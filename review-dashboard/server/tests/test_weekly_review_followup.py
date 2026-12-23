"""Offline owner messages and read-only follow-up."""

from concurrent.futures import ThreadPoolExecutor
from secrets import token_hex
import json
from datetime import date, timedelta
from threading import Event
from unittest.mock import Mock, patch

from support import Fixture, entry, png, posting
import audit
from adapters.base import Result
from corrections import wire_entry
import test_review
import test_weekly_review_decisions as decisions


class WeeklyReviewFollowupTests(Fixture):
    Decisions = decisions.WeeklyReviewDecisionTests
    interest_and_check, moved = Decisions.interest_and_check, Decisions.moved
    add, clock, reviewer, run_batch, review_suggestions = (
        Decisions.add,
        Decisions.clock,
        Decisions.reviewer,
        Decisions.run_batch,
        Decisions.review_suggestions,
    )

    def test_precedent_returns_owner_answers_and_readonly_period_checks(self):
        from lookups import LookupStore
        from review_lookup import ReviewLookup, issue_grant
        from store import dump

        first, second, earlier = ("1" * 16, "2" * 16, "3" * 16)
        postings = [posting("Expenses:Food", "10.00"), posting("Assets:Cash", "-10.00")]
        sessions = [
            entry(earlier, "2026-01-01", "Aster Hall", postings),
            entry(first, "2026-02-01", "Willow Workshop", postings),
            entry(second, "2026-02-02", "Willow Workshop — pottery", postings),
        ]
        sessions[1]["possible-duplicate-of"] = [
            dict(id=second, reason="several-candidates")
        ]
        path = self.ledger / "data/expenses/2026.json"
        dump(path, sessions)
        line = self.add(entry_id=first)
        issue = self.review_suggestions((line, {"kind": "question-only"}))[line]["id"]
        with self.client(worker=False, timeout=15) as client:
            # Enter in the Answer box keeps the line break.
            body = dict(text="The earlier booking\r\ncovered one session.")
            url = f"/api/review/issues/{issue}"
            self.assertEqual(
                client.post(f"{url}/answer/{token_hex(16)}", json=body).status_code, 200
            )
            self.assertEqual(
                client.post(
                    f"{url}/keep/{token_hex(16)}", json={"note": "Leave it"}
                ).status_code,
                200,
            )
            history = client.get(f"/api/entries/{first}/review-history").json()["items"]
            self.assertEqual(
                [r["kind"] for r in history], ["review-message", "review-resolution"]
            )

        selected = self.add(entry_id=second)
        self.checkpoint("Fictional outside-period imbalance")
        revision = self.head()
        grant = issue_grant(self.ledger, self.base, revision, [selected])
        lookups = LookupStore(self.ledger, review=ReviewLookup(self.ledger, grant))
        before = self.bytes()

        def lookup(name, **arguments):
            return json.loads(lookups.call(name, arguments)["data"])

        payee = lookup("review_precedent", entry_id=second, payee="Willow workshop")
        self.assertEqual([r["entry"]["id"] for r in payee["matches"]], [first])
        self.assertEqual(
            payee["matches"][0]["history"][0]["text"],
            "The earlier booking\ncovered one session.",
        )
        account = lookup("review_precedent", entry_id=second, account="Assets:Cash")
        self.assertEqual(
            {r["entry"]["id"] for r in account["matches"]}, {first, earlier}
        )
        report = lookup("review_period_checks")
        self.assertEqual(report["suspected_duplicates"][0]["entries"], [first, second])
        self.assertNotIn(
            "assertions",
            [
                r["check"]
                for r in report["mismatches"]
                if r["scope"] == "outside_period"
            ],
        )
        self.assertEqual(self.bytes(), before)

    def test_review_followup_files_and_reply_are_scoped_and_durable(self):
        entry = test_review.ReviewTests.seed(self)[0]
        financial = "data/expenses/2026.json"
        saved = (self.ledger / financial).read_bytes()
        line = self.add(entry_id=entry["id"])
        issue = self.review_suggestions((line, {"kind": "question-only"}))[line]["id"]
        operation = token_hex(16)
        url = f"/api/review/issues/{issue}/answer/{operation}"
        with self.client(worker=False, timeout=15) as client:
            staging = self.create(client, text="")
            body = dict(text="Go ahead", draft_id=staging)
            result = client.post(url, json=body)
            self.assertEqual(result.status_code, 200, result.text)
            message = result.json()["audit_id"]
            replay = client.post(url, json=body)
            self.assertEqual(replay.json()["audit_id"], message)
            self.assertEqual(
                client.post(url, json={**body, "text": "Different answer"}).status_code,
                409,
            )
            row = next(r for r in audit.records(self.view) if r["id"] == message)
            self.assertEqual(
                (row["kind"], row["actor"], row["reply_to"]),
                ("review-message", "user", issue),
            )
            (file,) = row["message_evidence"]
            self.assertTrue(
                file["path"].startswith(f"Bills/Reviews/{issue}/{message}/")
            )
            self.assertEqual((self.ledger / file["path"]).read_bytes(), png())
            self.assertEqual(
                client.get(f"/api/drafts/{staging}").json()["state"], "added"
            )
            self.assertEqual(
                client.get("/api/drafts?include_review=true").json()["review"]["items"][
                    0
                ]["id"],
                issue,
            )
            self.assertNotIn(row, audit.unreviewed(audit.records(self.view)))

            weekly = client.app.state.worker.weekly
            weekly.gate = Mock()
            proposal = wire_entry(self.reader, entry)
            proposal["entry"]["description"] = "Willow Workshop pottery"
            explanation = "\n\n".join(
                [
                    "The receipt shows the booking date. The card statement shows the posting date. "
                    * 11
                ]
                * 3
            )

            def reply(task):
                self.assertIn("Go ahead", task.prompt)
                (source,) = task.lookups.call("review_pending", {})["items"]
                self.assertEqual(source["id"], line)
                evidence = [
                    task.lookups.call("review_evidence", {"evidence_id": handle})
                    for handle in source["evidence_ids"]
                ]
                self.assertEqual(
                    [result["status"] for result in evidence],
                    ["available", "available"],
                )
                proofs = [json.loads(result["data"]) for result in evidence]
                self.assertEqual(
                    [p["text"] for p in proofs if "text" in p], ["Fictional evidence"]
                )
                self.assertEqual(
                    [v for p in proofs for v in p["visuals"]], [dict(page=1, image=1)]
                )
                return Result(
                    dict(
                        text=explanation,
                        suggestion=dict(
                            kind="entry",
                            target=entry["id"],
                            answer={**proposal, "billing-period": None},
                        ),
                    )
                )

            adapter = Mock(run=Mock(side_effect=reply))
            with patch("adapters.get_adapter", return_value=adapter):
                weekly.tick()  # Reviewer gate.
                weekly.tick()  # Checkpoint the reply in a distinct idle turn.
            adapter.run.assert_called_once()
            self.assertEqual(
                len(
                    [
                        r
                        for r in audit.records(self.view)
                        if r["kind"] == "review-message"
                    ]
                ),
                1,
            )

        with (
            self.client(worker=False, timeout=15) as client,
            patch("adapters.get_adapter", return_value=adapter),
        ):
            client.app.state.worker.weekly.tick()
            history = client.get(
                f"/api/drafts?include_review=true&review_issue_id={issue}"
            ).json()["review"]["history"]
            self.assertEqual(
                [(r["actor"], r["reply_to"]) for r in history["items"]],
                [("user", issue), ("reviewer", message)],
            )
            self.assertEqual(history["items"][1]["text"], explanation.strip())
            replacement = history["items"][1]["suggestion"]["id"]
            ref = client.get(f"/api/review/issues/{issue}/suggestion/{replacement}")
            self.assertEqual(ref.json()["form"], proposal)
            self.assertEqual((self.view / financial).read_bytes(), saved)
            adapter.run.assert_called_once()

            weekly = client.app.state.worker.weekly
            weekly.gate = Mock()

            def send(text):
                response = client.post(
                    f"/api/review/issues/{issue}/answer/{token_hex(16)}",
                    json={"text": text},
                )
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()["audit_id"]

            def finding():
                items = client.get("/api/drafts?include_review=true").json()["review"][
                    "items"
                ]
                return next(item for item in items if item["id"] == issue)

            def finish():
                for _ in range(5):
                    weekly.tick()
                    item = finding()
                    if item.get("followup") != "waiting":
                        return item
                self.fail("The reviewer did not finish its turn")

            replies = Mock(
                run=Mock(
                    return_value=Result(
                        dict(text="Here is the explanation.", suggestion=None)
                    )
                )
            )
            with patch("adapters.get_adapter", return_value=replies):
                discarded = send("An older answer")
                weekly.tick()
                weekly.tick()
                newest = send("A newer answer")
                finish()
                rows = audit.records(self.view)
                self.assertFalse(
                    any(
                        r["actor"] == "reviewer" and r["reply_to"] == discarded
                        for r in rows
                        if r["kind"] == "review-message"
                    )
                )
                self.assertTrue(any(r.get("reply_to") == newest for r in rows))
                for _ in range(8):
                    send("A further detail")
                    finish()
                self.assertEqual(finding()["followup"], "capped")
                send("Please explain one more detail")
                calls = replies.run.call_count
                weekly.tick()
                self.assertEqual(replies.run.call_count, calls)
                self.assertEqual(finding()["followup"], "capped")
                next_week = date.fromisoformat(weekly.today()) + timedelta(days=7)
                weekly.today = next_week.isoformat
                weekly.next_check = 0
                weekly.tick()
                self.assertEqual(replies.run.call_count, calls + 1)
                self.assertEqual(
                    client.post(
                        f"/api/review/issues/{issue}/keep/{token_hex(16)}", json={}
                    ).status_code,
                    200,
                )
                weekly.tick()
                self.assertEqual(
                    sum(
                        r["kind"] == "review-message" and r["actor"] == "reviewer"
                        for r in audit.records(self.view)
                    ),
                    10,
                )

    def test_review_attachment_rollback_retains_temporary_upload(self):

        line = self.add()
        issue = self.review_suggestions((line, {"kind": "question-only"}))[line]["id"]
        with self.client(worker=False) as client:
            draft = self.create(client, text="")
            url = f"/api/review/issues/{issue}/answer/{token_hex(16)}"
            # Format 3 refuses just before the write, after staging the upload.
            refusal = ValueError("Fictional verification refusal")
            with patch("ledger_writer.Pins.check", side_effect=refusal):
                self.assertEqual(
                    client.post(url, json={"draft_id": draft}).status_code, 409
                )
            self.assertFalse((self.view / "Bills/Reviews").exists())
            self.assertFalse(
                any(r["kind"] == "review-message" for r in audit.records(self.view))
            )
            self.assertEqual(
                client.get(f"/api/drafts/{draft}").json()["state"], "editing"
            )
            self.assertEqual(
                client.post(url, json={"draft_id": draft}).status_code, 200
            )

    def test_review_answer_replay_completes_draft_left_open_by_a_hard_stop(self):
        import drafts as drafts_module

        line = self.add()
        issue = self.review_suggestions((line, {"kind": "question-only"}))[line]["id"]
        with self.client(worker=False) as client:
            draft = self.create(client, text="")
            url = f"/api/review/issues/{issue}/answer/{token_hex(16)}"
            with patch.object(
                drafts_module.Drafts,
                "completed",
                side_effect=RuntimeError("Fictional hard stop"),
            ):
                try:
                    stopped = client.post(url, json={"draft_id": draft}).status_code
                except RuntimeError:
                    stopped = None
                self.assertNotEqual(stopped, 200)
            self.assertTrue(
                any(r["kind"] == "review-message" for r in audit.records(self.view))
            )
            self.assertEqual(
                client.get(f"/api/drafts/{draft}").json()["state"], "editing"
            )
            replay = client.post(url, json={"draft_id": draft})
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertTrue(replay.json()["replayed"])
            self.assertEqual(
                client.get(f"/api/drafts/{draft}").json()["state"], "added"
            )

    def test_owner_requests_survive_a_blocked_weekly_followup(self):
        from review_followup import job_for, reply_id, turn

        line = self.add()
        issue = self.review_suggestions((line, {"kind": "question-only"}))[line]["id"]
        entered, release, published = Event(), Event(), Event()

        def reply(task):
            if not entered.is_set():
                entered.set()
                self.assertTrue(release.wait(120))
            return Result(
                dict(text="I compared the two purchase dates.", suggestion=None)
            )

        def observe(weekly, state, revision, rows, owner):
            saving = job_for(state, owner).get("answer") is not None
            worked = turn(weekly, state, revision, rows, owner)
            if saving and worked:
                published.set()
            return worked

        with (
            self.client(timeout=180) as client,
            ThreadPoolExecutor(1) as pool,
            patch("adapters.get_adapter", return_value=Mock(run=reply)),
            patch("review_followup.turn", side_effect=observe),
        ):
            client.app.state.worker.weekly.gate = Mock()
            finding = f"/api/review/issues/{issue}"
            weekly = "/api/review/weekly"

            def post(path, body):
                response = pool.submit(client.post, path, json=body).result(timeout=30)
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()

            try:
                owner = post(
                    f"{finding}/explain/{token_hex(16)}", {"text": "Which date?"}
                )
                operation = reply_id({"id": owner["audit_id"]})
                self.assertTrue(entered.wait(60))
                self.assertEqual(
                    post(f"{finding}/retry/{operation}", {}), {"reply_id": operation}
                )
                start = dict(action="start", request_id=token_hex(16))
                started = post(weekly, start)
                close = dict(
                    action="close-partial",
                    run_id=started["run_id"],
                    request_id=token_hex(16),
                )
                closed = post(weekly, close)
            finally:
                release.set()
            self.assertTrue(published.wait(90))
            self.assertEqual(post(weekly, start), started)
            self.assertEqual(post(weekly, close), closed)
            replay = post(f"{finding}/retry/{operation}", {})
            self.assertEqual(replay, {"reply_id": operation, "replayed": True})
        replies = [
            r
            for r in audit.records(self.view)
            if r.get("review_issue_id") == issue and r.get("actor") == "reviewer"
        ]
        self.assertEqual([r["id"] for r in replies], [operation])

    def test_reply_describes_only_scoped_attachment_names(self):
        from review_followup import InvalidReply, checked_reply

        def check(text):
            return checked_reply(
                dict(text=text, suggestion=None),
                {"type": "object"},
                evidence=[
                    dict(path="Bills/May invoice.pdf"),
                    dict(path="Bills/invoice.pdf"),
                    dict(path="Bills/monthly_note.md"),
                    dict(path="Bills/scan.v2.png"),
                    dict(path="Bills/totals.csv"),
                    dict(path="Bills/internal.json"),
                ],
            )["text"]

        self.assertEqual(
            check("See May invoice.pdf, monthly_note.md, scan.v2.png and totals.csv."),
            "See PDF attachment, text attachment, image attachment and spreadsheet attachment.",
        )
        for invalid in (
            "other.pdf",
            "Bills/invoice.pdf",
            "data/invoice.pdf",
            "../invoice.pdf",
            "entry.invoice.pdf",
            "my-invoice.pdf",
            "invoice.pdf.extra",
            "internal.json",
            "invoice.pdf and references.order-id",
            "invoice.pdf and entry_key",
            "invoice.pdf and 0123456789abcdef",
            "invoice.pdf? Which one?",
            "invoice.pdf\u200b",
            "a " * 1994 + "invoice.pdf",
        ):
            with self.subTest(invalid=invalid[:40]), self.assertRaises(InvalidReply):
                check(invalid)

    def test_retry_with_evidence_names_preserves_the_checked_order_edit(self):
        from store import dump
        from test_agent import pdf_bytes

        item = entry(
            token_hex(8),
            "2026-10-21",
            "Willow Workshop",
            [posting("Expenses:Food", "12.50"), posting("Assets:Cash", "-12.50")],
            references={"reference": "PAY-42", "order-id": []},
        )
        for name in (
            "invoice.pdf",
            "statement.pdf",
            "confirmation.pdf",
            "renewal.md",
            "receipt-1.md",
        ):
            path = self.ledger / "Bills" / name
            path.write_bytes(
                pdf_bytes() if name.endswith(".pdf") else b"Fictional note"
            )
            item["evidence"].append("Bills/" + name)
        dump(self.ledger / "data/expenses/2026.json", [item])
        self.checkpoint("Fictional subscription and evidence")
        line = self.add(entry_id=item["id"])
        issue = self.review_suggestions((line, {"kind": "question-only"}))[line]["id"]
        with self.client(worker=False, timeout=30) as client:
            weekly = client.app.state.worker.weekly
            weekly.gate = Mock()
            url = f"/api/review/issues/{issue}"
            message = "Save this as the order number."
            response = client.post(
                f"{url}/answer/{token_hex(16)}", json={"text": message}
            )
            self.assertEqual(response.status_code, 200, response.text)
            proposal = wire_entry(self.reader, item)
            proposal["entry"]["references"]["order-id"] = ["ORDER-42"]
            suggestion = dict(
                kind="entry",
                target=item["id"],
                answer={**proposal, "billing-period": None},
            )
            adapter = Mock(
                run=Mock(
                    return_value=Result(
                        dict(text="Check entry.private_field.", suggestion=None)
                    )
                )
            )

            def finding():
                return client.get("/api/drafts?include_review=true").json()["review"][
                    "items"
                ][0]

            with patch("adapters.get_adapter", return_value=adapter):
                with self.assertLogs(level="WARNING") as logs:
                    for _ in range(4):
                        weekly.tick()
                        if finding().get("followup") == "failed":
                            break
                failed = finding()
                self.assertEqual(failed["followup"], "failed")
                hint = "Avoid dotted names"
                self.assertIn(hint, adapter.run.call_args.args[0].prompt)
                self.assertNotIn(hint, weekly.path.read_text() + "".join(logs.output))
                self.assertNotIn(
                    "entry.private_field",
                    weekly.path.read_text() + "".join(logs.output),
                )
                reply = failed["reply_id"]
                self.assertEqual(
                    client.post(f"{url}/retry/{reply}", json={}).status_code, 200
                )
                rejected = Result(
                    dict(
                        text="I have prepared the edit.",
                        suggestion={**suggestion, "target": token_hex(8)},
                    )
                )
                adapter.run.side_effect = [
                    rejected,
                    Result(
                        dict(
                            text="I checked the invoice.pdf and the receipt-1.md. The order number is separate from the payment reference.",
                            suggestion=suggestion,
                        )
                    ),
                ]
                for _ in range(5):
                    weekly.tick()
                    if finding().get("followup") != "waiting":
                        break
                self.assertNotIn("followup", finding())
                self.assertEqual(adapter.run.call_count, 4)
                self.assertIn(
                    "outside the source", adapter.run.call_args.args[0].prompt
                )
                self.assertIn(message, adapter.run.call_args.args[0].prompt)
            messages = [
                r for r in audit.records(self.view) if r["kind"] == "review-message"
            ]
            self.assertEqual([r["actor"] for r in messages], ["user", "reviewer"])
            saved = messages[-1]
            self.assertEqual(saved["id"], reply)
            self.assertEqual(
                saved["text"],
                "I checked the PDF attachment and the text attachment. The order number is separate from the payment reference.",
            )
            self.assertEqual(saved["suggestion"]["form"], proposal)
            self.assertEqual(
                json.loads((self.view / "data/expenses/2026.json").read_text())[0][
                    "references"
                ]["order-id"],
                [],
            )

    def test_twice_refused_edit_explains_limit_without_promising_apply(self):
        from store import dump

        item = entry(
            token_hex(8),
            "2026-11-01",
            "Willow club",
            [posting("Expenses:Food", "12.50"), posting("Assets:Cash", "-12.50")],
        )
        dump(self.ledger / "data/expenses/2026.json", [item])
        line = self.add(entry_id=item["id"])
        issue = self.review_suggestions((line, {"kind": "question-only"}))[line]["id"]
        bad = dict(
            kind="entry",
            target=token_hex(8),
            answer={**wire_entry(self.reader, item), "billing-period": None},
        )
        adapter = Mock(
            run=Mock(
                side_effect=[
                    Result(dict(text="The edit is ready.", suggestion=bad)),
                    Result(
                        dict(text="The edit is ready. Click Apply.", suggestion=None)
                    ),
                ]
            )
        )
        with (
            self.client(worker=False, timeout=30) as client,
            patch("adapters.get_adapter", return_value=adapter),
        ):
            weekly = client.app.state.worker.weekly
            weekly.gate = Mock()
            response = client.post(
                f"/api/review/issues/{issue}/answer/{token_hex(16)}",
                json={"text": "Please fix the number."},
            )
            self.assertEqual(response.status_code, 200, response.text)
            for _ in range(5):
                weekly.tick()
                replies = [
                    r
                    for r in audit.records(self.view)
                    if r["kind"] == "review-message" and r["actor"] == "reviewer"
                ]
                if replies:
                    break
            self.assertEqual(adapter.run.call_count, 2)
            self.assertEqual(len(replies), 1)
            self.assertIn("No changes were saved", replies[0]["text"])
            self.assertNotIn("edit is ready", replies[0]["text"])
            self.assertEqual(replies[0]["suggestion"]["kind"], "question-only")
            # An explicit repair uses the recorded answer. It never asks the
            # owner to retype the decision or silently applies a correction.
            proposal = wire_entry(self.reader, item)
            proposal["entry"]["notes"].append("Checked the number against the receipt.")
            adapter.run.side_effect = [
                Result(
                    dict(
                        text="Check the note against the receipt.",
                        suggestion=dict(
                            kind="entry",
                            target=item["id"],
                            answer={**proposal, "billing-period": None},
                        ),
                    )
                )
            ]
            refresh = f"/api/review/issues/{issue}/refresh/{token_hex(16)}"
            for _ in range(2):
                response = client.post(refresh, json={})
                self.assertEqual(response.status_code, 200, response.text)
            for _ in range(4):
                weekly.tick()
                card = next(
                    row
                    for row in client.get("/api/drafts?include_review=true").json()[
                        "review"
                    ]["items"]
                    if row["id"] == issue
                )
                if card.get("followup") != "waiting":
                    break
            self.assertEqual(card["owner_answer"], "Please fix the number.")
            self.assertEqual(card["suggestion"]["form"], proposal)
            self.assertEqual(adapter.run.call_count, 3)
            self.assertIn(
                "Please fix the number.", adapter.run.call_args.args[0].prompt
            )

    def test_an_answer_can_bring_changes_to_several_records(self):
        interest, check, _ = self.interest_and_check()
        line = self.add(entry_id=interest["id"])
        issue = self.review_suggestions((line, {"kind": "question-only"}))[line]["id"]
        suggestion = self.moved(interest, check)
        for change in suggestion["changes"]:
            change["answer"]["billing-period"] = None
        adapter = Mock(
            run=Mock(
                return_value=Result(
                    dict(
                        text="The bank confirmed both on 30 September.",
                        outcome="edit",
                        suggestion=suggestion,
                    )
                )
            )
        )
        with (
            self.client(worker=False, timeout=30) as client,
            patch("adapters.get_adapter", return_value=adapter),
        ):
            weekly = client.app.state.worker.weekly
            weekly.gate = Mock()
            response = client.post(
                f"/api/review/issues/{issue}/answer/{token_hex(16)}",
                json={"text": "The statement says 30 September."},
            )
            self.assertEqual(response.status_code, 200, response.text)

            def finding():
                queue = client.get("/api/drafts?include_review=true").json()
                return next(i for i in queue["review"]["items"] if i["id"] == issue)

            for _ in range(5):
                weekly.tick()
                if finding().get("followup") != "waiting":
                    break
            card = finding()["suggestion"]
            self.assertEqual((card["kind"], card["count"]), ("changes", 2))
            shown = client.post(
                "/api/changes/preview", json=dict(issue=issue, suggestion=card["id"])
            )
            self.assertEqual(shown.status_code, 200, shown.text)
            self.assertEqual(
                [c["id"] for c in shown.json()["changes"]],
                [interest["id"], check["id"]],
            )

    def test_refresh_unrelated_edit_never_forges_an_answer(self):
        from review_followup import pending, turn
        from replacements import entry_hash

        from store import dump

        item = entry(
            token_hex(8),
            "2026-11-01",
            "Willow club",
            [posting("Expenses:Food", "12.50"), posting("Assets:Cash", "-12.50")],
        )
        dump(self.ledger / "data/expenses/2026.json", [item])
        first = wire_entry(self.reader, item)
        first["entry"]["description"] = "Willow pottery workshop"
        line = self.add(entry_id=item["id"])
        issue = self.review_suggestions(
            (line, dict(kind="entry", target=item["id"], answer=first))
        )[line]["id"]
        with self.client(worker=False, timeout=15) as client:
            weekly = client.app.state.worker.weekly
            weekly.ready = True
            corrected = wire_entry(self.reader, item)
            corrected["entry"]["notes"] = ["Keep this newer note."]
            saved = client.post(
                f"/api/entries/{item['id']}/corrections/{token_hex(16)}",
                json=dict(
                    version=entry_hash(item), proposal=corrected, reason="Owner note"
                ),
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            first["entry"]["notes"] = corrected["entry"]["notes"]
            adapter = Mock()
            adapter.run.return_value = Result(
                dict(
                    text="The receipt gives the full name.",
                    outcome="edit",
                    suggestion=dict(
                        kind="entry",
                        target=item["id"],
                        answer={**first, "billing-period": None},
                    ),
                )
            )
            revision, _, rows = weekly.published()
            work = pending(rows)[issue]
            self.assertIn("refresh", work)
            with patch("adapters.get_adapter", return_value=adapter):
                for _ in range(2):
                    turn(weekly, weekly.state(), revision, rows, work)
            self.assertIn("No new answer", adapter.run.call_args.args[0].prompt)
            saved_rows = audit.records(self.view)
            messages = [r for r in saved_rows if r["kind"] == "review-message"]
            self.assertEqual([r["actor"] for r in messages], ["reviewer"])
            self.assertEqual(messages[0]["suggestion"]["form"], first)
            self.assertNotIn(issue, pending(saved_rows))

    def test_verified_outcome_needs_owner_answer_and_complete_lookup(self):
        from review_decisions import open_issues
        from review_followup import turn

        from store import dump

        item = entry(
            token_hex(8),
            "2026-10-14",
            "Willow club",
            [posting("Expenses:Food", "12.50"), posting("Assets:Cash", "-12.50")],
        )
        financial = "data/expenses/2026.json"
        dump(self.ledger / financial, [item])
        saved = (self.ledger / financial).read_bytes()
        line = self.add(entry_id=item["id"])
        issue = self.review_suggestions((line, {"kind": "question-only"}))[line]["id"]
        with self.client(worker=False, timeout=15) as client:
            weekly = client.app.state.worker.weekly
            weekly.ready = True

            def send(action):
                reply = client.post(
                    f"/api/review/issues/{issue}/{action}/{token_hex(16)}",
                    json={
                        "text": "  The saved payment is correct.  "
                        if action == "explain"
                        else "The saved payment is correct.",
                        **(
                            {"draft_id": self.create(client, text="")}
                            if action == "answer"
                            else {}
                        ),
                    },
                )
                self.assertEqual(reply.status_code, 200, reply.text)
                return audit.records(self.view)[-1]

            def advance(owner):
                revision, _, rows = weekly.published()
                turn(weekly, weekly.state(), revision, rows, owner)

            read = True

            def reply(task):
                data = task.lookups.call("review_entry", {"entry_id": item["id"]})
                while data.get("next"):
                    data = task.lookups.call(
                        "review_entry", {"entry_id": item["id"], "cursor": data["next"]}
                    )
                if read:
                    for source in task.lookups.call("review_pending", {})["items"]:
                        for handle in source["evidence_ids"]:
                            task.lookups.call(
                                "review_evidence", {"evidence_id": handle}
                            )
                return Result(
                    dict(
                        text="The saved payment matches your answer.",
                        suggestion=None,
                        outcome="confirmed",
                    )
                )

            explain = send("explain")
            with patch("adapters.get_adapter", return_value=Mock(run=reply)):
                advance(explain)
                self.assertEqual(weekly.state()["followups"][issue]["invalid"], 1)
                advance(explain)
            answer = send("answer")
            with patch("adapters.get_adapter", return_value=Mock(run=reply)):
                read = False
                advance(answer)
                self.assertIn(issue, open_issues(audit.records(self.view)))
                self.assertEqual(weekly.state()["followups"][issue]["invalid"], 1)
                read = True
                advance(answer)
                advance(answer)
            rows = audit.records(self.view)
            self.assertNotIn(issue, open_issues(rows))
            self.assertEqual(rows[-1]["actor"], "reviewer")
            self.assertEqual(rows[-1]["suggestion"]["outcome"], "confirmed")
            from weekly_review_report import display_report

            report = display_report(
                dict(decisions=[issue], fine=[], patterns=[]),
                rows,
                weekly.settings.base_path,
            )
            (decision,) = report["decisions"]
            self.assertEqual(decision["status"], "resolved")
            self.assertEqual(decision["resolution_id"], rows[-1]["id"])
            (event,) = client.get("/api/review/details").json()["weekly_history"]
            self.assertTrue(event["verified"])
            self.assertEqual(event["source_href"], decision["resolution_href"])
            self.assertEqual(
                client.get(event["source_href"]).json()["id"], rows[-1]["id"]
            )
            self.assertEqual(rows[-1]["reply_to"], answer["id"])
            self.assertEqual((self.view / financial).read_bytes(), saved)
            self.assertIn(
                issue, open_issues([*rows[:-1], dict(rows[-1], reply_to=explain["id"])])
            )

    def test_fallback_replies_once_to_same_saved_answer(self):
        from adapters.base import AdapterError
        from settings import parse_profile, profile_ids
        import json

        line = self.add()
        issue = self.review_suggestions((line, {"kind": "question-only"}))[line]["id"]
        profiles = tuple(
            tuple(parse_profile(dict(model=m)).items())
            for m in (self.settings.model, "reserve")
        )
        ids = profile_ids(profiles)
        with self.client(
            worker=False, timeout=15, available_profiles=profiles
        ) as client:
            (self.ledger / "drafts/agent-selection.json").write_text(
                json.dumps(dict(add=ids[0], review=ids[0], reviewFallbacks=[ids[1]]))
            )
            weekly = client.app.state.worker.weekly
            weekly.ready = True
            user = client.post(
                f"/api/review/issues/{issue}/answer/{token_hex(16)}",
                json=dict(text="Check this payment please."),
            )
            self.assertEqual(user.status_code, 200, user.text)
            calls = []

            def invoke(profile, task):
                self.assertIn("Check this payment please.", task.prompt)
                calls.append(profile.model)
                if len(calls) == 1:
                    raise AdapterError("quota", kind="usage_limit")
                return Result(
                    dict(text="Please check the payment date.", suggestion=None)
                )

            with (
                patch(
                    "agent_gate.get_gate",
                    return_value=Mock(status=Mock(return_value={"state": "ready"})),
                ),
                patch(
                    "adapters.get_adapter",
                    side_effect=lambda s: Mock(run=lambda t: invoke(s, t)),
                ),
            ):
                for _ in range(6):
                    weekly.next_check = 0
                    weekly.tick()
            self.assertEqual(calls, [self.settings.model, "reserve"])
            messages = [
                row
                for row in audit.records(self.view)
                if row["kind"] == "review-message"
            ]
            self.assertEqual([row["actor"] for row in messages], ["user", "reviewer"])
            self.assertEqual(messages[-1]["reply_to"], user.json()["audit_id"])
            self.assertEqual(
                weekly.state()["reply_profiles"][messages[-1]["id"]]["model"], "reserve"
            )

    def test_saved_answer_survives_web_switch_before_and_after_preparation(self):
        from settings import parse_profile
        from adapters.base import AdapterError

        line = self.add()
        issue = self.review_suggestions((line, {"kind": "question-only"}))[line]["id"]
        profiles = tuple(
            tuple(parse_profile(dict(model=m)).items())
            for m in (self.settings.model, "replacement")
        )
        with self.client(worker=False, available_profiles=profiles) as client:
            weekly = client.app.state.worker.weekly
            weekly.ready = True
            user = client.post(
                f"/api/review/issues/{issue}/answer/{token_hex(16)}",
                json=dict(text="Please check the payment."),
            )
            self.assertEqual(user.status_code, 200, user.text)

            def switch(index):
                path = "/api/settings/owner"
                view = client.post(path, json=dict(action="view")).json()
                with patch("agent_gate.AgentGate.require_ready"):
                    response = client.post(
                        path,
                        json=dict(
                            action="agents",
                            add=0,
                            review=index,
                            profileVersion=view["profileVersion"],
                        ),
                    )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(weekly.delay(), 0)

            calls = []

            def answer(settings, task):
                self.assertIn("Please check the payment.", task.prompt)
                calls.append(settings.model)
                if len(calls) == 1:
                    raise AdapterError("quota", kind="usage_limit")
                return Result(
                    dict(text="Please check the payment date.", suggestion=None)
                )

            with patch(
                "adapters.get_adapter",
                side_effect=lambda s: Mock(run=lambda t: answer(s, t)),
            ):
                weekly.tick()
            self.assertTrue(weekly.pause.blocked())
            switch(1)
            self.assertFalse(weekly.pause.blocked())
            with (
                patch("agent_gate.AgentGate.require_ready"),
                patch(
                    "adapters.get_adapter",
                    side_effect=lambda s: Mock(run=lambda t: answer(s, t)),
                ),
            ):
                for _ in range(4):
                    weekly.next_check = 0
                    weekly.tick()
                    if weekly.state()["followups"][issue].get("answer"):
                        break
            self.assertEqual(calls, [self.settings.model, "replacement"])
            switch(0)
            # Local publication of an already validated reply needs no further quota.
            weekly.tick()
            rows = [
                r for r in audit.records(self.view) if r["kind"] == "review-message"
            ]
            self.assertEqual([r["actor"] for r in rows], ["user", "reviewer"])
            self.assertEqual(rows[-1]["reply_to"], user.json()["audit_id"])

    def test_provider_refusal_leaves_reply_available_for_retry(self):
        from adapters.failures import SCHEMA_ERROR, event_failure
        from review_followup import turn

        line = self.add()
        issue = self.review_suggestions((line, {"kind": "question-only"}))[line]["id"]
        with self.client(worker=False, timeout=15) as client:
            weekly = client.app.state.worker.weekly
            weekly.ready = True
            self.assertEqual(
                client.post(
                    f"/api/review/issues/{issue}/answer/{token_hex(16)}",
                    json={"text": "Check the same payment."},
                ).status_code,
                200,
            )
            error = event_failure(
                [{"message": "Invalid schema for response_format: private-value"}]
            )
            self.assertEqual(error.kind, "invalid_schema")
            self.assertEqual(error.errors, [])
            revision, _, rows = weekly.published()
            adapter = Mock(run=Mock(side_effect=error))
            with patch("adapters.get_adapter", return_value=adapter):
                turn(weekly, weekly.state(), revision, rows, rows[-1])
                weekly.advance(weekly.state())
            self.assertEqual(adapter.run.call_count, 1)
            job = weekly.state()["followups"][issue]
            self.assertEqual(job["error"], SCHEMA_ERROR)
            queue = client.get("/api/drafts?include_review=true").json()["review"]
            self.assertEqual(
                next(i for i in queue["items"] if i["id"] == issue)["followup"],
                "failed",
            )
            self.assertEqual(queue["needs_you"], len(queue["items"]) - 1)
            self.assertNotIn("invalid", job)
            self.assertIsNone(weekly.pause.status())

    def test_review_followup_retry_keeps_reply_identity(self):
        line = self.add()
        issue = self.review_suggestions((line, {"kind": "question-only"}))[line]["id"]
        with self.client(worker=False, timeout=15) as client:
            weekly = client.app.state.worker.weekly
            weekly.gate = Mock()
            owner_text = "Which date did you compare?"
            response = client.post(
                f"/api/review/issues/{issue}/explain/{token_hex(16)}",
                json={"text": owner_text},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(audit.records(self.view)[-1]["text"], owner_text)
            weekly.folder.rename(weekly.folder.with_name("old-review-drafts"))
            private = "Fictional reply content that must stay out of feedback"
            rejected_reference = "9876543210987654321"
            adapter = Mock(
                run=Mock(
                    side_effect=[
                        Result(dict(text=private.ljust(6001, "a"), suggestion=None)),
                        Result(
                            dict(text=f"Check {rejected_reference}?", suggestion=None)
                        ),
                    ]
                )
            )

            def finding():
                view = client.get("/api/drafts?include_review=true").json()["review"]
                return next(item for item in view["items"] if item["id"] == issue)

            reply_id = finding()["reply_id"]
            with patch("adapters.get_adapter", return_value=adapter):
                with self.assertLogs(level="WARNING") as logs:
                    for _ in range(4):
                        weekly.tick()
                self.assertEqual(finding()["followup"], "failed")
                self.assertEqual(
                    finding()["reason"], "The reviewer's reply couldn't be used"
                )
                self.assertEqual(adapter.run.call_count, 2)
                first, second = [
                    call.args[0].prompt for call in adapter.run.call_args_list
                ]
                for instruction in (
                    "at most 60 words",
                    "what the owner decided",
                    "decisive fact from the evidence",
                    "what the proposed edit changes and why",
                ):
                    self.assertIn(instruction, first)
                    self.assertLess(first.index(owner_text), first.index(instruction))
                diagnostic = (
                    "text was 6001 characters, exceeding the 4000-character limit"
                )
                self.assertIn(diagnostic, second)
                self.assertIn(diagnostic, "\n".join(logs.output))
                self.assertNotIn(private, second + "\n".join(logs.output))
                self.assertNotIn(rejected_reference, "\n".join(logs.output))
                diagnostics = weekly.path.read_text()
                self.assertNotIn(rejected_reference, diagnostics)
                self.assertNotIn(
                    "Please describe", diagnostics + "\n".join(logs.output)
                )
                retry = f"/api/review/issues/{issue}/retry/{reply_id}"
                for _ in range(2):
                    self.assertEqual(
                        client.post(retry, json={}).json()["reply_id"], reply_id
                    )
                # A valid reply keeps its paragraphs after the owner retries.
                adapter.run.side_effect = None
                adapter.run.return_value = Result(
                    dict(
                        text="Please check the filed reference.\n\nThen\tcompare it.",
                        suggestion=None,
                    )
                )
                weekly.tick()
                weekly.tick()
                self.assertNotIn("followup", finding())
                self.assertEqual(audit.records(self.view)[-1]["id"], reply_id)
                self.assertEqual(
                    audit.records(self.view)[-1]["text"],
                    "Please check the filed reference.\n\nThen compare it.",
                )
