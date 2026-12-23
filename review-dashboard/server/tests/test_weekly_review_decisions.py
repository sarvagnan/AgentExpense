"""Weekly review decisions through the fake batch adapter and normal save routes."""

from copy import deepcopy
import json
from secrets import token_hex

from support import Fixture, posting, rule

import audit
from adapters.base import Result
from corrections import wire_entry
from store import dump
import test_review
import test_weekly_review_batch as batch_tests


class WeeklyReviewDecisionTests(Fixture):
    add = batch_tests.WeeklyReviewBatchTests.add
    clock = batch_tests.WeeklyReviewBatchTests.clock
    reviewer = batch_tests.WeeklyReviewBatchTests.reviewer
    run_batch = batch_tests.WeeklyReviewBatchTests.run_batch

    def review_suggestions(self, *items, rules=(), questions=None, decide=()):
        from weekly_review_batch import freeze_run

        def review(task):
            evidence = {}
            for item in task.lookups.call("review_pending", {})["items"]:
                line = item["id"]
                source = json.loads(
                    task.lookups.call("review_audit_line", {"line_id": line})["data"]
                )
                evidence[line] = list(source["evidence"])
                if questions and "target" in dict(items)[line]:
                    task.lookups.call(
                        "review_entry", {"entry_id": dict(items)[line]["target"]}
                    )
                    for handle in evidence[line]:
                        task.lookups.call("review_evidence", {"evidence_id": handle})
            for r in rules:
                task.lookups.call("review_rule", {"rule_id": r["rule"]})
            return Result(
                dict(
                    lines=[
                        dict(
                            line=line,
                            verdict="issue",
                            title="Check the saved details",
                            points=["Check the saved details"],
                            decide=(questions or {}).get(
                                line,
                                decide[index]
                                if decide
                                else "Should the saved details change?",
                            ),
                            evidence=evidence[line],
                            suggestion=suggestion,
                        )
                        for index, (line, suggestion) in enumerate(items)
                    ],
                    rules=list(rules),
                )
            )

        self.checkpoint("Fictional sources for checked suggestions")
        adapter = self.reviewer(None)
        adapter.run.side_effect = review
        result = self.run_batch(freeze_run(self.settings), adapter)
        self.assertEqual(result["status"], "committed", result)
        return {
            row["line_id"]: row
            for row in audit.records(self.view)
            if row["kind"] == "review"
        }

    def purchase(self):
        from support import entry

        item = entry(
            token_hex(8),
            "2026-11-01",
            "Willow club",
            [posting("Expenses:Food", "12.50"), posting("Assets:Cash", "-12.50")],
        )
        dump(self.ledger / "data/expenses/2026.json", [item])
        return item

    def test_match_repayment_multiple_partial_and_close(self):
        from support import entry, metadata

        person = "Assets:People:Willow"
        path = self.ledger / "data/accounts.json"
        accounts = json.loads(path.read_text())
        accounts["accounts"][person] = metadata(person, kind="person", currency="INR")
        accounts["accounts"]["Expenses:Travel"] = metadata("Expenses:Travel")
        dump(path, accounts)
        first = entry(
            token_hex(8),
            "2026-10-20",
            "Train and lunch",
            [
                posting("Expenses:Travel", "6.00"),
                posting("Expenses:Food", "4.00"),
                posting("Assets:Cash", "-10.00"),
            ],
        )
        second = entry(
            token_hex(8),
            "2026-10-22",
            "Change fee",
            [posting("Expenses:Travel", "2.00"), posting("Assets:Cash", "-2.00")],
        )
        paid = entry(
            token_hex(8),
            "2026-11-01",
            "Willow repayment",
            [posting("Assets:Cash", "9.00"), posting(person, "-9.00")],
        )
        dump(self.ledger / "data/expenses/2026.json", [first, second, paid])
        source = self.add(entry_id=paid["id"])
        issue = self.review_suggestions((source, {"kind": "question-only"}))[source][
            "id"
        ]
        with self.client(worker=False) as client:
            path = "/api/payment-matches"
            params = dict(target=paid["id"], issue=issue)
            preview = client.get(path, params=params)
            self.assertEqual(preview.status_code, 200, preview.text)
            shares = [
                dict(id=e["id"], index=i, amount=a)
                for e, i, a in [(first, 0, "6"), (first, 1, "1"), (second, 0, "2")]
            ]
            body = dict(
                **params,
                version=preview.json()["version"],
                operation=token_hex(16),
                selection=shares,
            )
            for invalid in [
                shares[:2],
                shares + [shares[0]],
                [dict(shares[0], amount="7"), shares[2]],
                [dict(shares[0], amount="NaN")],
            ]:
                self.assertEqual(
                    client.post(path, json=dict(body, selection=invalid)).status_code,
                    409,
                )
            self.assertEqual(
                client.post(path, json=dict(body, issue=token_hex(16))).status_code, 409
            )
            self.assertEqual(
                client.post(path, json=dict(body, version="old")).status_code, 409
            )
            # A failed verification must leave both the ledger and finding untouched.
            from unittest.mock import patch
            from payment_matches import apply

            failure = "ledger_writer.Session.validate_documents"
            before = audit.records(self.view)
            with patch(failure, side_effect=ValueError("verification refused")):
                with self.assertRaisesRegex(ValueError, "verification refused"):
                    apply(self.settings, body)
            self.assertEqual(audit.records(self.view), before)
            self.assertEqual(
                json.loads((self.view / "data/expenses/2026.json").read_text()),
                [first, second, paid],
            )
            saved = client.post(path, json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertTrue(client.post(path, json=body).json()["replayed"])
            remaining = client.get("/api/drafts?include_review=true").json()["review"][
                "items"
            ]
            self.assertNotIn(issue, [row["id"] for row in remaining])
            items = json.loads((self.view / "data/expenses/2026.json").read_text())
            self.assertEqual(len({e["reimbursement"]["group"] for e in items}), 1)
            from review_checks import settled_group

            self.assertEqual(
                settled_group(items[-1], items, accounts["accounts"])["purchases"], 2
            )
            self.assertIsNone(settled_group(items[-1], items[1:], accounts["accounts"]))
            from review_checks import REPAYMENT, observations

            card = dict(
                id=paid["id"], kind="doubt", doubts=[REPAYMENT, "Check the date."]
            )
            source_row = dict(
                kind="draft",
                outcome="added",
                entry_id=paid["id"],
                time="2026-11-01T00:00:00Z",
                proposal={"review-checks": [dict(kind="repayment")]},
            )
            history = observations(
                [card], items, accounts["accounts"], set(), [source_row], self.clock
            )
            self.assertEqual(card["doubts"], ["Check the date."])
            self.assertIn("balance in full", history[0]["detail"])
            self.assertEqual(
                client.get(path, params=dict(target=paid["id"])).status_code, 409
            )
            self.assertEqual(items[-1]["postings"], paid["postings"])
            self.assertEqual(items[0]["postings"][2], first["postings"][2])
            self.assertEqual(items[0]["postings"][1]["amount"], "3.00")
            self.assertEqual(
                sum(r["kind"] == "review-resolution" for r in audit.records(self.view)),
                1,
            )

    def test_train_repayment_only_exact_scoped_owner_match_closes(self):
        from support import entry, metadata

        person = "Assets:People:Willow"
        path = self.ledger / "data/accounts.json"
        accounts = json.loads(path.read_text())
        accounts["accounts"][person] = metadata(person, kind="person", currency="INR")
        accounts["accounts"]["Expenses:Travel"] = metadata("Expenses:Travel")
        dump(path, accounts)
        purchase = entry(
            token_hex(8),
            "2026-10-31",
            "Train fare",
            [
                posting("Expenses:Travel", "8.00"),
                posting(person, "8.00"),
                posting("Assets:Cash", "-16.00"),
            ],
        )
        payment = entry(
            token_hex(8),
            "2026-11-01",
            "Payment from Willow",
            [posting("Assets:Cash", "8.00"), posting(person, "-8.00")],
        )
        dump(self.ledger / "data/expenses/2026.json", [purchase, payment])
        source = self.add(entry_id=payment["id"])
        issue = self.review_suggestions(
            (
                source,
                dict(
                    kind="confirmation",
                    field="repayment",
                    target=payment["id"],
                    purchase=purchase["id"],
                ),
            ),
            questions={source: "Did this repay the train fare?"},
        )[source]
        with self.client(worker=False) as client:
            card = next(
                r
                for r in client.get("/api/drafts?include_review=true").json()["review"][
                    "items"
                ]
                if r["id"] == issue["id"]
            )
            fact = card["confirmation"]
            self.assertIn("Train fare", fact["note"])
            keep = f"/api/review/issues/{issue['id']}/keep/{token_hex(16)}"
            self.assertEqual(
                client.post(keep, json=dict(confirm="forged")).status_code, 409
            )
            response = client.post(keep, json=dict(confirm=fact["token"]))
            self.assertEqual(response.status_code, 200, response.text)
            from review_checks import settled

            rows = audit.records(self.view)
            self.assertEqual(settled(rows), {purchase["id"]: payment["id"]})
            from review_checks import already_confirmed
            from types import SimpleNamespace

            proposal = dict(
                kind="confirmation",
                field="repayment",
                target=payment["id"],
                purchase=purchase["id"],
            )
            actual = {e["id"]: deepcopy(e) for e in (payment, purchase)}
            review = SimpleNamespace(
                entries_by_id=actual,
                audit_rows=rows,
                lines={source: {"entry_id": payment["id"]}},
            )
            actual[payment["id"]]["notes"].append("Unrelated filing detail")
            self.assertTrue(already_confirmed(proposal, review, source))
            actual[payment["id"]]["postings"][0]["amount"] = "7.50"
            self.assertFalse(already_confirmed(proposal, review, source))
            actual[payment["id"]] = payment
            del actual[purchase["id"]]
            self.assertFalse(already_confirmed(proposal, review, source))
            self.assertFalse(
                any(r["kind"] in ("correction", "review-message") for r in rows)
            )

    def test_invoice_keep_confirms_specific_reference(self):
        item = self.purchase()
        item["references"] = {"reference": "INV-42", "order-id": []}
        dump(self.ledger / "data/expenses/2026.json", [item])
        source = self.add(entry_id=item["id"])
        form = wire_entry(self.reader, item)
        form["entry"]["references"] = {"reference": None, "order-id": ["INV-42"]}
        issue = self.review_suggestions(
            (source, dict(kind="entry", target=item["id"], answer=form))
        )[source]
        with self.client(worker=False) as client:
            card = next(
                r
                for r in client.get("/api/drafts?include_review=true").json()["review"][
                    "items"
                ]
                if r["id"] == issue["id"]
            )
            keep = f"/api/review/issues/{issue['id']}/keep/{token_hex(16)}"
            for _ in range(2):
                response = client.post(keep, json=dict(confirm=card["invoice_move"]))
                self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(
                audit.records(self.view)[-1]["note"], "INV-42 is the payment reference."
            )

    def test_invoice_move_exact_difference_and_direct_save(self):
        item = self.purchase()
        item["references"] = {"reference": "INV-42", "order-id": ["Earlier"]}
        dump(self.ledger / "data/expenses/2026.json", [item])
        source = self.add(entry_id=item["id"])
        proposed = wire_entry(self.reader, item)
        proposed["entry"]["references"] = {
            "reference": None,
            "order-id": ["Earlier", "INV-42"],
        }
        issue = self.review_suggestions(
            (source, dict(kind="entry", target=item["id"], answer=proposed))
        )[source]
        with self.client(worker=False) as client:
            queue = "/api/drafts?include_review=true"
            card = next(
                r
                for r in client.get(queue).json()["review"]["items"]
                if r["id"] == issue["id"]
            )
            self.assertTrue(card["invoice_move"])
            suggestion = card["suggestion"]
            body = dict(
                version=suggestion["version"],
                proposal=suggestion["form"],
                review_issue_id=issue["id"],
                review_suggestion_id=suggestion["id"],
            )
            saved = client.post(
                f"/api/entries/{item['id']}/corrections/{token_hex(16)}", json=body
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertFalse(
                any(
                    r["id"] == issue["id"]
                    for r in client.get(queue).json()["review"]["items"]
                )
            )
            self.assertEqual(
                audit.records(self.view)[-1]["after"]["references"],
                proposed["entry"]["references"],
            )

    def test_confirm_saved_fact_without_agent_or_edit(self):
        item = self.purchase()
        source = self.add(entry_id=item["id"])
        issue = self.review_suggestions(
            (
                source,
                dict(
                    kind="confirmation", target=item["id"], field="date", purchase=None
                ),
            ),
            questions={source: "Was this the payment date?"},
        )[source]
        with self.client(worker=False) as client:
            url = "/api/drafts?include_review=true"
            card = next(
                r
                for r in client.get(url).json()["review"]["items"]
                if r["id"] == issue["id"]
            )
            fact = card["confirmation"]
            self.assertIn(item["date"], fact["note"])
            path = f"/api/review/issues/{issue['id']}/keep/{token_hex(16)}"
            self.assertEqual(
                client.post(path, json=dict(confirm="invalid")).status_code, 409
            )
            for _ in range(2):
                saved = client.post(path, json=dict(confirm=fact["token"]))
                self.assertEqual(saved.status_code, 200, saved.text)
            self.assertFalse(
                any(
                    r["id"] == issue["id"]
                    for r in client.get(url).json()["review"]["items"]
                )
            )
            rows = audit.records(self.view)
            self.assertEqual(
                [r["note"] for r in rows if r["kind"] == "review-resolution"],
                [fact["note"]],
            )
            self.assertFalse(
                any(r["kind"] in ("review-message", "correction") for r in rows)
            )

    def test_confirmation_refuses_newer_payment(self):
        item = self.purchase()
        source = self.add(entry_id=item["id"])
        issue = self.review_suggestions(
            (
                source,
                dict(
                    kind="confirmation", target=item["id"], field="date", purchase=None
                ),
            )
        )[source]
        with self.client(worker=False) as client:
            card = next(
                r
                for r in client.get("/api/drafts?include_review=true").json()["review"][
                    "items"
                ]
                if r["id"] == issue["id"]
            )
            from replacements import entry_hash

            form = wire_entry(self.reader, item)
            form["entry"]["date"] = "2026-11-02"
            saved = client.post(
                f"/api/entries/{item['id']}/corrections/{token_hex(16)}",
                json=dict(
                    version=entry_hash(item), proposal=form, reason="New payment date"
                ),
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            path = f"/api/review/issues/{issue['id']}/keep/{token_hex(16)}"
            self.assertEqual(
                client.post(
                    path, json=dict(confirm=card["confirmation"]["token"])
                ).status_code,
                409,
            )

    def test_manual_edit_only_closes_selected_finding_on_same_entry(self):
        from replacements import entry_hash

        item = self.purchase()
        lines = [self.add(entry_id=item["id"]) for _ in range(2)]
        issues = self.review_suggestions(
            *[(line, {"kind": "question-only"}) for line in lines],
            questions={lines[1]: "Is the amount correct?"},
        )
        first, second = [issues[line]["id"] for line in lines]
        form = wire_entry(self.reader, item)
        form["entry"]["notes"] = ["Receipt checked"]
        with self.client(worker=False) as client:
            close = f"/api/review/issues/{first}/keep/" + token_hex(16)
            self.assertEqual(
                client.post(close, json=dict(corrected_by=token_hex(16))).status_code,
                409,
            )
            saved = client.post(
                f"/api/entries/{item['id']}/corrections/" + token_hex(16),
                json=dict(
                    version=entry_hash(item),
                    proposal=form,
                    sources=[],
                    approved_accounts=[],
                ),
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            for _ in range(2):
                reply = client.post(
                    close, json=dict(corrected_by=saved.json()["audit_id"])
                )
                self.assertEqual(reply.status_code, 200, reply.text)
            self.assertEqual(
                [
                    r["id"]
                    for r in client.get("/api/drafts?include_review=true").json()[
                        "review"
                    ]["items"]
                    if r["kind"] == "review-issue"
                ],
                [second],
            )

    def test_waiting_finding_survives_reload_skips_carry_and_resumes(self):
        from weekly_review_batch import freeze_run

        entry = self.purchase()
        line = self.add(entry_id=entry["id"])
        issue = self.review_suggestions((line, {"kind": "question-only"}))[line]["id"]
        base = f"/api/review/issues/{issue}/"
        url = "/api/drafts?include_review=true"
        with self.client(worker=False) as client:
            wait = base + "wait/" + token_hex(16)
            self.assertEqual(client.post(wait, json={}).status_code, 200)
            self.assertEqual(client.post(wait, json={}).json(), {"waiting": True})
            weekly = client.app.state.worker.weekly
            plan = json.loads(
                freeze_run(self.settings, state=weekly.state()).read_text()
            )
            self.assertFalse(any(batch.get("carry") for batch in plan["batches"]))
        with self.client(worker=False) as client:
            queue = client.get(url).json()["review"]
            other = sum(i["kind"] != "review-issue" for i in queue["items"])
            self.assertEqual(queue["needs_you"], other)
            self.assertTrue(queue["items"][0]["waiting_evidence"])
            self.assertEqual(
                client.post(base + "resume/" + token_hex(16), json={}).status_code, 200
            )
            self.assertEqual(client.get(url).json()["review"]["needs_you"], other + 1)
            self.assertEqual(
                client.post(
                    base + "answer/" + token_hex(16), json={"text": "My own expense"}
                ).status_code,
                200,
            )
            item = client.get(url).json()["review"]["items"][0]
            self.assertEqual(item["owner_answer"], "My own expense")
            self.assertFalse(item["choices"])
            self.assertEqual(
                client.post(base + "wait/" + token_hex(16), json={}).status_code, 409
            )

    def test_retry_keeps_prior_decision_and_upload_in_a_long_conversation(self):
        from review_decisions import REFRESH_EDIT, recent_exchange, owner_answer
        from rules_service import digest

        text = "Does this change my next renewal?"
        question = dict(
            actor="user",
            review_issue_id="finding",
            text=text,
            request_hash=digest(["finding", "explain", text, None]),
        )
        self.assertIsNone(owner_answer(question))
        answer = dict(actor="user", review_issue_id="finding", text="Keep my date.")
        upload = dict(
            actor="user",
            review_issue_id="finding",
            text="",
            message_evidence=[dict(path="Bills/club.md")],
        )
        retry = dict(actor="user", review_issue_id="finding", text=REFRESH_EDIT)
        history = [
            answer,
            upload,
            question,
            *[dict(decide=f"Another week {i}") for i in range(8)],
            retry,
        ]
        exchange = recent_exchange(history)
        self.assertEqual(len(exchange), 6)
        self.assertEqual(exchange[:2], [answer, upload])
        self.assertEqual(exchange[-1], retry)
        self.assertEqual(
            [a for r in exchange if (a := owner_answer(r))], ["Keep my date."]
        )

    def test_only_related_new_evidence_breaks_a_wait(self):
        from review_followup import evidence_waits, evidence_versions
        from review_decisions import open_issues, changed_evidence

        rows = [
            dict(id="purchase", kind="draft", entry_id="one"),
            dict(id="finding", line_id="purchase", kind="review", verdict="issue"),
        ]
        wait = evidence_versions(rows, open_issues(rows))
        state = dict(evidence_waits=wait)
        rows.extend(
            [
                dict(id="unrelated", kind="statement", confirmed_entry_ids=["two"]),
                dict(
                    id="note",
                    kind="correction",
                    entry_id="one",
                    before={},
                    after=dict(notes=["Paid"]),
                ),
            ]
        )
        self.assertEqual(evidence_waits(rows, state), wait)
        self.assertFalse(changed_evidence(rows, open_issues(rows)))
        newer = [*rows, dict(id="proof", kind="statement", confirmed_entry_ids=["one"])]
        self.assertEqual(changed_evidence(newer, open_issues(newer)), {"finding"})
        newer.append(
            dict(
                id="reply",
                kind="review-message",
                review_issue_id="finding",
                actor="reviewer",
            )
        )
        self.assertFalse(changed_evidence(newer, open_issues(newer)))
        for update in [
            dict(kind="statement", confirmed_entry_ids=["one"]),
            dict(
                kind="correction",
                entry_id="one",
                before={},
                after=dict(evidence=["Bills/due.md"]),
            ),
            dict(kind="review-message", review_issue_id="finding", actor="user"),
        ]:
            self.assertFalse(evidence_waits([*rows, dict(id="proof", **update)], state))

    def test_linked_receipt_cleanup_keeps_renewal_and_closes_only_approved_pair(self):
        from support import entry
        from store import load, entries
        from review_decisions import entry_card_limit

        postings = [posting("Expenses:Food", "10.00"), posting("Assets:Cash", "-10.00")]
        renewal = rule(token_hex(8), "2026-12-01", "Willow club", postings)
        path = "Bills/club.md"
        (self.ledger / path).write_text("Club order Willow")
        item = entry(
            token_hex(8),
            "2026-11-01",
            "Willow club",
            postings,
            evidence=[path],
            rule={"id": renewal["id"], "occurrence": "2026-11-01"},
        )
        dump(self.ledger / "data/forecast.json", [renewal])
        dump(self.ledger / "data/expenses/2026.json", [item])
        proposed = wire_entry(self.reader, item)
        proposed["entry"]["notes"] = ["The receipt identifies this renewal."]
        changed = deepcopy(proposed)
        changed["entry"]["description"] = "A different payment"
        self.assertIsNotNone(
            entry_card_limit(item, changed, wire_entry(self.reader, item), [])
        )
        lines = [
            self.add(
                entry_id=item["id"],
                files=[dict(original_name="club.md", filed_path=path)],
            )
            for _ in range(2)
        ]
        self.review_suggestions(
            *[
                (line, dict(kind="entry", target=item["id"], answer=proposed))
                for line in lines
            ],
            questions={lines[-1]: "Should we record the receipt detail?"},
            rules=[
                dict(rule=renewal["id"], verdict="confirm", reason="Regular payment")
            ],
        )
        url = "/api/drafts?include_review=true"
        with self.client(worker=False) as client:
            queue = client.get(url).json()["review"]
            a, b = [i for i in queue["items"] if i["kind"] == "review-issue"]
            self.assertEqual(queue["needs_you"], len(queue["items"]) - 1)
            self.assertEqual(a["same_edit"], b["id"])
            change = a["suggestion"]
            self.assertIsNone(change["direct_limit"])
            keep = f"/api/review/issues/{b['id']}/keep/" + token_hex(16)
            self.assertEqual(
                client.post(keep, json=dict(covered_by=token_hex(16))).status_code, 409
            )
            save = client.post(
                f"/api/entries/{item['id']}/corrections/" + token_hex(16),
                json=dict(
                    **{"version": change["version"], "proposal": change["form"]},
                    review_issue_id=a["id"],
                    review_suggestion_id=change["id"],
                    review_direct=True,
                    approved_accounts=[],
                ),
            )
            self.assertEqual(save.status_code, 200, save.text)
            self.assertEqual(
                [
                    v["id"]
                    for v in client.get(url).json()["review"]["items"]
                    if v["kind"] == "review-issue"
                ],
                [b["id"]],
            )
            for _ in range(2):
                response = client.post(
                    keep, json=dict(covered_by=save.json()["audit_id"])
                )
                self.assertEqual(response.status_code, 200, response.text)
            self.assertFalse(
                any(
                    i["kind"] == "review-issue"
                    for i in client.get(url).json()["review"]["items"]
                )
            )
            docs = load(self.view)
            self.assertEqual(docs[self.view / "data/forecast.json"], [renewal])
            saved = next(iter(entries(docs)))
            self.assertEqual(saved, {**item, "notes": proposed["entry"]["notes"]})

    def test_initial_edit_repair_cannot_change_verdict_or_target(self):
        from weekly_review_batch import freeze_run

        entry = self.purchase()
        line = self.add(entry_id=entry["id"])
        self.checkpoint("Fictional purchase for isolated repair")
        form = wire_entry(self.reader, entry)
        form["entry"]["notes"].append("Invoice checked.")
        correct = dict(
            kind="entry", target=entry["id"], answer={**form, "billing-period": None}
        )
        bad = dict(
            correct,
            answer={**form, "billing-period": None, "attachment-names": ["unexpected"]},
        )

        def respond(task):
            if "edit0" in task.schema["properties"]:
                self.assertIn("Repair only the rejected", task.prompt)
                return Result(dict(edit0=correct))
            task.lookups.call("review_pending", {})
            data = json.loads(
                task.lookups.call("review_audit_line", {"line_id": line})["data"]
            )
            return Result(
                dict(
                    lines=[
                        dict(
                            line=line,
                            verdict="issue",
                            title="Receipt detail",
                            points=["Check the note."],
                            decide="Should this note change?",
                            suggestion=bad,
                            evidence=list(data["evidence"]),
                        )
                    ],
                    rules=[],
                )
            )

        adapter = self.reviewer(None)
        adapter.run.side_effect = respond
        path = freeze_run(self.settings)
        for _ in range(4):
            result = self.run_batch(path, adapter, one_turn=True)
            if result["status"] == "committed":
                break
        self.assertEqual(result["status"], "committed", result)
        self.assertEqual(adapter.run.call_count, 2)
        review = next(
            row for row in audit.records(self.view) if row["kind"] == "review"
        )
        self.assertEqual(review["decide"], "Should this note change?")
        self.assertIn("form", review["suggestion"], review["suggestion"])
        self.assertEqual(review["suggestion"]["form"]["entry"], form["entry"])

    def test_variable_suggestion_must_match_the_actual_save(self):
        from review_decisions import EDIT_FIELDS, VARIABLE_ESTIMATE, preview
        from review_lookup import issue_grant, ReviewLookup
        from ledger_writer import revision

        payment = self.purchase()
        recurring = rule(
            "a" * 16,
            "2026-12-01",
            payment["description"],
            [posting("Expenses:Food", "10.00"), posting("Assets:Cash", "-10.00")],
            amount="varies",
        )
        dump(self.ledger / "data/forecast.json", [recurring])
        identity = recurring["id"]
        line = self.add(rule_id=identity)
        form = {k: deepcopy(recurring[k]) for k in EDIT_FIELDS}
        result = self.review_suggestions(
            (line, dict(kind="rule", target=identity, form=form)),
            rules=[dict(rule=identity, verdict="confirm", reason="Monthly renewal")],
        )
        self.assertEqual(result[line]["suggestion"]["kind"], "question-only")
        self.assertEqual(result[line]["suggestion"]["reason"], VARIABLE_ESTIMATE)
        grant = issue_grant(
            self.ledger,
            self.base,
            revision(self.ledger),
            [line],
            rules=[identity],
        )
        lookup = ReviewLookup(self.ledger, grant)
        info = json.loads(lookup.rule(identity)["data"])["varying"]
        self.assertEqual(info["estimate_on_save"], "12.50")
        self.assertEqual(info["sample_size"], 1)
        form["postings"] = payment["postings"]
        from dataclasses import replace

        preview(replace(self.settings, ledger=lookup.ledger), "rule", identity, form)

    def test_review_suggestion_reuses_entry_and_rule_checks(self):
        rows = test_review.ReviewTests.seed(self, statement=True)
        locked, ordinary = rows[2:4]
        recurring = rule(
            "a" * 16,
            "2026-12-01",
            "Fictional renewal",
            [posting("Expenses:Food", "10.00"), posting("Assets:Cash", "-10.00")],
        )
        dump(self.ledger / "data/forecast.json", [recurring])
        locked_form = wire_entry(self.reader, locked)
        locked_form["entry"]["postings"][0]["amount"] = "13.50"
        locked_form["entry"]["postings"][1]["amount"] = "-13.50"
        entry_form = wire_entry(self.reader, ordinary)
        entry_form["entry"]["description"] = "Willow Workshop admission"
        rule_form = {
            key: deepcopy(recurring[key])
            for key in (
                "description",
                "date",
                "status",
                "postings",
                "schedule",
                "amount",
                "notes",
            )
        }
        rule_form["postings"][0]["amount"] = "20.00"
        locked_id = self.add(entry_id=locked["id"])
        rule_id = self.add(rule_id=recurring["id"])
        entry_id = self.add(entry_id=ordinary["id"])
        rows = self.review_suggestions(
            (locked_id, dict(kind="entry", target=locked["id"], answer=locked_form)),
            (rule_id, dict(kind="rule", target=recurring["id"], form=rule_form)),
            (entry_id, dict(kind="entry", target=ordinary["id"], answer=entry_form)),
            rules=[
                dict(
                    rule=recurring["id"],
                    verdict="propose-removal",
                    reason="Check the schedule",
                )
            ],
        )
        findings = {identity: row["suggestion"] for identity, row in rows.items()}
        self.assertEqual(findings[locked_id]["kind"], "question-only")
        self.assertIn("statement", findings[locked_id]["reason"])
        self.assertEqual(findings[rule_id]["kind"], "question-only")
        self.assertIn("forecast", findings[rule_id]["reason"])
        self.assertEqual(findings[entry_id]["form"], entry_form)
        self.assertRegex(findings[entry_id]["id"], "^[0-9a-f]{32}$")

    def interest_and_check(self):
        """Interest dated a day late, and the balance check recorded with it."""
        from support import entry, metadata

        accounts = self.stored("data/accounts.json")
        accounts["accounts"]["Income:Interest"] = metadata("Income:Interest")
        dump(self.ledger / "data/accounts.json", accounts)
        interest = entry(
            "1" * 16,
            "2026-10-01",
            "Interest credit",
            [posting("Assets:Cash", "5.00"), posting("Income:Interest", "-5.00")],
        )
        check = entry(
            "2" * 16,
            "2026-10-01",
            "Confirmed balance",
            [posting("Assets:Cash", "0.00")],
        )
        check["postings"][0]["assert"] = dict(amount="5.00", commodity="INR")
        other = entry(
            "3" * 16,
            "2026-10-20",
            "Willow lunch",
            [posting("Expenses:Food", "1.00"), posting("Assets:Cash", "-1.00")],
        )
        dump(self.ledger / "data/expenses/2026.json", [interest, check, other])
        return interest, check, other

    def moved(self, *items, day="2026-09-30"):
        changes = []
        for item in items:
            form = wire_entry(self.reader, item)
            form["entry"]["date"] = day
            changes.append(dict(kind="entry", target=item["id"], answer=form))
        return dict(kind="changes", changes=changes)

    def test_interest_and_its_balance_check_move_together_from_the_card(self):
        interest, check, other = self.interest_and_check()
        source = self.add(entry_id=interest["id"])
        issue = self.review_suggestions((source, self.moved(interest, check)))[source]
        self.assertEqual(issue["suggestion"]["kind"], "changes")
        queue = "/api/drafts?include_added=true&include_review=true"
        with self.client(worker=False) as client:

            def cards():
                items = client.get(queue).json()["review"]["items"]
                return {i["id"]: i for i in items}

            card = cards()[issue["id"]]
            self.assertEqual(
                card["suggestion"],
                dict(
                    kind="changes",
                    id=issue["suggestion"]["id"],
                    count=2,
                    outdated=False,
                ),
            )
            request = dict(issue=issue["id"], suggestion=issue["suggestion"]["id"])
            shown = client.post("/api/changes/preview", json=request)
            self.assertEqual(shown.status_code, 200, shown.text)
            self.assertEqual(
                [
                    (c["id"], c["balance_check"], c["after"]["entry"]["date"])
                    for c in shown.json()["changes"]
                ],
                [
                    (interest["id"], False, "2026-09-30"),
                    (check["id"], True, "2026-09-30"),
                ],
            )
            body = dict(
                request, version=shown.json()["version"], operation=token_hex(16)
            )
            saved = client.post("/api/changes", json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertNotIn(issue["id"], cards())
            self.assertTrue(client.post("/api/changes", json=body).json()["replayed"])
            late = client.post("/api/changes/preview", json=request)
            self.assertEqual(late.status_code, 409)
        rows = self.stored("data/expenses/2026.json")
        self.assertEqual(
            [(e["id"], e["date"]) for e in rows],
            [
                (interest["id"], "2026-09-30"),
                (check["id"], "2026-09-30"),
                (other["id"], other["date"]),
            ],
        )
        closed = [
            r["kind"]
            for r in audit.records(self.view)
            if r.get("review_issue_id") == issue["id"]
        ]
        self.assertEqual(closed, ["review-resolution"])

    def test_changes_together_must_pass_their_checks_and_stay_in_the_source(self):
        interest, check, other = self.interest_and_check()
        apart, outside, good = (self.add(entry_id=interest["id"]) for _ in range(3))
        broken = self.moved(interest, check)
        broken["changes"][0]["answer"]["entry"]["date"] = "2026-10-10"
        rows = self.review_suggestions(
            (apart, broken),
            (outside, self.moved(interest, other)),
            (good, self.moved(interest, check)),
            decide=["Is the interest late?", "Which date?", "Move both?"],
        )
        found = {line: row["suggestion"] for line, row in rows.items()}
        self.assertEqual(found[apart]["kind"], "question-only")
        self.assertIn("checks together", found[apart]["reason"])
        self.assertEqual(found[outside]["kind"], "question-only")
        self.assertIn("outside the source", found[outside]["reason"])
        self.assertEqual(found[good]["kind"], "changes")
        # The owner's own edit makes the prepared set out of date.
        with self.client(worker=False) as client:
            form = wire_entry(self.reader, interest)
            form["entry"]["description"] = "Quarterly interest"
            from replacements import entry_hash

            saved = client.post(
                f"/api/entries/{interest['id']}/corrections/{token_hex(16)}",
                json=dict(
                    version=entry_hash(interest),
                    proposal=form,
                    sources=[],
                    approved_accounts=[],
                    reason="",
                ),
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            queue = "/api/drafts?include_added=true&include_review=true"
            cards = {i["id"]: i for i in client.get(queue).json()["review"]["items"]}
            self.assertTrue(cards[rows[good]["id"]]["suggestion"]["outdated"])
            stale = client.post(
                "/api/changes/preview",
                json=dict(issue=rows[good]["id"], suggestion=found[good]["id"]),
            )
            self.assertEqual(stale.status_code, 409)

    def test_the_owner_closes_a_finding_by_changing_its_records_together(self):
        interest, check, other = self.interest_and_check()
        source = self.add(entry_id=interest["id"])
        issue = self.review_suggestions((source, {"kind": "question-only"}))[source]
        request = dict(
            entries=[interest["id"]],
            field="date",
            value="2026-09-30",
            linked=True,
            issue=issue["id"],
        )
        with self.client(worker=False) as client:
            wrong = client.post(
                "/api/changes/preview", json=dict(request, entries=[other["id"]])
            )
            self.assertEqual(wrong.status_code, 409)
            shown = client.post("/api/changes/preview", json=request).json()
            self.assertEqual(len(shown["changes"]), 2)
            body = dict(request, version=shown["version"], operation=token_hex(16))
            saved = client.post("/api/changes", json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
            queue = "/api/drafts?include_added=true&include_review=true"
            left = client.get(queue).json()["review"]["items"]
            self.assertNotIn(issue["id"], [i["id"] for i in left])

    def test_prepared_choices_apply_only_the_checked_alternative_once(self):
        from review_decisions import current_suggestion, second_choice, prune_choices

        entry = self.purchase()
        source = self.add(entry_id=entry["id"])
        first = wire_entry(self.reader, entry)
        second = deepcopy(first)
        first["entry"]["description"] = "Willow Hall"
        second["entry"]["description"] = "Willow Cafe"
        issue = self.review_suggestions(
            (
                source,
                dict(
                    kind="entry-choices", target=entry["id"], first=first, second=second
                ),
            )
        )[source]
        primary = issue["suggestion"]
        self.assertEqual(primary["form"], first)
        other = second_choice(self.ledger, primary)
        self.assertEqual(other["form"], second)
        link = dict(review_issue_id=issue["id"], review_suggestion_id=other["id"])
        rows = audit.records(self.view)
        newer = dict(
            kind="review-message",
            actor="user",
            id=token_hex(16),
            text="Neither.",
            review_issue_id=issue["id"],
        )
        statement = dict(
            kind="statement", id=token_hex(16), confirmed_entry_ids=[entry["id"]]
        )
        for change in (newer, statement):
            with self.assertRaisesRegex(ValueError, "out of date"):
                current_suggestion([*rows, change], link, root=self.ledger)
        with self.client(worker=False) as client:
            queue = "/api/drafts?include_added=true&include_review=true"
            card = next(
                i
                for i in client.get(queue).json()["review"]["items"]
                if i["id"] == issue["id"]
            )
            self.assertEqual(card["alternative"]["id"], other["id"])
            self.assertEqual(
                card["alternative"]["baseline"], wire_entry(self.reader, entry)
            )
            self.assertFalse(card.get("choices"))
            url = f"/api/review/issues/{issue['id']}/suggestion/{other['id']}"
            self.assertEqual(client.get(url).json()["form"], second)
            endpoint = f"/api/entries/{entry['id']}/corrections/"
            body = dict(
                link,
                review_direct=True,
                proposal=second,
                version=other["version"],
                approved_accounts=[],
            )
            head = self.head()
            for wrong in (
                dict(body, proposal=first),
                dict(body, review_suggestion_id=primary["id"]),
            ):
                response = client.post(endpoint + token_hex(16), json=wrong)
                self.assertEqual(response.status_code, 409, response.text)
            path = (
                self.ledger / "drafts/weekly-review/choices" / (primary["id"] + ".json")
            )
            prune_choices(self.ledger, rows)
            original = path.read_bytes()
            path.write_text(json.dumps(dict(other, form=first)))
            self.assertEqual(client.get(url).status_code, 409)
            self.assertEqual(
                client.post(endpoint + token_hex(16), json=body).status_code, 409
            )
            path.write_bytes(original)
            self.assertEqual(self.head(), head)
            request = endpoint + token_hex(16)
            saved = client.post(request, json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertTrue(client.post(request, json=body).json()["replayed"])
            remaining = client.get(queue).json()["review"]["items"]
            self.assertNotIn(issue["id"], [i["id"] for i in remaining])
            self.assertEqual(
                client.post(endpoint + token_hex(16), json=body).status_code, 409
            )
        decisions = [
            r
            for r in audit.records(self.view)
            if r.get("review_issue_id") == issue["id"]
        ]
        self.assertEqual([r["kind"] for r in decisions], ["correction"])
        self.assertEqual(decisions[0]["after"]["description"], "Willow Cafe")
        self.assertFalse(decisions[0]["review_suggestion_edited"])
        from weekly_review_report import carry_plan

        unrelated = dict(id=token_hex(16), kind="draft", entry_id=token_hex(8))
        plan = carry_plan(
            [dict(lines=[decisions[0]["id"], unrelated["id"]], rules={})],
            [*audit.records(self.view), unrelated],
            "next",
        )
        self.assertFalse(any(batch.get("carry") for batch in plan))
        prune_choices(self.ledger, audit.records(self.view))
        self.assertFalse(path.exists())

    def test_prepared_rule_choices_save_only_the_selected_renewal(self):
        item = self.purchase()
        renewal = rule("a" * 16, "2026-12-01", "Fictional membership", item["postings"])
        dump(self.ledger / "data/forecast.json", [renewal])
        source = self.add(rule_id=renewal["id"])
        first = {
            k: renewal[k]
            for k in (
                "description",
                "date",
                "status",
                "postings",
                "schedule",
                "amount",
                "notes",
            )
        }
        first["description"] = "Willow membership"
        second = dict(first, description="Willow annual pass")
        issue = self.review_suggestions(
            (
                source,
                dict(
                    kind="rule-choices",
                    target=renewal["id"],
                    first=first,
                    second=second,
                ),
            ),
            rules=[dict(rule=renewal["id"], verdict="confirm", reason="Renewal due")],
        )[source]
        with self.client(worker=False) as client:
            queue = "/api/drafts?include_added=true&include_review=true"
            card = next(
                i
                for i in client.get(queue).json()["review"]["items"]
                if i["id"] == issue["id"]
            )
            self.assertEqual(card["suggestion"]["form"], first)
            other = card["alternative"]
            self.assertEqual(other["form"], second)
            saved = client.post(
                "/api/rules/operations/" + token_hex(16),
                json=dict(
                    action="edited",
                    rule=second,
                    rule_id=renewal["id"],
                    version=other["version"],
                    review_direct=True,
                    review_issue_id=issue["id"],
                    review_suggestion_id=other["id"],
                ),
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertNotIn(
                issue["id"],
                [i["id"] for i in client.get(queue).json()["review"]["items"]],
            )
        self.assertEqual(
            json.loads((self.view / "data/forecast.json").read_text())[0][
                "description"
            ],
            second["description"],
        )
        self.assertEqual(
            json.loads((self.view / "data/expenses/2026.json").read_text())[0][
                "description"
            ],
            item["description"],
        )

    def test_invalid_second_choice_preserves_checked_first_after_repair_fails(self):
        entry = self.purchase()
        source = self.add(entry_id=entry["id"])
        first = wire_entry(self.reader, entry)
        first["entry"]["description"] = "Willow Hall"
        second = deepcopy(first)
        second["entry"]["postings"][0]["amount"] = "15.50"
        issue = self.review_suggestions(
            (
                source,
                dict(
                    kind="entry-choices", target=entry["id"], first=first, second=second
                ),
            )
        )[source]
        from review_decisions import second_choice

        self.assertEqual(issue["suggestion"]["kind"], "entry")
        self.assertEqual(issue["suggestion"]["form"], first)
        self.assertIsNone(second_choice(self.ledger, issue["suggestion"]))

    def test_invalid_first_choice_shape_keeps_the_valid_sibling(self):
        entry = self.purchase()
        source = self.add(entry_id=entry["id"])
        valid = wire_entry(self.reader, entry)
        valid["entry"]["description"] = "Willow Hall"
        issue = self.review_suggestions(
            (
                source,
                dict(
                    kind="entry-choices", target=entry["id"], first=None, second=valid
                ),
            )
        )[source]
        self.assertEqual(issue["suggestion"]["kind"], "entry")
        self.assertEqual(issue["suggestion"]["form"], valid)

    def test_review_suggestion_stale_at_open_or_save(self):
        entry = test_review.ReviewTests.seed(self)[0]
        original = wire_entry(self.reader, entry)
        suggested = deepcopy(original)
        suggested["entry"]["description"] = "Willow Workshop admission"
        source = self.add(entry_id=entry["id"])
        issue = self.review_suggestions(
            (source, dict(kind="entry", target=entry["id"], answer=suggested))
        )[source]
        link = dict(
            review_issue_id=issue["id"], review_suggestion_id=issue["suggestion"]["id"]
        )
        url = f"/api/review/issues/{issue['id']}/suggestion/{issue['suggestion']['id']}"
        editor = f"/api/entries/{entry['id']}"
        with self.client(worker=False) as client:
            opened = client.get(url)
            self.assertEqual(opened.status_code, 200, opened.text)
            self.assertEqual(opened.json()["form"], suggested)

            self.assertEqual(opened.json()["baseline"], original)
            draft = client.post(editor + "/correction-form", json=link).json()
            draft_url = f"/api/drafts/{draft['id']}"
            claim = client.post(draft_url + "/claim", json={}).json()
            edited = deepcopy(suggested)
            edited["entry"]["notes"].append("Retain my draft edit")
            staged = client.post(
                draft_url + "/hand-form",
                json=dict(proposal=edited, claim_token=claim["claim_token"]),
            )
            self.assertEqual(staged.status_code, 200, staged.text)
            version = opened.json()["version"]
            concurrent = deepcopy(original)
            concurrent["entry"]["description"] = "Saved by the owner elsewhere"
            updated = client.post(
                editor + "/corrections/" + token_hex(16),
                json=dict(version=version, proposal=concurrent),
            )
            self.assertEqual(updated.status_code, 200, updated.text)
            for route in (url, url.rsplit("/", 1)[0] + "/" + "b" * 32):
                result = client.get(route)
                self.assertEqual(
                    (result.status_code, result.json()["detail"]),
                    (409, "Suggestion is out of date"),
                )
            save = client.post(
                editor + "/corrections/" + token_hex(16),
                json=dict(link, version=version, proposal=edited, draft_id=draft["id"]),
            )
            self.assertEqual(
                (save.status_code, save.json()["detail"]),
                (409, "Suggestion is out of date"),
            )
            self.assertEqual(client.get(draft_url).json()["hand_form"], edited)
            self.assertFalse(
                any(
                    row.get("review_issue_id") == issue["id"]
                    for row in audit.records(self.view)
                )
            )

    def test_queue_suggestion_direct_correction_is_exact_and_version_checked(self):
        from replacements import entry_hash
        from store import entries, load

        stale_entry, accepted_entry = test_review.ReviewTests.seed(self)[:2]
        proposals = {
            e["id"]: wire_entry(self.reader, e) for e in (stale_entry, accepted_entry)
        }
        for proposal in proposals.values():
            proposal["entry"]["notes"].append("The receipt confirms the shop name.")
        sources = {
            e["id"]: self.add(entry_id=e["id"]) for e in (stale_entry, accepted_entry)
        }
        findings = self.review_suggestions(
            *(
                (
                    source,
                    dict(kind="entry", target=identity, answer=proposals[identity]),
                )
                for identity, source in sources.items()
            )
        )

        def suggestion(entry, items):
            finding_id = findings[sources[entry["id"]]]["id"]
            item = next(row for row in items if row["id"] == finding_id)
            change = item["suggestion"]
            body = dict(
                version=change["version"],
                proposal=change["form"],
                approved_accounts=change["new_accounts"],
                review_issue_id=finding_id,
                review_suggestion_id=change["id"],
                review_direct=True,
            )
            return body, change

        with self.client(worker=False) as client:
            queue = "/api/drafts?include_added=true&include_review=true"
            items = client.get(queue).json()["review"]["items"]
            accepted, change = suggestion(accepted_entry, items)
            self.assertEqual(
                change["baseline"], wire_entry(self.reader, accepted_entry)
            )
            stale, _ = suggestion(stale_entry, items)
            edited = wire_entry(self.reader, stale_entry)
            edited["entry"]["notes"].append("The owner added a newer note.")
            url = f"/api/entries/{stale_entry['id']}/corrections/"
            update = client.post(
                url + token_hex(16),
                json=dict(version=entry_hash(stale_entry), proposal=edited),
            )
            self.assertEqual(update.status_code, 200, update.text)
            head = self.head()
            refused = client.post(url + token_hex(16), json=stale)
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertIn("Suggestion is out of date", refused.text)
            self.assertEqual(self.head(), head)

            op = token_hex(16)
            url = f"/api/entries/{accepted_entry['id']}/corrections/{op}"
            result = client.post(url, json=accepted)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["changed"], ["notes"])
            self.assertTrue(client.post(url, json=accepted).json()["replayed"])
            remaining = client.get(queue).json()["review"]["items"]
            self.assertNotIn(
                accepted["review_issue_id"], [row["id"] for row in remaining]
            )
            self.assertTrue(suggestion(stale_entry, remaining)[1]["outdated"])
        (record,) = [
            row for row in audit.records(self.view) if row.get("operation_id") == op
        ]
        self.assertEqual(record["actor"], "user")
        self.assertEqual(record["review_issue_id"], accepted["review_issue_id"])
        self.assertFalse(record["review_suggestion_edited"])
        saved = next(
            e for e in entries(load(self.view)) if e["id"] == accepted_entry["id"]
        )
        self.assertEqual(
            saved, {**accepted_entry, "notes": accepted["proposal"]["entry"]["notes"]}
        )
        message = self.last_change()
        self.assertIn("Changed: notes:", message)
        self.assertIn("Added-by: user (correction)", message)

    def test_review_owner_actions_close_only_on_verified_commit(self):
        from threading import Event
        from unittest.mock import patch
        from rules_service import snapshot

        entry = test_review.ReviewTests.seed(self)[0]
        original = wire_entry(self.reader, entry)
        suggested = deepcopy(original)
        suggested["entry"]["description"] = "Willow Workshop admission"
        recurring = rule(
            "a" * 16, "2026-12-01", "Fictional membership", entry["postings"]
        )
        dump(self.ledger / "data/forecast.json", [recurring])
        rule_form = {
            key: deepcopy(recurring[key])
            for key in (
                "description",
                "date",
                "status",
                "postings",
                "schedule",
                "amount",
                "notes",
            )
        }
        rule_form["description"] = "Willow membership"
        entry_line, rule_line, keep_line = (
            self.add(entry_id=entry["id"]),
            self.add(rule_id=recurring["id"]),
            self.add(),
        )
        findings = self.review_suggestions(
            (entry_line, dict(kind="entry", target=entry["id"], answer=suggested)),
            (rule_line, dict(kind="rule", target=recurring["id"], form=rule_form)),
            (keep_line, dict(kind="question-only")),
            rules=[
                dict(
                    rule=recurring["id"],
                    verdict="propose-removal",
                    reason="Check the renewal",
                )
            ],
        )
        missing_target = self.add(entry_id="f" * 16)
        legacy = audit.event(
            "review",
            line_id=missing_target,
            verdict="issue",
            note="Check the archived source",
            reviewer="Offline reviewer",
        )
        self.add_audit(legacy)
        self.checkpoint("Fictional legacy issue")
        with self.client(worker=False) as client:

            def review_queue():
                response = client.get("/api/drafts?include_review=true")
                self.assertEqual(response.status_code, 200, response.text)
                queue = response.json()["review"]
                self.assertEqual(queue["needs_you"], len(queue["items"]))
                return {row["id"]: row for row in queue["items"]}

            def get_rule():
                return self.fresh_rules(client)["rules"][0]

            def prefill(line):
                issue = findings[line]
                suggestion = issue["suggestion"]
                url = f"/api/review/issues/{issue['id']}/suggestion/{suggestion['id']}"
                response = client.get(url)
                self.assertEqual(response.status_code, 200, response.text)
                link = dict(
                    review_issue_id=issue["id"], review_suggestion_id=suggestion["id"]
                )
                return dict(link, version=response.json()["version"]), response.json()[
                    "form"
                ]

            items = review_queue()
            self.assertEqual(client.get("/api/review/weekly").status_code, 200)
            self.assertEqual(items[legacy["id"]]["decide"], "Review the cited record.")
            self.assertEqual(
                client.get(items[legacy["id"]]["source_href"]).json()["id"],
                missing_target,
            )
            entry_link, proposal = prefill(entry_line)
            correct = f"/api/entries/{entry['id']}/corrections/" + token_hex(16)
            self.assertEqual(
                client.post(
                    correct, json=dict(entry_link, proposal=original)
                ).status_code,
                409,
            )
            entry_body = dict(entry_link, proposal=proposal)
            keep_issue = findings[keep_line]["id"]
            keep = f"/api/review/issues/{keep_issue}/keep/" + token_hex(16)
            note = dict(note="Confirmed the original details")
            # A save that fails before its commit: format 2's verifier, or format 3's last check.
            with patch(
                "ledger_writer.Pins.check",
                side_effect=RuntimeError("Offline verifier refusal"),
            ):
                self.assertEqual(client.post(correct, json=entry_body).status_code, 409)
                self.assertEqual(client.post(keep, json=note).status_code, 409)
            self.assertIn(entry_link["review_issue_id"], review_queue())
            self.assertIn(keep_issue, review_queue())
            saved = client.post(correct, json=entry_body)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertTrue(client.post(correct, json=entry_body).json()["replayed"])
            kept = client.post(keep, json=note)
            self.assertEqual(kept.status_code, 200, kept.text)
            self.assertEqual(
                client.post(keep, json=note).json()["audit_id"], kept.json()["audit_id"]
            )
            self.assertEqual(
                client.post(keep, json={"note": "Different note"}).status_code, 409
            )

            proposal_id = get_rule()["review"]["id"]
            frozen = self.format3_files is not None
            if frozen:  # The line waits in the root file for checkpoint() to seed it.
                self.freeze(0o644)
            audit.append(
                self.ledger,
                audit.event(
                    "rule-review",
                    rule_id=recurring["id"],
                    rule_verdict="confirm",
                    reason="The later payment matches",
                    reviewer="Offline reviewer",
                    run_id=token_hex(16),
                    batch=1,
                    rule_sources=[rule_line],
                ),
                lines=[] if frozen else None,
            )
            self.checkpoint("Fictional later automatic confirmation")
            before_edit = get_rule()
            self.assertEqual(before_edit["review"]["id"], proposal_id)
            self.assertIn(proposal_id, review_queue())

            rule_link, form = prefill(rule_line)
            form["description"] = "Willow annual membership"
            edit_rule = "/api/rules/operations/" + token_hex(16)
            dispose = "/api/rules/operations/" + token_hex(16)
            rebuilding, release = Event(), Event()

            def hold_edited_projection(*args, inputs, **kwargs):
                documents, _ = inputs
                forecast = documents[self.ledger / "data/forecast.json"]
                if any(row["description"] == form["description"] for row in forecast):
                    rebuilding.set()
                    self.assertTrue(
                        release.wait(30), "Rules rebuild was never released"
                    )
                return snapshot(*args, inputs=inputs, **kwargs)

            disposition = dict(action="kept", rule_id=recurring["id"])
            with patch("rules_service.snapshot", side_effect=hold_edited_projection):
                try:
                    edited = client.post(
                        edit_rule,
                        json=dict(
                            rule_link,
                            rule=form,
                            action="edited",
                            rule_id=recurring["id"],
                        ),
                    )
                    self.assertEqual(edited.status_code, 200, edited.text)
                    self.assertTrue(rebuilding.wait(10))
                    response = client.get("/api/rules")
                    self.assertEqual(response.status_code, 200, response.text)
                    stale = response.json()
                    self.assertIs(stale.get("fresh"), False)
                    stale_version = stale["rules"][0]["version"]
                    self.assertEqual(stale_version, before_edit["version"])
                    edited_head = self.head()
                    self.assertEqual(edited_head, edited.json()["commit_id"])
                    edited_audit = audit.records(self.view)
                    refused = client.post(
                        dispose,
                        json=dict(
                            disposition,
                            version=stale_version,
                            review_proposal_id=proposal_id,
                        ),
                    )
                    self.assertEqual(refused.status_code, 409, refused.text)
                    self.assertEqual(
                        refused.json()["detail"], "The rule changed; reload it"
                    )
                    self.assertEqual(self.head(), edited_head)
                    self.assertEqual(audit.records(self.view), edited_audit)
                finally:
                    release.set()

            fresh_rule = get_rule()
            self.assertEqual(fresh_rule["description"], form["description"])
            self.assertNotEqual(fresh_rule["version"], stale_version)
            disposition["version"] = fresh_rule["version"]
            self.assertEqual(
                client.post(
                    dispose, json=dict(disposition, review_proposal_id="b" * 32)
                ).status_code,
                409,
            )
            accepted = client.post(
                dispose, json=dict(disposition, review_proposal_id=proposal_id)
            )
            self.assertEqual(accepted.status_code, 200, accepted.text)
            accepted_commit = accepted.json()["commit_id"]
            self.assertEqual(self.head(), accepted_commit)
            self.assertNotEqual(accepted_commit, edited_head)
            items = review_queue()
            self.assertTrue(
                {
                    entry_link["review_issue_id"],
                    rule_link["review_issue_id"],
                    keep_issue,
                    proposal_id,
                }.isdisjoint(items)
            )
            self.assertIsNone(get_rule()["review"])
        audit_by_id = {row["id"]: row for row in audit.records(self.view)}
        self.assertFalse(
            audit_by_id[saved.json()["audit_id"]]["review_suggestion_edited"]
        )
        self.assertTrue(
            audit_by_id[edited.json()["audit_id"]]["review_suggestion_edited"]
        )
        self.assertEqual(
            audit_by_id[accepted.json()["audit_id"]]["review_proposal_id"], proposal_id
        )
        self.assertEqual(
            audit_by_id[kept.json()["audit_id"]]["review_issue_id"], keep_issue
        )
        self.assertNotIn(
            kept.json()["audit_id"],
            {r["id"] for r in audit.unreviewed(audit.records(self.view))},
        )
