"""Where a rule's next due date goes when payments are corrected, deleted and restored."""

from copy import deepcopy
import secrets
from typing import Any

from test_rules import as_entry, payment_rule
from test_skip_due_date import RULE, RuleLedger
from audit import event
from build_dashboard_data import build_data
from rules_service import digest, snapshot
from store import dump, entries, read_json
from support import operate

OTHER = "f000000000000002"
MONTHS = [f"2026-{month:02}-15" for month in range(3, 12)]
QUARTERS = ["2025-12-15", "2026-03-15", "2026-06-15", "2026-09-15", "2026-12-15"]
YEARS = ["2023-06-15", "2024-06-15", "2025-06-15", "2026-06-15", "2027-06-15"]


class RuleDueDateTests(RuleLedger):
    def scheduled(self, day, every="month", interval=1, amount="fixed"):
        rule: Any = dict(payment_rule(day), amount=amount)
        rule["schedule"].update({"every": every, "interval": interval})
        return rule

    def seed_payments(self, rule, linked=(), unlinked=(), **changes):
        """The payments, by date. Only some are linked to the rule."""
        path = self.ledger / "data/accounts.json"
        accounts = read_json(path)
        accounts["accounts"]["Expenses:Travel"] = {"category": None}
        dump(path, accounts)
        days = sorted([*linked, *unlinked])
        rows = [
            as_entry(
                rule,
                id=f"{index:016x}",
                date=day,
                rule=dict(id=RULE, occurrence=day) if day in linked else None,
                **changes,
            )
            for index, day in enumerate(days, 1)
        ]
        dump(self.ledger / "data/forecast.json", [rule])
        years = {day[:4] for day in days} | {"2026"}
        for year in years:
            dump(
                self.ledger / f"data/expenses/{year}.json",
                [row for row in rows if row["date"][:4] == year],
            )
        self.checkpoint("Fictional rule and payments")

    def dated(self, day):
        return next(e for e in entries(self.load()) if e["date"] == day)

    def recategorise(self, entry):
        return self.correct(entry, category="Expenses:Travel")

    def test_a_removed_payment_keeps_the_date_that_later_payments_reached(self):
        for every, interval, days in (
            ("month", 1, MONTHS),
            ("month", 3, QUARTERS),
            ("year", 1, YEARS),
        ):
            for amount in ("fixed", "varies"):
                for remove in (self.recategorise, self.delete):
                    with self.subTest(
                        every=every, n=interval, amount=amount, by=remove.__name__
                    ):
                        self.fresh_ledger()
                        rule = self.scheduled(days[-1], every, interval, amount)
                        self.seed_payments(rule, days[:1], days[1:-1])
                        before = self.rule()
                        self.assertEqual(remove(self.dated(days[0])), days[-1])
                        self.assertEqual(self.rule(), before)

    def test_early_payments_without_a_link_reach_the_due_date_they_were_for(self):
        early = [f"2026-{month:02}-28" for month in range(4, 10)]
        for remove in (self.drop, self.delete):
            with self.subTest(by=remove.__name__):
                self.fresh_ledger()
                rule = self.scheduled("2026-11-01")
                self.seed_payments(rule, ["2026-04-01"], early)
                self.assertEqual(remove(self.dated("2026-04-01")), "2026-11-01")

    def test_a_payment_moved_to_another_day_keeps_the_date_later_payments_reached(self):
        self.seed_payments(self.scheduled(MONTHS[-1]), MONTHS[:1], MONTHS[1:-1])
        march = self.dated(MONTHS[0])
        self.assertEqual(self.correct(march, date="2026-03-20", kept=True), MONTHS[-1])

    def test_a_payment_moved_within_its_due_date_keeps_the_date_reached(self):
        """Catch up passed October, whose late payment has no link."""
        for every, linked, late, due, moved in (
            ("month", "2026-09-15", "2026-11-03", "2026-11-15", "2026-09-16"),
            ("year", "2025-06-15", "2026-12-20", "2027-06-15", "2025-06-16"),
        ):
            with self.subTest(every=every):
                self.fresh_ledger()
                self.seed_payments(self.scheduled(due, every), [linked], [late])
                paid = self.dated(linked)
                self.assertEqual(self.correct(paid, date=moved, kept=True), due)

    def test_a_later_linked_payment_keeps_the_date_too(self):
        for remove in (self.drop, self.delete):
            with self.subTest(by=remove.__name__):
                self.fresh_ledger()
                rule = self.scheduled(MONTHS[-1])
                self.seed_payments(rule, [MONTHS[0], MONTHS[-2]])
                self.assertEqual(remove(self.dated(MONTHS[0])), MONTHS[-1])

    def test_a_date_that_nothing_paid_still_shows(self):
        for linked, unlinked, removed, due in (
            # Nothing later counts, so the payment's own date is unpaid.
            (MONTHS[:1], [], 0, MONTHS[0]),
            (MONTHS[-2:-1], MONTHS[:-2], -2, MONTHS[-2]),
            # Another payment that month has no link, so the owner decides what it paid.
            (MONTHS[-2:-1], ["2026-10-16"], -2, MONTHS[-2]),
            # One near the date the rule waits for never moved the rule on.
            (MONTHS[-2:-1], ["2026-11-10"], -2, MONTHS[-2]),
            # April to August were paid. September is the first date that was not.
            (MONTHS[:1], MONTHS[1:6], 0, MONTHS[6]),
        ):
            for remove in (self.drop, self.delete):
                with self.subTest(due=due, by=remove.__name__):
                    self.fresh_ledger()
                    self.seed_payments(self.scheduled(MONTHS[-1]), linked, unlinked)
                    self.assertEqual(remove(self.dated(MONTHS[removed])), due)

    def test_a_payment_near_the_next_due_date_hides_no_unpaid_year(self):
        for remove in (self.drop, self.delete):
            with self.subTest(by=remove.__name__):
                self.fresh_ledger()
                rule = self.scheduled(YEARS[-1], "year")
                self.seed_payments(rule, YEARS[-2:-1], ["2027-02-10"])
                self.assertEqual(remove(self.dated(YEARS[-2])), YEARS[-2])

    def test_payments_that_do_not_count_do_not_hold_the_date(self):
        """One the owner turned down with Not this payment, and one from another category."""
        for remove in (self.drop, self.delete):
            with self.subTest(by=remove.__name__):
                self.fresh_ledger()
                october, november = MONTHS[-2:]
                self.seed_payments(
                    self.scheduled(november), [MONTHS[-3]], [october, november]
                )
                self.recategorise(self.dated(october))
                with self.client(worker=False) as client:
                    path = "/api/payment-matches"
                    offer = client.get(path).json()["rules"][0]["candidate"]
                    self.assertEqual(offer["date"], november)
                    body = dict(
                        operation=secrets.token_hex(16),
                        target=RULE,
                        issue="",
                        version=offer["version"],
                        selection=dict(payment=offer["id"], action="dismiss"),
                    )
                    saved = client.post(path, json=body)
                    self.assertEqual(saved.status_code, 200, saved.text)
                self.assertEqual(remove(self.dated(MONTHS[-3])), MONTHS[-3])

    def test_skipped_dates_stay_skipped_whatever_the_order_of_restores(self):
        for deleted in ((0, 1), (1, 0)):
            for restored in ((0, 1), (1, 0)):
                with self.subTest(deleted=deleted, restored=restored):
                    self.fresh_ledger()
                    self.seed(payment_rule("2026-08-15"))
                    paid = [self.pay("2026-08-15"), self.pay("2026-09-15")]
                    self.op("skipped")
                    before = self.rule()
                    self.assertEqual(before["date"], "2026-11-15")
                    items = {}
                    for index in deleted:
                        self.delete(paid[index])
                        items[index] = self.trashed
                    for index in restored:
                        self.restore(items[index])
                    self.assertEqual(self.rule(), before)
                    self.assertEqual(
                        [e["rule"] for e in entries(self.load())],
                        [e["rule"] for e in paid],
                    )

    def test_restore_leaves_a_due_date_to_the_payment_that_covers_it_now(self):
        for amount in ("fixed", "varies"):
            with self.subTest(amount=amount):
                self.fresh_ledger()
                self.seed(self.scheduled("2026-10-15", amount=amount))
                first = self.pay("2026-10-15", amount="100")
                self.delete(first)
                second = self.pay("2026-10-15", amount="100")
                before = self.rule()
                with self.client(worker=False) as client:
                    url = "/api/retention/operations/" + secrets.token_hex(16)
                    body = dict(action="restore", item_id=self.trashed)
                    saved = client.post(url, json=body)
                    self.assertEqual(saved.status_code, 200, saved.text)
                    again = client.post(url, json=body).json()
                shown = [
                    dict(id=RULE, description="Willow club", occurrence="2026-10-15")
                ]
                self.assertEqual(saved.json()["covered_dates"], shown)
                self.assertEqual(again["covered_dates"], shown)
                rows = {e["id"]: e for e in entries(self.load())}
                self.assertEqual(rows[first["id"]], {**deepcopy(first), "rule": None})
                self.assertEqual(rows[second["id"]], second)
                self.assertEqual(self.rule(), before)
                self.assertIn(
                    f"Rule: unlinked rule {RULE}, 2026-10-15 is already paid\n",
                    self.last_change(),
                )

    def test_restore_of_a_combined_payment_leaves_out_only_the_covered_rule(self):
        first, second = payment_rule(), payment_rule(amount="40.00")
        second.update(id=OTHER, description="Willow club lessons")
        both = dict(first, description="Willow club and lessons")
        paid = as_entry(both, id="d" * 16)
        for leg, amount in zip(paid["postings"], ("140.00", "-140.00"), strict=True):
            leg["amount"] = amount
        dump(self.ledger / "data/forecast.json", [first, second])
        dump(self.ledger / "data/expenses/2026.json", [paid])
        due = first["date"]
        with self.client(worker=False) as client:
            path = "/api/payment-matches"
            choice = client.get(path, params=dict(target=RULE)).json()
            body = dict(
                operation=secrets.token_hex(16),
                target=RULE,
                issue="",
                version=choice["version"],
                selection=dict(payment=paid["id"], due_date=due, also=OTHER),
            )
            saved = client.post(path, json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
        paid = self.dated(due)
        self.delete(paid)
        dates = lambda: [r["date"] for r in self.stored("data/forecast.json")]
        self.assertEqual(dates(), [due, due])
        lessons = self.pay(due, rule_id=OTHER)
        self.assertEqual(dates(), [due, "2026-11-15"])
        result = self.restore(self.trashed)
        self.assertEqual([c["id"] for c in result["covered_dates"]], [OTHER])
        self.assertEqual(dates(), ["2026-11-15", "2026-11-15"])
        self.assertIn(paid, entries(self.load()))
        # The page reads the server's rules and the published ones. Neither counts the
        # payment for the second rule any more.
        output = self.base / "published"
        build_data(self.view, output, "2026-10-20", self.application)
        published = read_json(output / "app/data/add-patterns.json")["rules"]
        for rules in (snapshot(self.settings)["rules"], published):
            (other,) = [r for r in rules if r["id"] == OTHER]
            linked = [
                p["id"]
                for p in other["payments"]
                if (p.get("rule") or {}).get("id") == OTHER
            ]
            self.assertEqual(linked, [lessons["id"]])

    def test_a_combined_payment_says_nothing_about_the_second_rules_amount(self):
        first, second = payment_rule(), payment_rule(amount="40.00")
        second.update(id=OTHER, description="Willow club lessons")
        both = dict(first, description="Willow club and lessons")
        paid = as_entry(both, id="d" * 16)
        for leg, amount in zip(paid["postings"], ("140.00", "-140.00"), strict=True):
            leg["amount"] = amount
        own = [
            as_entry(
                second,
                id=digit * 16,
                date=day,
                rule=dict(id=OTHER, occurrence=day),
            )
            for digit, day in (("a", MONTHS[-4]), ("b", MONTHS[-3]))
        ]
        dump(self.ledger / "data/forecast.json", [first, second])
        dump(self.ledger / "data/expenses/2026.json", [*own, paid])
        with self.client(worker=False) as client:
            path = "/api/payment-matches"
            choice = client.get(path, params=dict(target=RULE)).json()
            body = dict(
                operation=secrets.token_hex(16),
                target=RULE,
                issue="",
                version=choice["version"],
                selection=dict(payment=paid["id"], due_date=first["date"], also=OTHER),
            )
            saved = client.post(path, json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
        operate(
            self.settings,
            secrets.token_hex(16),
            dict(action="edited", rule_id=OTHER, rule={"amount": "varies"}),
        )
        self.correct(self.dated(MONTHS[-3]), amount="42.00", kept=True, rule=1)
        amounts = [
            r["postings"][0]["amount"] for r in self.stored("data/forecast.json")
        ]
        self.assertEqual(amounts, ["100.00", "41.00"])

    def test_a_paid_bill_stays_paid_when_later_payments_passed_it(self):
        for later in (MONTHS[1:-1], []):
            with self.subTest(later=bool(later)):
                self.fresh_ledger()
                bill = {
                    "amount": "100.00",
                    "received": MONTHS[0],
                    "pay-by": None,
                    "occurrence": MONTHS[0],
                    "evidence": [],
                }
                self.seed_payments(
                    self.scheduled(MONTHS[-1], amount="varies"), MONTHS[:1], later
                )
                line = event(
                    "rule",
                    rule_action="bill-paid",
                    rule_id=RULE,
                    request_id="e8" * 16,
                    request_hash=digest(bill),
                    rule_changes=[],
                    bill=bill,
                    text="Paid fictional bill",
                    files=[],
                    doubts=[],
                    entry_id=self.dated(MONTHS[0])["id"],
                )
                self.add_audit(line)
                due = MONTHS[-1] if later else MONTHS[0]
                self.assertEqual(self.delete(self.dated(MONTHS[0])), due)
                self.assertEqual(self.rule()["bill"], None if later else bill)
                self.restore(self.trashed)
                self.assertIsNone(self.rule()["bill"])
                self.assertEqual(self.rule()["date"], MONTHS[-1])
