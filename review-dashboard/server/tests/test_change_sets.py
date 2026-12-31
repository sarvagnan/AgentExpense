"""Several changes in one save: preview, approval, the limits of single edits and replay."""

from copy import deepcopy
from itertools import permutations
from decimal import Decimal
from secrets import token_hex
from typing import Any

from support import Fixture, meta, posting, png
from support import entry as store_entry
from support import rule as store_rule

import audit
from change_sets import apply, preview
from corrections import apply as correct
from corrections import wire_entry
from replacements import correction_rules, entry_hash
from rules_service import chosen_links
from store import dump, entries, load

SALARY, CHECK, LUNCH, GYM, SPLIT, INTEREST, NEXT = (str(i) * 16 for i in range(1, 8))
AUGUST, SEPTEMBER = "8" * 16, "9" * 16
RULE = "f" * 16


class ChangeSetTests(Fixture):
    def seed(self, *, statement=False):
        """A bank account whose balance was confirmed at the end of the year."""
        code = self.stored("ledger.json")["defaultCurrency"]
        p = lambda account, amount: posting(account, amount, code)
        dump(
            self.ledger / "data/accounts.json",
            dict(
                commodities=[code],
                accounts={
                    "Assets:Bank": meta(kind="bank", currency=code, label="Cedar Bank"),
                    "Expenses:Food": {"category": None},
                    "Expenses:Learning": {"category": None},
                    "Income:Interest": {},
                    "Equity:Opening Balances": {},
                },
            ),
        )
        opening = store_entry(
            SALARY,
            "2026-09-30",
            "Opening balance",
            [p("Assets:Bank", "1000.00"), p("Equity:Opening Balances", "-1000.00")],
        )
        opening["postings"][0]["assert"] = dict(amount="1000.00", commodity=code)
        lunch = store_entry(
            LUNCH,
            "2026-10-05",
            "Willow lunch",
            [p("Expenses:Food", "100.00"), p("Assets:Bank", "-100.00")],
        )
        gym = store_entry(
            GYM,
            "2026-10-29",
            "Cedar club",
            [p("Expenses:Food", "50.00"), p("Assets:Bank", "-50.00")],
            rule=dict(id=RULE, occurrence="2026-10-29"),
        )
        split = store_entry(
            SPLIT,
            "2026-11-02",
            "Book and lunch",
            [
                p("Expenses:Food", "10.00"),
                p("Expenses:Learning", "20.00"),
                p("Assets:Bank", "-30.00"),
            ],
        )
        interest = store_entry(
            INTEREST,
            "2026-12-31",
            "Interest credit",
            [p("Assets:Bank", "5.00"), p("Income:Interest", "-5.00")],
            evidence=["Bills/2026-12-31/interest.png"],
        )
        check = store_entry(
            CHECK, "2026-12-31", "Confirmed balance", [p("Assets:Bank", "0.00")]
        )
        check["postings"][0]["assert"] = dict(amount="825.00", commodity=code)
        later = store_entry(
            NEXT,
            "2027-01-03",
            "Willow dinner",
            [p("Expenses:Food", "7.00"), p("Assets:Bank", "-7.00")],
        )
        source = self.ledger / interest["evidence"][0]
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(png())
        if statement:
            filed = "Bills/cedar-bank.pdf"
            (self.ledger / filed).write_bytes(b"%PDF-fictional bank statement")
            interest["evidence"].append(filed)
            check["evidence"].append(filed)
            row = {
                "entry-id": INTEREST,
                "review-candidates": [],
                **dict(
                    date="2026-12-31",
                    serial="1",
                    description="Interest",
                    amount="5.00",
                    direction="Credit",
                    citation=dict(page=1, line=1),
                    reference=None,
                    balance=None,
                    disposition="recorded",
                ),
            }
            summary = {
                "source-balance-style": None,
                "opening-balance": "820.00",
                "closing-balance": "825.00",
                "assertion-id": CHECK,
                **dict(
                    id="b" * 16,
                    kind="bank",
                    account="Assets:Bank",
                    start="2026-12-01",
                    end="2026-12-31",
                    source=filed,
                    rows=1,
                    members=[row],
                    reader="fictional-csv",
                    debits="0.00",
                    credits="5.00",
                ),
            }
            dump(self.ledger / "data/card-statements.json", [summary])
        dump(
            self.ledger / "data/forecast.json",
            [store_rule(RULE, "2026-11-29", "Cedar club", deepcopy(gym["postings"]))],
        )
        dump(
            self.ledger / "data/expenses/2026.json",
            [opening, lunch, gym, split, interest, check],
        )
        dump(self.ledger / "data/expenses/2027.json", [later])
        self.checkpoint("Fictional confirmed bank balance")

    def rows(self):
        return {e["id"]: e for e in entries(self.load())}

    def request(
        self, *chosen, field="category", value="Expenses:Learning", linked=False
    ):
        return dict(
            entries=list(chosen), field=field, value=value, linked=linked, issue=""
        )

    def approved(self, request):
        version = preview(self.settings, request)["version"]
        return dict(request, version=version, operation=token_hex(16))

    def changes(self):
        return [r for r in audit.records(self.view) if r["kind"] == "change"]

    def refused(self, request, words):
        head = self.head()
        with self.assertRaisesRegex(ValueError, words):
            apply(self.settings, self.approved(request))
        self.assertEqual(self.head(), head)

    def test_category_of_several_entries_saves_once_with_one_audit_line(self):
        self.seed()
        request = self.request(LUNCH, GYM, SPLIT, linked=True)
        with self.client(worker=False) as client:
            shown = client.post("/api/changes/preview", json=request)
            self.assertEqual(shown.status_code, 200, shown.text)
            shown = shown.json()
            self.assertEqual(
                [(c["kind"], c["id"], c.get("link")) for c in shown["changes"]],
                [("entry", LUNCH, None), ("entry", GYM, None), ("rule", RULE, None)],
            )
            first = shown["changes"][0]
            self.assertEqual(
                [
                    first[side]["entry"]["postings"][0]["account"]
                    for side in ("before", "after")
                ],
                ["Expenses:Food", "Expenses:Learning"],
            )
            self.assertEqual([s["id"] for s in shown["skipped"]], [SPLIT])
            before = self.rows()
            audited = len(self.changes())
            body = dict(request, version=shown["version"], operation=token_hex(16))
            saved = client.post("/api/changes", json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["changed"], 3)
            head = self.head()
            again = client.post("/api/changes", json=body)
            self.assertTrue(again.json()["replayed"], again.text)
            self.assertEqual(self.head(), head)
            # The same request under another id finds its preview out of date.
            other = client.post(
                "/api/changes", json=dict(body, operation=token_hex(16))
            )
            self.assertEqual(other.status_code, 409)
        after = self.rows()
        for identity in (LUNCH, GYM):
            wanted = deepcopy(before[identity])
            wanted["postings"][0]["account"] = "Expenses:Learning"
            self.assertEqual(after[identity], wanted)
        self.assertEqual(after[SPLIT], before[SPLIT])
        rule = self.stored("data/forecast.json")[0]
        self.assertEqual(rule["postings"][0]["account"], "Expenses:Learning")
        changes = self.changes()
        self.assertEqual(len(changes), audited + 1)
        self.assertEqual(changes[-1]["actor"], "user")
        self.assertEqual(changes[-1]["id"], saved.json()["audit_id"])

    def test_a_payment_that_leaves_its_rule_behind_shows_the_lost_link(self):
        self.seed()
        request = self.request(GYM)
        shown, rule = preview(self.settings, request)["changes"]
        self.assertEqual(shown["link"], ["Cedar club, due 2026-10-29", None])
        # The payment's due date is unpaid again.
        self.assertEqual(rule["before"]["date"], "2026-11-29")
        self.assertEqual(rule["after"]["date"], "2026-10-29")
        apply(self.settings, self.approved(request))
        self.assertIsNone(self.rows()[GYM]["rule"])
        rule = self.stored("data/forecast.json")[0]
        self.assertEqual(rule["date"], "2026-10-29")
        self.assertEqual(rule["postings"][0]["account"], "Expenses:Food")

    def seed_months(self, *, paid="50.00", rule="50.00", unlinked=()):
        """The club paid in August, September and October, and due next in November."""
        self.seed()
        year = self.ledger / "data/expenses/2026.json"
        rows = self.stored("data/expenses/2026.json")
        gym = next(e for e in rows if e["id"] == GYM)
        check = next(e for e in rows if e["id"] == CHECK)
        earlier = []
        for identity, day in ((AUGUST, "2026-08-29"), (SEPTEMBER, "2026-09-29")):
            row: dict[str, Any] = {**deepcopy(gym), "id": identity, "date": day}
            row["rule"]["occurrence"] = day
            earlier.append(row)
        for payment in (*earlier, gym):
            for leg, sign in zip(payment["postings"], ("", "-"), strict=True):
                leg["amount"] = sign + paid
            if payment["id"] in unlinked:
                payment["rule"] = None
        # The opening balance at the end of September follows the two older payments.
        spent = Decimal(paid) - Decimal("50.00")
        amount = Decimal(check["postings"][0]["assert"]["amount"]) - spent
        check["postings"][0]["assert"]["amount"] = str(amount)
        opening = rows[0]
        opening["postings"][0]["amount"] = str(Decimal("1000.00") + 2 * Decimal(paid))
        opening["postings"][1]["amount"] = "-" + opening["postings"][0]["amount"]
        dump(year, [*earlier, *rows])
        forecast = self.stored("data/forecast.json")
        for leg, sign in zip(forecast[0]["postings"], ("", "-"), strict=True):
            leg["amount"] = sign + rule
        dump(self.ledger / "data/forecast.json", forecast)

    def test_the_rule_returns_to_one_date_whatever_order_payments_are_picked_in(self):
        for chosen, unlinked, due in (
            ((SEPTEMBER, GYM), (), "2026-09-29"),
            ((AUGUST, SEPTEMBER, GYM), (), "2026-08-29"),
            # September still counts, so August does not come back.
            ((AUGUST, GYM), (), "2026-10-29"),
            ((AUGUST, SEPTEMBER), (), "2026-11-29"),
            # A payment without a link counts until its category changes with the others.
            ((SEPTEMBER, GYM), (GYM,), "2026-09-29"),
            ((AUGUST, SEPTEMBER, GYM), (SEPTEMBER, GYM), "2026-08-29"),
            ((AUGUST, SEPTEMBER), (GYM,), "2026-11-29"),
        ):
            for order in permutations(chosen):
                with self.subTest(due=due, order=order, unlinked=unlinked):
                    self.fresh_ledger()
                    self.seed_months(unlinked=unlinked)
                    request = self.request(*order)
                    shown = preview(self.settings, request)["changes"]
                    dates = [c["after"]["date"] for c in shown if c["kind"] == "rule"]
                    self.assertEqual(dates, [due] if due != "2026-11-29" else [])
                    apply(self.settings, self.approved(request))
                    rule = self.stored("data/forecast.json")[0]
                    self.assertEqual(rule["date"], due)
                    rows = self.rows()
                    for identity in (AUGUST, SEPTEMBER, GYM):
                        link = rows[identity]["rule"]
                        gone = identity in chosen or identity in unlinked
                        self.assertEqual(link is None, gone)

    def test_a_payment_of_another_amount_keeps_its_link_when_its_rule_moves_too(self):
        for order in permutations((AUGUST, SEPTEMBER, GYM)):
            with self.subTest(order=order):
                self.fresh_ledger()
                self.seed_months(paid="55.00")
                before = self.rows()
                old = self.stored("data/forecast.json")[0]
                request = self.request(*order, linked=True)
                shown = preview(self.settings, request)["changes"]
                self.assertEqual([c for c in shown if c.get("link")], [])
                apply(self.settings, self.approved(request))
                rows = self.rows()
                for identity in order:
                    self.assertEqual(rows[identity]["rule"], before[identity]["rule"])
                rule = self.stored("data/forecast.json")[0]
                wanted = deepcopy(old)
                wanted["postings"][0]["account"] = "Expenses:Learning"
                self.assertEqual(rule, wanted)

    def test_only_a_category_that_follows_the_rule_keeps_another_amount(self):
        """Edit entry, after the rule got the new category."""
        for change, status in (
            (dict(), "kept"),
            (dict(description="Pine club"), "dropped"),
            (dict(amount="56.00"), "dropped"),
        ):
            with self.subTest(change=change):
                self.fresh_ledger()
                self.seed_months(paid="55.00")
                forecast = self.stored("data/forecast.json")
                forecast[0]["postings"][0]["account"] = "Expenses:Learning"
                dump(self.ledger / "data/forecast.json", forecast)
                gym = self.rows()[GYM]
                after: Any = {**deepcopy(gym), **change}
                amount = after.pop("amount", None)
                after["postings"][0]["account"] = "Expenses:Learning"
                if amount:
                    after["postings"][0]["amount"] = amount
                    after["postings"][1]["amount"] = "-" + amount
                self.activate_format3()
                documents = load(self.view)
                outcome = correction_rules(documents, self.view, gym, after)
                self.assertEqual(outcome["status"], status)
                self.assertEqual(
                    after["rule"], gym["rule"] if status == "kept" else None
                )

    def test_a_link_that_followed_a_changed_date_follows_it_back(self):
        """Only Match chooses a due date; a change set's dates behave as in Edit entry."""
        for later, covered in [("2026-11-28", "2026-11-29"), ("2026-10-28", None)]:
            with self.subTest(later=later):
                self.fresh_ledger()
                self.seed()
                due = lambda: self.stored("data/forecast.json")[0]["date"]
                started = due(), self.rows()[GYM]["rule"]["occurrence"]
                for value in (later, "2026-10-29"):
                    apply(
                        self.settings,
                        self.approved(self.request(GYM, field="date", value=value)),
                    )
                    if value == later and covered:
                        link = self.rows()[GYM]["rule"]
                        self.assertEqual(link["occurrence"], covered)
                        self.assertEqual(due(), "2026-12-29")
                self.assertEqual(
                    (due(), self.rows()[GYM]["rule"]["occurrence"]), started
                )
                # Deleting the payment gives back its own due date, not a chosen one.
                self.assertFalse(
                    any(chosen_links(audit.records(self.view)).get(GYM, ()))
                )

    def test_anything_changed_since_the_preview_refuses_the_whole_save(self):
        self.seed()
        body = self.approved(self.request(LUNCH, NEXT))
        lunch = self.rows()[LUNCH]
        proposal = wire_entry(self.reader, lunch)
        proposal["entry"]["notes"] = ["Paid by Willow"]
        correct(
            self.settings,
            LUNCH,
            token_hex(16),
            dict(
                version=entry_hash(lunch),
                proposal=proposal,
                sources=[],
                approved_accounts=[],
                reason="",
            ),
        )
        head = self.head()
        with self.assertRaisesRegex(ValueError, "Preview the changes again"):
            apply(self.settings, body)
        self.assertEqual(self.head(), head)
        # An unrelated save leaves the preview good.
        body = self.approved(self.request(LUNCH))
        apply(self.settings, self.approved(self.request(NEXT)))
        apply(self.settings, body)
        self.assertEqual(
            self.rows()[LUNCH]["postings"][0]["account"], "Expenses:Learning"
        )

    def test_a_payment_and_its_balance_check_move_together_only(self):
        self.seed()
        move = dict(field="date", value="2027-01-01")
        self.refused(self.request(INTEREST, **move), "Cedar Bank was confirmed")
        # Alone, the check would take in the payment made before its new date.
        self.refused(self.request(CHECK, field="date", value="2027-01-04"), "balance")
        self.refused(
            self.request(INTEREST, CHECK, field="date", value="2027-01-04"),
            "balance",
        )
        request = self.request(INTEREST, linked=True, **move)
        shown = preview(self.settings, request)["changes"]
        self.assertEqual(
            [(c["id"], c["balance_check"], c["files"]) for c in shown],
            [(INTEREST, False, ["interest.png"]), (CHECK, True, [])],
        )
        apply(self.settings, self.approved(request))
        rows = self.stored("data/expenses/2027.json")
        self.assertEqual([e["id"] for e in rows], [INTEREST, CHECK, NEXT])
        self.assertEqual({e["date"] for e in rows[:2]}, {"2027-01-01"})
        self.assertEqual(rows[0]["evidence"], ["Bills/2027-01-01/interest.png"])
        self.assertTrue((self.view / rows[0]["evidence"][0]).is_file())
        self.assertFalse((self.ledger / "Bills/2026-12-31/interest.png").exists())
        self.assertTrue(self.ledger_clean())

    def test_description_and_note_keep_everything_else(self):
        self.seed()
        before = self.rows()
        for field, value in [("description", "Willow meal"), ("note", "With Asha")]:
            request = self.request(LUNCH, NEXT, field=field, value=value)
            apply(self.settings, self.approved(request))
        after = self.rows()
        for identity in (LUNCH, NEXT):
            wanted = dict(
                before[identity], description="Willow meal", notes=["With Asha"]
            )
            self.assertEqual(after[identity], wanted)
        with self.assertRaisesRegex(ValueError, "Already set"):
            preview(self.settings, self.request(LUNCH, field="note", value="With Asha"))

    def test_a_filed_statement_keeps_its_closing_balance(self):
        self.seed(statement=True)
        self.refused(
            self.request(INTEREST, linked=True, field="date", value="2027-01-01"),
            "[Ss]tatement",
        )

    def test_requests_outside_the_offered_choices_are_refused(self):
        self.seed()
        for request, words in [
            (self.request(LUNCH, value="Expenses:Unknown"), "existing category"),
            (self.request(LUNCH, value="Assets:Bank"), "existing category"),
            (self.request(LUNCH, value="Income:Interest"), "another kind of category"),
            (self.request(LUNCH, field="date", value="2026-02-30"), "real calendar"),
            (self.request("9" * 16), "no longer exists"),
            (self.request(LUNCH, field="postings"), "one detail"),
            (self.request(), "Choose up to"),
            (dict(self.request(LUNCH), issue="0" * 32), "already closed"),
        ]:
            with self.subTest(request=request):
                with self.assertRaisesRegex(ValueError, words):
                    preview(self.settings, request)
