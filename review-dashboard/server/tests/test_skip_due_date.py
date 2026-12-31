"""Skip this due date and its Undo, through the checked rule operations."""

from copy import deepcopy
import secrets

from test_rules import as_entry, payment_rule
from support import Fixture, operate, posting
from audit import records
from build_dashboard_data import build_data
from drafts import Drafts
from replacements import correction_rules, entry_hash
from retention_service import Retention
from rules_service import (
    preview_bulk,
    queue_usual,
    skipped_dates,
    skipped_facts,
    snapshot,
    undoable_skip,
)
from store import dump, entries, load, read_json

RULE = "f000000000000001"
URL = "/api/rules/operations/"


class RuleLedger(Fixture):
    """One fictional monthly rule, its payments and the saves that remove them."""

    def seed(self, rule, actual=()):
        dump(self.ledger / "data/forecast.json", [rule])
        dump(self.ledger / "data/expenses/2026.json", list(actual))
        self.checkpoint("Fictional rule")

    def op(self, action, **body):
        body = dict(action=action, rule_id=RULE, **body)
        return operate(self.settings, secrets.token_hex(16), body)

    def rule(self):
        return self.stored("data/forecast.json")[0]

    def shown(self):
        rule = snapshot(self.settings)["rules"][0]
        return rule["date"], rule.get("skipped")

    def pay(self, day, **choices):
        drafts = Drafts(self.ledger)
        draft = drafts.create("Willow club")
        body = {"rule_id": RULE, "date": day, **choices}
        queue_usual(self.settings, drafts, draft, body)
        result = self.save_add(drafts, draft, draft["proposal"])
        drafts.completed(draft, result)
        return next(e for e in entries(self.load()) if e["id"] == result["entry_id"])

    def paid(self, day, digit="1", **changes):
        link = dict(id=RULE, occurrence=day)
        return as_entry(
            payment_rule(day), id=digit * 16, date=day, rule=link, **changes
        )

    def delete(self, entry):
        body = dict(action="delete", entry_id=entry["id"], version=entry_hash(entry))
        service = Retention(self.settings, Drafts(self.ledger))
        self.trashed = service.operate(secrets.token_hex(16), body)["item_id"]
        return self.rule()["date"]

    def restore(self, item):
        service = Retention(self.settings, Drafts(self.ledger))
        body = dict(action="restore", item_id=item)
        return service.operate(secrets.token_hex(16), body)

    def drop(self, entry):
        """Correct the amount, so the payment no longer belongs to the rule."""
        return self.correct(entry, amount="9.00")

    def correct(
        self, entry, *, amount=None, category=None, date=None, kept=False, rule=0
    ):
        """Edit entry. The page's warning and the save must name the same due date."""
        with self.client(worker=False) as client:
            url = f"/api/entries/{entry['id']}"
            draft = client.post(url + "/correction-form").json()
            claim = client.post(f"/api/drafts/{draft['id']}/claim", json={}).json()
            form = claim["form"]
            if amount:
                for leg, sign in zip(form["entry"]["postings"], ("", "-"), strict=True):
                    leg["amount"] = sign + amount
            if category:
                form["entry"]["postings"][0]["account"] = category
            if date:
                form["entry"]["date"] = date
            preview = client.post(
                f"/api/drafts/{draft['id']}/hand-form",
                json=dict(claim_token=claim["claim_token"], proposal=form),
            ).json()
            body = dict(
                version=entry_hash(entry),
                proposal=form,
                sources=entry["evidence"],
                approved_accounts=[],
                reason="",
            )
            saved = client.post(
                url + "/corrections/" + secrets.token_hex(16), json=body
            )
            self.assertEqual(saved.status_code, 200, saved.text)
        due = self.stored("data/forecast.json")[rule]["date"]
        if not entry["rule"]:
            return due
        status = "kept" if kept else "dropped"
        self.assertEqual(saved.json()["rule"]["status"], status)
        self.assertEqual(saved.json()["rule"]["next_due"], due)
        if not kept:
            self.assertEqual(preview["forecast_warning"]["next_due"], due)
        return due


class SkipDueDateTests(RuleLedger):
    def test_each_skip_moves_one_date_on_the_rules_own_schedule(self):
        for every, interval, anchor, dates in (
            ("month", 1, 31, ("2026-01-31", "2026-02-28", "2026-03-31", "2026-04-30")),
            ("month", 3, None, ("2026-11-30", "2027-02-28", "2027-05-30")),
            ("year", 1, 29, ("2024-02-29", "2025-02-28", "2026-02-28", "2027-02-28")),
            ("year", 1, 29, ("2027-02-28", "2028-02-29")),
        ):
            with self.subTest(every=every, interval=interval, start=dates[0]):
                self.fresh_ledger()
                rule = payment_rule(dates[0])
                rule["schedule"].update(
                    {"every": every, "interval": interval, "anchor-day": anchor}
                )
                self.seed(rule)
                for date in dates[1:]:
                    self.op("skipped")
                    moved = deepcopy(rule)
                    moved["date"] = moved["schedule"]["from"] = date
                    moved["schedule"]["anchor-day"] = anchor or int(dates[0][-2:])
                    self.assertEqual(self.rule(), moved)
                # The newest skip is undone first, back to the rule as it was.
                for index in range(len(dates) - 1, 0, -1):
                    self.assertEqual(self.shown(), (dates[index], dates[index - 1]))
                    self.op("unskipped")
                self.assertEqual(self.rule(), rule)
                self.assertEqual(self.shown(), (dates[0], None))

    def test_a_skip_is_not_a_payment(self):
        self.seed(payment_rule("2026-10-15"), [self.paid("2026-09-15")])
        self.activate_format3()
        before = snapshot(self.settings)["rules"][0]
        saved = entries(self.load())
        self.op("skipped")
        after = snapshot(self.settings)["rules"][0]
        self.assertEqual(entries(self.load()), saved)
        for key in ("last_payment", "payments", "origin", "postings", "lifecycle"):
            self.assertEqual(after[key], before[key], key)
        self.assertNotEqual(after["rule_status"], "stale")

    def test_save_retry_and_undo_after_a_restart(self):
        self.seed(payment_rule("2026-10-15"))
        with self.client(worker=False) as client:
            path = URL + secrets.token_hex(16)
            version = self.rule_card(client, RULE)["version"]
            body = dict(action="skipped", rule_id=RULE, version=version)
            missing = client.post(path, json=dict(action="skipped", rule_id=RULE))
            self.assertEqual(missing.status_code, 409)
            saved = client.post(path, json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
            count = len(records(self.view))
            self.assertTrue(client.post(path, json=body).json()["replayed"])
            stale = client.post(URL + secrets.token_hex(16), json=body)
            self.assertEqual(stale.status_code, 409)
            self.assertEqual(len(records(self.view)), count)
            self.assertEqual(self.rule()["date"], "2026-11-15")
        with self.client(worker=False) as client:
            card = self.fresh_rules(client)["rules"][0]
            self.assertEqual(card["skipped"], "2026-10-15")
            body = dict(action="unskipped", rule_id=RULE, version=card["version"])
            undone = client.post(URL + secrets.token_hex(16), json=body)
            self.assertEqual(undone.status_code, 200, undone.text)
            self.assertEqual(self.shown(), ("2026-10-15", None))

    def test_a_saved_bill_and_an_inactive_rule_are_refused(self):
        rule = payment_rule("2026-10-15")
        bill = dict(amount="90.00", received="2026-10-01", occurrence="2026-10-15")
        self.seed(
            dict(rule, amount="varies", bill={**bill, "pay-by": None, "evidence": []})
        )
        with self.assertRaisesRegex(ValueError, "Remove the bill first"):
            self.op("skipped")
        for lifecycle in ("paused", "ended", "removed"):
            self.fresh_ledger()
            removal = {"date": "2026-10-01", "entry-ids": []}
            removed = dict(removal=removal) if lifecycle == "removed" else {}
            self.seed(dict(rule, lifecycle=lifecycle, **removed))
            with self.assertRaisesRegex(ValueError, "Only an active rule"):
                self.op("skipped")

    def test_undo_ends_with_a_payment_or_an_edit_and_never_returns_twice(self):
        quarterly = {
            "every": "month",
            "interval": 3,
            "from": "2026-11-15",
            "anchor-day": 15,
        }
        for change in (
            lambda: self.pay("2026-10-15"),
            lambda: self.pay("2026-11-15"),
            lambda: self.op("edited", rule=dict(schedule=quarterly)),
            lambda: self.op("unskipped"),
        ):
            self.fresh_ledger()
            self.seed(payment_rule("2026-10-15"))
            self.op("skipped")
            self.assertEqual(self.shown()[1], "2026-10-15")
            change()
            self.assertIsNone(self.shown()[1])
            before = self.rule()
            with self.assertRaisesRegex(ValueError, "can’t be undone"):
                self.op("unskipped")
            self.assertEqual(self.rule(), before)

    def test_a_late_payment_still_matches_the_skipped_date(self):
        rule = payment_rule("2026-10-15")
        self.seed(rule, [as_entry(rule, id="1" * 16, date="2026-10-25")])
        self.op("skipped")
        with self.client(worker=False) as client:
            path = "/api/payment-matches"
            choice = client.get(path, params=dict(target=RULE)).json()
            dates = choice["candidates"][0]["due_dates"]
            self.assertIn(
                dict(date="2026-10-15", next_due="2026-11-15", skipped=[]), dates
            )
            body = dict(
                operation=secrets.token_hex(16),
                target=RULE,
                issue="",
                version=choice["version"],
                selection=dict(payment="1" * 16, due_date="2026-10-15"),
            )
            saved = client.post(path, json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(self.shown(), ("2026-11-15", None))

    def test_deleting_a_later_payment_does_not_bring_the_skipped_date_back(self):
        self.seed(payment_rule("2026-10-15"), [self.paid("2026-09-15")])
        self.op("skipped")
        entry = self.pay("2026-11-15")
        self.assertEqual(self.rule()["date"], "2026-12-15")
        service = Retention(self.settings, Drafts(self.ledger))
        body = dict(action="delete", entry_id=entry["id"], version=entry_hash(entry))
        item = service.operate(secrets.token_hex(16), body)["item_id"]
        self.assertEqual(self.rule()["date"], "2026-11-15")
        service.operate(secrets.token_hex(16), dict(action="restore", item_id=item))
        self.assertEqual(self.rule()["date"], "2026-12-15")

    def test_correcting_a_later_payment_does_not_bring_the_skipped_date_back(self):
        self.seed(payment_rule("2026-10-15"), [self.paid("2026-09-15")])
        self.op("skipped")
        entry = self.pay("2026-11-15")
        documents = load(self.view)
        postings = [posting("Expenses:Food", "9.00"), posting("Assets:Cash", "-9.00")]
        after = {**deepcopy(entry), "postings": postings}
        outcome = correction_rules(documents, self.view, entry, after)
        self.assertEqual(outcome["status"], "dropped")
        self.assertEqual(outcome["next_due"], "2026-11-15")
        rules = documents[self.view / "data/forecast.json"]
        self.assertEqual(rules[0]["date"], "2026-11-15")

    def test_a_removed_payment_reopens_its_date_after_an_old_skip_of_it(self):
        for remove in (self.delete, self.drop):
            with self.subTest(remove=remove.__name__):
                self.fresh_ledger()
                self.seed(payment_rule("2026-10-15"), [self.paid("2026-09-15")])
                self.op("skipped")
                self.op("edited", rule=dict(date="2026-10-15"))
                self.assertEqual(self.shown(), ("2026-10-15", None))
                entry = self.pay("2026-10-15")
                self.assertEqual(self.rule()["date"], "2026-11-15")
                self.assertEqual(remove(entry), "2026-10-15")

    def test_a_payment_added_again_steps_past_the_dates_still_skipped(self):
        for remove in (self.delete, self.drop):
            with self.subTest(remove=remove.__name__):
                self.fresh_ledger()
                self.seed(payment_rule("2026-09-15"), [self.paid("2026-08-15")])
                september = self.pay("2026-09-15")
                self.op("skipped")
                self.op("skipped")
                self.assertEqual(self.delete(september), "2026-09-15")
                self.pay("2026-09-15")
                self.assertEqual(self.rule()["date"], "2026-12-15")
                self.assertEqual(self.shown(), ("2026-12-15", "2026-11-15"))
                # A payment for the first skipped date leaves the next due date alone.
                october = self.pay("2026-10-15")
                self.assertEqual(october["rule"]["occurrence"], "2026-10-15")
                self.assertEqual(remove(october), "2026-12-15")

    def test_matching_and_catching_up_step_past_the_dates_still_skipped(self):
        def match():
            with self.client(worker=False) as client:
                path = "/api/payment-matches"
                choice = client.get(path, params=dict(target=RULE)).json()
                offer = next(
                    d
                    for c in choice["candidates"]
                    for d in c["due_dates"]
                    if d["date"] == "2026-09-15"
                )
                self.assertEqual(offer["next_due"], "2026-12-15")
                self.assertEqual(offer["skipped"], [])
                body = dict(
                    operation=secrets.token_hex(16),
                    target=RULE,
                    issue="",
                    version=choice["version"],
                    selection=dict(payment=payment["id"], due_date="2026-09-15"),
                )
                saved = client.post(path, json=body)
                self.assertEqual(saved.status_code, 200, saved.text)

        def one():
            self.op("catch-up")

        def every():
            proposed = preview_bulk(self.view, "catch-up")
            self.assertEqual([row["after"] for row in proposed], ["2026-12-15"])
            body = dict(action="catch-up", selected=[row["key"] for row in proposed])
            operate(self.settings, secrets.token_hex(16), body)

        for act in (match, one, every):
            with self.subTest(act=act.__name__):
                self.fresh_ledger()
                self.seed(payment_rule("2026-09-15"), [self.paid("2026-08-15")])
                payment = self.pay("2026-09-15")
                self.op("skipped")
                self.op("skipped")
                self.assertEqual(self.drop(payment), "2026-09-15")
                rule = snapshot(self.settings)["rules"][0]
                self.assertEqual(rule["skips"], ["2026-10-15", "2026-11-15"])
                act()
                self.assertEqual(self.shown(), ("2026-12-15", "2026-11-15"))

    def test_a_dropped_only_payment_reopens_its_date(self):
        for remove in (self.delete, self.drop):
            for skip in (False, True):
                with self.subTest(remove=remove.__name__, skip=skip):
                    self.fresh_ledger()
                    self.seed(payment_rule("2026-10-15"))
                    entry = self.pay("2026-10-15")
                    if skip:
                        self.op("skipped")
                    self.assertEqual(remove(entry), "2026-10-15")
        # An imported payment has no saved schedule.
        self.fresh_ledger()
        self.seed(payment_rule("2026-11-15"), [self.paid("2026-10-15")])
        self.activate_format3()
        entry = next(iter(entries(self.load())))
        self.assertEqual(self.drop(entry), "2026-10-15")

    def test_which_skips_still_stand(self):
        october, november = "2026-10-15", "2026-11-15"

        def rule(date):
            schedule = {"every": "month", "from": date, "interval": 1, "anchor-day": 15}
            return dict(id=RULE, date=date, schedule=schedule)

        def moved(kind, old, new, **fields):
            change = dict(id=RULE, before=rule(old), after=rule(new))
            return dict(kind=kind, rule_changes=[change], **fields)

        def linked(date):
            return dict(rule=dict(id=RULE, occurrence=date))

        def action(name, before, after):
            return moved("rule", before, after, rule_action=name, rule_id=RULE)

        def standing(*lines, payments=()):
            skips = skipped_dates([skip, *lines], payments)
            self.assertEqual(
                skipped_facts([skip, *lines], payments),
                {RULE: [s["from"]["date"] for s in skips[RULE]]},
            )
            # Undo is offered for exactly the skips that stand.
            offered = undoable_skip(rule(november), skips[RULE])
            self.assertEqual(offered, october if skips[RULE] else None)
            return bool(skips[RULE])

        skip = action("skipped", october, november)
        dropped = dict(before=linked("2026-09-15"), after=dict(rule=None))
        hand = dict(changed_fields=dict(date=dict(before=november, after=october)))
        match = dict(
            changed_fields=dict(rule=dict(before=None, after=linked(october)["rule"]))
        )
        self.assertTrue(standing())
        self.assertTrue(standing(payments=[linked(november)]))
        self.assertTrue(standing(action("edited", november, "2026-09-15")))
        self.assertTrue(standing(moved("correction", november, october, **dropped)))
        self.assertFalse(standing(payments=[linked(october)]))
        for line in (
            action("unskipped", november, october),
            action("edited", november, october),
            moved("draft", "2026-09-15", october),
            moved("statement", "2026-09-15", october),
            dict(kind="change", rules=[dict(id=RULE, **hand)]),
            dict(kind="change", entries=[dict(id="1" * 16, **match)]),
            dict(kind="change", entries=[dict(id="1" * 16, entry=linked(october))]),
            dict(kind="correction", before=linked(october), after=dict(rule=None)),
            dict(kind="retention", details=dict(entry=linked(october))),
        ):
            with self.subTest(line=line):
                self.assertFalse(standing(line))

    def test_the_skipped_amount_leaves_this_months_forecast(self):
        self.seed(payment_rule("2026-10-15"))
        self.activate_format3()

        def october():
            output = self.base / secrets.token_hex(4)
            build_data(self.view, output, "2026-10-20", self.application)
            forecast = read_json(output / "app/data/dashboard.json")["forecast"]
            month = next(m for m in forecast["months"] if m["month"] == "2026-10")
            items = [i for i in forecast["items"] if i["ruleId"] == RULE]
            return month["committed"], items[0]["date"]

        self.assertEqual(october(), (100, "2026-10-15"))
        self.op("skipped")
        self.assertEqual(october(), (0, "2026-11-15"))
        self.op("unskipped")
        self.assertEqual(october(), (100, "2026-10-15"))
