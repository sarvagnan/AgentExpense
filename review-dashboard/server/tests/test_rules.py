"""Real checked recurring writes in disposable ledgers; all agents are offline fakes."""

from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import threading
from unittest.mock import patch

from fastapi.testclient import TestClient
from app import create_app
from persona_guard import persona_sensitive
from support import (
    Fixture,
    ready,
    entry as store_entry,
    posting,
    rule as store_rule,
    format2_only,
)
from store import dump, entries, load, read_json
from audit import append, event, records
from drafts import Drafts
from ledger_lock import ledger_lock
from rules_service import digest, queue_usual, snapshot
from support import operate
from transactions import Transaction, clean
from time import monotonic, sleep
from contextlib import nullcontext


def payment_rule(day="2026-10-15", amount="100.00", life="active"):
    return store_rule(
        "f000000000000001",
        day,
        "Willow club",
        [posting("Expenses:Food", amount), posting("Assets:Cash", "-" + amount)],
        lifecycle=life,
        origin={"kind": "owner", "words": None, "entry-ids": [], "came-back": False},
    )


def as_entry(template, **changes):
    """A payment entry with the rule's description and postings."""
    return store_entry(
        template["id"],
        template["date"],
        template["description"],
        deepcopy(template["postings"]),
        **changes,
    )


class RuleTests(Fixture):
    def seed(self, rule=None, actual=None):
        if rule is not False:
            dump(self.ledger / "data/forecast.json", [rule or payment_rule()])
        if actual is not None:
            dump(self.ledger / "data/expenses/2026.json", actual)
        self.checkpoint("Fictional rules baseline")

    def op(self, action, **kw):
        return operate(self.settings, secrets.token_hex(16), dict(action=action, **kw))

    def add_direct(self, text="Willow club", **body):
        drafts = Drafts(self.ledger)
        draft = drafts.create(text)
        day = body.pop("date", "2026-11-15")
        queue_usual(
            self.settings,
            drafts,
            draft,
            dict(rule_id="f000000000000001", date=day, **body),
        )
        with ledger_lock(self.ledger) as fd:
            result = Transaction(self.settings, drafts, draft).apply(
                draft["proposal"], fd
            )
        drafts.completed(draft, result)
        return drafts, draft, result

    def test_usual_verified_atomic_advance_audit_retry(self):
        self.seed()
        before = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        drafts, draft, result = self.add_direct(date="2026-11-10")
        self.assertNotEqual(result["commit_id"], before)
        self.assertTrue(clean(self.ledger))
        documents = load(self.ledger)
        entry = entries(documents)[0]
        rule = documents[self.ledger / "data/forecast.json"][0]
        self.assertEqual(entry["rule"], dict(id=rule["id"], occurrence="2026-11-15"))
        self.assertEqual(rule["date"], "2026-12-15")
        self.assertEqual(entry["date"], "2026-11-10")
        line = records(self.ledger)[-1]
        self.assertEqual(len(line["rule_changes"]), 1)
        self.assertTrue(line["usual_payment"])
        self.assertEqual(line["entry_id"], entry["id"])
        self.assertIn(
            "Added-by: user (usual payment, rule " + rule["id"] + ")",
            self.jj("log", "-r", "@-", "--no-graph", "-T", "description"),
        )
        queued_at = draft["queued_at"]
        queue_usual(
            self.settings, drafts, draft, dict(rule_id=rule["id"], date="2026-11-10")
        )
        self.assertEqual(draft["queued_at"], queued_at)
        with self.assertRaisesRegex(ValueError, "different usual"):
            queue_usual(
                self.settings,
                drafts,
                draft,
                dict(rule_id=rule["id"], date="2026-11-16"),
            )

    def test_early_usual_payment_uses_the_next_occurrence_across_cadences(self):
        for case, previous, due, paid, next_due, every, interval in (
            (
                "same month",
                "2026-10-17",
                "2026-11-17",
                "2026-11-09",
                "2026-12-17",
                "month",
                1,
            ),
            (
                "prior month",
                "2026-10-02",
                "2026-11-02",
                "2026-10-27",
                "2026-12-02",
                "month",
                1,
            ),
            (
                "within three days",
                "2026-10-02",
                "2026-11-02",
                "2026-10-30",
                "2026-12-02",
                "month",
                1,
            ),
            ("yearly", None, "2026-11-17", "2026-09-23", "2027-11-17", "year", 1),
            (
                "two months",
                "2026-10-17",
                "2026-12-17",
                "2026-11-28",
                "2027-02-17",
                "month",
                2,
            ),
        ):
            with self.subTest(case=case):
                rule = payment_rule(day=due)
                rule["schedule"].update(every=every, interval=interval)
                history = (
                    [
                        as_entry(
                            rule,
                            id="1" * 16,
                            date=previous,
                            rule=dict(id=rule["id"], occurrence=previous),
                        )
                    ]
                    if previous
                    else []
                )
                self.seed(rule, history)
                _, _, result = self.add_direct(date=paid)
                self.assertEqual(result["rule"]["occurrence"], due)
                self.assertEqual(result["next_due"], next_due)
                self.assertEqual(
                    snapshot(self.settings)["rules"][0]["next_due"], next_due
                )

    def test_early_hand_payment_removes_the_paid_occurrence_from_forecast(self):
        rule = payment_rule(day="2026-11-02")
        self.seed(
            rule,
            [
                as_entry(
                    rule,
                    id="1" * 16,
                    date="2026-10-02",
                    rule=dict(id=rule["id"], occurrence="2026-10-02"),
                )
            ],
        )
        drafts = Drafts(self.ledger)
        draft = drafts.create("Willow club")
        drafts.save_time(draft)
        proposal = ready(new=False)
        proposal["attachment-names"] = []
        proposal["entry"].update(date="2026-10-27", description="Willow club")
        draft.update(
            proposal=proposal,
            finished_by=dict(actor="user", reason="agent unavailable"),
        )
        drafts.put(draft)
        with ledger_lock(self.ledger) as fd:
            result = Transaction(self.settings, drafts, draft).apply(proposal, fd)
        self.assertEqual(result["rule"]["occurrence"], "2026-11-02")
        self.assertEqual(result["next_due"], "2026-12-02")
        subprocess.run(
            [
                "node",
                str(
                    self.application
                    / "review-dashboard/scripts/build-dashboard-data.mjs"
                ),
            ],
            env={
                **os.environ,
                "LEDGER_DIR": str(self.ledger),
                "DASHBOARD_TODAY": "2026-11-01",
            },
            check=True,
            capture_output=True,
            text=True,
        )
        forecast = read_json(self.settings.dashboard_data / "app/data/dashboard.json")[
            "forecast"
        ]
        self.assertEqual(
            [
                item["date"]
                for item in forecast["items"]
                if item["description"] == rule["description"]
            ][:2],
            ["2026-12-02", "2027-01-02"],
        )
        with self.assertRaisesRegex(ValueError, "already has"):
            self.add_direct(date="2026-10-27")

    def test_late_previous_payment_keeps_the_next_occurrence_due(self):
        for due, paid, previous in (
            ("2026-11-17", "2026-10-25", "2026-10-17"),
            ("2026-11-29", "2026-11-03", "2026-10-29"),
        ):
            with self.subTest(paid=paid):
                self.seed(payment_rule(day=due), [])
                _, _, result = self.add_direct(date=paid)
                self.assertEqual(result["rule"]["occurrence"], previous)
                self.assertEqual(result["next_due"], due)

    def test_stale_rule_advances_past_a_new_payment_without_backfill(self):
        self.seed(payment_rule(day="2026-07-17"), [])
        _, _, result = self.add_direct(date="2026-11-09")
        self.assertEqual(result["rule"]["occurrence"], "2026-11-17")
        self.assertEqual(result["next_due"], "2026-12-17")
        self.assertEqual(len(entries(load(self.ledger))), 1)

    def test_another_usual_payment_keeps_an_outstanding_occurrence_due(self):
        rule = payment_rule(day="2026-11-17")
        self.seed(
            rule,
            [
                as_entry(
                    rule,
                    id="1" * 16,
                    date="2026-11-09",
                    rule=dict(id=rule["id"], occurrence=rule["date"]),
                )
            ],
        )
        _, _, result = self.add_direct(date="2026-11-10", another_anyway=True)
        self.assertEqual(result["rule"]["occurrence"], rule["date"])
        self.assertEqual(result["next_due"], rule["date"])
        self.assertEqual(result["rule_changes"], [])

    def test_amount_this_payment_or_update_rule_and_duplicate_override(self):
        for update in (False, True):
            with self.subTest(update=update):
                self.seed()
                _, _, result = self.add_direct(amount="125", update_rule=update)
                self.assertEqual(
                    entries(load(self.ledger))[-1]["postings"][0]["amount"], "125.00"
                )
                rule = read_json(self.ledger / "data/forecast.json")[0]
                self.assertEqual(
                    rule["postings"][0]["amount"], "125.00" if update else "100.00"
                )
                drafts = Drafts(self.ledger)
                draft = drafts.create("Willow another")
                with self.assertRaisesRegex(ValueError, "already has"):
                    queue_usual(
                        self.settings,
                        drafts,
                        draft,
                        dict(rule_id=rule["id"], date="2026-11-20"),
                    )
                queue_usual(
                    self.settings,
                    drafts,
                    draft,
                    dict(rule_id=rule["id"], date="2026-11-20", another_anyway=True),
                )
                with ledger_lock(self.ledger) as fd:
                    Transaction(self.settings, drafts, draft).apply(
                        draft["proposal"], fd
                    )
                self.assertTrue(
                    records(self.ledger)[-1]["usual_payment"]["another_anyway"]
                )
                # Reset only this disposable fixture between the two variants.
                dump(self.ledger / "data/expenses/2026.json", [])
                self.checkpoint("Reset disposable payment examples")

    def test_usual_payment_updates_the_future_day(self):
        for varies, interval, amount, update, expected_amount, expected_due in (
            (False, 1, None, True, "100.00", "2026-12-25"),
            (False, 1, "125", True, "125.00", "2026-12-25"),
            (False, 1, "125", False, "100.00", "2026-12-15"),
            (True, 1, "125", True, "125.00", "2026-12-25"),
            (False, 3, None, True, "100.00", "2027-02-25"),
        ):
            with self.subTest(
                varies=varies, interval=interval, amount=amount, update=update
            ):
                rule = payment_rule(day="2026-11-15")
                rule["schedule"]["interval"] = interval
                if varies:
                    rule["amount"] = "varies"
                self.seed(rule, [])
                _, _, result = self.add_direct(
                    date="2026-11-25",
                    update_rule=update,
                    **({"amount": amount} if amount else {}),
                )
                self.assertEqual(result["rule"]["occurrence"], "2026-11-15")
                self.assertEqual(result["next_due"], expected_due)
                line = records(self.ledger)[-1]
                self.assertEqual(line["usual_payment"]["update_rule"], update)
                self.assertEqual(
                    line["rule_changes"][0]["after"]["postings"][0]["amount"],
                    expected_amount,
                )

    def test_reanchored_payment_can_be_deleted_and_restored(self):
        from retention_service import Retention
        from replacements import entry_hash

        for bill in (False, True):
            with self.subTest(bill=bill):
                rule = payment_rule(day="2026-11-15")
                if bill:
                    rule.update(
                        amount="varies",
                        bill={
                            "amount": "100.00",
                            "received": "2026-11-01",
                            "pay-by": None,
                            "occurrence": rule["date"],
                            "evidence": [],
                        },
                    )
                self.seed(rule, [])
                drafts, _, result = self.add_direct(date="2026-11-25", update_rule=True)
                after = read_json(self.ledger / "data/forecast.json")[0]
                self.assertEqual(after["date"], "2026-12-25")
                service = Retention(self.settings, drafts)
                entry = next(
                    e
                    for e in entries(load(self.ledger))
                    if e["id"] == result["entry_id"]
                )
                removed = service.operate(
                    secrets.token_hex(16),
                    dict(
                        action="delete", entry_id=entry["id"], version=entry_hash(entry)
                    ),
                )
                reopened = read_json(self.ledger / "data/forecast.json")[0]
                self.assertEqual(
                    reopened["date"], "2026-11-15" if bill else "2026-11-25"
                )
                self.assertEqual(reopened["bill"], rule["bill"])
                service.operate(
                    secrets.token_hex(16),
                    dict(action="restore", item_id=removed["item_id"]),
                )
                self.assertEqual(
                    read_json(self.ledger / "data/forecast.json")[0], after
                )
                self.assertEqual(
                    next(
                        e for e in entries(load(self.ledger)) if e["id"] == entry["id"]
                    ),
                    entry,
                )

    def agent_payment(self, client, day, amount):
        answer = ready(new=False)
        answer["attachment-names"] = []
        answer["entry"].update(date=day, description="Willow club")
        for posting, value in zip(answer["entry"]["postings"], (amount, "-" + amount)):
            posting["amount"] = value
        self.set_answers(answer)
        identity = self.create(client, "Willow club", upload=False)
        self.save(client, identity)
        draft = self.wait_condition(
            client, identity, lambda d: d["state"] in ("question", "added", "failed")
        )
        self.assertNotEqual(draft["state"], "failed", draft.get("error"))
        return identity, draft

    @format2_only("format2-reseed")
    def test_agent_link_waits_for_the_rule_choice(self):
        for choice, expected_amount, expected_due in (
            ("This payment only", "100.00", "2026-12-15"),
            ("Update the rule too", "125.00", "2026-12-25"),
        ):
            with self.subTest(choice=choice):
                self.seed(payment_rule(day="2026-11-15"), [])
                with self.client() as client:
                    identity, draft = self.agent_payment(client, "2026-11-25", "125.00")
                    self.assertEqual(draft["state"], "question")
                    self.assertIsNotNone(draft["proposal"])
                    self.assertEqual(list(entries(load(self.ledger))), [])
                    question = draft["questions"][-1]["question"]
                    for value in ("100.00", "125.00", "2026-11-15", "2026-11-25"):
                        self.assertIn(value, question)
                    path = f"/api/drafts/{identity}/answer"
                    body = dict(answer=choice, rule_choice=draft["rule_question"]["id"])
                    applying, release = threading.Event(), threading.Event()
                    original_apply = Transaction.apply

                    def hold_apply(transaction, *args, **kwargs):
                        applying.set()
                        self.assertTrue(release.wait(30), "Release the checked save")
                        return original_apply(transaction, *args, **kwargs)

                    with patch.object(Transaction, "apply", hold_apply):
                        try:
                            response = client.post(path, json=body)
                            self.assertEqual(response.status_code, 200, response.text)
                            self.assertTrue(
                                applying.wait(30),
                                "The checked save should reach the hold",
                            )
                            replay = client.post(path, json=body)
                            self.assertEqual(replay.status_code, 200, replay.text)
                            self.assertEqual(replay.json()["state"], "working")
                        finally:
                            release.set()
                        result = self.wait(client, identity, "added")
                    self.assertEqual(client.post(path, json=body).status_code, 200)
                    self.assertEqual(len(self.calls()), 1)
                    self.assertEqual(len(list(entries(load(self.ledger)))), 1)
                    lines = [
                        line
                        for line in records(self.ledger)
                        if line.get("draft_id") == identity
                    ]
                    self.assertEqual(len(lines), 1)
                    self.assertEqual(lines[0]["questions"][-1]["answer"], choice)
                    self.assertEqual(
                        lines[0]["rule_changes"][0]["after"]["postings"][0]["amount"],
                        expected_amount,
                    )
                    self.assertEqual(result["result"]["next_due"], expected_due)

    def test_agent_rule_question_excludes_grace_dates_and_varying_amounts(self):
        for varies, date, amount in (
            (False, "2026-11-10", "100.00"),
            (False, "2026-11-18", "100.00"),
            (True, "2026-11-15", "125.00"),
            (True, "2026-11-25", "125.00"),
        ):
            with self.subTest(varies=varies, date=date):
                rule = payment_rule(day="2026-11-15")
                if varies:
                    rule["amount"] = "varies"
                self.seed(rule, [])
                with self.client() as client:
                    _, draft = self.agent_payment(client, date, amount)
                    if date.endswith("-25"):
                        self.assertEqual(draft["state"], "question")
                        self.assertIn(date, draft["questions"][-1]["question"])
                        self.assertNotIn("125.00", draft["questions"][-1]["question"])
                    else:
                        self.assertEqual(draft["state"], "added")
                        self.assertEqual(draft["questions"], [])

    def test_stale_agent_rule_answer_prompts_again_before_saving(self):
        rule = payment_rule(day="2026-11-15")
        self.seed(rule, [])
        with self.client() as client:
            identity, draft = self.agent_payment(client, "2026-11-25", "125.00")
            stale = draft["rule_question"]["id"]
            self.op("edited", rule_id=rule["id"], rule={"date": "2026-11-17"})
            path = f"/api/drafts/{identity}/answer"
            body = dict(answer="Update the rule too", rule_choice=stale)
            self.assertEqual(client.post(path, json=body).status_code, 200)
            current = self.wait_condition(
                client, identity, lambda d: d["rule_question"]["id"] != stale
            )
            self.assertEqual(current["state"], "question")
            self.assertIn("2026-11-17", current["questions"][-1]["question"])
            self.assertEqual(client.post(path, json=body).status_code, 409)
            self.assertEqual(list(entries(load(self.view))), [])
            body.update(
                answer="This payment only", rule_choice=current["rule_question"]["id"]
            )
            self.assertEqual(client.post(path, json=body).status_code, 200)
            added = self.wait(client, identity, "added")
            self.assertEqual(added["result"]["next_due"], "2026-12-17")
            self.assertEqual(len(self.calls()), 1)

    def test_foreign_planned_cost_note_and_missing_payer_remember(self):
        r = payment_rule()
        r["postings"][0].update(
            amount="10.00",
            commodity="USD",
            cost=dict(amount="100.00", commodity="INR", per="total"),
        )
        self.seed(r)
        _, _, result = self.add_direct()
        e = entries(load(self.ledger))[0]
        self.assertEqual(e["postings"][0]["cost"], r["postings"][0]["cost"])
        self.assertIn("statement reconciliation will correct", e["notes"][-1])
        self.assertTrue(records(self.ledger)[-1]["usual_payment"]["estimated"])
        self.assertTrue(result["usual_payment"]["estimated"])
        declarations = read_json(self.ledger / "data/accounts.json")
        declarations["accounts"]["Equity:Unassigned"] = {}
        dump(self.ledger / "data/accounts.json", declarations)
        r = payment_rule(day="2026-12-15")
        r["postings"][-1]["account"] = "Equity:Unassigned"
        dump(self.ledger / "data/forecast.json", [r])
        self.checkpoint("Unassigned payment fixture")
        drafts = Drafts(self.ledger)
        draft = drafts.create("Willow")
        with self.assertRaisesRegex(ValueError, "paying account"):
            queue_usual(
                self.settings, drafts, draft, dict(rule_id=r["id"], date="2026-12-15")
            )
        queue_usual(
            self.settings,
            drafts,
            draft,
            dict(
                rule_id=r["id"],
                date="2026-12-15",
                account="Assets:Cash",
                amount="120",
                update_rule=True,
                remember_account=False,
            ),
        )
        with ledger_lock(self.ledger) as fd:
            Transaction(self.settings, drafts, draft).apply(draft["proposal"], fd)
        self.assertEqual(
            read_json(self.ledger / "data/forecast.json")[0]["postings"][-1]["account"],
            "Equity:Unassigned",
        )
        draft = drafts.create("Willow next")
        queue_usual(
            self.settings,
            drafts,
            draft,
            dict(
                rule_id=r["id"],
                date="2027-01-15",
                account="Assets:Cash",
                remember_account=True,
            ),
        )
        with ledger_lock(self.ledger) as fd:
            Transaction(self.settings, drafts, draft).apply(draft["proposal"], fd)
        self.assertEqual(
            read_json(self.ledger / "data/forecast.json")[0]["postings"][-1]["account"],
            "Assets:Cash",
        )

    def test_automatic_words_hand_add_and_dont_make_rule_preserves_entry(self):
        self.seed(False)
        draft = Drafts(self.ledger).create("Willow annual membership")
        drafts = Drafts(self.ledger)
        drafts.save_time(draft)
        proposal = ready(new=False)
        proposal["attachment-names"] = []
        proposal["entry"]["description"] = "Willow club"
        draft.update(
            proposal=proposal,
            finished_by=dict(actor="user", reason="agent unavailable"),
        )
        drafts.put(draft)
        with ledger_lock(self.ledger) as fd:
            result = Transaction(self.settings, drafts, draft).apply(proposal, fd)
        rule = read_json(self.ledger / "data/forecast.json")[0]
        self.assertEqual(rule["schedule"]["every"], "year")
        self.assertEqual(rule["origin"]["kind"], "subscription-words")
        self.assertEqual(len(result["made_rules"]), 1)
        entry = deepcopy(entries(load(self.ledger))[0])
        self.op("removed", rule_id=rule["id"])
        self.assertEqual(entries(load(self.ledger))[0], entry)
        removed = read_json(self.ledger / "data/forecast.json")[0]
        self.assertEqual(removed["removal"]["entry-ids"], [entry["id"]])
        self.assertEqual(removed["lifecycle"], "removed")
        self.assertEqual(self.op("backfill")["changed"], 0)

    @format2_only("format2-reseed")
    def test_printed_billing_period_drives_the_saved_rule(self):
        answer = ready(new=False)
        answer["entry"].update(date="2026-10-15", description="Willow subscription")
        answer["billing-period"] = "year"
        for words in ("Willow 100", "Willow monthly subscription"):
            with self.subTest(words=words):
                dump(self.ledger / "data/forecast.json", [])
                self.seed(False, [])
                self.set_answers(answer)
                with self.client() as client:
                    identity = self.create(client, words)
                    self.save(client, identity)
                    draft = self.wait(client, identity, "added")
                    self.assertEqual(len(draft["result"]["made_rules"]), 1)
                    rule = read_json(self.ledger / "data/forecast.json")[0]
                    self.assertEqual(rule["schedule"]["every"], "year")
                    self.assertEqual(rule["date"], "2027-10-15")

    def test_backdated_addition_then_delete_does_not_block_later_saves(self):
        self.seed(False)
        drafts = Drafts(self.ledger)

        def add(day, text):
            draft = drafts.create(text)
            drafts.save_time(draft)
            proposal = ready(new=False)
            proposal["attachment-names"] = []
            proposal["entry"].update(date=day, description="Willow club")
            draft.update(
                proposal=proposal,
                finished_by=dict(actor="user", reason="agent unavailable"),
            )
            drafts.put(draft)
            with ledger_lock(self.ledger) as fd:
                result = Transaction(self.settings, drafts, draft).apply(proposal, fd)
            drafts.completed(draft, result)
            return records(self.ledger)[-1]

        add("2026-09-15", "Willow club monthly membership")
        latest = records(self.ledger)[-1]
        self.assertTrue(latest["rule_changes"])
        from retention_service import Retention
        from replacements import entry_hash

        service = Retention(self.settings, drafts)
        entry = entries(load(self.ledger))[0]
        service.operate(
            secrets.token_hex(16),
            dict(action="delete", entry_id=entry["id"], version=entry_hash(entry)),
        )
        add("2026-10-15", "Willow club later payment")
        self.op("kept", rule_id=read_json(self.ledger / "data/forecast.json")[0]["id"])
        self.assertTrue(clean(self.ledger))
        self.assertEqual(len(records(self.ledger)), 4)

    @format2_only("format2-transaction")
    def test_agent_and_hand_additions_link_and_advance_and_paused_offer(self):
        r = payment_rule(day="2026-10-01")
        r["description"] = "Cafe"
        self.seed(r)
        with self.client() as client:
            proposal = ready(new=False)
            proposal["attachment-names"] = []
            proposal["entry"]["date"] = "2026-10-04"
            self.set_answers(proposal)
            identity = self.create(client, upload=False)
            self.save(client, identity)
            result = self.wait(client, identity, "added")["result"]
            self.assertEqual(result["rule"]["id"], r["id"])
            self.assertEqual(result["next_due"], "2026-11-01")
            self.assertEqual(len(self.calls()), 1)
        self.op("paused", rule_id=r["id"])
        drafts = Drafts(self.ledger)
        draft = drafts.create("Cafe")
        drafts.save_time(draft)
        proposal = ready(new=False)
        proposal["attachment-names"] = []
        proposal["entry"]["date"] = "2026-11-05"
        draft.update(
            proposal=proposal, finished_by=dict(actor="user", reason="paused agent")
        )
        with ledger_lock(self.ledger) as fd:
            result = Transaction(self.settings, drafts, draft).apply(proposal, fd)
        self.assertEqual(result["resume_rules"][0]["id"], r["id"])
        self.assertEqual(
            read_json(self.ledger / "data/forecast.json")[0]["lifecycle"], "paused"
        )
        line = records(self.ledger)[-1]
        self.assertEqual(line["rule_changes"], [])
        self.assertEqual(
            read_json(self.ledger / "data/forecast.json")[0]["lifecycle"], "paused"
        )

    def test_each_operation_idempotency_and_changed_payload_and_version(self):
        self.seed()
        self.activate_format3()
        identity = "f000000000000001"
        for action in (
            "paused",
            "resumed",
            "ended",
            "restored",
            "removed",
            "restored",
            "edited",
            "kept",
        ):
            body = dict(action=action, rule_id=identity)
            if action == "edited":
                body["rule"] = {"description": "Willow club revised"}
            op_id = secrets.token_hex(16)
            result = operate(self.settings, op_id, body)
            self.assertEqual(result["action"], action)
            self.assertTrue(operate(self.settings, op_id, body)["replayed"])
            self.assertEqual(records(self.view)[-1]["rule_action"], action)
            with self.assertRaisesRegex(ValueError, "different payload"):
                operate(self.settings, op_id, {**body, "entry_id": "1" * 16})
        with self.assertRaisesRegex(ValueError, "changed"):
            self.op("paused", rule_id=identity, version="old")

    def test_owner_kept_settles_rule_review(self):
        self.seed()
        identity = "f000000000000001"
        with ledger_lock(self.ledger):
            append(
                self.ledger,
                event(
                    "rule-review",
                    rule_id=identity,
                    rule_verdict="propose-removal",
                    reason="No longer needed",
                    reviewer="Offline reviewer",
                ),
            )
        self.checkpoint("Fictional review proposal")
        self.assertIsNotNone(snapshot(self.settings)["rules"][0]["review"])
        self.op("kept", rule_id=identity)
        self.assertIsNone(snapshot(self.settings)["rules"][0]["review"])
        copy = payment_rule()
        copy["id"] = "f000000000000002"
        self.op("made", rule=copy)
        self.assertEqual(len(read_json(self.ledger / "data/forecast.json")), 2)

    def test_backfill_catch_up_noop(self):
        a = as_entry(payment_rule(), id="0000000000000001", date="2026-09-15")
        b = {**deepcopy(a), "id": "0000000000000002", "date": "2026-10-15"}
        self.seed(False, [a, b])
        clock = lambda: datetime(2026, 11, 1, tzinfo=timezone.utc)
        made = operate(
            self.settings, secrets.token_hex(16), {"action": "backfill"}, clock=clock
        )
        self.assertEqual(made["changed"], 1)
        r = read_json(self.ledger / "data/forecast.json")[0]
        self.assertEqual(r["origin"]["kind"], "history-pass")
        before = self.bytes()
        self.assertEqual(
            operate(
                self.settings,
                secrets.token_hex(16),
                {"action": "backfill"},
                clock=clock,
            )["changed"],
            0,
        )
        self.assertEqual(self.bytes(), before)
        no_op = secrets.token_hex(16)
        self.assertEqual(
            operate(self.settings, no_op, {"action": "backfill"}, clock=clock)[
                "changed"
            ],
            0,
        )
        self.assertTrue(
            operate(self.settings, no_op, {"action": "backfill"}, clock=clock)[
                "replayed"
            ]
        )
        with self.assertRaisesRegex(ValueError, "different payload"):
            operate(self.settings, no_op, {"action": "catch-up"}, clock=clock)
        r["date"] = r["schedule"]["from"] = "2026-09-15"
        dump(self.ledger / "data/forecast.json", [r])
        self.checkpoint("Fictional stale rule")
        self.assertEqual(
            snapshot(self.settings, clock)["rules"][0]["rule_status"], "stale"
        )
        caught = self.op("catch-up")
        self.assertEqual(caught["changed"], 1)
        self.assertEqual(
            read_json(self.ledger / "data/forecast.json")[0]["date"], "2026-11-15"
        )
        self.assertEqual(self.op("catch-up")["changed"], 0)

    def test_http_rule_save_and_native_replay_request_publication_without_a_tick(self):
        from support import FORMAT3

        if not FORMAT3:
            self.skipTest("requires format 3 publication")
        self.seed()
        path = "/api/rules/operations/" + secrets.token_hex(16)
        with self.client(worker=False) as client:
            version = self.rule_card(client, "f000000000000001")["version"]
            body = dict(action="paused", rule_id="f000000000000001", version=version)
            refresh = client.app.state.data_refresh
            self.assertTrue(refresh.wait_idle())
            before = self.head()
            with patch.object(refresh, "request", wraps=refresh.request) as request:
                saved = client.post(path, json=body)
                self.assertEqual(saved.status_code, 200, saved.text)
                revision = saved.json()["commit_id"]
                self.assertEqual(revision, self.head())
                self.assertNotEqual(revision, before)
                request.assert_called_once_with(revision)
                self.assertEqual(
                    client.get("/api/data-status").json()["commit"], revision
                )
                request.reset_mock()
                replay = client.post(path, json=body)
                self.assertEqual(replay.status_code, 200, replay.text)
                self.assertTrue(replay.json()["replayed"])
                self.assertEqual(replay.json()["commit_id"], revision)
                request.assert_called_once_with(revision)

    def test_existing_rule_actions_require_the_version_the_owner_saw(self):
        self.seed()
        rule_id = "f000000000000001"
        forms = dict(edited=dict(rule=dict(date="2026-12-15")))
        with self.client(worker=False) as client:
            version = self.rule_card(client, rule_id)["version"]

            def post(action, **body):
                return client.post(
                    "/api/rules/operations/" + secrets.token_hex(16),
                    json=dict(
                        action=action, rule_id=rule_id, **forms.get(action, {}), **body
                    ),
                )

            before, audit = self.head(), len(records(self.view))
            for action in (
                "edited",
                "paused",
                "resumed",
                "ended",
                "restored",
                "removed",
                "kept",
                "catch-up",
                "bill-saved",
                "bill-removed",
            ):
                with self.subTest(action=action):
                    missing = post(action)
                    self.assertEqual(missing.status_code, 409, missing.text)
                    self.assertEqual(
                        missing.json()["detail"],
                        "The rule version is missing; reload it",
                    )
            # The Add receipt's actions with a version the owner no longer sees.
            for action in ("edited", "resumed", "removed", "kept", "bill-removed"):
                with self.subTest(stale=action):
                    stale = post(action, version="0" * 64)
                    self.assertEqual(stale.status_code, 409, stale.text)
                    self.assertEqual(
                        stale.json()["detail"], "The rule changed; reload it"
                    )
            self.assertEqual((self.head(), len(records(self.view))), (before, audit))
            saved = post("paused", version=version)
            self.assertEqual(saved.status_code, 200, saved.text)

    def test_catch_up_no_op_replays_after_the_rule_becomes_stale(self):
        current = payment_rule(day="2026-11-15")
        self.seed(
            current, [as_entry(current, id="0000000000000001", date="2026-10-15")]
        )
        operation = secrets.token_hex(16)
        body = dict(action="catch-up", rule_id=current["id"])
        with self.client(worker=False):
            before = self.head()
            original = operate(self.settings, operation, body)
            self.assertEqual(original, dict(changed=0, changes=[]))
            self.assertEqual(self.head(), before)
        with self.client(worker=False):
            self.op("edited", rule_id=current["id"], rule=dict(date="2026-10-15"))
            independent = self.head()
            self.assertEqual(
                operate(self.settings, operation, body), {**original, "replayed": True}
            )
            self.assertEqual(self.head(), independent)
            with self.assertRaisesRegex(ValueError, "different payload"):
                operate(self.settings, operation, {"action": "backfill"})
            self.assertEqual(self.op("catch-up", rule_id=current["id"])["changed"], 1)

    def test_rule_apply_checks_refuse_without_changing_the_ledger(self):
        from rules_commands import core_enabled
        from rules_service import RuleRecords

        self.seed()
        with self.client(worker=False) as client:
            version = self.rule_card(client, "f000000000000001")["version"]
            before = self.head(), self.bytes()
            validator = (
                "store.validate"
                if self.format3_files is not None
                else "rules_commands.validate"
                if core_enabled()
                else "rules_service.validate"
            )
            for check in (validator, "strict_check.check_forecast"):
                with self.subTest(check=check):
                    identity = secrets.token_hex(16)
                    with patch(
                        check, side_effect=ValueError("Fictional check refusal")
                    ):
                        response = client.post(
                            "/api/rules/operations/" + identity,
                            json=dict(
                                action="edited",
                                rule_id="f000000000000001",
                                version=version,
                                rule=dict(description="Willow club revised"),
                            ),
                        )
                    self.assertEqual(response.status_code, 409, response.text)
                    self.assertIn("Fictional check refusal", response.json()["detail"])
                    self.assertEqual((self.head(), self.bytes()), before)
                    self.assertFalse(RuleRecords(self.ledger).folder(identity).exists())

    def test_atomic_rollback_rule_edits_and_stale_queued_rule(self):
        self.seed()
        before = self.bytes()
        with patch.object(
            Transaction,
            "verified_commit",
            side_effect=RuntimeError("injected verification failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                self.op("paused", rule_id="f000000000000001")
        self.assertEqual(self.bytes(), before)
        self.assertTrue(clean(self.ledger))
        drafts = Drafts(self.ledger)
        draft = drafts.create("Willow")
        queue_usual(
            self.settings,
            drafts,
            draft,
            dict(rule_id="f000000000000001", date="2026-11-15"),
        )
        self.op(
            "edited",
            rule_id="f000000000000001",
            rule=dict(description="Willow revised"),
        )
        before = self.bytes()
        with ledger_lock(self.ledger) as fd:
            with self.assertRaisesRegex(ValueError, "rule changed"):
                Transaction(self.settings, drafts, draft).apply(draft["proposal"], fd)
        self.assertEqual(self.bytes(), before)
        self.assertTrue(clean(self.ledger))

    def test_api_reads_usual_fifo_place_and_access(self):
        self.seed()
        with self.client(worker=False) as client:
            rules = client.get("/api/rules").json()["rules"]
            self.assertEqual(len(rules), 1)
            self.assertEqual(
                client.get(
                    "/api/rules/match", params={"text": "Willow 100 INR"}
                ).json()["rule_id"],
                "f000000000000001",
            )
            draft_id = self.create(client, upload=False)
            drafts = client.app.state.drafts
            draft = drafts.get(draft_id)
            draft.update(state="queued", queued_at="2026-01-01T00:00:00+00:00")
            drafts.put(draft)
            path = f"/api/drafts/{draft_id}/usual"
            body = dict(self.rule_card(client, rules[0]["id"]), date="2026-11-15")
            self.assertEqual(
                client.post(path, json={**body, "version": "old"}).status_code, 409
            )
            response = client.post(path, json=body)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["queued_at"], "2026-01-01T00:00:00+00:00")
            client.app.state.worker.process(drafts.get(draft_id))
            added = client.get("/api/drafts/" + draft_id).json()
            self.assertEqual(added["state"], "added")
            self.assertEqual(self.calls(), [])
            self.assertNotIn("can_undo", added["result"])
            replay = client.post(path, json=body)
            self.assertEqual(replay.status_code, 200)
            entry_id = added["result"]["entry_id"]
            self.assertEqual(
                client.get("/api/rules/from-entry/" + entry_id).status_code, 200
            )
        with self.client(worker=False, dev=False) as client:
            response = client.post(
                "/api/rules/operations/" + "1" * 32,
                json=dict(action="paused", rule_id="f000000000000001"),
            )
            self.assertEqual(response.status_code, 403)

    def seed_rules_projection(self):
        rule = payment_rule(day="2026-11-15")
        declarations = read_json(self.ledger / "data/accounts.json")
        category = "Expenses:Reed Workshop"
        declarations["accounts"][category] = declarations["accounts"][
            "Expenses:Food"
        ].copy()
        dump(self.ledger / "data/accounts.json", declarations)
        rows = [
            store_entry(
                f"{i:016x}",
                day,
                "Reed workshop",
                [posting(category, "12.00"), posting("Assets:Cash", "-12.00")],
            )
            for i, day in enumerate(("2026-08-03", "2026-10-22"), 1)
        ]
        self.seed(rule, rows)
        return category

    @format2_only("format2-live-files")
    def test_rules_cache_hit_date_settings_and_checked_save(self):
        category = self.seed_rules_projection()
        at = datetime(2026, 11, 15, 12, tzinfo=timezone.utc)
        app = create_app(self.settings, start_worker=False, agent_clock=lambda: at)
        with (
            TestClient(app) as client,
            patch("rules_service.snapshot", wraps=snapshot) as build,
        ):
            first = client.get("/api/rules").json()
            self.assertEqual(first["rules"][0]["rule_status"], "due")
            self.assertEqual(len(first["suggestions"]), 1)
            app.state.drafts.create("Unrelated draft")
            self.assertEqual(client.get("/api/rules").json(), first)
            self.assertEqual(build.call_count, 1)

            at += timedelta(days=1)
            self.assertEqual(
                self.fresh_rules(client)["rules"][0]["rule_status"], "overdue"
            )
            self.assertEqual(build.call_count, 2)
            dump(
                self.ledger / "data/recurring-settings.json",
                {"never-automatic": [category]},
            )
            self.assertEqual(self.fresh_rules(client)["suggestions"], [])
            self.assertEqual(build.call_count, 3)
            self.checkpoint("Fictional recurring settings")

            _, _, saved = self.add_direct()
            rule = self.fresh_rules(client)["rules"][0]
            self.assertEqual(rule["last_payment"]["id"], saved["entry_id"])
            self.assertEqual(rule["next_due"], "2026-12-15")
            self.assertEqual(build.call_count, 4)

    def test_rules_midnight_warms_once_without_blocking_readers(self):
        self.seed(payment_rule(day="2026-11-15"))
        self.activate_format3()
        started, release = threading.Event(), threading.Event()
        at = datetime(2026, 11, 15, 12, tzinfo=timezone.utc)

        def held_snapshot(*args, **kwargs):
            self.assertTrue(threading.current_thread().name.startswith("rules-warm"))
            started.set()
            self.assertTrue(release.wait(10))
            return snapshot(*args, **kwargs)

        app = create_app(self.settings, start_worker=False, agent_clock=lambda: at)
        with TestClient(app) as client, ThreadPoolExecutor(4) as pool:
            warm = client.get("/api/rules").json()
            self.assertEqual(warm["rules"][0]["rule_status"], "due")
            with patch("rules_service.snapshot", side_effect=held_snapshot) as build:
                try:
                    at += timedelta(days=1)
                    # The existing maintenance timer notices midnight without a request.
                    self.assertTrue(started.wait(5))
                    futures = [pool.submit(client.get, "/api/rules") for _ in range(4)]
                    for future in futures:
                        response = future.result(timeout=1)
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.json(), {**warm, "fresh": False})
                    self.assertEqual(build.call_count, 1)
                finally:
                    release.set()
                self.assertEqual(
                    self.fresh_rules(client)["rules"][0]["rule_status"], "overdue"
                )
                self.assertEqual(build.call_count, 1)

    @format2_only("format2-live-files")
    def test_warmup_thread_start_failure_preserves_rule_save(self):
        self.seed()
        route = "/api/rules/operations/" + secrets.token_hex(16)
        start = threading.Thread.start

        def refuse_warmer(thread):
            if thread.name.startswith("rules-warm"):
                raise RuntimeError("Fictional thread-start failure")
            return start(thread)

        with self.client(worker=False) as client:
            before = self.head()
            card = self.rule_card(client, "f000000000000001")
            with (
                patch.object(threading.Thread, "start", refuse_warmer),
                self.assertLogs("app", level="ERROR") as errors,
            ):
                saved = client.post(
                    route,
                    json=dict(
                        action="paused",
                        rule_id=card["rule_id"],
                        version=card["version"],
                    ),
                )
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertIn("Fictional thread-start failure", "\n".join(errors.output))
            self.assertEqual(
                self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"),
                self.head(),
            )
            self.assertNotEqual(self.head(), before)
            self.assertEqual(
                read_json(self.ledger / "data/forecast.json")[0]["lifecycle"], "paused"
            )
            self.assertEqual(records(self.ledger)[-1]["id"], saved.json()["audit_id"])
            self.assertEqual(records(self.ledger)[-1]["rule_action"], "paused")

    @format2_only("format2-transaction")
    def test_rules_monitor_recovers_after_bad_manifest_and_reports_held_lock(self):
        self.seed(payment_rule(day="2026-11-15"))
        at = datetime(2026, 11, 15, 12, tzinfo=timezone.utc)
        app = create_app(self.settings, start_worker=False, agent_clock=lambda: at)
        manifest = self.ledger / "ledger.json"
        with TestClient(app) as client:
            self.assertEqual(
                client.get("/api/rules").json()["rules"][0]["rule_status"], "due"
            )
            self.assertTrue(app.state.data_refresh.wait_idle())
            original = manifest.read_bytes()
            with self.assertLogs("app", level="ERROR") as errors:
                try:
                    manifest.write_bytes(b"{")
                    sleep(2.5)
                finally:
                    manifest.write_bytes(original)
                self.assertTrue(
                    any(
                        "Rules maintenance check failed" in msg for msg in errors.output
                    )
                )
            rebuilt = threading.Event()

            def watched(*args, **kwargs):
                rebuilt.set()
                return snapshot(*args, **kwargs)

            with patch("rules_service.snapshot", side_effect=watched) as build:
                at += timedelta(days=1)
                self.assertTrue(rebuilt.wait(5))
                self.assertEqual(
                    self.fresh_rules(client)["rules"][0]["rule_status"], "overdue"
                )
                self.assertEqual(build.call_count, 1)
                with patch("app.LOCK_WARNING_SECONDS", 0), ledger_lock(self.ledger):
                    deadline = monotonic() + 5
                    while client.get("/api/health").json()["ledger_lock"] is None:
                        self.assertLess(monotonic(), deadline)
                        sleep(0.05)

    def test_failed_rules_warmup_waits_for_a_changed_key(self):
        from read_cache import ledger_signature

        self.seed()
        self.activate_format3()
        at = datetime(2026, 11, 15, 12, tzinfo=timezone.utc)
        malformed = False

        def signature(root):
            if malformed:
                raise ValueError("Invalid ledger settings during signature check")
            return ledger_signature(root)

        with patch("read_cache.ledger_signature", signature):
            app = create_app(self.settings, start_worker=False, agent_clock=lambda: at)
        with TestClient(app) as client:
            self.assertEqual(client.get("/api/rules").status_code, 200)
            with (
                patch(
                    "rules_service.snapshot",
                    side_effect=ValueError("Fictional projection failure"),
                ) as build,
                self.assertLogs("app", level="ERROR"),
            ):
                at += timedelta(days=1)
                deadline = monotonic() + 5
                while (response := client.get("/api/rules")).status_code == 200:
                    self.assertIs(response.json()["fresh"], False)
                    self.assertLess(monotonic(), deadline)
                    sleep(0.05)
                self.assertEqual(response.status_code, 503)
                self.assertIn("Rules could not refresh", response.json()["detail"])
                sleep(1.1)
                for _ in range(3):
                    self.assertEqual(client.get("/api/rules").status_code, 503)
                self.assertEqual(build.call_count, 1)
                if self.format3_files is None:
                    malformed = True
                    try:
                        refused = client.get("/api/rules")
                        self.assertEqual(refused.status_code, 409, refused.text)
                        self.assertIn(
                            "Invalid ledger settings", refused.json()["detail"]
                        )
                    finally:
                        malformed = False
                with ledger_lock(self.ledger):
                    held = client.get("/api/rules")
                    self.assertEqual(held.status_code, 200, held.text)
                    self.assertIs(held.json().get("fresh"), False)
            saved = client.post("/api/settings/name", json={"name": "River Ledger"})
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertTrue(self.fresh_rules(client)["rules"])

    def test_rules_capture_does_not_block_delete_eligibility(self):
        source = "Bills/2026-11-15/Willow.txt"
        evidence = self.ledger / source
        evidence.parent.mkdir(parents=True, exist_ok=True)
        evidence.write_text("Fictional receipt")
        rule = payment_rule(day="2026-11-15")
        entry = as_entry(rule, id="1000000000000001", evidence=[source])
        self.seed(rule, [entry])
        self.activate_format3()
        started, release = threading.Event(), threading.Event()
        at = datetime(2026, 11, 15, 12, tzinfo=timezone.utc)
        app = create_app(self.settings, start_worker=False, agent_clock=lambda: at)
        path = f"/api/entries/{entry['id']}/retention"

        if self.format3_files is not None:
            from agentexpense_core import format3_committed_read as genuine

            target = "agentexpense_core.format3_committed_read"
            model_check = nullcontext()
        else:
            from store import ledger_models
            from store import validate as genuine

            target = "store.validate"

            def check_models(*args, **kwargs):
                if threading.current_thread().name.startswith("rules-warm"):
                    with ledger_lock(self.ledger, blocking=False):
                        pass
                return ledger_models(*args, **kwargs)

            model_check = patch("store.ledger_models", side_effect=check_models)

        def held(*args, **kwargs):
            rules_inputs = self.format3_files is None or (args[1] is None and args[2])
            if rules_inputs and threading.current_thread().name.startswith(
                "rules-warm"
            ):
                started.set()
                self.assertTrue(release.wait(10))
            return genuine(*args, **kwargs)

        with TestClient(app) as client, ThreadPoolExecutor(1) as pool:
            self.assertEqual(client.get("/api/rules").status_code, 200)
            before = client.get(path)
            self.assertEqual(before.status_code, 200, before.text)
            self.assertTrue(app.state.data_refresh.wait_idle())
            with patch(target, side_effect=held), model_check:
                try:
                    at += timedelta(days=1)
                    self.assertTrue(started.wait(5))
                    eligibility = pool.submit(client.get, path).result(timeout=2)
                    self.assertEqual(eligibility.status_code, 200, eligibility.text)
                    # Restore eligibility uses today's clock independently of Rules.
                    after, original = eligibility.json(), before.json()
                    self.assertEqual(
                        after.pop("restore_until"),
                        (
                            datetime.fromisoformat(original.pop("restore_until"))
                            + timedelta(days=1)
                        ).isoformat(),
                    )
                    self.assertEqual(after, original)
                finally:
                    release.set()

    def test_two_cold_rules_reads_share_one_build_and_enforce_admission(self):
        from app import sqlite_identity

        self.seed()
        started, release, second = (threading.Event() for _ in range(3))

        def hold(*args, **kwargs):
            started.set()
            self.assertTrue(release.wait(10))
            return snapshot(*args, **kwargs)

        def slow_guard(*args, **kwargs):
            sleep(0.08)
            return sqlite_identity(*args, **kwargs)

        def arrived(*args, **kwargs):
            second.set()
            return sqlite_identity(*args, **kwargs)

        with (
            self.client(worker=False) as client,
            patch("rules_service.snapshot", side_effect=hold) as build,
            ThreadPoolExecutor(2) as pool,
        ):
            path = "/api/rules"
            with (
                patch("app.RULES_QUEUE_WAIT", 0.03),
                patch("app.sqlite_identity", side_effect=slow_guard),
            ):
                late = client.get(path)
            self.assertEqual(late.status_code, 503, late.text)
            self.assertEqual(
                late.json()["detail"], "Rules are busy. Try again shortly."
            )
            self.assertEqual(build.call_count, 0)
            first = pool.submit(client.get, path)
            try:
                self.assertTrue(started.wait(5))
                with patch("app.RULES_QUEUE_WAIT", 0.05):
                    busy = client.get(path)
                self.assertEqual(busy.status_code, 503, busy.text)
                self.assertEqual(busy.json(), late.json())
                with patch("app.sqlite_identity", side_effect=arrived):
                    other = pool.submit(client.get, path)
                    self.assertTrue(second.wait(5))
            finally:
                release.set()
            self.assertEqual(first.result().status_code, 200)
            self.assertEqual(first.result().content, other.result().content)
            self.assertEqual(build.call_count, 1)

    def test_cold_read_crossing_midnight_returns_stale(self):
        self.seed(payment_rule(day="2026-11-15"))
        self.activate_format3()
        at = datetime(2026, 11, 15, 12, tzinfo=timezone.utc)
        app = create_app(self.settings, start_worker=False, agent_clock=lambda: at)

        def cross_midnight(*args, **kwargs):
            nonlocal at
            value = snapshot(*args, **kwargs)
            at += timedelta(days=1)
            return value

        with (
            TestClient(app) as client,
            patch("rules_service.snapshot", side_effect=cross_midnight),
        ):
            response = client.get("/api/rules")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["rules"][0]["rule_status"], "due")
            self.assertIs(response.json().get("fresh"), False)

    def test_cold_rules_capture_committed_before_a_save_is_stale(self):
        self.seed()
        started, release = threading.Event(), threading.Event()

        def held(*args, **kwargs):
            started.set()
            self.assertTrue(release.wait(15))
            return snapshot(*args, **kwargs)

        with (
            self.client(worker=False) as client,
            patch("rules_service.snapshot", side_effect=held),
            ThreadPoolExecutor(1) as pool,
        ):
            pending = pool.submit(client.get, "/api/rules")
            try:
                self.assertTrue(started.wait(5))
                before = self.head()
                saved = client.post(
                    "/api/settings/name", json={"name": "Fictional cold save"}
                )
                self.assertEqual(saved.status_code, 200, saved.text)
                self.assertNotEqual(self.head(), before)
            finally:
                release.set()
            response = pending.result(timeout=5)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIs(response.json().get("fresh"), False)
            self.assertNotEqual(
                self.fresh_rules(client)["stamp"], response.json()["stamp"]
            )

    @format2_only("format2-transaction")
    def test_rules_stay_fresh_for_fifteen_seconds_of_writers_on_a_cache_hit(self):
        self.seed()
        path = "/api/rules"
        with self.client(worker=False) as client:
            before = client.get(path).json()
            for _ in range(3):
                with ledger_lock(self.ledger):
                    deadline = monotonic() + 5
                    while monotonic() < deadline:
                        response = client.get(path)
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertEqual(response.json(), before)
                        sleep(0.4)

    @format2_only("format2-transaction")
    def test_rules_reuses_previous_projection_under_the_writer_lock(self):
        self.seed()
        path = "/api/rules"
        manifest = self.ledger / "ledger.json"
        with self.client(worker=False) as client, ThreadPoolExecutor(1) as pool:
            before = client.get(path).json()
            original = manifest.read_bytes()
            with ledger_lock(self.ledger):
                current = pool.submit(client.get, path).result(timeout=1)
                self.assertEqual(current.status_code, 200)
                self.assertIs(current.json().get("fresh", True), True)
                self.assertEqual(current.json(), before)
                sidecar = self.ledger / "ledger.sqlite3-wal"
                sidecar.touch()
                try:
                    refused = pool.submit(client.get, path).result(timeout=1)
                    self.assertEqual(refused.status_code, 409, refused.text)
                    self.assertIn(
                        "marker and SQLite database disagree", refused.json()["detail"]
                    )
                finally:
                    sidecar.unlink()
                try:
                    changed = dict(json.loads(original), name="Fictional writer")
                    for staged in (json.dumps(changed).encode(), b""):
                        manifest.write_bytes(staged)
                        response = pool.submit(client.get, path).result(timeout=1)
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.json(), {**before, "fresh": False})
                finally:
                    manifest.write_bytes(original)
            self.assertEqual(self.fresh_rules(client)["rules"], before["rules"])

    def test_rules_queue_skips_disconnected_readers_and_shares_one_retry(self):
        import asyncio
        from app import Request, sqlite_identity

        self.seed()
        self.activate_format3()
        started, all_waiting, release = (threading.Event() for _ in range(3))
        tail_arrived, tail_admitted, late_arrived, release_tail = (
            threading.Event() for _ in range(4)
        )
        app = create_app(self.settings, start_worker=False)
        waiting = 0
        disconnect_check = Request.is_disconnected

        def arrived(*args, **kwargs):
            nonlocal waiting
            if started.is_set():
                waiting += 1
                if waiting == 4:
                    all_waiting.set()
                if waiting == 5:
                    tail_arrived.set()
                if waiting == 6:
                    late_arrived.set()
            return sqlite_identity(*args, **kwargs)

        def failed_snapshot(*args, **kwargs):
            started.set()
            self.assertTrue(release.wait(10))
            if build.call_count <= 2:
                raise RuntimeError("Fictional build failure")
            return snapshot(*args, **kwargs)

        async def hold_old_tail(request):
            if request.headers.get("x-test-tail"):
                tail_admitted.set()
                self.assertTrue(await asyncio.to_thread(release_tail.wait, 10))
            return await disconnect_check(request)

        async def disconnecting(scope, receive, send):
            async def disconnect():
                return {"type": "http.disconnect"}

            if (b"x-test-disconnect", b"1") in scope.get("headers", ()):
                receive = disconnect
            await app(scope, receive, send)

        with (
            TestClient(disconnecting) as client,
            patch("app.sqlite_identity", side_effect=arrived),
            patch.object(Request, "is_disconnected", hold_old_tail),
            patch("rules_service.snapshot", side_effect=failed_snapshot) as build,
            ThreadPoolExecutor(7) as pool,
            self.assertLogs("app", level="ERROR") as errors,
        ):
            path = "/api/rules"
            first = pool.submit(client.get, path)
            try:
                self.assertTrue(started.wait(10))
                disconnected = pool.submit(
                    client.get, path, headers={"x-test-disconnect": "1"}
                )
                readers = [pool.submit(client.get, path) for _ in range(3)]
                self.assertTrue(all_waiting.wait(10))
                tail = pool.submit(client.get, path, headers={"x-test-tail": "1"})
                self.assertTrue(tail_arrived.wait(10))
                release.set()
                self.assertTrue(tail_admitted.wait(10))
                late = pool.submit(client.get, path)
                self.assertTrue(late_arrived.wait(10))
            finally:
                release.set()
                release_tail.set()
            self.assertEqual(first.result().status_code, 503)
            self.assertEqual(disconnected.result().status_code, 499)
            for reader in [*readers, tail]:
                busy = reader.result()
                self.assertEqual(busy.status_code, 503)
                self.assertEqual(
                    busy.json()["detail"], "Rules are busy. Try again shortly."
                )
            self.assertEqual(late.result().status_code, 200)
            self.assertEqual(build.call_count, 3)
            self.assertEqual(
                sum("Fictional build failure" in line for line in errors.output), 2
            )

    @format2_only("format2-transaction")
    def test_rules_match_survives_manifest_rollback_but_keeps_format_guard(self):
        self.seed()
        manifest = self.ledger / "ledger.json"
        original = manifest.read_bytes()
        path = "/api/rules/match"
        read_text = Path.read_text

        def unreadable(file, *args, **kwargs):
            if file == manifest:
                raise OSError("Transient manifest read failure")
            return read_text(file, *args, **kwargs)

        with self.client(worker=False) as client, ledger_lock(self.ledger):
            try:
                manifest.write_bytes(b"")
                responses = [client.get(path)]
                manifest.write_bytes(b'{"name":"\xc3')
                responses.append(client.get(path))
                with patch.object(Path, "read_text", unreadable):
                    responses.append(client.get(path))
                for response in responses:
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertFalse(response.json()["fresh"])
                    self.assertIsNone(response.json()["rule_id"])
                with patch(
                    "app.sqlite_identity",
                    side_effect=OSError("Ledger state unavailable"),
                ):
                    self.assertEqual(client.get(path).status_code, 409)
                manifest.write_text(json.dumps({**json.loads(original), "format": 99}))
                self.assertEqual(client.get(path).status_code, 409)
            finally:
                manifest.write_bytes(original)

    def test_rules_match_preserves_an_unreadable_maintenance_refusal(self):
        self.seed()
        with self.client(worker=False) as client, ledger_lock(self.ledger):
            pending = self.ledger / ".format3/pending"
            pending.parent.mkdir(exist_ok=True)
            pending.write_bytes(b"\xc3")
            try:
                response = client.get("/api/rules/match")
                self.assertEqual(response.status_code, 409)
                self.assertIn(
                    "SQLite activation or restore is incomplete",
                    response.json()["detail"],
                )
            finally:
                pending.unlink()

    def test_rule_card_guards_bill_version_and_usual_stamp(self):
        from support import FORMAT3

        refusals = read_json(Path(__file__).parent / "fixtures/rule-card-refusals.json")
        self.seed({**payment_rule(), "amount": "varies"})
        with self.client(worker=False) as client:
            before = client.get("/api/rules").json()
            identity = before["rules"][0]["id"]
            release = threading.Event()

            def held_snapshot(*args, **kwargs):
                self.assertTrue(release.wait(10))
                return snapshot(*args, **kwargs)

            with (
                nullcontext()
                if FORMAT3
                else patch("rules_service.snapshot", side_effect=held_snapshot)
            ):
                try:
                    self.op(
                        "edited",
                        rule_id=identity,
                        rule=dict(description="Willow club revised"),
                    )
                    if not FORMAT3:
                        self.assertEqual(
                            client.get("/api/rules").json(), {**before, "fresh": False}
                        )
                        for action in ("bill", "usual"):
                            draft = self.create(client, upload=False)
                            response = client.post(
                                f"/api/drafts/{draft}/{action}",
                                json=dict(
                                    rule_id=identity,
                                    amount="100.00",
                                    version=before["rules"][0]["version"],
                                    stamp=before["stamp"],
                                ),
                            )
                            self.assertEqual(response.status_code, 409)
                            self.assertEqual(
                                response.json(), {"detail": refusals["changed"]}
                            )
                finally:
                    release.set()
            after = self.fresh_rules(client)
            self.assertNotEqual(before["stamp"], after["stamp"])
            for action in ("bill", "usual"):
                draft = self.create(client, upload=False)
                response = client.post(
                    f"/api/drafts/{draft}/{action}",
                    json=dict(
                        rule_id=identity,
                        amount="100.00",
                        version=(before if action == "bill" else after)["rules"][0][
                            "version"
                        ],
                        stamp=(after if action == "bill" else before)["stamp"],
                    ),
                )
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json(), {"detail": refusals["changed"]})
            self.op("paused", rule_id=identity)
            for action in ("bill", "usual"):
                draft = self.create(client, upload=False)
                response = client.post(
                    f"/api/drafts/{draft}/{action}",
                    json=dict(
                        rule_id=identity,
                        amount="100.00",
                        stamp=after["stamp"],
                        version=after["rules"][0]["version"],
                    ),
                )
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.json(), {"detail": refusals[action]})

    def test_old_rule_card_requests_keep_draft_and_can_only_replay_if_accepted(self):
        from rules_service import queue_bill

        refusals = read_json(Path(__file__).parent / "fixtures/rule-card-refusals.json")
        self.seed({**payment_rule(), "amount": "varies"})
        with self.client(worker=False) as client:
            card = self.rule_card(client, "f000000000000001")
            body = dict(rule_id=card["rule_id"], amount="100.00")
            drafts = client.app.state.drafts
            for action, queue in (("usual", queue_usual), ("bill", queue_bill)):
                identity = self.create(client, upload=False)
                path = f"/api/drafts/{identity}/{action}"
                for extra in (
                    {},
                    {"version": card["version"]},
                    {"stamp": card["stamp"]},
                ):
                    with self.subTest(action=action, supplied=extra.keys()):
                        response = client.post(path, json={**body, **extra})
                        self.assertEqual(response.status_code, 409, response.text)
                        self.assertEqual(
                            response.json()["detail"],
                            refusals["outdated"],
                        )
                        self.assertEqual(drafts.get(identity)["state"], "editing")
                # Model a queued request already accepted by a pre-upgrade server.
                with ledger_lock(self.ledger), drafts.mutex:
                    queue(self.settings, drafts, drafts.get(identity), body)
                replay = client.post(path, json=body)
                self.assertEqual(replay.status_code, 200, replay.text)
                self.assertEqual(replay.json()["state"], "queued")
                self.assertEqual(
                    client.post(path, json={**body, "amount": "102.00"}).status_code,
                    409,
                )

    def test_rules_projection_matches_baseline_and_hits_without_a_lease(self):
        from hashlib import sha256
        from itertools import zip_longest

        def first_difference(expected, actual, path="$"):
            if type(expected) is not type(actual):
                return path
            if isinstance(expected, dict):
                for left, right in zip_longest(expected, actual):
                    if left != right:
                        return f"{path}[{right or left!r}]"
                    if diff := first_difference(
                        expected[left], actual[right], f"{path}[{left!r}]"
                    ):
                        return diff
            elif isinstance(expected, list):
                for i, (left, right) in enumerate(
                    zip_longest(expected, actual, fillvalue=object())
                ):
                    if diff := first_difference(left, right, f"{path}[{i}]"):
                        return diff
            elif expected != actual:
                return path
            return None

        def assert_projection(name, value, digest):
            encoded = json.dumps(
                value, ensure_ascii=False, separators=(",", ":")
            ).encode()
            if sha256(encoded).hexdigest() != digest:
                baseline = read_json(
                    Path(__file__).parent / "fixtures/rules-projection-bec375f.json"
                )
                self.fail(
                    f"{name} differs at {first_difference(baseline[name], value) or '$'}"
                )

        # Regenerate in a disposable git archive of bec375f. Use this test's
        # seed_rules_projection, UTC clock and queries, then capture both GETs,
        # normalize the suggestion ID below, and hash the ordered compact JSON.

        self.seed_rules_projection()
        self.activate_format3()
        at = datetime(2026, 11, 15, 12, tzinfo=timezone.utc)
        app = create_app(self.settings, start_worker=False, agent_clock=lambda: at)
        try_text = ("Willow 100 INR", "Willow", "club", "Food 100 USD", "")
        path = "/api/rules/match"

        def hint(client, text):
            return client.get(
                path, params={"text": text, "today": at.date().isoformat()}
            )

        with TestClient(app) as client:
            first = client.get("/api/rules")
            self.assertEqual(first.status_code, 200)
            body = first.json()
            stamp = body.pop("stamp")
            self.assertIsInstance(stamp, str)
            self.assertIsInstance(body.pop("projection"), int)
            self.assertEqual(body.pop("defaultCurrency"), "INR")
            for suggestion in body.get("suggestions") or []:
                if "id" in (rule := suggestion.get("rule") or {}):
                    rule["id"] = "generated"
            # Recorded from bec375f with these inputs in both formats.
            assert_projection(
                "rules",
                body,
                "20d8c695d6f40097cd5f673010963115c3cf1f5c61dac39e2acf92758c667e66",
            )
            matches = {text: hint(client, text).json() for text in try_text}
            self.assertTrue(all(value["stamp"] == stamp for value in matches.values()))
            assert_projection(
                "matches",
                {
                    text: {key: field for key, field in value.items() if key != "stamp"}
                    for text, value in matches.items()
                },
                "99b1faec9b851182e93e59ba62c1f93d27a1539f48e0a8ff93f46eec5f5c852d",
            )
            with (
                ledger_lock(self.ledger, blocking=False),
                patch("format3_server.pinned_export", side_effect=AssertionError),
                patch("app.ledger_read", side_effect=AssertionError),
                patch("rules_service.load", side_effect=AssertionError),
                patch("format3_store.connect", side_effect=AssertionError),
            ):
                locked = client.get("/api/rules").json()
                self.assertEqual(locked, first.json())
                denied = client.get(
                    "/api/rules", headers={"host": "unapproved.invalid"}
                )
                self.assertEqual(denied.status_code, 400)
                for text, expected in matches.items():
                    response = hint(client, text)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json(), expected)
            if self.format3_files is not None:
                from rules_service import check_card

                forecast = read_json(self.view / "data/forecast.json")
                version = body["rules"][0]["version"]
                self.assertEqual(
                    check_card(
                        self.ledger, forecast[0], dict(stamp=stamp, version=version)
                    ),
                    version,
                )
                at += timedelta(days=1)
                self.assertEqual(
                    self.fresh_rules(client)["rules"][0]["rule_status"],
                    "overdue",
                )

    @format2_only("format2-live-files")
    def test_typing_returns_the_previous_hint_during_a_forecast_change(self):
        from recurring import match_index

        self.seed()
        path = "/api/rules/match"
        query = {"text": "Willow 100 INR"}
        started, release = threading.Event(), threading.Event()

        def held_index(*args):
            started.set()
            self.assertTrue(release.wait(10))
            return match_index(*args)

        with self.client(worker=False) as client:
            first = client.get(path, params=query)
            self.assertEqual(first.json()["rule_id"], "f000000000000001")
            self.assertEqual(client.get("/api/rules").status_code, 200)
            with patch("recurring.match_index", side_effect=held_index):
                self.op("paused", rule_id="f000000000000001")
                try:
                    self.assertTrue(started.wait(10))
                    self.assertEqual(
                        client.get(path, params=query).json(),
                        {**first.json(), "fresh": False},
                    )
                finally:
                    release.set()
                fresh = self.fresh_rules(client, path, params=query)
                self.assertIsNone(fresh["rule_id"])
                self.assertNotIn("fresh", fresh)
                self.assertEqual(client.get(path, params=query).json(), fresh)

    @format2_only("format2-transaction")
    def test_typing_reports_repeated_failures_and_recovers_after_a_cooldown(self):
        from recurring import match_index

        self.seed()
        path = "/api/rules/match"
        query = {"text": "Willow 100 INR"}
        attempts = []

        def fail_twice(*args):
            attempts.append(monotonic())
            if len(attempts) <= 2:
                raise ValueError("Fictional typing build failure")
            return match_index(*args)

        with self.client(worker=False) as client:
            first = client.get(path, params=query).json()
            with patch("recurring.match_index", side_effect=fail_twice) as build:
                self.op("paused", rule_id="f000000000000001")
                deadline = monotonic() + 5
                while True:
                    response = client.get(path, params=query)
                    self.assertEqual(response.status_code, 200, response.text)
                    stale = response.json()
                    if stale.get("retry_error"):
                        break
                    self.assertLess(monotonic(), deadline)
                    sleep(0.01)
                self.assertIs(stale.get("fresh"), False)
                self.assertEqual(stale["stamp"], first["stamp"])
                fresh = self.fresh_rules(client, path, params=query)
                self.assertNotEqual(fresh["stamp"], first["stamp"])
                self.assertIsNone(fresh["rule_id"])
                self.assertNotIn("retry_error", fresh)
                self.assertEqual(build.call_count, 3)
                self.assertGreaterEqual(attempts[1] - attempts[0], 1)
                self.assertGreaterEqual(attempts[2] - attempts[1], 1)

    @format2_only("format2-transaction")
    def test_typing_uses_the_prior_index_while_a_forecast_change_rolls_back(self):
        self.seed()
        path = "/api/rules/match"
        forecast = self.ledger / "data/forecast.json"
        original = read_json(forecast)
        changed = [{**original[0], "description": "Juniper lessons"}]
        with self.client(worker=False) as client:
            before = client.get(path, params={"text": "Willow 100 INR"}).json()
            self.assertEqual(before["rule_id"], original[0]["id"])
            with ledger_lock(self.ledger):
                dump(forecast, changed)
                try:
                    staged = client.get(
                        path, params={"text": "Juniper lessons 100 INR"}
                    ).json()
                    self.assertEqual(staged["matches"], [])
                    self.assertFalse(staged["fresh"])
                    prior = client.get(path, params={"text": "Willow 100 INR"}).json()
                    self.assertEqual(prior, {**before, "fresh": False})
                    cold = TestClient(create_app(self.settings, start_worker=False))
                    empty = cold.get(path, params={"text": "Willow 100 INR"}).json()
                    self.assertEqual(empty["matches"], [])
                    self.assertFalse(empty["fresh"])
                finally:
                    dump(forecast, original)
            restored = self.fresh_rules(client, path, params={"text": "Willow 100 INR"})
            self.assertEqual(
                restored.pop("stamp"), client.get("/api/rules").json()["stamp"]
            )
            before.pop("stamp")
            self.assertEqual(restored, before)

    @format2_only("format2-tooling")
    def test_rules_cache_invalidates_for_an_audit_only_change(self):
        self.seed()
        with self.client(worker=False) as client:
            first = client.get("/api/rules").json()
            self.assertIsNone(first["rules"][0]["review"])
            review = event(
                "rule-review",
                rule_id=first["rules"][0]["id"],
                rule_verdict="propose-removal",
                reason="No longer needed",
                reviewer="Offline reviewer",
            )
            with ledger_lock(self.ledger):
                append(self.ledger, review)
            self.checkpoint("Fictional hand review")
            refresh = client.app.state.data_refresh
            with patch.object(refresh, "warm_rules", wraps=refresh.warm_rules) as warm:
                refresh.tick()
                warm.assert_called_once()
            updated = self.fresh_rules(client)
            self.assertEqual(updated["stamp"], first["stamp"])
            self.assertGreater(updated["projection"], first["projection"])
            self.assertEqual(updated["rules"][0]["review"], review)
            self.assertEqual(updated["history"], [*first["history"], review])

    def test_rules_and_typing_warm_after_commit_before_another_read(self):
        from recurring import match_index

        self.seed()
        started, release = threading.Event(), threading.Event()

        def held_snapshot(*args, **kwargs):
            if build.call_count > 1:
                started.set()
                self.assertTrue(release.wait(10))
            return snapshot(*args, **kwargs)

        with (
            self.client(worker=False) as client,
            patch("rules_service.snapshot", side_effect=held_snapshot) as build,
            patch("recurring.match_index", wraps=match_index) as index,
            ThreadPoolExecutor(1) as pool,
        ):
            before = client.get("/api/rules").json()
            self.assertEqual(client.get("/api/rules/match").status_code, 200)
            self.assertEqual((build.call_count, index.call_count), (1, 1))
            refresh = client.app.state.data_refresh
            try:
                with patch.object(
                    refresh, "warm_rules", wraps=refresh.warm_rules
                ) as warm:
                    saved = client.post(
                        "/api/settings/name", json={"name": "River Ledger"}
                    )
                    self.assertEqual(saved.status_code, 200, saved.text)
                    warm.assert_called_once()
                self.assertTrue(started.wait(5))
                response = pool.submit(client.get, "/api/rules").result(timeout=1)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {**before, "fresh": False})
            finally:
                release.set()
            updated = self.fresh_rules(client)
            self.assertNotEqual(updated["stamp"], before["stamp"])
            self.assertEqual(
                client.get("/api/rules/match").json()["stamp"], updated["stamp"]
            )
            self.assertEqual((build.call_count, index.call_count), (2, 2))

    @format2_only("format2-transaction")
    def test_a_failed_commit_answers_409_with_its_reason_and_keeps_the_rule(self):
        # CI, 2026-11-06: a rule save answered a bare 500. Whatever fails after the checks
        # (strict verification, a jj command), the transaction rolls back and the request
        # answers 409 with a one-line reason, through the worker or without it.
        self.seed()
        forecast = self.ledger / "data/forecast.json"
        before = load(self.ledger)[forecast]
        head = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        with self.client(worker=False) as client:
            paused = dict(
                action="paused",
                **{
                    k: v
                    for k, v in self.rule_card(client, before[0]["id"]).items()
                    if k != "stamp"
                },
            )
        failures = [
            (
                RuntimeError(
                    "Ledger commit failed verification: fictional strict check\nmore output"
                ),
                "(Ledger commit failed verification: fictional strict check)",
            ),
            (
                subprocess.CalledProcessError(
                    1,
                    [
                        "jj",
                        "--config",
                        "snapshot.max-new-file-size=0",
                        "-R",
                        "/tmp/fixture",
                        "commit",
                        "-m",
                        "x",
                    ],
                    stderr="Error: fictional concurrent operation\n",
                ),
                "(jj -R /tmp/fixture commit -m x exited 1: Error: fictional concurrent operation)",
            ),
        ]
        for worker in (False, True):
            for failure, reason in failures:
                with self.subTest(worker=worker, failure=type(failure).__name__):
                    with (
                        patch(
                            "transactions.Transaction.verified_commit",
                            side_effect=failure,
                        ),
                        self.client(worker=worker) as client,
                        self.assertLogs("worker", level="ERROR") as log,
                    ):
                        response = client.post(
                            "/api/rules/operations/" + secrets.token_hex(16),
                            json=paused,
                        )
                    self.assertEqual(response.status_code, 409, response.text)
                    self.assertEqual(
                        response.json()["detail"],
                        f"The ledger could not save this change {reason}. Try again; if it fails again, run make doctor.",
                    )
                    self.assertIsNotNone(log.records[0].exc_info)
                    self.assertEqual(load(self.ledger)[forecast], before)
                    self.assertTrue(clean(self.ledger))
                    self.assertEqual(
                        self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"),
                        head,
                    )
        # The same operation then saves normally.
        with self.client(worker=True) as client:
            response = client.post(
                "/api/rules/operations/" + secrets.token_hex(16),
                json=paused,
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(load(self.ledger)[forecast][0]["lifecycle"], "paused")

    def test_an_operations_own_http_answer_passes_through_the_worker(self):
        # Intake's dispatch raises HTTPException for a draft in the wrong state; that answer
        # must reach the client unchanged, not as a failed save.
        import worker
        from fastapi import HTTPException

        answer = HTTPException(409, "This submission is already in Queue")
        with self.assertNoLogs("worker", level="ERROR"):
            self.assertIs(worker.refusal(answer, "intake"), answer)
        with self.assertLogs("worker", level="ERROR"):
            self.assertIsInstance(
                worker.refusal(OSError("disk full"), "intake"), worker.SaveFailed
            )

    def test_cli_shared_operations_match_backfill_and_catch_up(self):
        self.seed()
        server = self.application / "review-dashboard/server"
        shutil.copytree(
            Path(__file__).resolve().parents[1],
            server,
            ignore=shutil.ignore_patterns(".venv", "tests", "__pycache__"),
        )
        script = self.application / "scripts/ledger/rules.py"

        def cli(*args):
            run = subprocess.run(
                [
                    __import__("sys").executable,
                    str(script),
                    "--root",
                    str(self.ledger),
                    *args,
                ],
                env={**os.environ, "LEDGER_DIR": str(self.ledger)},
                capture_output=True,
                text=True,
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            return json.loads(run.stdout)

        self.assertEqual(len(cli("list")["rules"]), 1)
        self.assertEqual(cli("match", "Willow 100 INR")["rule_id"], "f000000000000001")
        # One shared word alone is only a suggestion, never a proposal (grade B-2 N2).
        weak = cli("match", "Willow")
        self.assertEqual((weak["rule_id"], weak["matches"]), (None, []))
        self.assertEqual([m["id"] for m in weak["suggestions"]], ["f000000000000001"])
        payload = self.base / "operation.json"
        body = dict(action="paused", rule_id="f000000000000001")
        payload.write_text(json.dumps(body))
        refused = subprocess.run(
            [__import__("sys").executable, str(script), "--root", str(self.ledger)]
            + ["operations", str(payload)],
            env={**os.environ, "LEDGER_DIR": str(self.ledger)},
            capture_output=True,
            text=True,
        )
        self.assertEqual(refused.returncode, 1)
        self.assertIn("The rule version is missing; reload it", refused.stderr)
        body["version"] = cli("list")["rules"][0]["version"]
        payload.write_text(json.dumps(body))
        self.assertEqual(cli("operations", str(payload))["action"], "paused")
        # The bulk commands carry no rule ID and act on the current rules.
        self.assertEqual(cli("backfill")["changed"], 0)
        self.assertEqual(cli("catch-up")["changed"], 0)

    def test_receipt_read_waits_for_a_brief_competing_reader(self):
        self.seed()
        _, draft, _ = self.add_direct()
        with self.client(worker=False) as client:
            held = threading.Event()
            release = threading.Event()

            def competing_read():
                with ledger_lock(self.ledger):
                    held.set()
                    release.wait(2)

            thread = threading.Thread(target=competing_read)
            thread.start()
            self.assertTrue(held.wait(2))
            timer = threading.Timer(0.2, release.set)
            timer.start()
            try:
                response = client.get("/api/drafts/" + draft["id"])
            finally:
                release.set()
                thread.join()
                timer.cancel()
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn("can_undo", response.json()["result"])

    @format2_only("format2-transaction")
    def test_usual_evidence_retry_preserves_fifo(self):
        self.seed()
        with self.client(worker=False) as client:
            identity = self.create(client)
            drafts = client.app.state.drafts
            response = client.post(
                "/api/drafts/" + identity + "/usual",
                json=dict(
                    **self.rule_card(client, "f000000000000001"),
                    date="2026-11-15",
                    file_kinds={
                        f["id"]: "receipt" for f in drafts.get(identity)["files"]
                    },
                ),
            )
            self.assertEqual(response.status_code, 200, response.text)
            position = response.json()["queued_at"]
            draft = drafts.get(identity)
            with patch.object(
                Transaction,
                "verified_commit",
                side_effect=RuntimeError("injected commit failure"),
            ):
                with ledger_lock(self.ledger) as fd:
                    with self.assertRaisesRegex(RuntimeError, "injected"):
                        Transaction(self.settings, drafts, draft).apply(
                            draft["proposal"], fd
                        )
            self.assertEqual(entries(load(self.ledger)), [])
            self.assertEqual(
                read_json(self.ledger / "data/forecast.json")[0]["date"], "2026-10-15"
            )
            draft.update(state="failed", error="injected")
            drafts.put(draft)
            from outcomes import draft_event

            self.assertEqual(
                draft_event(draft, "failed")["usual_payment"], draft["usual_payment"]
            )
            retry = client.post("/api/drafts/" + identity + "/retry")
            self.assertEqual(retry.status_code, 200)
            self.assertEqual(retry.json()["queued_at"], position)
            self.assertEqual(retry.json()["proposal"]["status"], "ready")
            client.app.state.worker.process(drafts.get(identity))
            added = client.get("/api/drafts/" + identity).json()
            self.assertEqual(added["state"], "added")
            self.assertEqual(self.calls(), [])
            source = self.ledger / added["result"]["sources"][0]
            self.assertTrue(source.is_file())

    def test_review_merge_preserves_rule_link_and_retargets_suppression_evidence(self):
        from review import apply as review_apply, snapshot as review_snapshot, link_pair

        a = as_entry(payment_rule(), id="0000000000000001", date="2026-10-15")
        b = {**deepcopy(a), "id": "0000000000000002"}
        r = payment_rule(day="2026-11-15")
        r.update(
            lifecycle="removed",
            origin={
                "kind": "monthly-history",
                "words": None,
                "entry-ids": [b["id"]],
                "came-back": False,
            },
            removal={"date": "2026-10-20", "entry-ids": [b["id"]]},
        )
        b["rule"] = dict(id=r["id"], occurrence=b["date"])
        link_pair({a["id"]: a, b["id"]: b}, a["id"], b["id"], "several-candidates")
        self.seed(r, [a, b])
        state = review_snapshot(self.ledger)
        result = review_apply(
            self.settings,
            dict(
                request_id=secrets.token_hex(16),
                action="merge",
                entry_id=a["id"],
                other_id=b["id"],
                versions={
                    i: state["entries"][i]["version"] for i in (a["id"], b["id"])
                },
            ),
        )
        actual = entries(load(self.ledger))
        self.assertEqual(len(actual), 1)
        self.assertEqual(actual[0]["rule"]["id"], r["id"])
        saved = read_json(self.ledger / "data/forecast.json")[0]
        self.assertEqual(saved["origin"]["entry-ids"], [actual[0]["id"]])
        self.assertEqual(saved["removal"]["entry-ids"], [actual[0]["id"]])
        self.assertTrue(records(self.ledger)[-1]["rule_changes"])

    @persona_sensitive
    def test_persona_backfill_and_catch_up_use_real_checked_services(self):
        from settings import APPLICATION

        for persona, count in [("asha", 1), ("empty", 0), ("jordan", 1), ("sam", 1)]:
            with self.subTest(persona=persona):
                source = APPLICATION / "fixtures/ledgers" / persona
                shutil.rmtree(self.ledger / "data")
                shutil.copytree(source / "data", self.ledger / "data")
                shutil.copyfile(source / "ledger.json", self.ledger / "ledger.json")
                shutil.copyfile(source / "AGENTS.md", self.ledger / "AGENTS.md")
                if (source / "extensions").is_dir():
                    shutil.copytree(
                        source / "extensions",
                        self.ledger / "extensions",
                        dirs_exist_ok=True,
                    )
                if (source / "Bills").is_dir():
                    shutil.copytree(
                        source / "Bills", self.ledger / "Bills", dirs_exist_ok=True
                    )
                self.checkpoint("Fictional " + persona + " history baseline")
                clock = lambda: datetime(2026, 11, 2, tzinfo=timezone.utc)
                result = operate(
                    self.settings,
                    secrets.token_hex(16),
                    dict(action="backfill"),
                    clock=clock,
                )
                self.assertEqual(result["changed"], count)
                if count:
                    created = [c["after"] for c in result["changes"]]
                    self.assertEqual(
                        [r["description"] for r in created], ["Cedar Studio membership"]
                    )
                    self.assertEqual(created[0]["date"], "2026-11-15")
                    self.assertTrue(clean(self.ledger))
                    self.assertEqual(
                        records(self.ledger)[-1]["rule_action"], "backfill"
                    )
                caught = operate(
                    self.settings,
                    secrets.token_hex(16),
                    dict(action="catch-up"),
                    clock=clock,
                )
                self.assertEqual(caught["changed"], count)
                self.assertEqual(
                    operate(
                        self.settings,
                        secrets.token_hex(16),
                        dict(action="catch-up"),
                        clock=clock,
                    )["changed"],
                    0,
                )

    def test_suggestion_dismissal_recomputes_postings_retains_suppression_and_replays(
        self,
    ):
        from copy import deepcopy

        rule = payment_rule()
        rows = []
        for i, day in enumerate(("2026-09-03", "2026-10-22"), 1):
            entry = as_entry(rule, id=f"{i:016x}", date=day)
            rows.append(entry)
        self.seed(False, rows)
        clock = lambda: datetime(2026, 11, 2, tzinfo=timezone.utc)
        suggestion = snapshot(self.settings, clock)["suggestions"][0]["rule"]
        tampered = deepcopy(suggestion)
        tampered["description"] = "Caller cannot change this"
        tampered["postings"][0]["amount"] = "9999"
        operation = secrets.token_hex(16)
        body = dict(action="removed", rule=tampered)
        result = operate(self.settings, operation, body, clock=clock)
        self.assertTrue(
            operate(self.settings, operation, body, clock=clock)["replayed"]
        )
        stored = read_json(self.ledger / "data/forecast.json")[0]
        self.assertEqual(stored["description"], rule["description"])
        self.assertEqual(stored["postings"], rule["postings"])
        self.assertEqual(stored["lifecycle"], "removed")
        self.assertEqual(stored["removal"]["entry-ids"], [e["id"] for e in rows])
        self.assertEqual(snapshot(self.settings, clock)["suggestions"], [])
        line = records(self.ledger)[-1]
        self.assertEqual(line["rule_action"], "removed")
        self.assertIsNone(line["rule_changes"][0]["before"])
        self.assertTrue(clean(self.ledger))
        with self.assertRaisesRegex(ValueError, "different payload"):
            operate(
                self.settings,
                operation,
                dict(action="removed", rule=suggestion),
                clock=clock,
            )
        with self.assertRaisesRegex(ValueError, "suggestion changed"):
            operate(
                self.settings,
                secrets.token_hex(16),
                dict(action="removed", rule=suggestion),
                clock=clock,
            )
        for invalid in ([1], {"origin": []}, {"origin": {"entry-ids": "invalid"}}):
            with self.assertRaisesRegex(ValueError, "suggestion"):
                operate(
                    self.settings,
                    secrets.token_hex(16),
                    dict(action="removed", rule=invalid),
                    clock=clock,
                )

    @format2_only("format2-live-files")
    def test_declined_guess_is_only_an_editing_draft_choice(self):
        self.seed()
        with self.client() as client:
            draft = client.post(
                "/api/drafts",
                json=dict(text="Willow club", declined_rules=["f000000000000001"]),
            ).json()
            self.assertEqual(draft["declined_rules"], ["f000000000000001"])
            self.assertEqual(draft["state"], "editing")
            response = client.patch(
                "/api/drafts/" + draft["id"], json=dict(declined_rules=[])
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["declined_rules"], ["f000000000000001"])
            for values in (["bad"], ["f000000000000001"] * 2):
                self.assertEqual(
                    client.patch(
                        "/api/drafts/" + draft["id"], json=dict(declined_rules=values)
                    ).status_code,
                    422,
                )
            self.assertEqual(
                client.get("/api/drafts/" + draft["id"]).json()["state"], "editing"
            )
        self.assertEqual(entries(load(self.ledger)), [])
        self.assertEqual(records(self.ledger), [])
        self.assertTrue(clean(self.ledger))
        self.assertEqual(self.calls(), [])

    def test_new_owner_rule_allocates_an_id_and_rejects_only_real_collisions(self):
        self.seed(False, [])
        self.activate_format3()
        proposed = payment_rule()
        proposed["id"] = None
        operation = secrets.token_hex(16)
        body = dict(action="made", rule=proposed)
        result = operate(self.settings, operation, body)
        saved = read_json(self.view / "data/forecast.json")[0]
        self.assertRegex(saved["id"], r"^[0-9a-f]{16}$")
        self.assertEqual(saved["description"], proposed["description"])
        self.assertEqual(len(result["changes"]), 1)
        self.assertTrue(operate(self.settings, operation, body)["replayed"])
        self.assertEqual(read_json(self.view / "data/forecast.json"), [saved])
        self.assertTrue(self.ledger_clean())
        with self.assertRaisesRegex(ValueError, "already exists"):
            operate(
                self.settings, secrets.token_hex(16), dict(action="made", rule=saved)
            )
        self.assertEqual(len(records(self.view)), 1)

    def test_schedule_notes_are_refused_on_rule_writes(self):
        rule = payment_rule()
        note = "Next payment 17 Dec"
        entry = as_entry(rule, id="a000000000000001", notes=[note])
        self.seed(rule, [entry])
        operations = (
            dict(
                action="made", rule={**rule, "id": "f000000000000002", "notes": [note]}
            ),
            dict(
                action="edited",
                rule_id=rule["id"],
                version=digest(rule),
                rule={"notes": [note]},
            ),
            dict(action="made", entry_id=entry["id"]),
        )
        with self.client(worker=False) as client:
            before = self.head(), self.bytes()
            for body in operations:
                with self.subTest(body=body):
                    response = client.post(
                        "/api/rules/operations/" + secrets.token_hex(16), json=body
                    )
                    self.assertEqual(response.status_code, 409, response.text)
                    self.assertIn(f'"{note}"', response.json()["detail"])
                    self.assertIn(rule["description"], response.json()["detail"])
                    self.assertEqual((self.head(), self.bytes()), before)
                    self.assertEqual(records(self.view), [])
        self.assertTrue(self.ledger_clean())

    def test_rule_edits_save_notes_about_other_dates(self):
        rule = payment_rule()
        self.seed(rule)
        notes = ["price rises in March", "paid 12 Nov by cash"]
        self.op("edited", rule_id=rule["id"], rule={"notes": notes})
        self.assertEqual(
            load(self.ledger)[self.ledger / "data/forecast.json"][0]["notes"], notes
        )

    def test_rules_compact_mode_slims_payload_and_supports_etag(self):
        fixed = payment_rule(day="2026-11-15")
        varying = store_rule(
            "f000000000000002",
            "2026-11-20",
            "Willow power",
            [posting("Expenses:Utilities", "80.00"), posting("Assets:Cash", "-80.00")],
            amount="varies",
            lifecycle="active",
            origin={
                "kind": "owner",
                "words": None,
                "entry-ids": [],
                "came-back": False,
            },
        )
        declarations = read_json(self.ledger / "data/accounts.json")
        declarations["accounts"]["Expenses:Utilities"] = {"category": None}
        dump(self.ledger / "data/accounts.json", declarations)
        months = ("2026-06", "2026-07", "2026-08", "2026-09", "2026-10")
        actual = []
        for idx, month in enumerate(months, 1):
            actual.append(
                as_entry(
                    fixed,
                    id=f"a00000000000000{idx}",
                    date=f"{month}-15",
                    rule=dict(id=fixed["id"], occurrence=f"{month}-15"),
                )
            )
            amount = f"{70 + idx * 5}.00"
            actual.append(
                store_entry(
                    f"b00000000000000{idx}",
                    f"{month}-20",
                    varying["description"],
                    [
                        posting("Expenses:Utilities", amount),
                        posting("Assets:Cash", "-" + amount),
                    ],
                    rule=dict(id=varying["id"], occurrence=f"{month}-20"),
                )
            )
        dump(self.ledger / "data/forecast.json", [fixed, varying])
        dump(self.ledger / "data/expenses/2026.json", actual)
        append(
            self.ledger,
            event(
                "rule",
                rule_action="made",
                rule_id=fixed["id"],
                request_id=secrets.token_hex(16),
                request_hash="a" * 64,
                rule_changes=[],
            ),
        )
        self.checkpoint("Seed fixed and varying rules with 5 payments each")
        with (
            patch("rules_service.snapshot", wraps=snapshot) as build,
            self.client(worker=False) as client,
        ):
            compact_resp = client.get("/api/rules?compact=1")
            self.assertEqual(compact_resp.status_code, 200)
            full_resp = client.get("/api/rules")
            self.assertEqual(full_resp.status_code, 200)
            # Both full and compact share one rules projection.
            self.assertEqual(build.call_count, 1)

            compact = compact_resp.json()
            full = full_resp.json()
            self.assertNotIn("history", compact)
            self.assertTrue(full["history"])
            self.assertNotEqual(compact_resp.headers["etag"], full_resp.headers["etag"])
            self.assertEqual(compact["defaultCurrency"], full["defaultCurrency"])
            self.assertEqual(compact["stamp"], full["stamp"])
            self.assertEqual(compact["projection"], full["projection"])

            by_id = {r["id"]: r for r in compact["rules"]}
            full_by_id = {r["id"]: r for r in full["rules"]}

            # Fixed rule keeps the 3 most recent payments in chronological order.
            c_fixed = by_id[fixed["id"]]
            self.assertEqual(len(full_by_id[fixed["id"]]["payments"]), 5)
            self.assertEqual(
                [p["date"] for p in c_fixed["payments"]],
                ["2026-08-15", "2026-09-15", "2026-10-15"],
            )
            self.assertEqual(
                c_fixed["last_payment"],
                dict(
                    id="a000000000000005",
                    date="2026-10-15",
                    rule=dict(id=fixed["id"], occurrence="2026-10-15"),
                ),
            )
            self.assertIn("postings", full_by_id[fixed["id"]]["last_payment"])

            # Varying rule keeps the 3 most recent payments (newest-first) and preserves varying details.
            c_varying = by_id[varying["id"]]
            self.assertEqual(len(full_by_id[varying["id"]]["payments"]), 5)
            self.assertEqual(
                [p["date"] for p in c_varying["payments"]],
                ["2026-10-20", "2026-09-20", "2026-08-20"],
            )
            self.assertEqual(
                c_varying["last_payment"],
                dict(
                    id="b000000000000005",
                    date="2026-10-20",
                    rule=dict(id=varying["id"], occurrence="2026-10-20"),
                ),
            )
            self.assertEqual(c_varying["varying"], full_by_id[varying["id"]]["varying"])
            for field in (
                "description",
                "date",
                "next_due",
                "rule_status",
                "version",
                "postings",
                "schedule",
                "lifecycle",
                "review",
                "review_state",
                "bill",
                "amount",
            ):
                self.assertEqual(c_varying[field], full_by_id[varying["id"]][field])

            # Conditional GET returns 304 Not Modified on matching ETag.
            unchanged = client.get(
                "/api/rules?compact=1",
                headers={"If-None-Match": compact_resp.headers["etag"]},
            )
            self.assertEqual((unchanged.status_code, unchanged.content), (304, b""))
            self.assertEqual(unchanged.headers["etag"], compact_resp.headers["etag"])
            self.assertEqual(build.call_count, 1)

    def test_compact_rule_exposes_all_paid_periods_for_backdated_payments(self):
        from rules_service import compact_rule

        fixed = payment_rule(day="2026-11-15")
        history = [
            # Oldest payment: unlinked confirmed payment resolved via period_for().
            as_entry(fixed, id="c000000000000001", date="2026-06-16"),
            # Remaining 4 payments: explicitly linked to the rule.
            *[
                as_entry(
                    fixed,
                    id=f"c00000000000000{i}",
                    date=f"2026-{month:02d}-15",
                    rule=dict(id=fixed["id"], occurrence=f"2026-{month:02d}-15"),
                )
                for i, month in enumerate((7, 8, 9, 10), start=2)
            ],
        ]
        self.seed(fixed, history)

        with self.client(worker=False) as client:
            resp = client.get("/api/rules?compact=1")
            self.assertEqual(resp.status_code, 200)
            c_fixed = next(r for r in resp.json()["rules"] if r["id"] == fixed["id"])
            # Wire payload keeps only the 3 most recent payments, while paid_periods covers all 5.
            self.assertEqual(
                [p["date"] for p in c_fixed["payments"]],
                ["2026-08-15", "2026-09-15", "2026-10-15"],
            )
            self.assertEqual(
                c_fixed["paid_periods"],
                [
                    "2026-06-15",
                    "2026-07-15",
                    "2026-08-15",
                    "2026-09-15",
                    "2026-10-15",
                ],
            )

        # Rules with <= 3 payments do not attach redundant paid_periods.
        short = compact_rule(
            dict(
                fixed,
                payments=[
                    dict(id="d1", date="2026-09-15"),
                    dict(id="d2", date="2026-10-15"),
                ],
            )
        )
        self.assertNotIn("paid_periods", short)
