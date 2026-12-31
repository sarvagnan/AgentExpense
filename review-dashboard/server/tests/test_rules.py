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
    entry as store_entry,
    metadata,
    operate,
    posting,
    ready,
    rule as store_rule,
)
from store import dump, entries, load, read_json
from audit import append, event, records
from build_dashboard_data import build_data
from drafts import Drafts
from ledger_lock import ledger_lock
from rules_service import (
    compact_rule,
    digest,
    linked_rule,
    queue_bill,
    queue_usual,
    snapshot,
)
from transactions import Transaction
from payment_matches import (
    common_words,
    due_choices,
    options,
    preview,
    rule_candidates,
)
from replacements import correction_rules, entry_hash
from corrections import apply, wire_entry
from retention_service import Retention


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
        result = self.save_add(drafts, draft, draft["proposal"])
        drafts.completed(draft, result)
        return drafts, draft, result

    def hand_payment(self, drafts, text, day=None, *, description="Willow club"):
        draft = drafts.create(text)
        drafts.save_time(draft)
        proposal = ready(new=False)
        proposal["attachment-names"] = []
        proposal["entry"]["description"] = description
        if day is not None:
            proposal["entry"]["date"] = day
        draft.update(
            proposal=proposal,
            finished_by=dict(actor="user", reason="agent unavailable"),
        )
        drafts.put(draft)
        result = self.save_add(drafts, draft, proposal)
        drafts.completed(draft, result)
        return result

    def test_match_changed_categories_and_payer(self):
        rule = payment_rule()
        accounts = {
            a: metadata(a, kind="cash", currency="INR")
            for a in ["Assets:Cash", "Assets:Travel"]
        }
        paid = store_entry(
            "d000000000000002",
            rule["date"],
            "Willow club",
            [
                posting("Expenses:Food", "88.00"),
                posting("Expenses:Travel", "20.00"),
                posting("Assets:Travel", "-108.00"),
            ],
        )
        hits = rule_candidates(rule, [paid], accounts)
        self.assertEqual(hits[0]["changes"], ["amount", "paying account", "categories"])
        for bad in [
            dict(paid, date="2026-09-15"),
            dict(paid, status="pending"),
            dict(paid, rule=dict(id=rule["id"], occurrence=rule["date"])),
        ]:
            self.assertFalse(rule_candidates(rule, [bad], accounts))
        for bad in [
            dict(rule, lifecycle="paused"),
            dict(rule, bill={"amount": "10.00"}),
        ]:
            self.assertFalse(rule_candidates(bad, [paid], accounts))

    def test_offers_require_more_than_paying_account_or_common_word(self):
        payer = "Liabilities:Card:Harbour"
        accounts = {
            payer: metadata(
                payer,
                kind="card",
                currency="INR",
                label="Harbour Credit",
                aliases=["Blue Pass"],
            )
        }
        rule = payment_rule()
        rule["description"] = "Flat rent — Harbour Credit — Blue Pass"
        rule["postings"] = [
            posting("Expenses:Food", "100.00"),
            posting(payer, "-100.00"),
        ]
        candidates = [
            as_entry(
                dict(rule, description="Corner shop — Harbour Credit"), id="1" * 16
            ),
            as_entry(dict(rule, description="Flat painting — Blue Pass"), id="2" * 16),
            as_entry(dict(rule, description="Flat maintenance — Harbour"), id="3" * 16),
            as_entry(dict(rule, description="Flat rent — Blue Pass"), id="4" * 16),
            as_entry(dict(rule, description="Payment — Blue Pass"), id="5" * 16),
            as_entry(dict(rule, description="Stationery — Blue Pass"), id="6" * 16),
        ]
        for index in (0, 1, 2, 5):
            candidates[index]["postings"][0]["account"] = "Expenses:Travel"
        candidates[1]["postings"][0]["amount"] = "80.00"
        candidates[1]["postings"][1]["amount"] = "-80.00"
        candidates[2]["date"] = "2026-10-16"
        candidates[2]["postings"][0]["amount"] = "90.00"
        candidates[2]["postings"][1]["amount"] = "-90.00"
        self.assertEqual(
            [item["id"] for item in rule_candidates(rule, candidates, accounts)],
            ["4" * 16, "5" * 16],
        )
        # The dialog stays broader, with the real matches first.
        common = common_words([rule, *candidates], accounts)
        listed = [c["id"] for c in due_choices(rule, candidates, accounts, [], common)]
        self.assertEqual(listed[:2], ["4" * 16, "5" * 16])
        self.assertIn("1" * 16, listed[2:])

    def test_automatic_varying_link_ignores_the_paying_accounts_name(self):
        rule = dict(payment_rule(), amount="varies", description="Willow club — Cash")
        paid = as_entry(dict(rule, description="Corner shop — Cash"), id="d" * 16)
        accounts = {"Assets:Cash": metadata("Assets:Cash", kind="cash", currency="INR")}
        self.assertIsNone(linked_rule(paid, [rule], accounts, set()))

    def test_match_combined_keeps_one_charge_and_two_histories(self):
        self.match_combined()

    def test_restore_combined_payment_after_its_first_rule_was_deleted(self):
        self.match_combined(deleted_rule="first")

    def test_restore_combined_payment_after_its_second_rule_was_deleted(self):
        self.match_combined(deleted_rule="second")

    def match_combined(self, deleted_rule=None):
        first = payment_rule()
        second = payment_rule(amount="40.00")
        second.update(id="f000000000000002", description="Willow club lessons")
        paid = store_entry(
            "d000000000000002",
            first["date"],
            "Willow club and lessons",
            [posting("Expenses:Food", "140.00"), posting("Assets:Cash", "-140.00")],
        )
        dump(self.ledger / "data/forecast.json", [first, second])
        self.seed(False, [paid])
        with self.client(worker=False) as client:
            path = "/api/payment-matches"
            result = client.get(path, params=dict(target=first["id"])).json()
            self.assertEqual(result["candidates"][0]["also"][0]["id"], second["id"])
            selection = dict(payment=paid["id"], due_date=first["date"])
            body = dict(
                operation=secrets.token_hex(16),
                target=first["id"],
                issue="",
                version=result["version"],
                selection=dict(selection, also=second["id"]),
            )
            self.assertEqual(
                client.post(
                    path,
                    json=dict(body, selection=dict(selection, also=first["id"])),
                ).status_code,
                409,
            )
            saved = client.post(path, json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertTrue(client.post(path, json=body).json()["replayed"])
            self.assertEqual(len(entries(load(self.view))), 1)
            state = snapshot(self.settings)
            for rule in state["rules"]:
                self.assertEqual(rule["next_due"], "2026-11-15")
                self.assertEqual(rule["last_payment"]["id"], paid["id"])
                self.assertEqual(
                    rule["payments"],
                    [
                        dict(
                            id=paid["id"],
                            date=paid["date"],
                            rule=dict(id=rule["id"], occurrence=paid["date"]),
                        )
                    ],
                )
            self.assertFalse(client.get(path).json()["rules"])
            current = entries(load(self.view))[0]
            deleted = self.retention(
                client,
                action="delete",
                entry_id=paid["id"],
                version=entry_hash(current),
            )
            for rule in snapshot(self.settings)["rules"]:
                self.assertEqual(rule["next_due"], paid["date"])
                self.assertFalse(rule["payments"])
            if deleted_rule is None:
                self.retention(client, action="restore", item_id=deleted["item_id"])
                self.assertEqual(snapshot(self.settings)["rules"], state["rules"])
                return
            missing, kept = (
                (first, second) if deleted_rule == "first" else (second, first)
            )
            path = self.view / "data/forecast.json"
            remaining = [r for r in read_json(path) if r["id"] != missing["id"]]
            self.hand_edit(lambda tree: dump(tree / "data/forecast.json", remaining))
            result = self.retention(
                client, action="restore", item_id=deleted["item_id"]
            )
            self.assertEqual(result["unlinked_rules"], [missing["id"]])
            restored = entries(load(self.view))[0]
            link = dict(id=kept["id"], occurrence=paid["date"])
            self.assertEqual(restored, dict(current, rule=link))
            (rule,) = snapshot(self.settings)["rules"]
            self.assertEqual(rule["next_due"], "2026-11-15")
            self.assertEqual([p["id"] for p in rule["payments"]], [paid["id"]])
            self.retention(
                client,
                action="delete",
                entry_id=paid["id"],
                version=entry_hash(restored),
            )
            (rule,) = snapshot(self.settings)["rules"]
            self.assertEqual(rule["next_due"], paid["date"])

    def test_match_changed_payment_once(self):
        rule = payment_rule()
        paid = store_entry(
            "d000000000000002",
            rule["date"],
            "Willow club with lunch",
            [
                posting("Expenses:Food", "88.00"),
                posting("Expenses:Food", "20.00"),
                posting("Assets:Cash", "-108.00"),
            ],
        )
        self.seed(rule, [paid])
        with self.client(worker=False) as client:
            path = "/api/payment-matches"
            preview = client.get(path, params=dict(target=rule["id"]))
            self.assertEqual(preview.status_code, 200, preview.text)
            self.assertIn("amount", preview.json()["candidates"][0]["changes"])
            selection = dict(payment=paid["id"], due_date=rule["date"])
            body = dict(
                target=rule["id"],
                issue="",
                operation=secrets.token_hex(16),
                version=preview.json()["version"],
                selection=selection,
            )
            for wrong in ("unknown", dict(selection, due_date="2026-10-16")):
                self.assertEqual(
                    client.post(path, json=dict(body, selection=wrong)).status_code, 409
                )
            saved = client.post(path, json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertTrue(client.post(path, json=body).json()["replayed"])
            self.assertEqual(
                client.post(
                    path, json=dict(body, operation=secrets.token_hex(16))
                ).status_code,
                409,
            )
            updated = load(self.view)
            self.assertEqual(
                entries(updated)[0]["rule"],
                dict(id=rule["id"], occurrence=rule["date"]),
            )
            new = updated[self.view / "data/forecast.json"][0]
            self.assertEqual(new["date"], "2026-11-15")
            self.assertEqual(new["postings"], rule["postings"])
            original = entries(updated)[0]
            edited = dict(original, notes=["Receipt checked"])
            outcome = correction_rules(updated, self.view, original, edited)
            self.assertEqual(outcome["status"], "kept")
            self.assertEqual(edited["rule"], original["rule"])

    def match_ledger(self, day, *payments, rule=None):
        """A rule and its unlinked payments, given as (id digit, payment date)."""
        rule = rule or payment_rule(day=day)
        self.fresh_ledger()
        self.seed(
            rule,
            [as_entry(rule, id=digit * 16, date=paid) for digit, paid in payments],
        )
        return rule

    def test_payment_summary_reused_only_for_same_app_and_revision(self):
        path = "/api/payment-matches"
        rule = self.match_ledger("2026-11-15", ("1", "2026-11-14"))
        self.activate_format3()
        expected = preview(self.settings)
        self.assertEqual([r["target"] for r in expected["rules"]], [rule["id"]])
        with patch("payment_matches.options", wraps=options) as build:
            with self.client(worker=False) as client:
                cold = client.get(path)
                self.assertEqual(cold.json(), expected)
                warm = client.get(path, params=dict(target="", issue="", payment=""))
                self.assertEqual(warm.content, cold.content)
                self.assertEqual(build.call_count, 1)

                self.assertEqual(
                    client.get(path, params={"payment": "2" * 16}).json(), {"rules": []}
                )
                self.assertEqual(
                    client.get(path, params={"issue": "missing"}).status_code, 409
                )
                self.assertIn(
                    "candidates", client.get(path, params={"target": rule["id"]}).json()
                )
                self.assertEqual(client.get(path).content, cold.content)
                self.assertEqual(build.call_count, 4)

            with self.client(worker=False) as other:
                self.assertEqual(other.get(path).content, cold.content)
                self.assertEqual(build.call_count, 5)
                saved = self.settle(other, "1", rule["date"])
                self.assertEqual(saved.status_code, 200, saved.text)
                self.assertEqual(other.get(path).json(), {"rules": []})

    def test_payment_summary_keeps_captured_revision_during_save(self):
        path = "/api/payment-matches"
        rule = self.match_ledger("2026-11-15", ("1", "2026-11-14"))
        started, release = threading.Event(), threading.Event()

        def held(*args, **kwargs):
            started.set()
            self.assertTrue(release.wait(15))
            return options(*args, **kwargs)

        with self.client(worker=False) as client, ThreadPoolExecutor(1) as pool:
            with patch("payment_matches.options", side_effect=held):
                pending = pool.submit(client.get, path)
                try:
                    self.assertTrue(started.wait(5))
                    self.op("paused", rule_id=rule["id"])
                finally:
                    release.set()
                before = pending.result(timeout=5).json()
            self.assertEqual([r["target"] for r in before["rules"]], [rule["id"]])
            self.assertEqual(client.get(path).json(), {"rules": []})

    def test_dismiss_payment_is_checked_replayable_and_reversible(self):
        path = "/api/payment-matches"
        rule = self.match_ledger("2026-11-15", ("2", "2026-11-11"), ("1", "2026-11-15"))
        target = rule["id"]
        identity = "1" * 16
        with self.client(worker=False) as client:
            offer = client.get(path).json()["rules"][0]["candidate"]
            self.assertEqual(offer["id"], identity)
            body = dict(
                operation=secrets.token_hex(16),
                target=target,
                issue="",
                version=offer["version"],
                selection=dict(payment=identity, action="dismiss"),
            )
            self.assertEqual(
                client.post(path, json=dict(body, version="old")).status_code, 409
            )
            saved = client.post(path, json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertTrue(client.post(path, json=body).json()["replayed"])
            next_offer = client.get(path).json()["rules"][0]["candidate"]
            self.assertEqual(next_offer["id"], "2" * 16)
            self.assertEqual(
                client.get(path, params=dict(payment=identity)).json(), {"rules": []}
            )
        with self.client(worker=False) as client:
            data = client.get(path, params=dict(target=target)).json()
            self.assertEqual(data["candidates"][-1]["id"], identity)
            self.assertTrue(data["candidates"][-1]["dismissed"])
            undo = dict(
                body,
                operation=secrets.token_hex(16),
                version=saved.json()["version"],
                selection=dict(payment=identity, action="undo"),
            )
            undone = client.post(path, json=undo)
            self.assertEqual(undone.status_code, 200, undone.text)
            self.assertTrue(client.post(path, json=undo).json()["replayed"])
            self.assertEqual(
                client.get(path).json()["rules"][0]["candidate"]["id"], identity
            )
            restored = client.get(path).json()["rules"][0]["candidate"]
            again = client.post(
                path,
                json=dict(
                    body, operation=secrets.token_hex(16), version=restored["version"]
                ),
            )
            self.assertEqual(again.status_code, 200, again.text)

            def set_notes(tree):
                file = tree / "data/expenses/2026.json"
                rows = read_json(file)
                next(e for e in rows if e["id"] == identity)["notes"] = [
                    "Checked receipt"
                ]
                dump(file, rows)

            self.hand_edit(set_notes)
            self.assertEqual(
                client.get(path, params=dict(payment=identity)).json(), {"rules": []}
            )
            # Undo still works after a note edit, and only once.
            late = dict(
                undo, operation=secrets.token_hex(16), version=again.json()["version"]
            )
            self.assertEqual(client.post(path, json=late).status_code, 200)
            repeated = client.post(path, json=dict(late, operation="e" * 32))
            self.assertEqual(repeated.status_code, 409)
            offer = client.get(path).json()["rules"][0]["candidate"]
            last = client.post(
                path,
                json=dict(
                    body, operation=secrets.token_hex(16), version=offer["version"]
                ),
            )
            self.assertEqual(last.status_code, 200, last.text)
            history = client.get("/api/review/details").json()["observations"]
            self.assertIn("isn’t the payment for", history[-1]["detail"])
            result = self.settle(client, "1", rule["date"])
            self.assertEqual(result.status_code, 200, result.text)

        from payment_matches import match_decisions

        self.assertNotIn(
            (target, identity), match_decisions(records(self.view, check=True))
        )

    def test_dismissed_payment_no_longer_counts_as_the_rules_own(self):
        from rules_service import preview_bulk

        rule = self.match_ledger("2026-11-15", ("1", "2026-11-15"))
        path = "/api/payment-matches"

        def shown():
            row = snapshot(self.settings)["rules"][0]
            return row["rule_status"], (row["last_payment"] or {}).get("id")

        self.assertEqual(shown(), ("stale", "1" * 16))
        self.assertEqual(len(preview_bulk(self.view, "catch-up")), 1)
        with self.client(worker=False) as client:
            offer = client.get(path).json()["rules"][0]["candidate"]
            body = dict(
                operation=secrets.token_hex(16),
                target=rule["id"],
                issue="",
                version=offer["version"],
                selection=dict(payment="1" * 16, action="dismiss"),
            )
            saved = client.post(path, json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
            status, last = shown()
            self.assertNotEqual(status, "stale")
            self.assertIsNone(last)
            self.assertEqual(preview_bulk(self.view, "catch-up"), [])
            undo = dict(
                body,
                operation=secrets.token_hex(16),
                version=saved.json()["version"],
                selection=dict(payment="1" * 16, action="undo"),
            )
            self.assertEqual(client.post(path, json=undo).status_code, 200)
        self.assertEqual(shown(), ("stale", "1" * 16))

    def decide_match(self, client, digit, action="dismiss", version=None):
        """Turn an offered payment down, or undo that, as Forecast does."""
        path = "/api/payment-matches"
        rule_id = payment_rule()["id"]
        if version is None:
            offer = client.get(path).json()["rules"][0]["candidate"]
            self.assertEqual(offer["id"], digit * 16)
            version = offer["version"]
        saved = client.post(
            path,
            json=dict(
                operation=secrets.token_hex(16),
                target=rule_id,
                issue="",
                version=version,
                selection=dict(payment=digit * 16, action=action),
            ),
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        return saved.json()["version"]

    def published_rule(self, day="2026-10-10"):
        """The rule as the dashboard core builds it for Add and for Forecast."""
        output = self.base / ("published-" + secrets.token_hex(4))
        build_data(self.view, output, day, self.application)
        rule = read_json(output / "app/data/add-patterns.json")["rules"][0]
        items = read_json(output / "app/data/dashboard.json")["forecast"]["items"]
        return rule, next(i for i in items if i["description"] == rule["description"])

    def readers(self):
        """The unlinked and linked payments each reader counts for the rule."""
        shown = snapshot(self.settings)["rules"][0]
        add, forecast = self.published_rule()
        # Any edit saves the estimate the core works out from the same payments.
        self.op("edited", rule_id=shown["id"], rule={"notes": [secrets.token_hex(4)]})
        estimate = self.stored("data/forecast.json")[0]["postings"][0]["amount"]
        ranges = {
            tuple(float(source["varying"][key]) for key in ("min", "max"))
            for source in (shown, add, forecast)
        }
        ids = {
            tuple(sorted(row["id"][0] for row in source["payments"]))
            for source in (shown, add)
        }
        return ranges, ids, float(estimate)

    def test_every_reader_leaves_out_the_same_dismissed_payment(self):
        rule = dict(payment_rule(), amount="varies")
        paid = [
            as_entry(rule, id="1" * 16, date="2026-09-15"),
            as_entry(
                dict(rule, description="Willow gifts"), id="2" * 16, date="2026-10-14"
            ),
        ]
        paid[0]["rule"] = dict(id=rule["id"], occurrence="2026-09-15")
        for row, value in zip(paid[1]["postings"], ("900.00", "-900.00"), strict=True):
            row["amount"] = value
        self.seed(rule, paid)
        counted = ({(100.0, 900.0)}, {("1", "2")}, 500.0)
        left_out = ({(100.0, 100.0)}, {("1",)}, 100.0)

        def rename(tree):
            file = tree / "data/expenses/2026.json"
            rows = read_json(file)
            rows[1]["description"] = "Willow club gifts"
            dump(file, rows)

        with self.client(worker=False) as client:
            self.assertEqual(self.readers(), counted)
            version = self.decide_match(client, "2")
            self.assertEqual(self.readers(), left_out)
            self.decide_match(client, "2", "undo", version)
            self.assertEqual(self.readers(), counted)
            self.decide_match(client, "2")
            self.assertEqual(self.readers(), left_out)
            self.hand_edit(rename)
            self.assertEqual(self.readers(), counted)
            self.decide_match(client, "2")
            self.assertEqual(self.readers(), left_out)
        # The period is free, so the real payment is added without "another anyway".
        self.add_direct(date="2026-10-15", amount="110.00")
        saved = self.stored("data/forecast.json")[0]
        self.assertEqual(saved["date"], "2026-11-15")
        self.assertEqual(saved["postings"][0]["amount"], "105.00")

    def test_turning_a_payment_down_corrects_the_saved_estimate_at_once(self):
        postings = [
            posting("Expenses:Food", "500.00"),
            posting("Assets:Cash", "-500.00"),
        ]
        rule = dict(payment_rule("2026-10-15"), amount="varies", postings=postings)
        paid = [as_entry(payment_rule(), id="1" * 16, date="2026-09-15")]
        paid[0]["rule"] = dict(id=rule["id"], occurrence="2026-09-15")
        paid.append(as_entry(payment_rule(), id="2" * 16, date="2026-10-14"))
        for row, value in zip(paid[1]["postings"], ("900.00", "-900.00"), strict=True):
            row["amount"] = value
        self.seed(rule, paid)

        def amounts():
            saved = self.stored("data/forecast.json")[0]
            forecast = self.published_rule()[1]
            return saved["postings"][0]["amount"], float(forecast["amount"])

        with self.client(worker=False) as client:
            self.assertEqual(amounts(), ("500.00", 500.0))
            version = self.decide_match(client, "2")
            self.assertEqual(amounts(), ("100.00", 100.0))
            version = self.decide_match(client, "2", "undo", version)
            self.assertEqual(amounts(), ("500.00", 500.0))
            self.decide_match(client, "2", version=version)
            self.assertEqual(amounts(), ("100.00", 100.0))
        changes = [
            [(c["id"], c["after"]["postings"][0]["amount"]) for c in r["rule_changes"]]
            for r in records(self.view, check=True)
            if r["kind"] == "rule"
        ]
        self.assertEqual(
            changes, [[(rule["id"], value)] for value in ("100.00", "500.00", "100.00")]
        )

    def test_the_real_payment_is_added_after_the_wrong_one_was_dismissed(self):
        self.match_ledger("2026-10-15", ("1", "2026-10-14"))
        with self.client(worker=False) as client:
            self.decide_match(client, "1")
        self.add_direct(date="2026-10-16")
        saved = entries(self.load())[-1]
        self.assertEqual(saved["rule"]["occurrence"], "2026-10-15")
        self.assertEqual(self.stored("data/forecast.json")[0]["date"], "2026-11-15")

    def test_catch_up_never_moves_past_a_dismissed_payment(self):
        from rules_service import preview_bulk

        for bulk in (False, True):
            with self.subTest(bulk=bulk):
                self.match_ledger(
                    "2026-11-15", ("1", "2026-10-16"), ("2", "2026-11-16")
                )
                with self.client(worker=False) as client:
                    self.decide_match(client, "2")
                self.op(
                    "edited", rule_id=payment_rule()["id"], rule={"date": "2026-10-15"}
                )
                proposed = preview_bulk(self.view, "catch-up")
                self.assertEqual([row["after"] for row in proposed], ["2026-11-15"])
                if bulk:
                    self.op("catch-up", selected=[row["key"] for row in proposed])
                else:
                    self.op("catch-up", rule_id=payment_rule()["id"])
                self.assertEqual(
                    self.stored("data/forecast.json")[0]["date"], "2026-11-15"
                )

    def test_a_dismissed_payment_can_start_a_rule_of_its_own(self):
        from recurring import detect
        from rules_commands import effect, ledger_facts

        rule = payment_rule(life="paused")
        rows = [
            as_entry(rule, id=digit * 16, date=day)
            for digit, day in (("1", "2026-09-15"), ("2", "2026-10-15"))
        ]
        documents = self.load()
        documents[self.ledger / "data/forecast.json"] = [rule]
        accounts = documents[self.ledger / "data/accounts.json"]["accounts"]
        for dismissed, found in (({}, 0), ({rule["id"]: {"1" * 16, "2" * 16}}, 1)):
            with self.subTest(found=found):
                made, suggested = detect(
                    rows, [rule], accounts, {}, "2026-10-20", dismissed
                )
                self.assertEqual(len(made) + len(suggested), found)
                facts = ledger_facts(self.ledger, documents, rows, dismissed)
                result = effect({"detect": "2026-10-20"}, facts)["result"]
                self.assertEqual(
                    len(result["rules"]) - 1 + len(result["suggestions"]), found
                )

    def test_a_rule_named_only_by_payment_words_finds_its_payments(self):
        rule = dict(payment_rule(), amount="varies", description="Loan — Cash")
        names = (
            ("1", "Loan", "120"),
            ("2", "Home loan", "900"),
            ("3", "Corner — Cash", "900"),
        )
        rows = []
        for digit, name, value in names:
            row = as_entry(
                dict(rule, description=name), id=digit * 16, date="2026-09-15"
            )
            row["postings"][0]["amount"] = value + ".00"
            row["postings"][1]["amount"] = "-" + value + ".00"
            rows.append(row)
        self.seed(rule, rows)
        self.assertEqual(self.readers(), ({(120.0, 120.0)}, {("1",)}, 120.0))

    def test_payment_amount_change_brings_back_dismissed_offer(self):
        target = self.match_ledger("2026-11-15", ("1", "2026-11-15"))["id"]
        path = "/api/payment-matches"
        with self.client(worker=False) as client:
            entry = client.get(path).json()["rules"][0]["candidate"]
            saved = client.post(
                path,
                json=dict(
                    target=target,
                    version=entry["version"],
                    issue="",
                    operation=secrets.token_hex(16),
                    selection=dict(payment=entry["id"], action="dismiss"),
                ),
            )
            self.assertEqual(saved.status_code, 200, saved.text)

            def change_amount(tree):
                file = tree / "data/expenses/2026.json"
                rows = read_json(file)
                rows[0]["postings"][0]["amount"] = "112.00"
                rows[0]["postings"][1]["amount"] = "-112.00"
                dump(file, rows)

            self.hand_edit(change_amount)
            candidate = client.get(path).json()["rules"][0]["candidate"]
            self.assertEqual(candidate["id"], entry["id"])
            self.assertEqual(candidate["amount"], "112.00")

    def declare_travel(self):
        path = self.ledger / "data/accounts.json"
        accounts = read_json(path)
        accounts["accounts"]["Expenses:Travel"] = {"category": None}
        dump(path, accounts)

    def due_dates(self, client, digit):
        """The due dates offered for one payment, as {date: (next due, skipped)}."""
        choice = client.get(
            "/api/payment-matches", params=dict(target="f" + "0" * 14 + "1")
        )
        if choice.status_code != 200:
            return {}
        found = [c for c in choice.json()["candidates"] if c["id"] == digit * 16]
        return {
            d["date"]: (d["next_due"], d["skipped"])
            for c in found
            for d in c["due_dates"]
        }

    def settle(self, client, digit, due):
        path = "/api/payment-matches"
        target = "f" + "0" * 14 + "1"
        body = dict(
            operation=secrets.token_hex(16),
            target=target,
            issue="",
            version=client.get(path, params=dict(target=target)).json()["version"],
            selection=dict(payment=digit * 16, due_date=due),
        )
        return client.post(path, json=body)

    def rule_state(self):
        rule = snapshot(self.settings)["rules"][0]
        return rule["next_due"], rule["rule_status"] == "stale"

    def linked_due(self, digit):
        entry = next(e for e in entries(load(self.view)) if e["id"] == digit * 16)
        return (entry["rule"] or {}).get("occurrence")

    def retention(self, client, **request):
        url = "/api/retention/operations/" + secrets.token_hex(16)
        response = client.post(url, json=request)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def delete(self, client, digit):
        entry = next(e for e in entries(load(self.view)) if e["id"] == digit * 16)
        return self.retention(
            client, action="delete", entry_id=entry["id"], version=entry_hash(entry)
        )["item_id"]

    def test_match_a_late_payment_to_an_earlier_due_date(self):
        # Paid three days after the November due date, for October.
        self.match_ledger("2026-11-15", ("2", "2026-11-14"), ("1", "2026-11-18"))
        with self.client(worker=False) as client:
            offered = self.due_dates(client, "1")
            self.assertEqual(offered["2026-10-15"], ("2026-11-15", []))
            self.assertEqual(offered["2026-11-15"], ("2026-12-15", []))
            self.assertNotIn("2026-08-15", offered, "More than two months late")
            saved = self.settle(client, "1", "2026-10-15")
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(self.linked_due("1"), "2026-10-15")
            self.assertEqual(self.rule_state(), ("2026-11-15", False))
            # The settled due date is no longer offered, and the server refuses it.
            self.assertNotIn("2026-10-15", self.due_dates(client, "2"))
            self.assertEqual(self.settle(client, "2", "2026-10-15").status_code, 409)
            item = self.delete(client, "1")
            self.assertEqual(self.rule_state()[0], "2026-11-15")
            self.retention(client, action="restore", item_id=item)
            self.assertEqual(self.linked_due("1"), "2026-10-15")
            self.assertEqual(self.rule_state()[0], "2026-11-15")
            # November is still unpaid, so its own earlier-dated payment moves the rule on.
            self.assertEqual(self.settle(client, "2", "2026-11-15").status_code, 200)
            self.assertEqual(self.rule_state(), ("2026-12-15", False))

    def test_match_a_payment_to_a_later_due_date_and_undo_the_skip(self):
        self.match_ledger("2026-11-15", ("1", "2026-11-14"))
        with self.client(worker=False) as client:
            self.assertEqual(
                self.due_dates(client, "1")["2026-12-15"],
                ("2027-01-15", ["2026-11-15"]),
            )
            self.assertEqual(self.settle(client, "1", "2026-12-15").status_code, 200)
            self.assertEqual(self.rule_state(), ("2027-01-15", False))
            item = self.delete(client, "1")
            self.assertEqual(self.rule_state()[0], "2026-11-15")
            self.retention(client, action="restore", item_id=item)
            self.assertEqual(self.rule_state()[0], "2027-01-15")

    def test_move_a_linked_payment_to_another_due_date(self):
        self.match_ledger("2026-10-15", ("1", "2026-10-15"), ("2", "2026-10-20"))
        with self.client(worker=False) as client:
            self.assertEqual(self.settle(client, "1", "2026-10-15").status_code, 200)
            self.assertEqual(self.settle(client, "2", "2026-11-15").status_code, 200)
            self.assertEqual(self.rule_state()[0], "2026-12-15")
            offered = self.due_dates(client, "2")
            self.assertNotIn("2026-10-15", offered)
            self.assertNotIn("2026-11-15", offered)
            # Freeing November leaves it due again; October stays paid.
            self.assertEqual(offered["2026-09-15"], ("2026-11-15", []))
            self.assertEqual(offered["2026-12-15"], ("2027-01-15", ["2026-11-15"]))
            self.assertEqual(self.settle(client, "2", "2026-09-15").status_code, 200)
            self.assertEqual(self.rule_state()[0], "2026-11-15")
            self.delete(client, "2")
            self.assertEqual(self.rule_state()[0], "2026-11-15")

    def test_delete_after_moving_a_payment_returns_the_first_unpaid_due_date(self):
        for first, second, due in (
            ("2026-11-15", "2026-12-15", "2027-01-15"),
            ("2026-12-15", "2026-11-15", "2026-12-15"),
        ):
            with self.subTest(first=first, second=second):
                self.match_ledger("2026-11-15", ("1", "2026-11-15"))
                with self.client(worker=False) as client:
                    self.assertEqual(self.settle(client, "1", first).status_code, 200)
                    self.assertEqual(self.settle(client, "1", second).status_code, 200)
                    self.assertEqual(self.rule_state()[0], due)
                    self.delete(client, "1")
                    self.assertEqual(self.rule_state()[0], "2026-11-15")

    def test_matching_payment_without_a_link_already_covers_its_due_date(self):
        self.match_ledger("2026-11-15", ("1", "2026-10-15"), ("2", "2026-11-12"))
        with self.client(worker=False) as client:
            self.assertIn("2026-10-15", self.due_dates(client, "1"))
            self.assertNotIn("2026-10-15", self.due_dates(client, "2"))

    def test_next_payment_advances_after_a_late_one(self):
        self.match_ledger("2026-11-15", ("1", "2026-11-18"))
        with self.client(worker=False) as client:
            saved = self.settle(client, "1", "2026-10-15")
            self.assertEqual(saved.status_code, 200, saved.text)
        _, _, result = self.add_direct(date="2026-11-16")
        self.assertEqual(result["rule"]["occurrence"], "2026-11-15")
        self.assertEqual(result["next_due"], "2026-12-15")

    def test_correction_keeps_or_returns_a_chosen_due_date(self):
        self.declare_travel()
        self.match_ledger("2026-11-15", ("1", "2026-11-14"))
        with self.client(worker=False) as client:
            self.assertEqual(self.settle(client, "1", "2026-12-15").status_code, 200)
        for change, status, link, due in (
            (dict(date="2026-11-13"), "kept", "2026-12-15", "2027-01-15"),
            (
                dict(
                    postings=[
                        posting("Expenses:Travel", "9.00"),
                        posting("Assets:Cash", "-9.00"),
                    ]
                ),
                "dropped",
                None,
                "2026-11-15",
            ),
        ):
            with self.subTest(status=status):
                documents = load(self.view)
                before = entries(documents)[0]
                after = {**deepcopy(before), **change}
                outcome = correction_rules(documents, self.view, before, after)
                self.assertEqual(outcome["status"], status)
                self.assertEqual(outcome["next_due"], due)
                expected = link and dict(id=before["rule"]["id"], occurrence=link)
                self.assertEqual(after["rule"], expected)

    def test_edit_sources_and_split_postings(self):
        self.declare_travel()
        self.seed()
        filed = self.ledger / "Bills/2026-10-15/lease.pdf"
        filed.parent.mkdir(parents=True, exist_ok=True)
        filed.write_bytes(b"%PDF-1.4 fictional lease")
        self.checkpoint("Fictional lease")
        rule = snapshot(self.settings)["rules"][0]

        def edit(**form):
            current = snapshot(self.settings)["rules"][0]
            self.op("edited", rule_id=rule["id"], version=current["version"], rule=form)
            return snapshot(self.settings)["rules"][0]

        sources = ["Bills/2026-10-15/lease.pdf", "Lease, page 2"]
        self.assertEqual(edit(evidence=sources)["evidence"], sources)
        for bad in (
            ["Bills/2026-10-15/missing.pdf"],
            ["Bills/../ledger.json"],
            ["Lease", "Lease"],
            [" "],
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                edit(evidence=bad)
        self.assertEqual(edit(evidence=sources[1:])["evidence"], sources[1:])
        split = [
            posting("Expenses:Food", "60.00"),
            posting("Expenses:Travel", "40.00"),
            posting("Assets:Cash", "-100.00"),
        ]
        self.assertEqual(len(edit(postings=split)["postings"]), 3)
        with self.assertRaisesRegex(ValueError, "balance"):
            edit(postings=[*split[:2], posting("Assets:Cash", "-99.00")])
        self.assertEqual(len(snapshot(self.settings)["rules"][0]["postings"]), 3)

    def test_split_usual_payment_balances_with_exact_payer_and_stable_remainder(self):
        from decimal import Decimal
        from rules_service import wire_proposal

        template = payment_rule()
        for code, original, typed, shares in (
            ("INR", "20.00", "15.01", ("7.50", "7.51")),
            ("KWD", "20.000", "15.001", ("7.500", "7.501")),
            ("JPY", "20", "15", ("7", "8")),
        ):
            with self.subTest(currency=code):
                template["postings"] = [
                    posting("Expenses:Food", "10.00", code),
                    posting("Expenses:Travel", "10.00", code),
                    posting("Assets:Cash", "-" + original, code),
                ]
                proposal, _ = wire_proposal(
                    template,
                    "2026-10-15",
                    [],
                    self.ledger,
                    {"amount": typed},
                    accounts={"Assets:Cash": {"kind": "cash", "currency": code}},
                )
                amounts = [Decimal(p["amount"]) for p in proposal["entry"]["postings"]]
                self.assertEqual(amounts, list(map(Decimal, (*shares, "-" + typed))))
                self.assertEqual(sum(amounts), 0)

        def usual(typed, currency):
            return wire_proposal(
                template,
                "2026-10-15",
                [],
                self.ledger,
                {"amount": typed},
                accounts={"Assets:Cash": {"kind": "cash", "currency": currency}},
            )[0]

        with (
            self.subTest(share="nothing left for one category"),
            self.assertRaisesRegex(ValueError, "too small to split"),
        ):
            usual("1", "JPY")
        converted = dict(per="total", amount="1.10", commodity="KWD")
        template["postings"] = [
            posting("Expenses:Food", "0.70", "KWD"),
            *[posting("Expenses:Fees", "100.00", "USD", cost=converted)] * 3,
            posting("Assets:Cash", "-4.00", "KWD"),
        ]
        for typed, refused in (("4.00", False), ("0.002", True), ("0.001", True)):
            with self.subTest(converted=typed):
                if refused:
                    with self.assertRaisesRegex(ValueError, "too small to split"):
                        usual(typed, "KWD")
                else:
                    self.assertEqual(len(usual(typed, "KWD")["entry"]["postings"]), 5)

        with self.subTest(entry_point="saved usual payment"):
            declarations = self.ledger / "data/accounts.json"
            accounts = read_json(declarations)
            accounts["accounts"]["Expenses:Travel"] = {"category": None}
            dump(declarations, accounts)
            template["postings"] = [
                posting("Expenses:Food", "10.00"),
                posting("Expenses:Travel", "10.00"),
                posting("Assets:Cash", "-20.00"),
            ]
            self.seed(template)
            _, _, result = self.add_direct(amount="15.01", update_rule=True)
            saved = next(
                entry
                for entry in entries(load(self.view))
                if entry["id"] == result["entry_id"]
            )
            self.assertEqual(
                [p["amount"] for p in saved["postings"]], ["7.50", "7.51", "-15.01"]
            )

    def test_varying_forecast_and_add_patterns_match_python_history(self):
        from decimal import Decimal
        from recurring import varying_details
        from rules_service import ignored_entries

        # A payee whose case folds to more letters, paid to the bare Expenses account.
        rule = {**payment_rule(), "amount": "varies", "description": "Straße — Cash"}
        rule["postings"] = [
            posting("Expenses", "50.00"),
            posting("Assets:Cash", "-50.00"),
        ]
        declarations = self.ledger / "data/accounts.json"
        accounts = read_json(declarations)
        accounts["accounts"]["Expenses"] = {"category": None}
        dump(declarations, accounts)
        rows = [
            as_entry(rule, id=str(i) * 16, date=f"2026-09-0{i}") for i in range(1, 5)
        ]
        # Another payee from the same account shares only the account's name.
        rows[3].update(description="Corner shop — Cash", rule=None)
        rows[1].update(description="STRASSE", rule=None)
        rows[1]["postings"] = [
            posting(
                "Expenses",
                "8.00",
                "USD",
                cost=dict(
                    per="total",
                    amount="75.00",
                    commodity="INR",
                ),
            ),
            posting("Assets:Cash", "-75.00"),
        ]
        rows[2]["postings"] = [
            posting("Expenses", "2400.00"),
            posting("Assets:Cash", "-2400.00"),
        ]
        self.seed(rule, rows)
        original = "1" * 32
        audit = [
            dict(
                version=1,
                id=original,
                kind="rule",
                rule_action="edited",
                entry_id=rows[2]["id"],
            ),
            dict(
                version=1,
                id="2" * 32,
                kind="rule",
                rule_action="undone",
                undoes=original,
            ),
        ]
        documents = self.load()
        accounts = documents[self.ledger / "data/accounts.json"]["accounts"]
        for name, lines in (("foreign", []), ("undone", audit)):
            with self.subTest(history=name):
                # Build from a disposable format 2 view so historical audit records can
                # be supplied exactly as published by old installations.
                root = self.base / name
                shutil.copytree(self.ledger, root)
                path = root / "data/additions/2026.jsonl"
                path.parent.mkdir(exist_ok=True)
                path.write_text("".join(json.dumps(line) + "\n" for line in lines))
                ignored = ignored_entries(lines)
                expected = varying_details(
                    rule,
                    [row for row in rows if row["id"] not in ignored],
                    accounts,
                )["varying"]
                output = self.base / (name + "-dashboard")
                build_data(root, output, "2026-10-01", self.application)
                folder = output / "app/data"
                add = read_json(folder / "add-patterns.json")
                published = next(r for r in add["rules"] if r["id"] == rule["id"])
                forecast = read_json(folder / "dashboard.json")["forecast"]
                occurrence = next(
                    item
                    for item in forecast["items"]
                    if item["description"] == rule["description"]
                )
                with self.subTest(reader="Add"):
                    self.assertEqual(
                        [
                            (row["id"], Decimal(row["amount"]))
                            for row in published["varying"]["history"]
                        ],
                        [
                            (row["id"], Decimal(row["amount"]))
                            for row in expected["history"]
                        ],
                    )
                with self.subTest(reader="Forecast"):
                    self.assertEqual(
                        tuple(
                            Decimal(occurrence["varying"][key])
                            for key in ("min", "max")
                        ),
                        tuple(Decimal(expected[key]) for key in ("min", "max")),
                    )

    def test_varying_forecast_counts_expense_account_with_a_nondecimal_numeral(self):
        template = payment_rule(amount="50.00")
        template["amount"] = "varies"
        expense = "Expenses:Tax½"
        template["postings"][0]["account"] = expense
        declarations = self.ledger / "data/accounts.json"
        accounts = read_json(declarations)
        accounts["accounts"][expense] = {"category": None}
        dump(declarations, accounts)
        row = as_entry(template, id="1" * 16, date="2026-09-15")
        self.seed(template, [row])
        output = self.base / "numeral-dashboard"
        build_data(self.ledger, output, "2026-10-01", self.application)
        add = read_json(output / "app/data/add-patterns.json")
        published = next(r for r in add["rules"] if r["id"] == template["id"])
        self.assertEqual(
            [r["id"] for r in published["varying"]["history"]], [row["id"]]
        )

    def test_native_automatic_rule_age_gap_and_amount_limits(self):
        from datetime import date
        from rules_commands import addition

        documents = self.load()
        payment_day = date(2026, 10, 15)
        for age, gap, amount, made in (
            (-1, 30, "20.00", False),
            (0, 30, "20.00", True),
            (40, 30, "20.00", True),
            (41, 30, "20.00", False),
            (1, 24, "20.00", False),
            (1, 25, "20.00", True),
            (1, 35, "20.00", True),
            (1, 36, "20.00", False),
            (1, 30, "17.99", False),
            (1, 30, "18.00", True),
            (1, 30, "22.00", True),
            (1, 30, "22.01", False),
        ):
            with self.subTest(age=age, gap=gap, amount=amount):
                old_day = (payment_day - timedelta(days=gap)).isoformat()
                today = (payment_day + timedelta(days=age)).isoformat()
                old = as_entry(payment_rule(old_day, "20.00"), id="1" * 16)
                new = as_entry(
                    payment_rule(payment_day.isoformat(), amount), id="2" * 16
                )
                rules = []
                result = addition(
                    self.ledger,
                    {**documents, self.ledger / "data/forecast.json": rules},
                    [old, new],
                    new,
                    dict(text="Willow club", client_time=today + "T12:00:00+00:00"),
                    None,
                    False,
                )
                self.assertIsNotNone(result)
                self.assertEqual(bool(result["made_rules"]), made)
                self.assertEqual(bool(new["rule"]), made)

    def test_native_automatic_rule_reads_account_words_as_python_does(self):
        from rules_commands import addition

        for account, made in (
            ("Expenses:Dıscount", True),
            ("Expenses:Discount", False),
        ):
            with self.subTest(account=account):
                template = payment_rule(amount="20.00")
                template["postings"][0]["account"] = account
                old = as_entry(template, id="1" * 16, date="2026-09-15")
                new = as_entry(template, id="2" * 16, date="2026-10-15")
                documents = self.load()
                accounts = documents[self.ledger / "data/accounts.json"]["accounts"]
                accounts[account] = {"category": None}
                documents[self.ledger / "data/forecast.json"] = []
                result = addition(
                    self.ledger,
                    documents,
                    [old, new],
                    new,
                    dict(text="Willow club", client_time="2026-10-15T12:00:00+00:00"),
                    None,
                    False,
                )
                self.assertEqual(bool(result["made_rules"]), made)

    def test_native_automatic_rule_requires_two_new_payments_after_removal(self):
        from rules_commands import addition

        documents = self.load()
        removed = payment_rule(life="removed", amount="20.00")
        removed["removal"] = {"date": "2026-10-20", "entry-ids": ["1" * 16, "4" * 16]}
        old = as_entry(removed, id="1" * 16)
        first = as_entry(removed, id="2" * 16, date="2026-11-15")
        second = as_entry(removed, id="3" * 16, date="2026-12-15")
        already_recorded = {**second, "id": "4" * 16}
        for history, new, today, made in (
            ([old], old, "2026-11-01", False),
            ([old, first], first, "2026-11-20", False),
            ([first, already_recorded], already_recorded, "2026-12-20", False),
            ([old, first, second], second, "2026-12-20", True),
        ):
            with self.subTest(payment=new["id"]):
                rules = [deepcopy(removed)]
                result = addition(
                    self.ledger,
                    {**documents, self.ledger / "data/forecast.json": rules},
                    history,
                    deepcopy(new),
                    dict(
                        text="Willow subscription",
                        client_time=today + "T12:00:00+00:00",
                    ),
                    None,
                    False,
                )
                self.assertIsNotNone(result)
                self.assertEqual(len(result["made_rules"]), int(made))
                if made:
                    self.assertEqual(
                        rules[-1]["origin"]["entry-ids"], [first["id"], second["id"]]
                    )
                    self.assertTrue(rules[-1]["origin"]["came-back"])
                    self.assertEqual(rules[0], removed)

    def test_usual_payment_keeps_history_on_rule(self):
        template = payment_rule()
        template["notes"] = ["First payment in April", "Check the annual price"]
        self.seed(template)
        self.add_direct()
        docs = self.load()
        self.assertEqual(entries(docs)[0]["notes"], [])
        self.assertEqual(
            docs[self.ledger / "data/forecast.json"][0]["notes"], template["notes"]
        )

    def test_native_add_failure_leaves_usual_payment_ready_for_retry(self):
        self.seed()
        with self.client(worker=False) as client:
            worker = client.app.state.worker
            drafts = client.app.state.drafts
            identity = self.create(client)
            path = f"/api/drafts/{identity}"
            body = dict(
                self.rule_card(client, "f000000000000001"),
                date="2026-11-15",
                file_kinds={f["id"]: "receipt" for f in drafts.get(identity)["files"]},
            )
            queued = client.post(path + "/usual", json=body)
            self.assertEqual(queued.status_code, 200, queued.text)
            before = self.bytes()
            with (
                self.assertLogs("write_commands", "WARNING") as log,
                patch(
                    "agentexpense_core.rule_effect",
                    side_effect=RuntimeError("Fictional private clinic"),
                ),
            ):
                worker.run_draft(*worker.start_draft(drafts.get(identity)))
                failed = drafts.get(identity)
                self.assertEqual(failed["state"], "failed")
                self.assertEqual(
                    failed["error"], "This was not saved. You can try again."
                )
            self.assertIn(
                "Rust rule effect addition failed (RuntimeError)", log.output[0]
            )
            self.assertNotIn("Fictional private clinic", "\n".join(log.output))
            self.assertNotIn("Traceback", "\n".join(log.output))
            self.assertEqual(self.bytes(), before)
            worker.flush_audits()
            [line] = records(self.view)
            self.assertEqual(
                {
                    key: line[key]
                    for key in ("kind", "draft_id", "outcome", "entry_id", "error")
                },
                dict(
                    kind="draft",
                    draft_id=identity,
                    outcome="failed",
                    entry_id=None,
                    error="This was not saved. You can try again.",
                ),
            )
            self.assertTrue(line["files"])
            self.assertNotIn("filed_path", line["files"][0])
            after_failure = self.bytes()
            financial = ("data/expenses/", "data/forecast.json", "Bills/")
            self.assertEqual(
                {
                    path: data
                    for path, data in after_failure.items()
                    if path.startswith(financial)
                },
                {
                    path: data
                    for path, data in before.items()
                    if path.startswith(financial)
                },
            )
            retried = client.post(path + "/retry")
            self.assertEqual(retried.status_code, 200, retried.text)
            worker.run_draft(*worker.start_draft(drafts.get(identity)))
            self.assertEqual(drafts.get(identity)["state"], "added")
            self.assertEqual(
                [line["outcome"] for line in records(self.view)], ["failed", "added"]
            )

    def test_usual_verified_atomic_advance_audit_retry(self):
        self.seed()
        before = self.head()
        drafts, draft, result = self.add_direct(date="2026-11-10")
        self.assertNotEqual(result["commit_id"], before)
        self.assertTrue(self.ledger_clean())
        documents = self.load()
        entry = entries(documents)[0]
        rule = documents[self.ledger / "data/forecast.json"][0]
        self.assertEqual(entry["rule"], dict(id=rule["id"], occurrence="2026-11-15"))
        self.assertEqual(rule["date"], "2026-12-15")
        self.assertEqual(entry["date"], "2026-11-10")
        line = records(self.view)[-1]
        self.assertEqual(len(line["rule_changes"]), 1)
        self.assertTrue(line["usual_payment"])
        self.assertEqual(line["entry_id"], entry["id"])
        self.assertIn(
            "Added-by: user (usual payment, rule " + rule["id"] + ")",
            self.last_change(),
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
                self.fresh_ledger()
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
        result = self.hand_payment(Drafts(self.ledger), "Willow club", "2026-10-27")
        self.assertEqual(result["rule"]["occurrence"], "2026-11-02")
        self.assertEqual(result["next_due"], "2026-12-02")
        output = self.base / "forecast"
        build_data(self.view, output, "2026-11-01", self.application)
        forecast = read_json(output / "app/data/dashboard.json")["forecast"]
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
                self.fresh_ledger()
                self.seed(payment_rule(day=due), [])
                _, _, result = self.add_direct(date=paid)
                self.assertEqual(result["rule"]["occurrence"], previous)
                self.assertEqual(result["next_due"], due)

    def test_stale_rule_advances_past_a_new_payment_without_backfill(self):
        self.seed(payment_rule(day="2026-07-17"), [])
        _, _, result = self.add_direct(date="2026-11-09")
        self.assertEqual(result["rule"]["occurrence"], "2026-11-17")
        self.assertEqual(result["next_due"], "2026-12-17")
        self.assertEqual(len(entries(self.load())), 1)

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
                self.fresh_ledger()
                self.seed()
                _, _, result = self.add_direct(amount="125", update_rule=update)
                self.assertEqual(
                    entries(self.load())[-1]["postings"][0]["amount"], "125.00"
                )
                rule = self.stored("data/forecast.json")[0]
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
                self.save_add(drafts, draft, draft["proposal"])
                self.assertTrue(
                    records(self.view)[-1]["usual_payment"]["another_anyway"]
                )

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
                self.fresh_ledger()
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
                line = records(self.view)[-1]
                self.assertEqual(line["usual_payment"]["update_rule"], update)
                self.assertEqual(
                    line["rule_changes"][0]["after"]["postings"][0]["amount"],
                    expected_amount,
                )

    def test_usual_early_amount_change_can_update_the_future_day(self):
        for due, day, interval, update, expected_due in (
            ("2027-01-05", "2026-12-27", 1, True, "2027-01-27"),
            ("2027-01-05", "2026-12-27", 1, False, "2027-02-05"),
            ("2026-02-05", "2026-01-31", 1, True, "2026-02-28"),
            ("2026-10-05", "2026-09-30", 3, True, "2026-12-30"),
        ):
            with self.subTest(day=day, interval=interval, update=update):
                self.fresh_ledger()
                rule = payment_rule(day=due)
                rule["schedule"]["interval"] = interval
                self.seed(rule, [])
                _, _, result = self.add_direct(
                    date=day, amount="125", update_rule=update
                )
                self.assertEqual(result["rule"]["occurrence"], due)
                self.assertEqual(result["next_due"], expected_due)
                after = self.stored("data/forecast.json")[0]
                self.assertEqual(
                    after["schedule"]["anchor-day"], int((day if update else due)[-2:])
                )
                self.assertEqual(
                    after["postings"][0]["amount"], "125.00" if update else "100.00"
                )

    def test_a_note_on_an_early_payment_keeps_the_day_it_chose(self):
        for due, day, every, interval, expected in (
            ("2026-12-20", "2026-12-10", "month", 1, "2027-01-10"),
            ("2026-10-05", "2026-09-30", "month", 3, "2026-12-30"),
            ("2027-01-05", "2026-12-27", "year", 1, "2027-12-27"),
        ):
            with self.subTest(every=every, interval=interval):
                self.fresh_ledger()
                rule = payment_rule(day=due)
                rule["schedule"].update(every=every, interval=interval)
                self.seed(rule, [])
                _, _, result = self.add_direct(date=day, amount="125", update_rule=True)
                self.assertEqual(result["next_due"], expected)
                saved = self.stored("data/forecast.json")[0]
                entry = next(iter(entries(self.load())))
                form = wire_entry(self.reader, entry)
                form["entry"]["notes"] = ["A fictional note"]
                apply(
                    self.settings,
                    entry["id"],
                    secrets.token_hex(16),
                    dict(
                        version=entry_hash(entry),
                        proposal=form,
                        sources=entry["evidence"],
                        reason="",
                    ),
                )
                self.assertEqual(self.stored("data/forecast.json")[0], saved)

    def test_reanchored_payment_can_be_deleted_and_restored(self):
        for bill in (False, True):
            with self.subTest(bill=bill):
                self.fresh_ledger()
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
                after = self.stored("data/forecast.json")[0]
                self.assertEqual(after["date"], "2026-12-25")
                service = Retention(self.settings, drafts)
                entry = next(
                    e for e in entries(self.load()) if e["id"] == result["entry_id"]
                )
                removed = service.operate(
                    secrets.token_hex(16),
                    dict(
                        action="delete", entry_id=entry["id"], version=entry_hash(entry)
                    ),
                )
                reopened = self.stored("data/forecast.json")[0]
                self.assertEqual(reopened["date"], "2026-11-15")
                self.assertEqual(reopened["bill"], rule["bill"])
                service.operate(
                    secrets.token_hex(16),
                    dict(action="restore", item_id=removed["item_id"]),
                )
                self.assertEqual(self.stored("data/forecast.json")[0], after)
                self.assertEqual(
                    next(e for e in entries(self.load()) if e["id"] == entry["id"]),
                    entry,
                )

    def agent_payment(self, client, day, amount):
        answer = ready(new=False)
        answer["attachment-names"] = []
        answer["entry"].update(date=day, description="Willow club")
        for leg, value in zip(
            answer["entry"]["postings"], (amount, "-" + amount), strict=True
        ):
            leg["amount"] = value
        self.set_answers(answer)
        identity = self.create(client, "Willow club", upload=False)
        self.save(client, identity)
        draft = self.wait_condition(
            client, identity, lambda d: d["state"] in ("question", "added", "failed")
        )
        self.assertNotEqual(draft["state"], "failed", draft.get("error"))
        return identity, draft

    def test_agent_link_waits_for_the_rule_choice(self):
        for day, choice, expected_amount, expected_due in (
            ("2026-11-25", "This payment only", "100.00", "2026-12-15"),
            ("2026-11-25", "Update the rule too", "125.00", "2026-12-25"),
            ("2026-11-05", "This payment only", "100.00", "2026-12-15"),
            ("2026-11-05", "Update the rule too", "125.00", "2026-12-05"),
        ):
            with self.subTest(day=day, choice=choice):
                self.fresh_ledger()
                self.seed(payment_rule(day="2026-11-15"), [])
                with self.client() as client:
                    identity, draft = self.agent_payment(client, day, "125.00")
                    self.assertEqual(draft["state"], "question")
                    self.assertIsNotNone(draft["proposal"])
                    self.assertEqual(list(entries(self.load())), [])
                    question = draft["questions"][-1]["question"]
                    for value in ("100.00", "125.00", f"Date from 2026-11-15 to {day}"):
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
                    self.assertEqual(len(list(entries(self.load()))), 1)
                    lines = [
                        line
                        for line in records(self.view)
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
            (False, "2026-11-05", "100.00"),
            (False, "2026-11-10", "100.00"),
            (False, "2026-11-18", "100.00"),
            (True, "2026-11-05", "125.00"),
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
        e = entries(self.load())[0]
        self.assertEqual(e["postings"][0]["cost"], r["postings"][0]["cost"])
        self.assertIn("statement reconciliation will correct", e["notes"][-1])
        self.assertTrue(records(self.view)[-1]["usual_payment"]["estimated"])
        self.assertTrue(result["usual_payment"]["estimated"])
        declarations = self.stored("data/accounts.json")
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
        self.save_add(drafts, draft, draft["proposal"])
        self.assertEqual(
            self.stored("data/forecast.json")[0]["postings"][-1]["account"],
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
        self.save_add(drafts, draft, draft["proposal"])
        self.assertEqual(
            self.stored("data/forecast.json")[0]["postings"][-1]["account"],
            "Assets:Cash",
        )

    def test_automatic_words_hand_add_and_dont_make_rule_preserves_entry(self):
        self.seed(False)
        result = self.hand_payment(Drafts(self.ledger), "Willow annual membership")
        rule = self.stored("data/forecast.json")[0]
        self.assertEqual(rule["schedule"]["every"], "year")
        self.assertEqual(rule["origin"]["kind"], "subscription-words")
        self.assertEqual(len(result["made_rules"]), 1)
        entry = deepcopy(entries(self.load())[0])
        self.op("removed", rule_id=rule["id"])
        self.assertEqual(entries(self.load())[0], entry)
        removed = self.stored("data/forecast.json")[0]
        self.assertEqual(removed["removal"]["entry-ids"], [entry["id"]])
        self.assertEqual(removed["lifecycle"], "removed")
        self.assertEqual(self.op("backfill")["changed"], 0)

    def test_printed_billing_period_drives_the_saved_rule(self):
        answer = ready(new=False)
        answer["entry"].update(date="2026-10-15", description="Willow subscription")
        answer["billing-period"] = "year"
        for words in ("Willow 100", "Willow monthly subscription"):
            with self.subTest(words=words):
                self.fresh_ledger()
                dump(self.ledger / "data/forecast.json", [])
                self.seed(False, [])
                self.set_answers(answer)
                with self.client() as client:
                    identity = self.create(client, words)
                    self.save(client, identity)
                    draft = self.wait(client, identity, "added")
                    self.assertEqual(len(draft["result"]["made_rules"]), 1)
                    rule = self.stored("data/forecast.json")[0]
                    self.assertEqual(rule["schedule"]["every"], "year")
                    self.assertEqual(rule["date"], "2027-10-15")

    def test_backdated_addition_then_delete_does_not_block_later_saves(self):
        self.seed(False)
        drafts = Drafts(self.ledger)

        self.hand_payment(drafts, "Willow club monthly membership", "2026-09-15")
        latest = records(self.view)[-1]
        self.assertTrue(latest["rule_changes"])
        service = Retention(self.settings, drafts)
        entry = entries(self.load())[0]
        service.operate(
            secrets.token_hex(16),
            dict(action="delete", entry_id=entry["id"], version=entry_hash(entry)),
        )
        self.hand_payment(drafts, "Willow club later payment", "2026-10-15")
        self.op("kept", rule_id=self.stored("data/forecast.json")[0]["id"])
        self.assertTrue(self.ledger_clean())
        self.assertEqual(len(records(self.view)), 4)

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
        result = self.hand_payment(
            Drafts(self.ledger), "Cafe", "2026-11-05", description="Cafe"
        )
        self.assertEqual(result["resume_rules"][0]["id"], r["id"])
        self.assertEqual(self.stored("data/forecast.json")[0]["lifecycle"], "paused")
        line = records(self.view)[-1]
        self.assertEqual(line["rule_changes"], [])

    def test_each_operation_idempotency_and_changed_payload_and_version(self):
        self.seed()
        self.activate_format3()
        identity = "f000000000000001"
        for case, action in (
            ("pause", "paused"),
            ("resume", "resumed"),
            ("end", "ended"),
            ("restore after end", "restored"),
            ("remove", "removed"),
            ("restore after removal", "restored"),
            ("edit", "edited"),
            ("keep", "kept"),
        ):
            with self.subTest(case=case):
                body = dict(action=action, rule_id=identity)
                if action == "edited":
                    body["rule"] = {"description": "Willow club revised"}
                op_id = secrets.token_hex(16)
                result = operate(self.settings, op_id, body)
                self.assertEqual(result["action"], action)
                revision = self.head()
                audit_count = len(records(self.view))
                self.assertTrue(operate(self.settings, op_id, body)["replayed"])
                self.assertEqual(self.head(), revision)
                self.assertEqual(len(records(self.view)), audit_count)
                self.assertEqual(records(self.view)[-1]["rule_action"], action)
                self.assertEqual(self.last_change().splitlines()[0], f"Rules: {action}")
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
        self.assertEqual(len(self.stored("data/forecast.json")), 2)

    def test_native_backfill_failure_keeps_preview_and_save_retryable(self):
        first = as_entry(payment_rule(), id="1" * 16, date="2026-09-15")
        latest = dict(first, id="2" * 16, date="2026-10-15")
        self.seed(False, [first, latest])
        before = self.bytes()
        path = "/api/settings/owner"
        preview = dict(action="preview", operation="backfill")
        with (
            self.client(worker=False) as client,
            patch("rules_service.today", return_value="2026-11-01"),
        ):
            picks = client.post(path, json=preview).json()["rules"]
            self.assertEqual(len(picks), 1)
            body = dict(
                preview, action="bulk", request_id="b" * 32, selected=[picks[0]["key"]]
            )
            for binding, requests, diagnostic in (
                (
                    "rule_effect",
                    (preview, body),
                    "Rust rule effect detect failed (RuntimeError)",
                ),
                ("plan_write", (body,), "Rust rules planning failed (RuntimeError)"),
            ):
                with self.subTest(binding=binding):
                    with (
                        self.assertLogs("write_commands", "WARNING") as log,
                        patch(
                            "agentexpense_core." + binding,
                            side_effect=RuntimeError("Fictional private clinic"),
                        ),
                    ):
                        for request in requests:
                            failed = client.post(path, json=request)
                            self.assertEqual(failed.status_code, 409, failed.text)
                            self.assertEqual(
                                failed.json()["detail"],
                                "This was not saved. You can try again.",
                            )
                    self.assertEqual(len(log.output), len(requests))
                    self.assertTrue(all(diagnostic in entry for entry in log.output))
                    self.assertNotIn("Fictional private clinic", "\n".join(log.output))
                    self.assertNotIn("Traceback", "\n".join(log.output))
                    self.assertEqual(self.bytes(), before)
            self.assertEqual(client.post(path, json=preview).json()["rules"], picks)
            saved = client.post(path, json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["changed"], 1)
            replay = client.post(path, json=body)
            self.assertEqual(replay.status_code, 200, replay.text)

    def test_backfill_catch_up_noop(self):
        a = as_entry(payment_rule(), id="0000000000000001", date="2026-09-15")
        b = {**deepcopy(a), "id": "0000000000000002", "date": "2026-10-15"}
        self.seed(False, [a, b])
        clock = lambda: datetime(2026, 11, 1, tzinfo=timezone.utc)
        made = operate(
            self.settings, secrets.token_hex(16), {"action": "backfill"}, clock=clock
        )
        self.assertEqual(made["changed"], 1)
        r = self.stored("data/forecast.json")[0]
        self.assertEqual(r["origin"]["kind"], "history-pass")
        before = self.bytes()
        operation = secrets.token_hex(16)
        backfill = {"action": "backfill"}
        result = operate(self.settings, operation, backfill, clock=clock)
        self.assertEqual(result["changed"], 0)
        self.assertEqual(
            operate(self.settings, operation, backfill, clock=clock),
            {**result, "replayed": True},
        )
        with self.assertRaisesRegex(ValueError, "different payload"):
            operate(self.settings, operation, {"action": "catch-up"}, clock=clock)
        self.assertEqual(self.bytes(), before)
        r["date"] = r["schedule"]["from"] = "2026-09-15"
        dump(self.ledger / "data/forecast.json", [r])
        self.checkpoint("Fictional stale rule")
        self.assertEqual(
            snapshot(self.settings, clock)["rules"][0]["rule_status"], "stale"
        )
        caught = self.op("catch-up")
        self.assertEqual(caught["changed"], 1)
        self.assertEqual(self.stored("data/forecast.json")[0]["date"], "2026-11-15")
        self.assertEqual(self.op("catch-up")["changed"], 0)

    def test_http_rule_save_and_native_replay_request_publication_without_a_tick(self):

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

    def test_rule_card_guards_bill_version_and_usual_stamp(self):

        refusals = read_json(Path(__file__).parent / "fixtures/rule-card-refusals.json")
        self.seed({**payment_rule(), "amount": "varies"})
        with self.client(worker=False) as client:
            before = client.get("/api/rules").json()
            identity = before["rules"][0]["id"]
            self.op(
                "edited",
                rule_id=identity,
                rule=dict(description="Willow club revised"),
            )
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

    def test_an_unrelated_save_leaves_a_rule_card_usable(self):
        self.seed()
        with self.client(worker=False) as client:
            card = self.rule_card(client, "f000000000000001")
            before = self.head()
            food = [posting("Expenses:Food", "2.00"), posting("Assets:Cash", "-2.00")]
            dump(
                self.ledger / "data/expenses/2026.json",
                [store_entry("ab" * 8, "2026-10-02", "Fictional snack", food)],
            )
            self.checkpoint("Unrelated payment")
            self.assertNotEqual(self.head(), before)
            self.assertEqual(self.rule_card(client, card["rule_id"]), card)
            self.assertEqual(
                client.get("/api/rules/match", params={"text": "Willow club"}).json()[
                    "stamp"
                ],
                card["stamp"],
            )
            draft = self.create(client, upload=False)
            response = client.post(
                f"/api/drafts/{draft}/usual", json={**card, "date": "2026-11-15"}
            )
            self.assertEqual(response.status_code, 200, response.text)

    def test_old_rule_card_requests_keep_draft_and_can_only_replay_if_accepted(self):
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

    def test_a_failed_commit_answers_409_with_its_reason_and_keeps_the_rule(self):
        # CI, 2026-11-06: a rule save answered a bare 500. Whatever fails after the checks
        # (strict verification or an external command), the transaction rolls back and the request
        # answers 409 with a one-line reason, through the worker or without it.
        self.seed()
        forecast = self.ledger / "data/forecast.json"
        before = self.load()[forecast]
        head = self.head()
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
                    ["jpegtran", "-copy", "none"],
                    stderr="Error: fictional invalid JPEG\n",
                ),
                "(jpegtran -copy none exited 1: Error: fictional invalid JPEG)",
            ),
        ]
        for worker in (False, True):
            for failure, reason in failures:
                with self.subTest(worker=worker, failure=type(failure).__name__):
                    with (
                        self.failing_save(failure),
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
                    self.assertEqual(self.load()[forecast], before)
                    self.assertTrue(self.ledger_clean())
                    self.assertEqual(
                        self.head(),
                        head,
                    )
        # The same operation then saves normally.
        with self.client(worker=True) as client:
            response = client.post(
                "/api/rules/operations/" + secrets.token_hex(16),
                json=paused,
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.load()[forecast][0]["lifecycle"], "paused")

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
        self.activate_format3()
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
        # One shared word alone is only a suggestion, never a proposal.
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
            with self.failing_save(RuntimeError("injected commit failure")):
                with self.assertRaisesRegex(RuntimeError, "injected"):
                    self.save_add(drafts, draft, draft["proposal"])
            self.assertEqual(entries(self.load()), [])
            self.assertEqual(self.stored("data/forecast.json")[0]["date"], "2026-10-15")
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

    @persona_sensitive
    def test_persona_backfill_and_catch_up_use_real_checked_services(self):
        from settings import APPLICATION

        for persona, count in [("asha", 1), ("empty", 0), ("jordan", 1), ("sam", 1)]:
            with self.subTest(persona=persona):
                source = APPLICATION / "fixtures/ledgers" / persona
                self.fresh_ledger()
                for folder in ("data", "extensions", "Bills"):
                    shutil.rmtree(self.ledger / folder, ignore_errors=True)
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
                    self.assertTrue(self.ledger_clean())
                    self.assertEqual(records(self.view)[-1]["rule_action"], "backfill")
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
        stored = self.stored("data/forecast.json")[0]
        self.assertEqual(stored["description"], rule["description"])
        self.assertEqual(stored["postings"], rule["postings"])
        self.assertEqual(stored["lifecycle"], "removed")
        self.assertEqual(stored["removal"]["entry-ids"], [e["id"] for e in rows])
        self.assertEqual(snapshot(self.settings, clock)["suggestions"], [])
        line = records(self.view)[-1]
        self.assertEqual(line["rule_action"], "removed")
        self.assertIsNone(line["rule_changes"][0]["before"])
        self.assertTrue(self.ledger_clean())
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
        self.assertEqual(entries(self.load()), [])
        self.assertEqual(records(self.view), [])
        self.assertTrue(self.ledger_clean())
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
            self.load()[self.ledger / "data/forecast.json"][0]["notes"], notes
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
        declarations = self.stored("data/accounts.json")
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
