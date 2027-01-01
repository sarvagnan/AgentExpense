"""Offline checked bill saves and varying estimates in disposable repositories."""

from copy import deepcopy
import secrets
from unittest.mock import patch
import threading
from support import Fixture, entry as store_entry, posting, ready, operate
from test_rules import payment_rule
from store import load, dump, entries, read_json, validate
from audit import records
from drafts import Drafts
from rules_service import queue_usual, AmountCheck


class VaryingTests(Fixture):
    def seed(self, *, bill=False, fixed=False):
        r = payment_rule(day="2026-11-15", amount="110.00")
        r["description"] = "Willow Energy"
        r["notes"] = ["Keep the original notes."]
        if not fixed:
            r["amount"] = "varies"
        if bill:
            r["bill"] = {
                "amount": "125.00",
                "received": "2026-11-01",
                "pay-by": "2026-11-20",
                "occurrence": r["date"],
                "evidence": [],
            }
        rows = []
        for i, (day, value) in enumerate(
            [
                ("2026-08-15", "100.00"),
                ("2026-09-15", "600.00"),
                ("2026-10-15", "110.00"),
            ],
            1,
        ):
            e = store_entry(f"{i:016x}", day, r["description"], deepcopy(r["postings"]))
            e["postings"][0]["amount"] = value
            e["postings"][1]["amount"] = "-" + value
            if i == 3:
                e["rule"] = dict(id=r["id"], occurrence=day)
            rows.append(e)
        dump(self.ledger / "data/forecast.json", [r])
        dump(self.ledger / "data/expenses/2026.json", rows)
        self.checkpoint("Fictional varying baseline")
        return r

    def rule(self):
        return read_json(self.view / "data/forecast.json")[0]

    def usual(self, *, receipt=None, **body):
        drafts = Drafts(self.ledger)
        d = drafts.create("Willow Energy payment")
        if receipt:
            (drafts.folder(d["id"]) / "files/receipt.txt").write_text(receipt)
            d["files"] = [
                dict(
                    id="1" * 32,
                    name="receipt.txt",
                    original_name="receipt.txt",
                    extension=".txt",
                    content_type="text/plain",
                )
            ]
        day = body.pop("date", "2026-11-15")
        queue_usual(
            self.settings, drafts, d, dict(rule_id=self.rule()["id"], date=day, **body)
        )
        result = self.save_add(drafts, d, d["proposal"])
        drafts.completed(d, result)
        return drafts, d, result

    def test_switch_to_varies_and_linked_correction_share_recompute(self):
        r = self.seed(fixed=True)
        operate(
            self.settings,
            secrets.token_hex(16),
            dict(action="edited", rule_id=r["id"], rule={"amount": "varies"}),
        )
        self.assertEqual(self.rule()["postings"][0]["amount"], "110.00")
        _, d, result = self.usual(amount="120.00")
        from corrections import open_form, apply

        drafts = Drafts(self.ledger)
        form = open_form(self.settings, drafts, result["entry_id"])
        proposal = deepcopy(form["hand_form"])
        proposal["entry"]["postings"][0]["amount"] = "130.00"
        proposal["entry"]["postings"][1]["amount"] = "-130.00"
        changed = apply(
            self.settings,
            result["entry_id"],
            secrets.token_hex(16),
            dict(version=form["correction"]["version"], proposal=proposal),
        )
        self.assertEqual(changed["rule"]["status"], "kept")
        self.assertEqual(self.rule()["postings"][0]["amount"], "130.00")
        self.assertEqual(
            records(self.view)[-1]["rule_changes"][0]["after"]["postings"][0]["amount"],
            "130.00",
        )

    def test_correcting_a_varying_payment_over_http_updates_its_rule(self):
        # The rule's amount is worked out from its payments and the audit's paid bills.
        self.seed()
        _, _, result = self.usual(amount="120.00")
        with self.client(worker=False) as client:
            path = f"/api/entries/{result['entry_id']}/"
            form = client.post(path + "correction-form", json={})
            self.assertEqual(form.status_code, 200, form.text)
            proposal = deepcopy(form.json()["hand_form"])
            proposal["entry"]["postings"][0]["amount"] = "130.00"
            proposal["entry"]["postings"][1]["amount"] = "-130.00"
            response = client.post(
                path + "corrections/" + secrets.token_hex(16),
                json=dict(
                    version=form.json()["correction"]["version"], proposal=proposal
                ),
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.rule()["postings"][0]["amount"], "130.00")

    def test_a_later_bill_waits_for_an_earlier_drafts_agent(self):
        r = self.seed()
        self.set_answers(ready(new=False))
        with self.held_agent() as (started, release, _), self.client() as client:
            first = self.create(client)
            self.save(client, first)
            self.assertTrue(started.wait(60), "the first agent never started")
            try:
                bill = self.create(client)
                self.save_bill(client, r["id"], bill)
                # A call queued after the bill has had its turn: the bill has not.
                client.app.state.worker.call(lambda: None, "test")
                self.assertEqual(client.app.state.drafts.get(bill)["state"], "queued")
            finally:
                release.set()
            self.wait(client, first, "added")
            self.wait(client, bill, "added")
        self.assertIn("Record Willow Energy bill via dashboard", self.last_change())

    def save_bill(self, client, rule_id, bill):
        body = dict(
            **self.rule_card(client, rule_id),
            amount="125.00",
            date="2026-11-01",
            pay_by="2026-11-20",
            file_kinds={
                f["id"]: "receipt"
                for f in client.get(f"/api/drafts/{bill}").json()["files"]
            },
        )
        response = client.post(f"/api/drafts/{bill}/bill", json=body)
        self.assertEqual(response.status_code, 200, response.text)
        return body

    def test_an_earlier_bill_commits_before_a_later_drafts_agent_starts(self):
        r = self.seed()
        self.set_answers(ready(new=False))
        line, go = threading.Event(), threading.Event()
        with self.held_agent() as (started, release, _), self.client() as client:
            worker = client.app.state.worker
            bill, first = self.create(client), self.create(client)
            busy = threading.Thread(
                target=worker.call, args=(lambda: line.set() or go.wait(60), "test")
            )
            busy.start()
            try:
                self.assertTrue(line.wait(60), "the line never took the held call")
                self.save_bill(client, r["id"], bill)  # Queued while the line is busy,
                self.save(client, first)  # then an Add whose agent judges the ledger.
            finally:
                go.set()
                busy.join(60)
            try:
                self.assertTrue(started.wait(60), "the agent never started")
                # The earlier bill committed before the agent began, not during its run.
                self.assertEqual(client.app.state.drafts.get(bill)["state"], "added")
            finally:
                release.set()
            self.wait(client, first, "added")
        self.assertTrue(self.last_change().startswith("Add "), self.last_change())

    def test_a_stale_working_draft_does_not_stop_the_line(self):
        r = self.seed()
        with self.client() as client:
            drafts = client.app.state.drafts
            with drafts.mutex:  # Left working with no run (a crash, a browser fixture).
                stale = drafts.create("Stale words")
                stale.update(state="working")
                drafts.put(stale)
            bill = self.create(client)
            self.save_bill(client, r["id"], bill)
            self.wait(client, bill, "added")
        self.assertIn("Record Willow Energy bill via dashboard", self.last_change())

    def test_a_requeued_bill_waits_for_the_running_agent_draft(self):
        from datetime import datetime, timedelta

        r = self.seed()
        self.set_answers(ready(new=False))
        with self.held_agent() as (started, release, _), self.client() as client:
            first = self.create(client)
            self.save(client, first)
            self.assertTrue(started.wait(60), "the first agent never started")
            drafts, worker = client.app.state.drafts, client.app.state.worker
            try:
                bill = self.create(client)
                self.save_bill(client, r["id"], bill)
                with drafts.mutex:  # A Retry or consent keeps its older queue place.
                    held = drafts.get(bill)
                    earlier = datetime.fromisoformat(drafts.get(first)["queued_at"])
                    held["queued_at"] = (earlier - timedelta(seconds=1)).isoformat()
                    drafts.put(held)
                worker.wake.set()
                worker.call(lambda: None, "test")
                worker.call(lambda: None, "test")
                self.assertEqual(drafts.get(bill)["state"], "queued")
            finally:
                release.set()
            self.wait(client, first, "added")
            self.wait(client, bill, "added")
        self.assertIn("Record Willow Energy bill via dashboard", self.last_change())

    def test_bill_save_retry_remove_and_no_expense(self):
        r = self.seed()
        with self.client(worker=False) as client:
            identity = self.create(client)
            before = len(entries(load(self.view)))
            body = self.save_bill(client, r["id"], identity)
            client.app.state.worker.process(client.app.state.drafts.get(identity))
            draft = client.get("/api/drafts/" + identity).json()
            self.assertEqual(draft["result"]["outcome"], "bill")
            self.assertEqual(len(entries(load(self.view))), before)
            self.assertEqual(self.rule()["date"], r["date"])
            self.assertTrue(self.rule()["bill"]["evidence"])
            for source in self.rule()["bill"]["evidence"]:
                self.assertTrue((self.ledger / source).is_file())
            count = len(records(self.view))
            replay = client.post(f"/api/drafts/{identity}/bill", json=body)
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(len(records(self.view)), count)
            message = self.last_change()
            self.assertIn("Record Willow Energy bill via dashboard", message)
            self.assertIn("Added-by: user (bill, rule " + r["id"] + ")", message)
            op = secrets.token_hex(16)
            payload = dict(action="bill-removed", rule_id=r["id"])
            operate(self.settings, op, payload)
            self.assertTrue(operate(self.settings, op, payload)["replayed"])
            self.assertIsNone(self.rule()["bill"])
            self.assertEqual(records(self.view)[-1]["rule_action"], "bill-removed")
            self.assertTrue(self.ledger_clean())
            self.assertEqual(self.calls(), [])

    def test_paying_bill_attaches_sources_clears_links_advances_and_audits(self):
        r = self.seed(bill=True)
        source = "Bills/2026-11-01/Willow-bill.txt"
        (self.ledger / source).parent.mkdir(parents=True, exist_ok=True)
        (self.ledger / source).write_text("Fictional bill evidence.")
        r["bill"]["evidence"] = [source]
        dump(self.ledger / "data/forecast.json", [r])
        self.checkpoint("Fictional filed bill")
        _, d, result = self.usual()
        entry = next(e for e in entries(self.load()) if e["id"] == result["entry_id"])
        self.assertEqual(entry["postings"][0]["amount"], "125.00")
        self.assertIn(source, entry["evidence"])
        self.assertIn(source, result["sources"])
        self.assertIsNone(self.rule()["bill"])
        self.assertEqual(self.rule()["date"], "2026-12-15")
        self.assertEqual(self.rule()["postings"][0]["amount"], "125.00")
        self.assertEqual(entry["rule"]["occurrence"], "2026-11-15")
        line = records(self.view)[-1]
        self.assertEqual(line["rule_action"], "bill-paid")
        self.assertEqual(line["text"], d["text"])
        self.assertEqual(line["bill"]["evidence"], [source])
        self.assertTrue(self.ledger_clean())

    def pay_filed_bill(self, receipt=None):
        r = self.seed(bill=True)
        bill = "Bills/2026-11-15/Willow-bill.txt"
        (self.ledger / bill).parent.mkdir(parents=True, exist_ok=True)
        (self.ledger / bill).write_text("Fictional bill evidence.")
        r["bill"]["evidence"] = [bill]
        dump(self.ledger / "data/forecast.json", [r])
        self.checkpoint("Fictional filed bill")
        drafts, draft, result = self.usual(receipt=receipt)
        self.assertIn(bill, result["sources"])
        return drafts, draft, result

    def test_a_paid_bill_is_never_read_as_its_receipt(self):
        from receipts import filed_receipts

        _, draft, result = self.pay_filed_bill("Fictional receipt.")
        receipt, bill = result["sources"]
        reading = draft["receipt_reading"]
        self.assertEqual(reading["sources"], [receipt])
        # After a date change both files have new names; later evidence is not this receipt.
        paths = {}
        for name, text in dict(
            bill="Fictional bill evidence.",
            receipt="Fictional receipt.",
            statement="Fictional bank statement.",
        ).items():
            paths[name] = f"Bills/2026-11-16/{name}.txt"
            (self.ledger / paths[name]).parent.mkdir(parents=True, exist_ok=True)
            (self.ledger / paths[name]).write_text(text)
        entry = dict(evidence=[*paths.values(), "Told by the owner"])
        self.assertEqual(
            filed_receipts(self.ledger, reading, entry), [paths["receipt"]]
        )

    def test_paying_a_bill_without_a_receipt_reads_nothing(self):
        _, draft, _ = self.pay_filed_bill()
        self.assertNotIn("receipt_reading", draft)

    def test_native_amount_check_failure_leaves_payment_form_ready_for_retry(self):
        rule = self.seed()
        with self.client(worker=False) as client:
            identity = self.create(client, upload=False)
            path = f"/api/drafts/{identity}/usual"
            body = dict(
                self.rule_card(client, rule["id"]), amount="125.00", date="2026-11-15"
            )
            before = self.bytes()
            with (
                self.assertLogs("write_commands", "WARNING") as log,
                patch(
                    "agentexpense_core.rule_effect",
                    side_effect=RuntimeError("Fictional private clinic"),
                ),
            ):
                failed = client.post(path, json=body)
                self.assertEqual(failed.status_code, 409, failed.text)
                self.assertIn("This was not saved. You can try again.", failed.text)
            self.assertIn(
                "Rust rule effect amount_check failed (RuntimeError)", log.output[0]
            )
            self.assertNotIn("Fictional private clinic", "\n".join(log.output))
            self.assertNotIn("Traceback", "\n".join(log.output))
            self.assertEqual(self.bytes(), before)
            draft = client.app.state.drafts.get(identity)
            self.assertEqual(draft["state"], "editing")
            self.assertNotIn("usual_payment", draft)
            retried = client.post(path, json=body)
            self.assertEqual(retried.status_code, 200, retried.text)
            client.app.state.worker.process(client.app.state.drafts.get(identity))
            self.assertEqual(client.app.state.drafts.get(identity)["state"], "added")

    def test_native_final_bill_plan_failure_leaves_the_draft_retryable(self):
        rule = self.seed()
        with self.client(worker=False) as client:
            worker, drafts = client.app.state.worker, client.app.state.drafts
            identity = self.create(client)
            path = f"/api/drafts/{identity}"
            body = dict(
                self.rule_card(client, rule["id"]),
                amount="125.00",
                date="2026-11-01",
                file_kinds={f["id"]: "receipt" for f in drafts.get(identity)["files"]},
            )
            queued = client.post(path + "/bill", json=body)
            self.assertEqual(queued.status_code, 200, queued.text)
            before = self.bytes()
            with (
                self.assertLogs("write_commands", "WARNING") as log,
                patch(
                    "agentexpense_core.plan_write",
                    side_effect=RuntimeError("Fictional private clinic"),
                ),
            ):
                worker.run_draft(*worker.start_draft(drafts.get(identity)))
                failed = drafts.get(identity)
                self.assertEqual(failed["state"], "failed")
                self.assertEqual(
                    failed["error"], "This was not saved. You can try again."
                )
            self.assertIn("Rust rules planning failed (RuntimeError)", log.output[0])
            self.assertNotIn("Fictional private clinic", "\n".join(log.output))
            self.assertNotIn("Traceback", "\n".join(log.output))
            self.assertEqual(self.bytes(), before)
            retried = client.post(path + "/retry")
            self.assertEqual(retried.status_code, 200, retried.text)
            worker.run_draft(*worker.start_draft(drafts.get(identity)))
            self.assertEqual(drafts.get(identity)["result"]["outcome"], "bill")
            [line] = records(self.view)
            self.assertEqual(line["rule_action"], "bill-saved")

    def test_amount_check_explicit_doubts_on_payment_and_bill(self):
        r = self.seed()
        drafts = Drafts(self.ledger)
        d = drafts.create("Willow Energy 1300")
        with self.assertRaises(AmountCheck):
            queue_usual(
                self.settings,
                drafts,
                d,
                dict(rule_id=r["id"], date="2026-11-15", amount="1300.00"),
            )
        _, d, result = self.usual(amount="1300.00", amount_anyway=True)
        self.assertTrue(records(self.view)[-1]["doubts"])
        self.assertIn(
            "Amount check:",
            self.last_change(),
        )
        body = dict(
            action="bill-saved",
            rule_id=r["id"],
            bill={
                "amount": "1.00",
                "received": "2026-12-01",
                "pay-by": None,
                "occurrence": self.rule()["date"],
                "evidence": [],
            },
            text="Willow Energy bill 1",
        )
        with self.assertRaises(AmountCheck):
            operate(self.settings, secrets.token_hex(16), body)
        operate(self.settings, secrets.token_hex(16), {**body, "amount_anyway": True})
        self.assertTrue(records(self.view)[-1]["doubts"])
        self.assertIn("amount_check", records(self.view)[-1])

    def test_bill_invalid_shapes_and_needs_amount(self):
        r = self.seed()
        before = self.bytes()
        payload = dict(
            action="bill-saved",
            rule_id=r["id"],
            bill={
                "amount": "120.00",
                "received": "2026-11-01",
                "pay-by": None,
                "occurrence": r["date"],
                "evidence": [],
            },
        )
        for change in (
            {"amount": "-1.00"},
            {"received": "2026-02-30"},
            {"occurrence": "2026-12-15"},
            {"extra": "invalid"},
        ):
            with self.assertRaises(ValueError):
                operate(
                    self.settings,
                    secrets.token_hex(16),
                    {**payload, "bill": {**payload["bill"], **change}},
                )
        drafts = Drafts(self.ledger)
        with self.assertRaisesRegex(ValueError, "Needs an amount"):
            queue_usual(
                self.settings,
                drafts,
                drafts.create("Willow Energy"),
                dict(rule_id=r["id"]),
            )
        invalid = deepcopy(r)
        invalid["postings"] += [
            posting("Expenses:Food", "1.00", "INR"),
            posting("Assets:Cash", "-1.00", "INR"),
        ]
        docs = self.load()
        docs[self.ledger / "data/forecast.json"] = [invalid]
        with self.assertRaisesRegex(ValueError, "two-posting"):
            validate(docs, self.ledger, manifest=docs[self.ledger / "ledger.json"])
        self.assertEqual(self.bytes(), before)

    def test_bill_retry_after_completion_receipt_loss_and_after_payment(self):
        r = self.seed()
        with self.client(worker=False) as client:
            identity = self.create(client, upload=False)
            body = dict(
                self.rule_card(client, r["id"]), amount="125.00", date="2026-11-01"
            )
            response = client.post(f"/api/drafts/{identity}/bill", json=body)
            self.assertEqual(response.status_code, 200, response.text)
            client.app.state.worker.process(client.app.state.drafts.get(identity))
            payment = self.create(client, upload=False)
            self.assertEqual(
                client.post(
                    f"/api/drafts/{payment}/usual",
                    json=dict(self.rule_card(client, r["id"]), date="2026-11-15"),
                ).status_code,
                200,
            )
            client.app.state.worker.process(client.app.state.drafts.get(payment))
            count = len(records(self.view))
            # A retry uses the frozen operation even though the rule has advanced.
            again = client.post(f"/api/drafts/{identity}/bill", json=body)
            self.assertEqual(again.status_code, 200, again.text)
            self.assertEqual(len(records(self.view)), count)
            self.assertIsNone(self.rule()["bill"])
            changed = client.post(
                f"/api/drafts/{identity}/bill", json={**body, "amount": "126.00"}
            )
            self.assertEqual(changed.status_code, 409)

    def test_queued_bill_saves_while_the_agent_is_paused(self):
        r = self.seed()
        with self.client() as client:
            worker = client.app.state.worker
            worker.pause.fail("usage_limit", reason="Fictional offline pause")
            identity = self.create(client, upload=False)
            body = dict(
                self.rule_card(client, r["id"]), amount="125", date="2026-11-01"
            )
            response = client.post(f"/api/drafts/{identity}/bill", json=body)
            self.assertEqual(response.status_code, 200, response.text)
            position = response.json()["queued_at"]
            done = self.wait(client, identity, "added")
            self.assertEqual(done["result"]["outcome"], "bill")
            self.assertEqual(done["queued_at"], position)
            self.assertEqual(self.calls(), [])
            self.assertTrue(self.ledger_clean())

    def test_queued_bill_requests_publication_without_a_tick(self):
        rule = self.seed()
        with self.client(worker=False) as client:
            refresh = client.app.state.data_refresh
            self.assertTrue(refresh.wait_idle())
            before = self.head()
            identity = self.create(client, upload=False)
            path = f"/api/drafts/{identity}"
            body = dict(self.rule_card(client, rule["id"]), amount="125.00")
            queued = client.post(path + "/bill", json=body)
            self.assertEqual(queued.status_code, 200, queued.text)
            with patch.object(refresh, "request", wraps=refresh.request) as request:
                worker = client.app.state.worker
                worker.process(client.app.state.drafts.get(identity))
                saved = client.get(path).json()["result"]
                revision = saved["commit_id"]
                self.assertEqual(revision, self.head())
                self.assertNotEqual(revision, before)
                request.assert_called_once_with(revision)
                self.assertEqual(
                    client.get("/api/data-status").json()["commit"], revision
                )

    def test_bill_receipt_finishes_queue_after_restart_without_a_second_write(self):
        r = self.seed()
        with self.client(worker=False) as client:
            identity = self.create(client, upload=False)
            path = f"/api/drafts/{identity}"
            body = dict(
                self.rule_card(client, r["id"]), amount="1.00", date="2026-11-01"
            )
            stale = client.post(path + "/bill", json={**body, "version": "old"})
            self.assertEqual(stale.status_code, 409, stale.text)
            self.assertIn("rule changed", stale.json()["detail"])
            refused = client.post(path + "/bill", json=body)
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertEqual(refused.json()["detail"]["kind"], "amount_check")
            accepted_body = {**body, "amount_anyway": True}
            accepted = client.post(path + "/bill", json=accepted_body)
            self.assertEqual(accepted.status_code, 200, accepted.text)
            worker = client.app.state.worker
            with (
                patch.object(Drafts, "completed", side_effect=SystemExit),
                self.assertRaises(SystemExit),
            ):
                worker.process(client.app.state.drafts.get(identity))
            self.assertEqual(client.get(path).json()["state"], "queued")
            revision = self.head()
            audit = records(self.view)
            self.assertEqual(len(audit), 1)
            self.assertTrue(audit[0]["doubts"])
        with self.client(worker=False) as client:
            saved = client.get(path).json()
            self.assertEqual(saved["state"], "added")
            self.assertEqual(saved["result"]["outcome"], "bill")
            self.assertEqual(saved["result"]["commit_id"], revision)
            replay = client.post(path + "/bill", json=accepted_body)
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(replay.json()["result"], saved["result"])
            self.assertEqual(self.head(), revision)
            self.assertEqual(records(self.view), audit)

    def test_plain_addition_links_varying_rule_and_recomputes_without_usual_path(self):
        r = self.seed()
        from rules_service import wire_proposal

        drafts = Drafts(self.ledger)
        draft = drafts.create("Paid Willow Energy 120")
        drafts.save_time(draft)
        answer, _ = wire_proposal(
            r,
            "2026-11-15",
            [],
            self.ledger,
            {"amount": "120.00"},
            accounts=self.load()[self.ledger / "data/accounts.json"]["accounts"],
        )
        draft["proposal"] = answer
        result = self.save_add(drafts, draft, answer)
        self.assertEqual(result["rule"]["id"], r["id"])
        self.assertEqual(self.rule()["postings"][0]["amount"], "120.00")

    def test_a_payment_sharing_only_the_accounts_name_is_not_linked(self):
        r = self.seed()
        r["description"] = "Willow Energy — Cash"
        dump(self.ledger / "data/forecast.json", [r])
        self.checkpoint("The rule names the account that pays it")
        from rules_service import wire_proposal

        drafts = Drafts(self.ledger)
        draft = drafts.create("Paid Corner shop 120")
        drafts.save_time(draft)
        answer, _ = wire_proposal(
            dict(r, description="Corner shop — Cash"),
            "2026-11-15",
            [],
            self.ledger,
            {"amount": "120.00"},
            accounts=self.load()[self.ledger / "data/accounts.json"]["accounts"],
        )
        draft["proposal"] = answer
        result = self.save_add(drafts, draft, answer)
        self.assertIsNone(result.get("rule"))
        self.assertEqual(self.rule(), r)

    def test_bill_payment_consumes_only_its_occurrence_when_early_or_late(self):
        for day in ("2026-10-10", "2026-12-20"):
            with self.subTest(payment_date=day):
                self.fresh_ledger()
                self.seed(bill=True)
                _, draft, result = self.usual(date=day)
                self.assertEqual(result["rule"]["occurrence"], "2026-11-15")
                self.assertEqual(self.rule()["date"], "2026-12-15")
                self.assertIsNone(self.rule()["bill"])
                from corrections import open_form, apply

                drafts = Drafts(self.ledger)
                form = open_form(self.settings, drafts, result["entry_id"])
                proposal = deepcopy(form["hand_form"])
                proposal["entry"]["postings"][0]["amount"] = "130.00"
                proposal["entry"]["postings"][1]["amount"] = "-130.00"
                apply(
                    self.settings,
                    result["entry_id"],
                    secrets.token_hex(16),
                    dict(version=form["correction"]["version"], proposal=proposal),
                )
                entry = next(
                    e for e in entries(self.load()) if e["id"] == result["entry_id"]
                )
                self.assertEqual(entry["rule"]["occurrence"], "2026-11-15")
                self.assertEqual(self.rule()["date"], "2026-12-15")
                self.assertTrue(self.ledger_clean())

    def test_bill_and_typed_varying_amount_keep_every_decimal_place(self):
        r = self.seed()
        bill = {
            "amount": "125.005",
            "received": "2026-11-01",
            "pay-by": None,
            "occurrence": r["date"],
            "evidence": [],
        }
        operate(
            self.settings,
            secrets.token_hex(16),
            dict(action="bill-saved", rule_id=r["id"], bill=bill),
        )
        _, draft, result = self.usual()
        entry = next(e for e in entries(self.load()) if e["id"] == result["entry_id"])
        self.assertEqual(entry["postings"][0]["amount"], "125.005")
        self.assertEqual(entry["postings"][1]["amount"], "-125.005")
        self.assertEqual(self.rule()["postings"][0]["amount"], "125.005")
        _, draft, result = self.usual(date="2026-12-15", amount="130.005")
        entry = next(e for e in entries(self.load()) if e["id"] == result["entry_id"])
        self.assertEqual(entry["postings"][0]["amount"], "130.005")
