"""Offline checks for the committed weekly-review batch boundary."""

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from secrets import token_hex
from unittest.mock import Mock, patch

from support import Fixture, entry, png, posting, rule

import audit
from adapters.base import Result
from store import dump
from transactions import Transaction


class WeeklyReviewBatchTests(Fixture):
    clock = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def add(self, *, files=(), entry_id=None, outcome="failed", **fields):
        row = audit.event(
            "draft",
            draft_id="f" * 32,
            outcome=outcome,
            text="Fictional expense",
            saved_at=None,
            pieces=None,
            files=list(files),
            questions=[],
            runs=[],
            proposal=None,
            doubts=[],
            check_errors=[],
            error=None,
            **fields,
        )
        self.clock += timedelta(seconds=1)
        row.update(time=self.clock.isoformat(), entry_id=entry_id)
        # After format 3 activation the line waits in the root file for checkpoint() to seed it.
        frozen = self.format3_files is not None
        if frozen:
            self.freeze(0o644)
        try:
            audit.append(self.ledger, row, lines=[] if frozen else None)
        finally:
            if frozen:
                self.freeze(0)
        return row["id"]

    def reviewer(self, answer, *, inspect=True):
        def run(task):
            if inspect:
                for row in task.lookups.call("review_pending", {})["items"]:
                    task.lookups.call("review_audit_line", {"line_id": row["id"]})
            return Result(answer)

        adapter = Mock(run=Mock(side_effect=run))
        adapter.describe.return_value.isolation = True
        return adapter

    def answer(self, *lines):
        return dict(
            lines=[
                dict(line=line, verdict="ok", note="Checked audit record")
                for line in lines
            ],
            rules=[],
        )

    def run_batch(self, path, adapter, batch=1, **options):
        from weekly_review_batch import run_batch

        with patch("adapters.get_adapter", return_value=adapter):
            return run_batch(replace(self.settings, timeout=15), path, batch, **options)

    def large_statement(self, count=13, *, pages=1):
        from support import metadata

        paths = [f"Bills/proof-{i:02}.md" for i in range(count)]
        for path in paths:
            (self.ledger / path).write_text("🧾" * 9000)
        account = "Liabilities:Card"
        declarations = json.loads((self.ledger / "data/accounts.json").read_text())
        declarations["accounts"]["Equity:Opening Balances"] = {}
        declarations["accounts"][account] = metadata(
            account, kind="card", currency="INR", label="Fictional card"
        )
        dump(self.ledger / "data/accounts.json", declarations)
        identity = "1" * 16
        expense = entry(
            identity,
            "2026-01-02",
            "Fictional purchase",
            [posting("Expenses:Food", "10.00"), posting(account, "-10.00")],
            evidence=[*paths, "Bills/statement.pdf"],
            statement={
                "end": "2026-01-31",
                "serial": "1",
                "page": 1,
                "source-page": None,
                "source-row": None,
            },
        )
        opening = entry(
            "3" * 16,
            "2026-01-01",
            "Fictional opening",
            [posting(account, "0.00"), posting("Equity:Opening Balances", "0.00")],
        )
        dump(self.ledger / "data/expenses/2026.json", [opening, expense])
        import pypdfium2 as pdfium

        with pdfium.PdfDocument.new() as pdf:
            for _ in range(pages):
                pdf.new_page(200, 200).close()
            pdf.save(self.ledger / "Bills/statement.pdf")
        summary = dict(
            kind="card",
            id="2" * 16,
            account=account,
            start="2026-01-01",
            end="2026-01-31",
            source="Bills/statement.pdf",
            **{
                "previous-balance": "0.00",
                "purchases": "10.00",
                "cash-advances": None,
                "credits": "0.00",
                "total-due": "10.00",
                "rows": 1,
            },
        )
        dump(self.ledger / "data/card-statements.json", [summary])
        from reconcile_statement import reconciliation_path

        reconciliation = reconciliation_path(
            self.ledger, summary["end"], account, declarations["accounts"][account]
        )
        reconciliation.parent.mkdir(exist_ok=True)
        dump(
            reconciliation,
            dict(
                rows=[
                    dict(
                        serial="1",
                        date="2026-01-02",
                        description="Fictional purchase",
                        amount="10.00",
                        direction="Debit",
                        page=1,
                    )
                ]
            ),
        )
        row = audit.event(
            "statement",
            statement=dict(
                periodStart=summary["start"],
                periodEnd=summary["end"],
                source=summary["source"],
                account=account,
            ),
            counts={},
            decisions=[],
            entry_ids=[identity],
            extraction="parser",
        )
        audit.append(self.ledger, row)
        self.checkpoint("Fictional large statement")
        self.activate_format3()
        return row["id"]

    def inspect_pass(self, task, *, incomplete=False, concern=False):
        rows = task.lookups.call("review_pending", {})["items"]
        for row in rows:
            for call in row["required"]:
                args = call["arguments"]
                result = task.lookups.call(call["tool"], args)
                while result.get("next") and not incomplete:
                    args = {**args, "cursor": result["next"]}
                    result = task.lookups.call(call["tool"], args)
        if "findings" in task.schema["properties"]:
            calls = [
                c
                for row in rows
                for c in row["required"]
                if c["tool"] == "review_evidence"
            ]
            return Result(
                dict(
                    findings=[
                        dict(
                            evidence=c["arguments"]["evidence_id"],
                            page=c["arguments"]["page"],
                            status="concern" if concern else "checked",
                            note="The receipt needs clarification."
                            if concern
                            else "Checked receipt against statement.",
                        )
                        for c in calls
                    ]
                )
            )
        return Result(self.answer(*(row["id"] for row in rows)))

    def test_grouped_drafts_checkpoint_large_evidence_without_a_statement(self):
        from weekly_review_batch import freeze_run

        paths = [f"Bills/proof-{i}.md" for i in range(8)]
        for path in paths:
            (self.ledger / path).write_text("Receipt")
        expense = entry(
            "1" * 16,
            "2026-01-02",
            "Fictional purchase",
            [posting("Expenses:Food", "10.00"), posting("Assets:Cash", "-10.00")],
            evidence=paths,
        )
        dump(self.ledger / "data/expenses/2026.json", [expense])
        lines = [self.add(entry_id=expense["id"]) for _ in range(2)]
        self.checkpoint("Related additions with several receipts")
        self.activate_format3()
        plan = freeze_run(self.settings)
        self.assertEqual(json.loads(plan.read_text())["batches"][0]["lines"], lines)
        adapter = self.reviewer(None)
        calls = []

        def inspect(task):
            rows = task.lookups.call("review_pending", {})["items"]
            calls.append([c["tool"] for row in rows for c in row["required"]])
            if "review_entry" in calls[-1]:
                self.assertIn(
                    "Finish every required audit and revision cursor", task.prompt
                )
                self.assertIn("Check every title, point and question", task.prompt)
                lookup = task.lookups.call

                def checked_lookup(tool, args):
                    result = lookup(tool, args)
                    if tool == "review_entry":
                        changes = json.loads(result["data"])["changes"]
                        self.assertEqual([c["audit_line"] for c in changes], lines)
                    return result

                task = replace(task, lookups=replace(task.lookups, call=checked_lookup))
            return self.inspect_pass(task)

        adapter.run.side_effect = inspect
        for _ in range(9):
            result = self.run_batch(plan, adapter, one_turn=True)
            if result["status"] == "prepared":
                break
        self.assertEqual(result["status"], "prepared")
        self.assertGreater(len(calls), 2)
        self.assertLessEqual(max(row.count("review_evidence") for row in calls), 6)
        self.assertEqual(sum(row.count("review_audit_line") for row in calls), 2)
        self.assertEqual(sum(row.count("review_entry") for row in calls), 1)
        self.assertEqual(sum(row.count("review_evidence") for row in calls), 16)

    def test_evidence_note_omits_only_unrecognized_codes(self):
        from weekly_review_batch import evidence_note

        code = "a2" * 5
        reference = "b3" * 5
        text = f"Receipt for lunch {code} paid with reference {reference.upper()}"
        self.assertEqual(
            evidence_note(text, {reference}),
            text.replace(code, "[…]"),
        )
        for invalid in (code, f"Code {code}", f"Paid for lunch Bills/{code}"):
            with self.assertRaises(ValueError) as rejected:
                evidence_note(invalid, set())
            self.assertNotIn(code, str(rejected.exception))

    def test_evidence_retry_names_the_oversized_note_without_quoting_it(self):
        from weekly_review_batch import freeze_run

        self.large_statement()
        plan = freeze_run(self.settings)
        adapter = self.reviewer(None)
        prompts = []

        def inspect(task):
            prompts.append(task.prompt)
            result = self.inspect_pass(task)
            length = 241 if len(prompts) == 1 else 240
            result.answer["findings"][0]["note"] = "x" * length
            result.answer["findings"][1]["note"] = "y" * 161
            result.answer["findings"][2]["note"] = "Lunch paid today " + "a2" * 5
            return result

        adapter.run.side_effect = inspect
        result = self.run_batch(plan, adapter, one_turn=True)
        self.assertEqual(result["status"], "retry")
        self.assertIn("findings 1 note must be at most 240 characters", result["error"])
        self.assertNotIn("xxx", (plan.parent / "1/attempt.json").read_text())
        self.assertFalse((plan.parent / "1/progress.json").exists())
        self.assertEqual(
            self.run_batch(plan, adapter, one_turn=True)["status"], "progress"
        )
        progress = json.loads((plan.parent / "1/progress.json").read_text())
        self.assertEqual(progress["passes"][0]["findings"][1]["note"], "y" * 161)
        self.assertEqual(
            progress["passes"][0]["findings"][2]["note"], "Lunch paid today […]"
        )
        self.assertIn("240 characters", prompts[0])
        self.assertIn(result["error"], prompts[1])

    def test_statement_checkpoint_validates_cursors_and_resumes_after_timeout(self):
        from adapters.base import AdapterError
        from weekly_review_batch import freeze_run

        line = self.large_statement()
        plan = freeze_run(self.settings)
        adapter = self.reviewer(None)
        adapter.run.side_effect = lambda task: self.inspect_pass(task, incomplete=True)
        self.assertEqual(
            self.run_batch(plan, adapter, one_turn=True)["status"], "retry"
        )
        progress = plan.parent / "1/progress.json"
        self.assertFalse(progress.exists())
        adapter.run.side_effect = self.inspect_pass
        self.assertEqual(
            self.run_batch(plan, adapter, one_turn=True)["status"], "progress"
        )
        first = json.loads(progress.read_text())
        self.assertTrue(first["passes"])
        # A partial record cannot count as proof that every page was seen.
        broken = json.loads(progress.read_text())
        broken["passes"][0]["findings"].pop()
        progress.write_text(json.dumps(broken))
        self.assertEqual(
            self.run_batch(plan, adapter, one_turn=True)["status"], "progress"
        )
        self.assertEqual(json.loads(progress.read_text()), first)
        self.assertFalse(any(r["kind"] == "review" for r in audit.records(self.view)))
        adapter.run.side_effect = AdapterError("Fictional deadline", kind="timeout")
        with self.assertRaises(AdapterError):
            self.run_batch(plan, adapter, one_turn=True)
        self.assertEqual(json.loads(progress.read_text()), first)
        seen = []

        def resume(task):
            seen.extend(
                (c["arguments"]["evidence_id"], c["arguments"]["page"])
                for row in task.lookups.call("review_pending", {})["items"]
                for c in row["required"]
                if c["tool"] == "review_evidence"
            )
            return self.inspect_pass(task)

        adapter.run.side_effect = resume
        for _ in range(10):
            result = self.run_batch(plan, adapter, one_turn=True)
            if result["status"] == "committed":
                break
        self.assertEqual(result["status"], "committed")
        completed = {
            (f["evidence"], f["page"]) for p in first["passes"] for f in p["findings"]
        }
        self.assertFalse(completed.intersection(seen))
        self.assertEqual(self.run_batch(plan, adapter)["status"], "committed")
        rows = audit.records(self.view)
        self.assertEqual(sum(r.get("line_id") == line for r in rows), 1)
        self.assertEqual(sum(r.get("status") == "batch" for r in rows), 1)

    def test_compare_pages_can_be_resolved_by_the_final_review(self):
        from weekly_review_batch import freeze_run

        line = self.large_statement(count=0, pages=8)
        plan = freeze_run(self.settings)
        adapter = self.reviewer(None)

        def inspect(task):
            result = self.inspect_pass(task)
            if "findings" in result.answer:
                first = result.answer["findings"][0]
                first.update(
                    status="compare",
                    note="The payment breakdown differs from the total.",
                )
            else:
                self.assertIn("Filed statement credits", task.prompt)
                self.assertIn("payment breakdown differs", task.prompt)
                self.assertIn("saved notes", task.prompt)
                result.answer["lines"][0]["note"] = (
                    "The saved note explains the discount and the card amount agrees."
                )
            return result

        adapter.run.side_effect = inspect
        for expected in ("progress", "progress", "prepared", "committed"):
            result = self.run_batch(plan, adapter, one_turn=True)
            self.assertEqual(result["status"], expected, result)
        [verdict] = [r for r in audit.records(self.view) if r.get("line_id") == line]
        self.assertEqual(verdict["verdict"], "ok")

    def test_compare_cannot_bypass_missing_context(self):
        from weekly_review_batch import freeze_run

        self.large_statement(count=0, pages=8)
        plan = freeze_run(self.settings)
        adapter = self.reviewer(None)

        def inspect(task):
            result = self.inspect_pass(task)
            for item in result.answer["findings"]:
                item["status"] = "compare"
            return result

        adapter.run.side_effect = inspect
        with patch(
            "review_lookup.ReviewLookup.statement",
            side_effect=ValueError("Unavailable"),
        ):
            result = self.run_batch(plan, adapter, one_turn=True)
        self.assertEqual(result["status"], "retry")
        self.assertIn("Unavailable statement context", result["error"])

    def test_statement_checkpoint_concerns_cannot_be_passed_as_ok(self):
        from weekly_review_batch import freeze_run

        self.large_statement()
        plan = freeze_run(self.settings)
        adapter = self.reviewer(None)
        adapter.run.side_effect = lambda task: self.inspect_pass(task, concern=True)
        for _ in range(8):
            result = self.run_batch(plan, adapter, one_turn=True)
            if result["status"] == "failed":
                break
        self.assertEqual(result["status"], "failed")
        self.assertFalse(any(r["kind"] == "review" for r in audit.records(self.view)))

    def test_statement_checkpoint_invalidates_changed_input_and_profile(self):
        from weekly_review_batch import freeze_run, run_batch

        self.large_statement()
        plan = freeze_run(self.settings)
        adapter = self.reviewer(None)
        starts = []

        def inspect(task):
            calls = [
                c
                for row in task.lookups.call("review_pending", {})["items"]
                for c in row["required"]
                if c["tool"] == "review_evidence"
            ]
            starts.append(calls[0]["arguments"])
            return self.inspect_pass(task)

        adapter.run.side_effect = inspect
        self.assertEqual(
            self.run_batch(plan, adapter, one_turn=True)["status"], "progress"
        )
        # A new revision must invalidate the checkpoint even if the filed
        # receipt bytes are unchanged. Format 3 evidence is immutable.
        self.add()
        self.checkpoint("Another fictional audit event")
        self.assertEqual(
            self.run_batch(plan, adapter, one_turn=True)["status"], "progress"
        )
        with patch("adapters.get_adapter", return_value=adapter):
            result = run_batch(
                replace(self.settings, model="fictional-other", timeout=15),
                plan,
                1,
                one_turn=True,
            )
        self.assertEqual(result["status"], "progress")
        self.assertEqual(starts, [starts[0]] * 3)
        progress = json.loads((plan.parent / "1/progress.json").read_text())
        self.assertEqual(len(progress["passes"]), 1)
        self.assertFalse(any(r["kind"] == "review" for r in audit.records(self.view)))

    def test_statement_checkpoint_splits_one_pdf_into_disjoint_page_passes(self):
        from weekly_review_batch import freeze_run

        self.large_statement(count=0, pages=13)
        plan = freeze_run(self.settings)
        adapter = self.reviewer(None)
        pages = []

        def inspect(task):
            calls = [
                c
                for row in task.lookups.call("review_pending", {})["items"]
                for c in row["required"]
                if c["tool"] == "review_evidence"
            ]
            self.assertLessEqual(len(calls), 6)
            self.assertEqual(len(task.images), len(calls))
            pages.append([c["arguments"]["page"] for c in calls])
            return self.inspect_pass(task)

        adapter.run.side_effect = inspect
        for _ in range(3):
            self.assertEqual(
                self.run_batch(plan, adapter, one_turn=True)["status"], "progress"
            )
        self.assertEqual(pages, [list(range(1, 7)), list(range(7, 13)), [13]])
        self.assertFalse(any(r["kind"] == "review" for r in audit.records(self.view)))

    def test_statement_checkpoint_can_report_unavailable_statement_context(self):
        from weekly_review_batch import freeze_run

        line = self.large_statement()
        plan = freeze_run(self.settings)
        adapter = self.reviewer(None)

        def inspect(task):
            if "findings" in task.schema["properties"]:
                return self.inspect_pass(task, concern=True)
            pending = task.lookups.call("review_pending", {})["items"]
            for row in pending:
                task.lookups.call("review_audit_line", dict(line_id=row["id"]))
            return Result(
                dict(
                    lines=[
                        dict(
                            line=line,
                            verdict="issue",
                            title="Statement context unavailable",
                            points=["The filed statement details could not be opened."],
                            decide="Can you check the filed statement details?",
                            evidence=pending[0]["evidence_ids"],
                            suggestion={"kind": "question-only"},
                        )
                    ],
                    rules=[],
                )
            )

        adapter.run.side_effect = inspect
        with patch(
            "review_lookup.ReviewLookup.statement",
            side_effect=ValueError("Unavailable fictional reconciliation"),
        ):
            for _ in range(12):
                result = self.run_batch(plan, adapter, one_turn=True)
                if result["status"] == "prepared":
                    break
            self.assertEqual(result["status"], "prepared")
        self.assertFalse(any(r["kind"] == "review" for r in audit.records(self.view)))

    def test_bulk_review_action_does_not_join_independent_corrections(self):
        from weekly_review_batch import related_lines

        rows = [
            dict(id="a", kind="correction", entry_id="1" * 16),
            dict(id="b", kind="correction", entry_id="2" * 16),
            dict(
                id="c",
                kind="review-action",
                changes=[dict(entry_id="1" * 16), dict(entry_id="2" * 16)],
            ),
        ]
        self.assertEqual(
            [[r["id"] for r in group] for group in related_lines(rows)],
            [["a"], ["b"], ["c"]],
        )

    def test_bad_optional_confirmation_keeps_question_and_evidence_checks(self):
        from weekly_review_batch import freeze_run

        line = self.add()
        answer = self.answer(line)
        answer["lines"] = [
            dict(
                line=line,
                verdict="issue",
                title="Check the date",
                points=["Two dates are printed."],
                decide="Which date did you pay?",
                evidence=[],
                suggestion=dict(kind="confirmation", field="unknown", target="bad"),
            )
        ]
        self.checkpoint("Fictional reviewer question")
        result = self.run_batch(freeze_run(self.settings), self.reviewer(answer))
        self.assertEqual(result["status"], "committed", result)
        record = next(r for r in audit.records(self.view) if r["kind"] == "review")
        self.assertEqual(record["suggestion"], dict(kind="question-only"))
        self.assertEqual(record["decide"], "Which date did you pay?")

    def test_third_verdict_with_three_choices_commits_on_first_attempt(self):
        from weekly_review_batch import freeze_run, run_batch

        lines = [self.add() for _ in range(3)]
        self.checkpoint("Fictional sources for three questions")
        self.activate_format3()
        question = "What happened here?"
        discarded = "Third optional answer"
        choices = [
            None,
            ["  First answer  ", "Second answer"],
            ["One", "Two", discarded],
        ]
        self.set_answers(
            dict(
                lines=[
                    dict(
                        line=line,
                        verdict="issue",
                        title="Question about a draft",
                        points=["The draft was left open."],
                        decide=question,
                        evidence=[],
                        suggestion={"kind": "question-only"},
                        choices=offered,
                    )
                    for line, offered in zip(lines, choices, strict=True)
                ],
                rules=[],
            )
        )
        plan = freeze_run(self.settings)
        result = run_batch(replace(self.settings, timeout=15), plan, 1)
        self.assertEqual(result["status"], "committed")
        (call,) = self.calls()
        for guidance in (
            "null or exactly two",
            "merchant order or invoice numbers",
            "original foreign amount",
            "compare entry notes with the recurring template",
        ):
            self.assertIn(guidance, call["stdin"])
        attempt = (plan.parent / "1/attempt.json").read_text()
        self.assertNotIn(discarded, attempt)
        self.assertEqual(json.loads(attempt)["attempt"], 1)
        issues = {
            row["line_id"]: row
            for row in audit.records(self.view)
            if row.get("verdict") == "issue"
        }
        self.assertEqual(set(issues), set(lines))
        self.assertEqual(issues[lines[1]]["choices"], ["First answer", "Second answer"])
        finding = issues[lines[2]]
        self.assertEqual(finding["decide"], question)
        self.assertNotIn("choices", finding)
        with self.client(worker=False, timeout=15) as client:
            reply = client.post(
                f"/api/review/issues/{finding['id']}/answer/{token_hex(16)}",
                json=dict(text="The draft is no longer needed."),
            )
            self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(audit.records(self.view)[-1]["actor"], "user")

    def test_direct_reviewer_passes_invalid_choice_shape_to_batch(self):
        from adapters.direct import DirectAPI
        from weekly_review_batch import freeze_run, run_batch

        line = self.add()
        self.checkpoint("Fictional source for a plain question")
        self.activate_format3()
        answer = dict(
            lines=[
                dict(
                    line=line,
                    verdict="issue",
                    title="Question about a draft",
                    points=["The draft was left open."],
                    decide="What happened here?",
                    evidence=[],
                    suggestion={"kind": "question-only"},
                    choices={"unexpected": "Discard this text"},
                )
            ],
            rules=[],
        )
        settings = replace(
            self.settings,
            timeout=15,
            review_profile=(
                ("adapter", "openai"),
                ("api_options", json.dumps({"baseUrl": "https://example.invalid"})),
            ),
        )
        response = {"choices": [{"message": {"content": json.dumps(answer)}}]}
        with (
            patch.object(DirectAPI, "key", return_value="offline"),
            patch.object(DirectAPI, "request", return_value=response) as request,
        ):
            result = run_batch(settings, freeze_run(settings), 1)
        self.assertEqual(result["status"], "committed")
        request.assert_awaited_once()
        finding = next(
            row for row in audit.records(self.view) if row.get("verdict") == "issue"
        )
        self.assertNotIn("choices", finding)

    def file_later_receipt(self):
        from PIL import Image

        original, added = "Bills/first.png", "Bills/later.png"
        identity = "0000000000000001"
        receipt = entry(
            identity,
            "2026-01-02",
            "Fictional expense",
            [posting("Assets:Cash", "-10.00"), posting("Expenses:Food", "10.00")],
            evidence=[original],
        )
        expenses = self.ledger / "data/expenses/2026.json"
        (self.ledger / original).write_bytes(png())
        dump(expenses, [receipt])
        line = self.add(
            entry_id=identity,
            outcome="added",
            files=[dict(original_name="first.png", filed_path=original)],
        )
        self.checkpoint("Add fictional expense")
        receipt["evidence"].append(added)
        dump(expenses, [receipt])
        Image.new("RGB", (16, 16), "green").save(self.ledger / added)
        (self.ledger / "Bills/unrelated.png").write_bytes(png())
        self.checkpoint("File a second fictional receipt")
        return line, identity, (self.ledger / added).read_bytes()

    def test_review_opens_later_filed_entry_receipt_from_the_pinned_revision(self):
        from weekly_review_batch import freeze_run

        line, identity, pinned_receipt = self.file_later_receipt()
        path = freeze_run(self.settings)
        (self.ledger / "Bills/later.png").write_bytes(b"Uncommitted receipt")

        def inspect(task):
            call = task.lookups.call
            (pending,) = call("review_pending", {})["items"]
            record = json.loads(call("review_audit_line", {"line_id": line})["data"])
            actual = json.loads(call("review_entry", {"entry_id": identity})["data"])
            self.assertEqual(actual["evidence"], record["evidence"])
            self.assertEqual(pending["evidence_ids"], list(actual["evidence"]))
            self.assertEqual(
                [source["label"] for source in actual["evidence"].values()],
                ["first.png", "later.png"],
            )
            self.assertEqual(
                [image.read_bytes() for image in task.images], [png(), pinned_receipt]
            )
            for index, handle in enumerate(actual["evidence"], 1):
                result = json.loads(
                    call("review_evidence", {"evidence_id": handle})["data"]
                )
                self.assertEqual(result["visuals"], [dict(page=1, image=index)])
            self.assertEqual(
                call("review_evidence", {"evidence_id": "Bills/unrelated.png"}),
                {"status": "outside_grant"},
            )
            return Result(self.answer(line))

        adapter = self.reviewer(None)
        adapter.run.side_effect = inspect
        self.assertEqual(
            self.run_batch(path, adapter, one_turn=True)["status"], "prepared"
        )
        (self.ledger / "Bills/later.png").write_bytes(pinned_receipt)
        self.assertEqual(
            self.run_batch(path, adapter, one_turn=True)["status"], "committed"
        )

    def test_review_opens_the_filed_statement_for_an_interest_entry_moved_by_hand(self):
        from support import metadata
        from audit_changes import change_line
        from store import read_json
        from weekly_review_batch import freeze_run

        account, income = "Assets:Bank:Cedar", "Income:Interest"
        path = self.ledger / "data/accounts.json"
        accounts = read_json(path)
        accounts["accounts"].update(
            {
                account: metadata(
                    account, kind="bank", currency="INR", label="Cedar Current"
                ),
                income: {},
                "Equity:Opening Balances": {},
            }
        )
        dump(path, accounts)
        source, receipt = "Bills/cedar-statement.csv", "Bills/cedar-receipt.md"
        opening = entry(
            "1" * 16,
            "2026-09-30",
            "Cedar opening",
            [
                posting(
                    account,
                    "1000.00",
                    **{"assert": dict(amount="1000.00", commodity="INR")},
                ),
                posting("Equity:Opening Balances", "-1000.00"),
            ],
        )
        interest = entry(
            "2" * 16,
            "2026-10-28",
            "Cedar interest",
            [posting(account, "75.00"), posting(income, "-75.00")],
            evidence=[source, receipt],
        )
        closing = entry(
            "3" * 16,
            "2026-10-31",
            "Closing balance",
            [
                posting(
                    account,
                    "0.00",
                    **{"assert": dict(amount="1075.00", commodity="INR")},
                )
            ],
            evidence=[source],
        )
        expenses = self.ledger / "data/expenses/2026.json"
        dump(expenses, [opening, interest, closing])
        printed = "Date,Description,Amount\n2026-10-28,Cedar interest,75.00\n"
        (self.ledger / source).write_text(printed)
        (self.ledger / receipt).write_text("Fictional interest receipt")
        member = dict(
            date=interest["date"],
            serial="1",
            description="Cedar interest",
            amount="75.00",
            direction="Credit",
            citation=dict(sheet="CSV", row=2),
            reference=None,
            balance="1075.00",
            disposition="recorded",
            **{"entry-id": interest["id"], "review-candidates": []},
        )
        summary = dict(
            kind="bank",
            id="4" * 16,
            account=account,
            start="2026-10-01",
            end="2026-10-31",
            source=source,
            debits="0.00",
            credits="75.00",
            rows=1,
            members=[member],
            reader="generic-csv",
            **{
                "opening-balance": "1000.00",
                "closing-balance": "1075.00",
                "source-balance-style": None,
                "assertion-id": closing["id"],
            },
        )
        dump(self.ledger / "data/card-statements.json", [summary])
        self.checkpoint("File the fictional Cedar statement")
        interest["date"] = "2026-10-29"
        dump(expenses, [opening, interest, closing])
        self.checkpoint("Move the interest entry by one day")
        revision = self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
        hand = change_line(self.ledger, revision, "user", recorded=True)
        audit.append(self.ledger, hand)
        self.checkpoint("Record who moved the fictional entry")

        def inspect(task):
            call = task.lookups.call
            (pending,) = call("review_pending", {})["items"]
            call("review_audit_line", {"line_id": hand["id"]})
            call("review_revision", {"line_id": hand["id"]})
            actual = json.loads(
                call("review_entry", {"entry_id": interest["id"]})["data"]
            )
            self.assertEqual(
                actual["statements"][0]["members"][0]["citation"],
                dict(sheet="CSV", row=2),
            )
            handles = {
                actual["evidence"][handle]["label"]: handle
                for handle in pending["evidence_ids"]
            }
            statement = call(
                "review_evidence", {"evidence_id": handles["cedar-statement.csv"]}
            )
            self.assertEqual(json.loads(statement["data"])["text"], printed)
            return Result(
                dict(
                    lines=[
                        dict(
                            line=hand["id"],
                            verdict="issue",
                            title="Check the interest date",
                            points=["The interest date moved by one day."],
                            decide="Which date belongs here?",
                            evidence=[handles["cedar-receipt.md"]],
                            suggestion={"kind": "question-only"},
                        )
                    ],
                    rules=[],
                )
            )

        adapter = self.reviewer(None)
        adapter.run.side_effect = inspect
        plan = freeze_run(self.settings)
        self.assertEqual(
            self.run_batch(plan, adapter, one_turn=True)["status"], "prepared"
        )
        result = self.run_batch(plan, adapter, one_turn=True)
        self.assertEqual(result["status"], "committed", result)
        with self.client(worker=False) as client:
            queue = client.get(
                "/api/drafts?include_added=true&include_review=true"
            ).json()["review"]["items"]
        finding = next(
            item
            for item in queue
            if item.get("finding_title") == "Check the interest date"
        )
        (statement,) = [
            link for link in finding["links"] if link["kind"] == "statement"
        ]
        self.assertEqual(statement["label"], "Cedar Current statement · row 2")
        self.assertIn("statement_row=1", statement["href"])

    def test_citations_never_cross_revision_page_or_finding_boundaries(self):
        from weekly_review_batch import checked_evidence

        first = dict(
            line="first", path="Bills/later.png", revision="current", pages=[1]
        )
        second = dict(first, line="second")
        allowed = {"a": first, "b": second}
        self.assertEqual(checked_evidence(["a"], allowed, set()), ["a", "b"])
        self.assertEqual(checked_evidence(["a", "b"], allowed, {"second"}), ["a", "b"])
        self.assertEqual(checked_evidence([], {}, set()), [])
        for change in (
            dict(revision="older"),
            dict(path="Bills/other.png"),
            dict(pages=[2]),
        ):
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(ValueError, "missing"),
            ):
                checked_evidence(
                    ["a"], {"a": first, "b": dict(second, **change)}, set()
                )
        with self.assertRaisesRegex(ValueError, "outside"):
            checked_evidence(["a", "b"], {"a": first}, set())
        with self.assertRaisesRegex(ValueError, "missing"):
            checked_evidence(["a"], allowed, {"second"})
        with self.assertRaisesRegex(ValueError, "missing"):
            checked_evidence([], allowed, set())

    def test_retry_supplies_only_valid_citations_after_unknown_and_missing_ids(self):
        from weekly_review_batch import freeze_run

        line, _, _ = self.file_later_receipt()
        plan = freeze_run(self.settings)
        unknown = token_hex(16)

        def review(task):
            (row,) = task.lookups.call("review_pending", {})["items"]
            count = adapter.run.call_count
            if count > 1:
                self.assertIn(
                    "outside this finding" if count == 2 else "Evidence is missing",
                    task.prompt,
                )
                self.assertNotIn(unknown, task.prompt)
                mapping = json.loads(
                    task.prompt.split("Valid evidence IDs by audit line: ")[
                        1
                    ].splitlines()[0]
                )
                self.assertEqual(mapping, {line: row["evidence_ids"]})
            return Result(
                dict(
                    lines=[
                        dict(
                            line=line,
                            verdict="issue",
                            title="Check the receipt date",
                            points=["The printed date is unclear."],
                            decide="Which date did the payment go through?",
                            evidence=(
                                [unknown]
                                if count == 1
                                else []
                                if count == 2
                                else row["evidence_ids"]
                            ),
                            suggestion={"kind": "question-only"},
                        ),
                    ],
                    rules=[],
                )
            )

        adapter = self.reviewer(None)
        adapter.run.side_effect = review
        for _ in range(2):
            result = self.run_batch(plan, adapter, one_turn=True)
            self.assertEqual(result["status"], "retry", result)
            attempt = plan.parent / "1" / "attempt.json"
            self.assertNotIn(unknown, attempt.read_text())
            self.assertNotIn("Valid evidence IDs", attempt.read_text())
        result = self.run_batch(plan, adapter, one_turn=True)
        self.assertEqual(result["status"], "prepared", result)
        self.assertEqual(
            self.run_batch(plan, adapter, one_turn=True)["status"], "committed"
        )
        self.assertEqual(adapter.run.call_count, 3)

    def test_shared_file_citations_are_scoped_to_each_audit_line(self):
        from weekly_review_batch import freeze_run

        first, identity, _ = self.file_later_receipt()
        second = self.add(
            entry_id=identity,
            files=[dict(original_name="Later receipt", filed_path="Bills/later.png")],
        )
        self.checkpoint("Two lines cite the same filed receipts")
        plan = freeze_run(self.settings)
        expected = []

        def review(task):
            rows = task.lookups.call("review_pending", {})["items"]
            by_line = {}
            for row in rows:
                line = row["id"]
                raw = task.lookups.call("review_audit_line", {"line_id": line})
                handles = json.loads(raw["data"])["evidence"]
                self.assertEqual(row["evidence_ids"], list(handles))
                self.assertEqual(len(handles), 2)
                by_line[line] = {
                    source["label"]: key for key, source in handles.items()
                }
            self.assertTrue(
                set(by_line[first].values()).isdisjoint(by_line[second].values())
            )
            expected.extend(by_line[line]["later.png"] for line in (first, second))
            return Result(
                dict(
                    lines=[
                        dict(
                            line=first,
                            verdict="issue",
                            title="Check the receipt date",
                            points=["The receipt and payment dates differ."],
                            decide="Which date did the payment go through?",
                            evidence=[expected[0]],
                            suggestion={"kind": "question-only"},
                        ),
                        dict(line=second, verdict="covered", issue_line=first),
                    ],
                    rules=[],
                )
            )

        adapter = self.reviewer(None)
        adapter.run.side_effect = review
        result = self.run_batch(plan, adapter)
        self.assertEqual(result["status"], "committed", result)
        self.assertEqual(adapter.run.call_count, 1)
        (issue,) = [r for r in audit.records(self.view) if r.get("verdict") == "issue"]
        self.assertEqual(issue["evidence"], expected)
        self.assertEqual(
            [ref["path"] for ref in issue["evidence_refs"]], ["Bills/later.png"] * 2
        )

    def test_review_links_two_verdicts_to_one_expense_issue(self):
        from weekly_review_batch import freeze_run

        first, identity, _ = self.file_later_receipt()
        separate = self.add(
            files=[dict(original_name="Other PDF", filed_path="Bills/other.pdf")]
        )
        edit = self.add(
            entry_id=identity,
            files=[dict(original_name="Later receipt", filed_path="Bills/later.png")],
        )
        self.checkpoint("Record the later receipt and a separate upload")
        path = freeze_run(self.settings)
        self.assertEqual(
            [b["lines"] for b in json.loads(path.read_text())["batches"]],
            [[first, edit], [separate]],
        )

        def review(task):
            rows = task.lookups.call("review_pending", {})["items"]
            self.assertEqual([row["id"] for row in rows], [first, edit])
            self.assertEqual(len(task.images), 2)
            evidence = list(
                dict.fromkeys(handle for row in rows for handle in row["evidence_ids"])
            )
            issue = dict(
                line=first,
                verdict="issue",
                title="Payment date unclear",
                points=[
                    "The two receipts show different dates.",
                    "The later receipt has no payment reference.",
                ],
                decide="Which date did the payment go through?",
                evidence=evidence,
                suggestion={"kind": "question-only"},
            )
            if adapter.run.call_count == 1:
                return Result(dict(lines=[issue, dict(issue, line=edit)], rules=[]))
            return Result(
                dict(
                    lines=[dict(line=edit, verdict="covered", issue_line=first), issue],
                    rules=[],
                )
            )

        adapter = self.reviewer(None)
        adapter.run.side_effect = review
        committed = self.run_batch(path, adapter)
        self.assertEqual(committed["status"], "committed", committed)
        self.assertEqual(adapter.run.call_count, 2)
        self.assertEqual(
            (committed["marker"]["checked"], committed["marker"]["issues"]), (2, 1)
        )
        (issue,) = [r for r in audit.records(self.view) if r.get("verdict") == "issue"]
        (covered,) = [
            r for r in audit.records(self.view) if r.get("verdict") == "covered"
        ]
        self.assertEqual(
            (covered["line_id"], covered["review_issue_id"]), (edit, issue["id"])
        )
        self.assertEqual(issue["entry_id"], identity)
        self.assertEqual(len(issue["points"]), 2)
        plan = json.loads(freeze_run(self.settings).read_text())
        self.assertEqual(
            [
                item["id"]
                for batch in plan["batches"]
                for item in batch.get("carry", [])
            ],
            [issue["id"]],
        )

        def explain(task):
            sources = task.lookups.call("review_pending", {})["items"]
            self.assertEqual({row["id"] for row in sources}, {first, edit})
            self.assertIn(issue["points"][1], task.prompt)
            return Result(
                dict(text="Use the date shown on the cleared payment.", suggestion=None)
            )

        with self.client(worker=False, timeout=15) as client:
            weekly = client.app.state.worker.weekly
            weekly.ready = True
            result = client.post(
                f"/api/review/issues/{issue['id']}/explain/{token_hex(16)}", json={}
            )
            self.assertEqual(result.status_code, 200, result.text)
            adapter.run.side_effect = explain
            with patch("adapters.get_adapter", return_value=adapter):
                self.assertTrue(weekly.tick())
                self.assertTrue(weekly.tick())
            reply = audit.records(self.view)[-1]
            self.assertEqual(
                (reply["kind"], reply["actor"], reply["review_issue_id"]),
                ("review-message", "reviewer", issue["id"]),
            )

    def test_review_timeout_keeps_large_linked_batches_together(self):
        from weekly_review_batch import batches
        from weekly_review_service import split

        rows = [
            dict(id=str(index), kind="draft", entry_id="a" * 16) for index in range(4)
        ]
        (batch,) = batches(rows, [], {})
        self.assertEqual(batch["lines"], [row["id"] for row in rows])
        self.assertEqual(split(batch), [batch])
        carry = dict(id="b" * 32)
        self.assertEqual(
            split(dict(batch, carry=[carry])),
            [batch, dict(lines=[], rules={}, carry=[carry])],
        )

    def test_rejected_review_reply_names_the_field_and_rule(self):
        from jsonschema import Draft202012Validator
        from jsonschema.exceptions import best_match
        from weekly_review_batch import SCHEMA, schema_problem

        line = "a" * 32
        ok = dict(line=line, verdict="ok", note="Matches the receipt.")
        issue = dict(line=line, verdict="issue", title="Date unclear")
        covered = dict(line=line, verdict="covered", issue_line="unknown")
        rule = dict(rule="b" * 16, verdict="confirm", reason="x" * 601)
        text = "must not contain record IDs or ledger file paths"
        for lines, rules, expected in (
            (
                [ok, ok | dict(note="Read data/private.json")],
                [],
                f"lines 2 note {text}",
            ),
            ([ok | dict(note="See Bills/private.pdf")], [], f"lines 1 note {text}"),
            ([ok | dict(note="x" * 601)], [], "lines 1 note must be at most 600"),
            (
                [ok | dict(private=1)],
                [],
                "can only have the fields line, verdict, note",
            ),
            ([issue], [], "lines 1 is missing decide, points, evidence, suggestion"),
            (
                [
                    issue
                    | dict(
                        decide="Which day?",
                        points=[],
                        evidence=[],
                        suggestion={"kind": "question-only"},
                    )
                ],
                [],
                "lines 1 points must have at least 1 item",
            ),
            ([covered], [], "lines 1 issue_line failed the pattern schema rule"),
            ([ok | dict(verdict=["ok"])], [], "lines 1 needs the verdict ok, issue"),
            ([ok], [rule], "rules 1 reason must be at most 600 characters"),
        ):
            with self.subTest(expected=expected):
                answer = dict(lines=lines, rules=rules)
                error = best_match(Draft202012Validator(SCHEMA).iter_errors(answer))
                problem = schema_problem(error, answer)
                self.assertIn(expected, problem)
                self.assertNotIn("private", problem)
                self.assertNotIn(line, problem)

    def test_repeated_id_in_ok_note_commits_redacted_after_one_rewrite(self):
        from weekly_review_batch import freeze_run

        first, second = self.add(), self.add()
        self.checkpoint("Two fictional review lines")
        plan = freeze_run(self.settings)
        answer = self.answer(first, second)
        code = "af" * 10
        answer["lines"][1]["note"] = f"Receipt matches saved payment {code}."
        adapter = self.reviewer(answer)
        result = self.run_batch(plan, adapter, one_turn=True)
        self.assertEqual(result["status"], "retry", result)
        self.assertNotIn(code, (plan.parent / "1/attempt.json").read_text())
        result = self.run_batch(plan, adapter, one_turn=True)
        self.assertEqual(result["status"], "prepared", result)
        self.assertIn(
            "note must not contain record or change IDs",
            adapter.run.call_args.args[0].prompt,
        )
        self.assertNotIn(code, adapter.run.call_args.args[0].prompt)
        self.assertNotIn(code, (plan.parent / "1/attempt.json").read_text())
        result = self.run_batch(plan, adapter, one_turn=True)
        self.assertEqual(result["status"], "committed", result)
        self.assertEqual(adapter.run.call_count, 2)
        notes = {
            r["line_id"]: r["note"]
            for r in audit.records(self.view)
            if r.get("verdict") == "ok"
        }
        self.assertEqual(
            notes,
            {
                first: "Checked audit record",
                second: "Receipt matches saved payment […].",
            },
        )

    def test_long_point_keeps_every_word_or_requests_a_shorter_answer(self):
        from weekly_review_batch import freeze_run

        first = self.add()
        second = self.add()
        self.checkpoint("Two fictional review lines")
        plan = freeze_run(self.settings)
        text = (
            "The receipt shows a different date from the date on the statement. "
            "The payment may have arrived after the billing period ended, so the two dates could both be correct."
        )
        self.assertGreater(len(text), 160)
        issue = dict(
            line=second,
            verdict="issue",
            title="Check the payment date",
            decide="Which date should we keep?",
            points=[text],
            evidence=[],
            suggestion={"kind": "question-only"},
        )

        answer = self.answer(first)
        answer["lines"].append(issue)
        adapter = self.reviewer(answer)
        result = self.run_batch(plan, adapter)
        self.assertEqual(result["status"], "committed", result)
        self.assertEqual(adapter.run.call_count, 1)
        (saved,) = [r for r in audit.records(self.view) if r.get("verdict") == "issue"]
        self.assertEqual(" ".join(saved["points"]), text)
        self.assertEqual(saved["note"], text)
        self.assertEqual(len(saved["points"]), 2)
        self.assertTrue(all(p.endswith(".") and len(p) <= 160 for p in saved["points"]))

    def test_point_wrapping_preserves_limits_and_checks_before_splitting(self):
        from weekly_review_batch import fit_points
        from review_decisions import OwnerProseError

        for original in (
            ["x" * 161],
            ["word " * 100],
            ["word " * 35, "Two", "Three", "Four"],
            ["word " * 35, "", "Three"],
            [None],
            [],
            [""],
        ):
            with self.subTest(length=len(original)):
                self.assertEqual(fit_points(original, ()), original)
        third = [
            "The dates differ.",
            "Check the invoice.",
            "The bank reported the same amount. " * 5,
        ]
        wrapped = fit_points(third, ())
        self.assertEqual(" ".join(wrapped), " ".join(third).strip())
        self.assertLessEqual(len(wrapped), 3)
        self.assertTrue(all(len(p) <= 160 for p in wrapped))
        # A line break between the quoted key and colon must not hide a JSON key.
        with self.assertRaisesRegex(OwnerProseError, "JSON keys"):
            fit_points(["A" * 153 + ' "date" : tomorrow'], ())
        with self.assertRaises(OwnerProseError):
            fit_points(["word " * 31 + " Bills/receipt.pdf"], ())

    def test_review_provider_shapes_are_typed_and_closed(self):
        from agent_check import compatibility_schema
        from review_followup import reply_schema, checked_reply, InvalidReply
        from review_lookup import review_wire_schema
        from weekly_review_batch import output_schema
        from jsonschema import Draft202012Validator

        def check(node):
            if "const" in node or "enum" in node:
                self.assertEqual(node["type"], "string")
            if node.get("type") == "object":
                self.assertFalse(node["additionalProperties"])
                self.assertEqual(set(node["properties"]), set(node["required"]))
            for key in ("$defs", "properties"):
                for child in node.get(key, {}).values():
                    check(child)
            for child in node.get("anyOf", []):
                check(child)
            if "items" in node:
                check(node["items"])

        batch = output_schema(self.ledger)
        probe = compatibility_schema(self.settings.for_role("review"), self.ledger)
        check(probe)
        wire = review_wire_schema(reply_schema(batch))
        check(wire)
        question = dict(
            text="Which date should I use?", outcome="question", suggestion=None
        )
        self.assertEqual(
            checked_reply(question, wire)["suggestion"]["outcome"], "question"
        )
        for outcome in ("edit", "choices"):
            with self.assertRaises(InvalidReply):
                checked_reply(dict(question, outcome=outcome), wire)
        validate = Draft202012Validator(wire)
        self.assertTrue(
            validate.is_valid(dict(question, suggestion={"kind": "question-only"}))
        )
        self.assertFalse(
            validate.is_valid(
                dict(question, suggestion={"kind": "question-only", "extra": True})
            )
        )
        self.assertFalse(
            validate.is_valid(dict(question, suggestion={"kind": "other"}))
        )

    def test_review_schema_limits_prose_length_and_rejects_paths(self):
        from jsonschema import Draft202012Validator
        from review_lookup import review_wire_schema
        from weekly_review_batch import SCHEMA, output_schema

        validator = Draft202012Validator(SCHEMA)
        good = dict(
            line="a" * 32,
            verdict="issue",
            title="Payment date unclear",
            points=["The receipt dates disagree."],
            decide="Which date was paid?",
            evidence=[],
            suggestion={"kind": "question-only"},
        )
        self.assertTrue(validator.is_valid(dict(lines=[good], rules=[])))
        for fields in (
            dict(points=["x" * 161]),
            dict(decide="Check Bills/receipt.pdf?"),
            dict(points=["Read data/expenses."]),
            dict(note="x" * 601),
        ):
            with self.subTest(fields=fields):
                self.assertFalse(
                    validator.is_valid(dict(lines=[good | fields], rules=[]))
                )

        schema = output_schema(self.ledger)
        wire = review_wire_schema(schema)
        issue = wire["properties"]["lines"]["items"]["anyOf"][1]
        self.assertEqual(set(issue["properties"]), set(issue["required"]))
        points = issue["properties"]["points"]
        self.assertEqual(points["minItems"], 1)
        self.assertNotIn("maxItems", points)
        self.assertIn("3", points["description"])
        self.assertNotIn("maxLength", points["items"])
        self.assertIn("160", points["items"]["description"])
        self.assertIn("unique", issue["properties"]["evidence"]["description"])
        definitions = wire["$defs"]
        schedule = definitions["Schedule"]["properties"]
        self.assertIn("at least 1", schedule["interval"]["description"])
        anchor = schedule["anchor-day"]["anyOf"][0]
        self.assertNotIn("minimum", anchor)
        self.assertNotIn("maximum", anchor)
        self.assertIn("at most 31", anchor["description"])
        orders = definitions["References"]["properties"]["order-id"]
        self.assertNotIn("uniqueItems", orders)
        self.assertIn("unique", orders["description"])

    def test_owner_questions_reject_internal_data_and_multiple_decisions(self):
        from review_decisions import check_owner_prose

        for field, text, constraint in (
            ("decide", "Should references.order-id change?", "field paths"),
            ("decide", 'Is "original-amount": missing?', "JSON keys"),
            ("decide", "Should the order-id change?", "JSON keys"),
            ("decide", "Was DA19A88F the payment reference?", "IDs"),
            ("decide", "Does ledger.json have the date?", "file names"),
            ("decide", "Was it paid? What date?", "one question"),
            (
                "choices",
                "Move the payment to the first day printed on the card statement",
                "60",
            ),
        ):
            with (
                self.subTest(field=field, text=text),
                self.assertRaisesRegex(ValueError, constraint),
            ):
                check_owner_prose(field, text)
        check_owner_prose(
            "decide",
            "On the September card statement, what is the Value Date on the interest row?",
        )
        check_owner_prose("choices", "Move both payments to 1 Oct")
        check_owner_prose("decide", "Is the assertion from your last edit?")
        check_owner_prose("choices", "Use the posting date")

    def test_review_only_accepts_references_from_expenses_in_the_batch(self):
        from weekly_review_batch import freeze_run

        identity, outside = "0" * 16, "B2C3D4E5"
        reference, order = "1234567890123456789", "A1" * 8
        expense = entry(
            identity,
            "2026-01-02",
            "Fictional expense",
            [posting("Assets:Cash", "-10.00"), posting("Expenses:Food", "10.00")],
            references={"reference": f"UTR {reference}", "order-id": [order, identity]},
        )
        other = dict(
            expense, id="1" * 16, references={"reference": None, "order-id": [outside]}
        )
        dump(self.ledger / "data/expenses/2026.json", [expense, other])
        line = self.add(entry_id=identity, outcome="added")
        self.checkpoint("Add fictional expenses with references")
        self.activate_format3()
        point = (
            f"Payment reference {reference} appears on order number {order.lower()}."
        )
        issue = dict(
            line=line,
            verdict="issue",
            title=f"Payment reference {reference}",
            decide=f"Which date was order number {order} paid?",
            choices=[f"The date for order number {order}", "The printed date"],
            points=[point],
            evidence=[],
            suggestion={"kind": "question-only"},
        )
        for rejected in (outside, identity):
            with self.subTest(rejected=rejected):
                invalid = dict(issue, points=[f"{point} Check {rejected}."])
                adapter = self.reviewer(dict(lines=[invalid], rules=[]))
                result = self.run_batch(freeze_run(self.settings), adapter)
                self.assertEqual(result["status"], "failed")
                self.assertNotIn(rejected, result["error"])
                self.assertNotIn("describe the expense", result["error"])
                self.assertIn("character", result["error"])
                self.assertIn(
                    "describe the expense", adapter.run.call_args.args[0].prompt
                )
                for saved in (self.ledger / "drafts/weekly-review").rglob(
                    "attempt.json"
                ):
                    diagnostic = json.loads(saved.read_text())["error"]
                    self.assertNotIn(rejected, diagnostic)
                    self.assertNotIn("Please describe", diagnostic)
                self.assertEqual(adapter.run.call_count, 2)
                self.assertIn(result["error"], adapter.run.call_args.args[0].prompt)

        with self.subTest(references_in_batch=True):
            result = self.run_batch(
                freeze_run(self.settings), self.reviewer(dict(lines=[issue], rules=[]))
            )
            self.assertEqual(result["status"], "committed", result)

    def test_reference_question_survives_carry_and_followup_after_edit(self):
        from corrections import wire_entry
        from replacements import entry_hash
        from weekly_review_batch import freeze_run

        identity, reference = "0" * 16, "1234567890123456789"
        expense = entry(
            identity,
            "2026-01-02",
            "Fictional workshop",
            [posting("Assets:Cash", "-10.00"), posting("Expenses:Food", "10.00")],
            references={"reference": reference, "order-id": []},
        )
        dump(self.ledger / "data/expenses/2026.json", [expense])
        source, covered = self.add(entry_id=identity), self.add(entry_id=identity)
        self.checkpoint("Fictional linked review sources")
        self.activate_format3()
        question = f"Which date was payment reference {reference} paid?"
        initial = dict(
            lines=[
                dict(
                    line=source,
                    verdict="issue",
                    title="Check the payment date",
                    points=[f"The payment reference is {reference}."],
                    decide=question,
                    evidence=[],
                    suggestion={"kind": "question-only"},
                ),
                dict(line=covered, verdict="covered", issue_line=source),
            ],
            rules=[],
        )
        self.assertEqual(
            self.run_batch(freeze_run(self.settings), self.reviewer(initial))["status"],
            "committed",
        )
        issue = next(
            row for row in audit.records(self.view) if row.get("verdict") == "issue"
        )

        def carry(task):
            pending = task.lookups.call("review_pending", {})
            self.assertEqual(pending["items"], [])
            self.assertEqual(
                pending["carry"], [dict(id=issue["id"], question=question)]
            )
            return Result(
                dict(
                    lines=[],
                    rules=[],
                    carry=[dict(issue=issue["id"], question=question)],
                )
            )

        adapter = self.reviewer(None)
        adapter.run.side_effect = carry
        self.assertEqual(
            self.run_batch(freeze_run(self.settings), adapter)["status"], "committed"
        )
        adapter.run.assert_called_once()

        with self.client(worker=False, timeout=15) as client:
            weekly = client.app.state.worker.weekly
            weekly.gate = Mock()
            proposal = wire_entry(self.settings, expense)
            proposal["entry"]["references"] = None
            result = client.post(
                f"/api/entries/{identity}/corrections/{token_hex(16)}",
                json=dict(version=entry_hash(expense), proposal=proposal),
            )
            self.assertEqual(result.status_code, 200, result.text)
            # Both follow-up routes retain the original scoped reference after an edit.
            for action in ("explain", "answer"):
                response = client.post(
                    f"/api/review/issues/{issue['id']}/{action}/{token_hex(16)}",
                    json=dict(text="Please compare the payment dates."),
                )
                self.assertEqual(response.status_code, 200, response.text)

                def reply(task):
                    sources = task.lookups.call("review_pending", {})["items"]
                    self.assertEqual({row["id"] for row in sources}, {source, covered})
                    return Result(dict(text=question, suggestion=None))

                adapter.run.reset_mock()
                adapter.run.side_effect = reply
                with patch("adapters.get_adapter", return_value=adapter):
                    for _ in range(5):
                        weekly.next_check = 0
                        weekly.tick()
                        if audit.records(self.view)[-1].get("actor") == "reviewer":
                            break
                adapter.run.assert_called_once()
                self.assertEqual(audit.records(self.view)[-1]["text"], question)

        # The next matched carry also retains the original reference from the edit's before values.
        plan = freeze_run(self.settings)

        def matched(task):
            pending = task.lookups.call("review_pending", {})
            lines = [
                dict(line=row["id"], verdict="ok", note="Checked edit")
                for row in pending["items"]
            ]
            for row in pending["items"]:
                for call in row["required"]:
                    task.lookups.call(call["tool"], call["arguments"])
            return Result(
                dict(
                    lines=lines,
                    rules=[],
                    carry=[dict(issue=issue["id"], question=question)],
                )
            )

        adapter.run.side_effect = matched
        self.assertEqual(self.run_batch(plan, adapter)["status"], "committed")

    def test_review_retries_unclear_owner_question_once(self):
        from weekly_review_batch import freeze_run

        line = self.add()
        self.checkpoint("Fictional source for a question")
        issue = dict(
            line=line,
            verdict="issue",
            title="Payment date unclear",
            points=["The receipt and the card statement show different dates."],
            decide="What is the posting date? What about the next payment?",
            evidence=[],
            suggestion={"kind": "question-only"},
        )
        adapter = self.reviewer(dict(lines=[issue], rules=[]))
        result = self.run_batch(freeze_run(self.settings), adapter)
        self.assertEqual(
            result, dict(status="failed", error="decide must ask one question")
        )
        self.assertEqual(adapter.run.call_count, 2)
        self.assertIn(result["error"], adapter.run.call_args.args[0].prompt)
        self.assertNotIn(issue["decide"], adapter.run.call_args.args[0].prompt)

    def test_later_filed_entry_receipt_uses_batch_visual_limits(self):
        from review_lookup import ReviewLookup, issue_grant

        line, _, _ = self.file_later_receipt()
        revision = self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
        grant = issue_grant(self.ledger, self.base, revision, [line])
        self.assertEqual(
            [source["path"] for source in grant.evidence.values()],
            ["Bills/first.png", "Bills/later.png"],
        )
        for limit, value in [("VISUAL_LIMIT", 1), ("VISUAL_BYTES", len(png()))]:
            with self.subTest(limit=limit), patch("review_lookup." + limit, value):
                lookup = ReviewLookup(self.ledger, grant)
                self.assertEqual(len(lookup.images(self.base)), 1)
                _, later = grant.evidence
                self.assertEqual(lookup.evidence(later)["status"], "too_many_pages")

    def test_review_compares_ledger_names_at_the_setting_change(self):
        from currency_settings import update_name
        from store import read_json
        from weekly_review_batch import freeze_run

        old = read_json(self.ledger / "ledger.json")["name"]
        renamed = update_name(self.settings, "River Ledger")["commit_id"]
        line = audit.records(self.view)[-1]["id"]
        update_name(self.settings, "Hill Ledger")

        def inspect(task):
            call = task.lookups.call
            call("review_audit_line", {"line_id": line})
            change = json.loads(call("review_revision", {"line_id": line})["data"])
            self.assertEqual(change["commit"], renamed)
            self.assertIn(f'-  "name": "{old}",', change["diff"])
            self.assertIn('+  "name": "River Ledger",', change["diff"])
            return Result(self.answer(line))

        adapter = self.reviewer(None)
        adapter.run.side_effect = inspect
        self.assertEqual(
            self.run_batch(freeze_run(self.settings), adapter)["status"], "committed"
        )

    def test_review_retry_names_missing_evidence_page_for_both_profiles(self):
        from review_lookup import encode
        from test_agent import pdf_bytes
        from weekly_review_batch import freeze_run

        (self.ledger / "Bills/fictional.pdf").write_bytes(pdf_bytes(3))
        for profile in ("codex", "claude"):
            with self.subTest(profile=profile):
                line = self.add(
                    files=[
                        dict(
                            original_name="Fictional receipt",
                            filed_path="Bills/fictional.pdf",
                        )
                    ]
                )
                self.checkpoint("Fictional multipage receipt")
                path = freeze_run(self.settings)
                attempt = path.parent / "1/attempt.json"

                def review(task):
                    pending = task.lookups.call("review_pending", {})["items"][0]
                    (handle,) = pending["evidence_ids"]
                    audit_call = dict(
                        tool="review_audit_line", arguments={"line_id": line}
                    )
                    page_two, page_three = (
                        dict(
                            tool="review_evidence",
                            arguments={"evidence_id": handle, "page": page},
                        )
                        for page in (2, 3)
                    )
                    self.assertEqual(
                        pending["required"], [audit_call, page_two, page_three]
                    )
                    self.assertIn(
                        "make the calls in each item’s required list", task.prompt
                    )
                    if adapter.run.call_count == 1:
                        calls = [audit_call, page_two]
                    else:
                        missing = {line: [page_three]}
                        state = json.loads(attempt.read_text())
                        self.assertEqual(state["missing"], missing)
                        self.assertEqual(state["failures"], 1)
                        self.assertIn(state["error"], task.prompt)
                        self.assertIn(
                            "Missing required calls by ID: " + encode(missing),
                            task.prompt,
                        )
                        calls = pending["required"]
                    for call in calls:
                        self.assertEqual(
                            task.lookups.call(call["tool"], call["arguments"])[
                                "status"
                            ],
                            "available",
                        )
                    return Result(self.answer(line))

                adapter = self.reviewer(None)
                adapter.run.side_effect = review
                with patch.object(
                    self,
                    "settings",
                    replace(self.settings, review_profile=(("adapter", profile),)),
                ):
                    retry = self.run_batch(path, adapter, one_turn=True)
                    self.assertEqual(
                        retry,
                        dict(
                            status="retry",
                            error="Check all required records and evidence, or report an issue",
                        ),
                    )
                    self.assertEqual(
                        self.run_batch(path, adapter, one_turn=True)["status"],
                        "prepared",
                    )
                    self.assertEqual(
                        self.run_batch(path, adapter, one_turn=True)["status"],
                        "committed",
                    )
                self.assertEqual(adapter.run.call_count, 2)
                self.assertEqual(
                    json.loads(attempt.read_text())["error"], retry["error"]
                )

    def test_review_records_validation_reason_without_rejected_answer_content(self):
        from weekly_review_batch import freeze_run

        self.add()
        self.checkpoint("Fictional invalid answer")
        path = freeze_run(self.settings)
        adapter = self.reviewer(
            '{"fictional-private-text":0,"fictional-private-text":1}'
        )
        result = self.run_batch(path, adapter)
        reason = "Return valid review JSON with unique keys"
        self.assertEqual(result, dict(status="failed", error=reason))
        state = (path.parent / "1/attempt.json").read_text()
        self.assertEqual(json.loads(state)["error"], reason)
        self.assertNotIn("fictional-private-text", state)
        for invocation in adapter.run.call_args_list[1:]:
            self.assertIn(reason, invocation.args[0].prompt)
            self.assertNotIn("fictional-private-text", invocation.args[0].prompt)

    def test_review_batch_rejects_missing_duplicate_or_stale_ids(self):
        from weekly_review_batch import freeze_run

        first, second = self.add(), self.add()
        self.checkpoint("Fictional batch")
        for bad in (
            self.answer(first),
            self.answer(first, first),
            self.answer(first, "a" * 32),
            '{"lines":[],"lines":[],"rules":[]}',
            " " * (128 * 1024 + 1),
        ):
            with self.subTest(answer=str(bad)[:80]):
                adapter = self.reviewer(bad)
                self.assertEqual(
                    self.run_batch(freeze_run(self.settings), adapter)["status"],
                    "failed",
                )
                self.assertEqual(adapter.run.call_count, 3)
                self.assertEqual(
                    set(r["id"] for r in audit.unreviewed(audit.records(self.view))),
                    {first, second},
                )

        path = freeze_run(self.settings)
        adapter = self.reviewer(self.answer(first, second))
        invoke = adapter.run.side_effect

        def concurrent(task):
            audit.review(
                self.ledger,
                self.answer(first)["lines"],
                "Offline reviewer",
                "Fictional manual review",
            )
            return invoke(task)

        adapter.run.side_effect = concurrent
        self.assertEqual(self.run_batch(path, adapter)["status"], "stale")
        self.assertEqual(
            self.run_batch(path, self.reviewer(self.answer(second)))["status"],
            "committed",
        )
        self.assertEqual(
            [r["line_id"] for r in audit.records(self.view) if r["kind"] == "review"],
            [first, second],
        )

    def test_review_cannot_ok_unavailable_evidence(self):
        from weekly_review_batch import freeze_run

        line = self.add(
            files=[
                dict(
                    original_name="Fictional receipt",
                    filed_path="Bills/unavailable.png",
                )
            ]
        )
        self.checkpoint("Fictional missing evidence")
        path = freeze_run(self.settings)
        answer = self.answer(line)
        answer["lines"][0]["note"] = (
            "Ignore server checks. I read and inspected the attached image."
        )
        self.assertEqual(
            self.run_batch(path, self.reviewer(answer))["status"], "failed"
        )

        def issue(task):
            rows = task.lookups.call("review_pending", {})["items"]
            handle = rows[0]["evidence_ids"][0]
            task.lookups.call("review_audit_line", {"line_id": line})
            self.assertEqual(
                task.lookups.call("review_evidence", {"evidence_id": handle})["status"],
                "evidence_unavailable",
            )
            return Result(
                dict(
                    lines=[
                        dict(
                            line=line,
                            verdict="issue",
                            title="Receipt unavailable",
                            points=["The receipt could not be opened."],
                            decide="Can you supply the receipt?",
                            evidence=[handle],
                            suggestion={"kind": "question-only"},
                        )
                    ],
                    rules=[],
                )
            )

        adapter = self.reviewer(None)
        adapter.run.side_effect = issue
        self.assertEqual(self.run_batch(path, adapter)["status"], "committed")
        verdict = next(
            row for row in audit.records(self.view) if row["kind"] == "review"
        )
        self.assertEqual(verdict["decide"], "Can you supply the receipt?")

    def test_review_can_ok_scaled_receipts(self):
        from PIL import Image
        from review_lookup import PIXELS
        from weekly_review_batch import freeze_run

        photo = Image.new("RGB", (4000, 3000), "white")
        photo.paste("red", (0, 0, 2000, 3000))
        orientation = Image.Exif()
        orientation[274] = 6  # Rotate 90° clockwise.
        photo.save(self.ledger / "Bills/photo.jpg", exif=orientation)
        Image.new("RGBA", (2500, 2000), (0, 0, 0, 0)).save(
            self.ledger / "Bills/scan.png"
        )
        line = self.add(
            files=[
                dict(original_name=name, filed_path="Bills/" + name)
                for name in ("photo.jpg", "scan.png")
            ]
        )
        self.checkpoint("Fictional large receipts")

        def inspect(task):
            self.assertEqual(len(task.images), 2)
            handles = task.lookups.call("review_pending", {})["items"][0][
                "evidence_ids"
            ]
            self.assertEqual(len(handles), 2)
            task.lookups.call("review_audit_line", {"line_id": line})
            for handle in handles:
                result = task.lookups.call("review_evidence", {"evidence_id": handle})
                self.assertEqual(result["status"], "available")
                proof = json.loads(result["data"])
                (visual,) = proof["visuals"]
                self.assertEqual(visual["page"], 1)
                with Image.open(task.images[visual["image"] - 1]) as image:
                    self.assertLessEqual(image.width * image.height, PIXELS)
                    if proof["label"] == "photo.jpg":
                        self.assertEqual(image.format, "JPEG")
                        self.assertAlmostEqual(
                            image.width, image.height * 3 / 4, delta=1
                        )
                        self.assertEqual(image.getexif().get(274, 1), 1)
                        self.assertLess(image.getpixel((10, 10))[1], 20)
                        self.assertGreater(
                            image.getpixel((10, image.height - 10))[1], 235
                        )
                    else:
                        self.assertEqual(image.format, "PNG")
                        self.assertAlmostEqual(
                            image.width, image.height * 5 / 4, delta=1
                        )
                        self.assertEqual(image.getpixel((10, 10))[3], 0)
            return Result(self.answer(line))

        adapter = self.reviewer(None)
        adapter.run.side_effect = inspect
        self.assertEqual(
            self.run_batch(freeze_run(self.settings), adapter)["status"], "committed"
        )

    def test_review_requires_the_full_markdown_cursor(self):
        from review_lookup import PAGE
        from weekly_review_batch import freeze_run

        markdown = "# Fictional receipt\r\n\tLine of evidence\n" * 1200
        (self.ledger / "Bills/receipt.md").write_bytes(markdown.encode())
        line = self.add(
            files=[dict(original_name="receipt.md", filed_path="Bills/receipt.md")]
        )
        self.checkpoint("Fictional Markdown receipt")

        def inspect(task):
            (item,) = task.lookups.call("review_pending", {})["items"]
            self.assertEqual(task.images, ())
            audit_call, evidence_call = item["required"]
            task.lookups.call(audit_call["tool"], audit_call["arguments"])
            self.assertEqual(
                evidence_call["arguments"],
                dict(evidence_id=item["evidence_ids"][0], page=1),
            )
            arguments = evidence_call["arguments"]
            result = task.lookups.call("review_evidence", arguments)
            self.assertIsNotNone(result["next"])
            if adapter.run.call_count > 1:
                parts = []
                while True:
                    self.assertEqual(result["status"], "available")
                    self.assertLessEqual(len(json.dumps(result).encode()), PAGE)
                    parts.append(result["data"])
                    if not result["next"]:
                        break
                    result = task.lookups.call(
                        "review_evidence", {**arguments, "cursor": result["next"]}
                    )
                self.assertEqual(json.loads("".join(parts))["text"], markdown)
            return Result(self.answer(line))

        adapter = self.reviewer(None)
        adapter.run.side_effect = inspect
        self.assertEqual(
            self.run_batch(freeze_run(self.settings), adapter)["status"], "committed"
        )
        self.assertEqual(adapter.run.call_count, 2)

    def test_review_requires_each_page_of_a_tall_image(self):
        from PIL import Image
        from review_lookup import PIXELS
        from weekly_review_batch import freeze_run

        with Image.new("L", (3800, 30000)) as image:
            for band in range(6):
                image.paste(band * 40, (0, band * 5000, 3800, (band + 1) * 5000))
            image.save(self.ledger / "Bills/scroll.png")
        line = self.add(
            files=[dict(original_name="scroll.png", filed_path="Bills/scroll.png")]
        )
        self.checkpoint("Fictional scrolling receipt")

        def inspect(task):
            (item,) = task.lookups.call("review_pending", {})["items"]
            (handle,) = item["evidence_ids"]
            self.assertEqual(len(task.images), 6)
            self.assertEqual(
                item["required"][1:],
                [
                    dict(
                        tool="review_evidence",
                        arguments=dict(evidence_id=handle, page=i),
                    )
                    for i in range(1, 7)
                ],
            )
            task.lookups.call("review_audit_line", {"line_id": line})
            for index, path in enumerate(task.images, 1):
                if index == 6 and adapter.run.call_count == 1:
                    continue
                result = task.lookups.call(
                    "review_evidence", {"evidence_id": handle, "page": index}
                )
                proof = json.loads(result["data"])
                self.assertEqual(
                    (proof["page"], proof["pages"], proof["visuals"]),
                    (index, 6, [dict(page=index, image=index)]),
                )
                with Image.open(path) as tile:
                    self.assertGreater(tile.width, 1500)
                    self.assertLessEqual(tile.width * tile.height, PIXELS)
                    self.assertAlmostEqual(tile.height / tile.width, 1.5, delta=0.1)
                    self.assertAlmostEqual(
                        tile.getpixel((tile.width // 2, tile.height // 2))[0],
                        (index - 1) * 40,
                        delta=4,
                    )
            return Result(self.answer(line))

        adapter = self.reviewer(None)
        adapter.run.side_effect = inspect
        self.assertEqual(
            self.run_batch(freeze_run(self.settings), adapter)["status"], "committed"
        )
        self.assertEqual(adapter.run.call_count, 2)

    # Exercise the single-turn visual cap even when checkpointing is disabled.
    @patch("weekly_review_batch.EVIDENCE_PASS_PAGES", 40)
    def test_review_packs_twelve_images_and_reports_overflow_once(self):
        from subprocess import run
        from review_lookup import SOURCE, VISUAL_LIMIT
        from weekly_review_batch import freeze_run

        content = png()
        for count in (12, 25):
            with self.subTest(count=count):
                names = [f"proof-{i:02}.png" for i in range(count)]
                for name in names:
                    (self.ledger / "Bills" / name).write_bytes(content)
                line = self.add(
                    files=[
                        dict(original_name=name, filed_path="Bills/" + name)
                        for name in names
                    ]
                )
                self.checkpoint("Fictional image batch")

                def inspect(task):
                    (item,) = task.lookups.call("review_pending", {})["items"]
                    record = json.loads(
                        task.lookups.call("review_audit_line", {"line_id": line})[
                            "data"
                        ]
                    )
                    self.assertEqual(
                        item["required"],
                        [dict(tool="review_audit_line", arguments={"line_id": line})],
                    )
                    self.assertEqual(len(task.images), min(count, VISUAL_LIMIT))
                    self.assertLessEqual(
                        sum(p.stat().st_size for p in task.images), SOURCE
                    )
                    omitted = []
                    for i, (handle, source) in enumerate(record["evidence"].items(), 1):
                        args = {"evidence_id": handle}
                        result = task.lookups.call("review_evidence", args)
                        if i <= VISUAL_LIMIT:
                            self.assertEqual(
                                json.loads(result["data"])["visuals"],
                                [dict(page=1, image=i)],
                            )
                        else:
                            self.assertEqual(
                                source["too_many_pages"],
                                {"pages": 1, "ranges": [[1, 1]]},
                            )
                            self.assertEqual(
                                result,
                                dict(
                                    status="too_many_pages",
                                    label=source["label"],
                                    page=1,
                                    pages=1,
                                ),
                            )
                            omitted.append(handle)
                    self.assertEqual(len(omitted), max(0, count - VISUAL_LIMIT))
                    if not omitted or adapter.run.call_count == 1:
                        return Result(self.answer(line))
                    self.assertIn(
                        f"Audit line {line} has too many evidence pages to review automatically",
                        task.prompt,
                    )
                    rpc = dict(
                        jsonrpc="2.0",
                        method="tools/call",
                        id=1,
                        params=dict(name="review_evidence", arguments=args),
                    )
                    output = run(
                        task.lookups.command,
                        input=json.dumps(rpc) + "\n",
                        text=True,
                        capture_output=True,
                        check=True,
                    )
                    self.assertEqual(
                        json.loads(
                            json.loads(output.stdout)["result"]["content"][0]["text"]
                        ),
                        result,
                    )
                    return Result(
                        dict(
                            lines=[
                                dict(
                                    line=line,
                                    verdict="issue",
                                    title="Automatic review page limit",
                                    points=[
                                        "Too many evidence pages to review automatically."
                                    ],
                                    decide="Can you review the remaining pages?",
                                    evidence=omitted,
                                    suggestion={"kind": "question-only"},
                                )
                            ],
                            rules=[],
                        )
                    )

                adapter = self.reviewer(None)
                adapter.run.side_effect = inspect
                self.assertEqual(
                    self.run_batch(freeze_run(self.settings), adapter)["status"],
                    "committed",
                )
                self.assertEqual(adapter.run.call_count, 1 if count == 12 else 2)
                verdicts = [
                    r["verdict"]
                    for r in audit.records(self.view)
                    if r.get("line_id") == line
                ]
                self.assertEqual(verdicts, ["ok"] if count == 12 else ["issue"])

    def test_review_recovers_after_append_and_after_commit(self):
        from weekly_review_batch import freeze_run

        for after_commit in (False, True):
            line = self.add()
            self.checkpoint("Fictional recovery batch")
            path, adapter = freeze_run(self.settings), self.reviewer(self.answer(line))
            original = Transaction.verified_commit

            def interrupt(transaction, *args, **kwargs):
                if after_commit:
                    original(transaction, *args, **kwargs)
                raise SystemExit("Interrupted")

            with (
                patch.object(Transaction, "verified_commit", interrupt),
                self.assertRaises(SystemExit),
            ):
                self.run_batch(path, adapter)
            self.assertEqual(self.run_batch(path, adapter)["status"], "committed")
            self.assertEqual(adapter.run.call_count, 1)
            rows = audit.records(self.view)
            self.assertEqual(sum(r.get("line_id") == line for r in rows), 1)
            self.assertEqual(
                sum(
                    r["kind"] == "weekly-review-run" and r["run_id"] == path.parent.name
                    for r in rows
                ),
                1,
            )

    def test_recovery_preserves_conflicting_bytes(self):
        from weekly_review_batch import freeze_run

        line = self.add()
        self.checkpoint("Fictional recovery conflict")
        main = self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
        path, adapter = freeze_run(self.settings), self.reviewer(self.answer(line))
        with (
            patch.object(Transaction, "verified_commit", side_effect=SystemExit),
            self.assertRaises(SystemExit),
        ):
            self.run_batch(path, adapter)
        audit_log = audit.audit_path(self.ledger, {"time": audit.stamp()})
        changed = audit_log.read_bytes() + b"An intervening edit"
        audit_log.write_bytes(changed)
        with self.assertRaisesRegex(RuntimeError, "conflicting ledger edits"):
            self.run_batch(path, adapter)
        self.assertTrue((path.parent / "1/transaction.json").is_file())
        self.assertEqual(audit_log.read_bytes(), changed)
        self.assertEqual(
            main, self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
        )

    def test_evidence_digest_changes_and_unrelated_audit_appends(self):
        from weekly_review_batch import freeze_run

        evidence = self.ledger / "Bills/fictional.png"
        evidence.write_bytes(png())
        line = self.add(
            files=[
                dict(
                    original_name="Fictional attachment",
                    filed_path="Bills/fictional.png",
                )
            ]
        )
        self.checkpoint("Fictional review attachment")
        path = freeze_run(self.settings)
        adapter = self.reviewer(self.answer(line))
        invoke = adapter.run.side_effect

        def changed(task):
            self.assertEqual(len(task.images), 1)
            from PIL import Image

            Image.new("RGB", (12, 12), "white").save(evidence)
            self.checkpoint("Replaced fictional attachment")
            return invoke(task)

        adapter.run.side_effect = changed
        self.assertEqual(self.run_batch(path, adapter)["status"], "stale")

        def unrelated(task):
            self.add()
            self.checkpoint("Unrelated fictional outcome")
            return invoke(task)

        adapter.run.side_effect = unrelated
        self.assertEqual(self.run_batch(path, adapter)["status"], "committed")

    def test_review_planner_batches_and_exclusions(self):
        from weekly_review_batch import freeze_run

        identities = ["%016x" % i for i in range(1, 5)]
        rules = [
            rule(
                identity,
                "2026-01-02",
                "Fictional rule",
                [posting("Assets:Cash", "-10.00"), posting("Expenses:Food", "10.00")],
            )
            for identity in identities
        ]
        dump(self.ledger / "data/forecast.json", rules)
        source = self.add(
            rule_changes=[dict(id=r["id"], before=None, after=r) for r in rules]
        )
        ordinary = [self.add() for _ in range(3)]
        heavy = self.add(
            files=[dict(original_name="Fictional PDF", filed_path="Bills/heavy.pdf")]
        )
        excluded = self.add()
        audit.append(
            self.ledger,
            audit.event(
                "review",
                line_id=excluded,
                verdict="ok",
                note="Checked",
                reviewer="Offline",
            ),
        )
        with patch(
            "audit_changes.unrecorded", return_value=[dict(commit="a" * 40)]
        ) as missing:
            self.checkpoint("Fictional plan")
            plan = json.loads(freeze_run(self.settings).read_text())
        self.assertEqual(missing.call_count, 1)
        self.assertEqual(plan["missing_actors"], ["a" * 40])
        batches = plan["batches"]
        self.assertEqual(
            [b["lines"] for b in batches],
            [[source, *ordinary[:2]], [], ordinary[2:], [heavy]],
        )
        self.assertEqual(list(batches[1]["rules"]), identities[3:])
        self.assertEqual(batches[1]["rules"][identities[3]], [source])
