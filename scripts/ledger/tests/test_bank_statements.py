"""Balance-style membership checks remain active in every verified ledger write."""

from copy import deepcopy
from test_ledger import Fixture, entry, posting, statement_row
from store import load, dump
from check_store import check_card_statements
from reconcile_bank import bank_plan
from check_bank_statements import check_bank_statements

BANK = "Assets:Bank:Savings Account"


class BankMembershipTests(Fixture):
    def setUp(self):
        super().setUp()
        self.rows = [
            entry(
                "1" * 16,
                "2026-01-01",
                description="Opening",
                postings=[
                    posting(BANK, "100.00"),
                    posting("Equity:Opening Balances", "-100.00"),
                ],
            ),
            entry(
                "2" * 16,
                "2026-01-02",
                description="Fable Shop",
                evidence=["Bills/bank.csv"],
                references={"reference": "EX-001", "order-id": []},
                postings=[posting("Expenses:Test", "10.00"), posting(BANK, "-10.00")],
            ),
            entry(
                "3" * 16,
                "2026-01-28",
                description="Closing",
                evidence=["Bills/bank.csv"],
                postings=[
                    posting(
                        BANK,
                        "0.00",
                        **{"assert": dict(amount="90.00", commodity="INR")},
                    )
                ],
            ),
        ]
        self.member = dict(
            date="2026-01-02",
            serial="row-2",
            description="Fable Shop",
            amount="10.00",
            direction="Debit",
            citation=dict(sheet="CSV", row=2),
            reference="EX-001",
            balance="90.00",
            disposition="recorded",
            **{"entry-id": "2" * 16, "review-candidates": []},
        )
        self.summary = dict(
            kind="bank",
            id="4" * 16,
            account=BANK,
            start="2026-01-01",
            end="2026-01-28",
            source="Bills/bank.csv",
            reader="generic-csv",
            rows=1,
            members=[self.member],
            **{
                "source-balance-style": None,
                "opening-balance": "100.00",
                "closing-balance": "90.00",
                "debits": "10.00",
                "credits": "0.00",
                "assertion-id": "3" * 16,
            },
        )

    def documents(self):
        dump(self.year, self.rows)
        dump(self.root / "data/card-statements.json", [self.summary])
        return load(self.root)

    def test_membership_totals_and_assertion(self):
        result = check_card_statements(self.documents(), self.root)
        self.assertEqual(result["statements"][0]["closingBalance"], "90.00")

    def test_bad_totals_missing_member_assertion_and_running_balance(self):
        baseline = deepcopy(self.summary)
        for change, reason in [
            ({"debits": "11.00"}, "totals"),
            ({"assertion-id": "9" * 16}, "assertion"),
            ({"closing-balance": "91.00"}, "closing balance"),
        ]:
            self.summary = {**deepcopy(baseline), **change}
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_card_statements(self.documents(), self.root)
        self.summary = deepcopy(baseline)
        self.summary["members"][0]["balance"] = "91.00"
        with self.assertRaisesRegex(ValueError, "running balance"):
            check_card_statements(self.documents(), self.root)
        self.summary = deepcopy(baseline)
        self.summary["members"][0]["entry-id"] = "9" * 16
        with self.assertRaisesRegex(ValueError, "Missing"):
            check_card_statements(self.documents(), self.root)

    def test_same_period_and_forged_overlap_membership_are_rejected(self):
        documents = self.documents()
        second = deepcopy(self.summary)
        second.update(id="5" * 16, end="2026-02-28")
        second["members"][0]["disposition"] = "already-in-ledger"
        second["members"][0]["reference"] = "OTHER"
        documents[self.root / "data/card-statements.json"].append(second)
        with self.assertRaisesRegex(ValueError, "earlier membership"):
            check_card_statements(documents, self.root)

    def test_bank_matching_reserves_reference_before_similar_amount(self):
        documents = self.documents()
        documents[self.root / "data/card-statements.json"] = []
        row = dict(
            date="2026-01-02",
            serial="row-2",
            description="Fable Shop",
            amount="10.00",
            direction="Debit",
            citation=dict(sheet="CSV", row=2),
        )
        rows = [row, {**row, "serial": "row-3", "reference": "EX-001"}]
        statement = dict(account=BANK, periodEnd="2026-01-28", rows=rows)
        planned = bank_plan(documents, statement, self.root)
        self.assertEqual(planned["items"][1]["rule"], "serial")
        self.assertEqual(planned["items"][1]["entry_id"], "2" * 16)
        self.assertIsNone(planned["items"][0]["entry_id"])
        documents[self.year][1]["statement"] = statement_row(serial="EX-ALIAS")
        rows[0]["reference"] = "EX-ALIAS"
        competing = bank_plan(documents, statement, self.root)["items"]
        self.assertTrue(
            all(
                i["needs_user"] and i["candidates"][0]["entryId"] == "2" * 16
                for i in competing
            )
        )

    def test_later_history_uses_imported_after_start_hook(self):
        documents = self.documents()
        documents[self.root / "data/card-statements.json"] = []
        row = dict(
            date="2026-01-15",
            serial="row-2",
            description="Other printed name",
            amount="10.00",
            direction="Debit",
            citation=dict(sheet="CSV", row=2),
        )
        planned = bank_plan(
            documents,
            dict(account=BANK, periodEnd="2026-01-28", rows=[row]),
            self.root,
            start_date="2026-01-01",
        )
        self.assertEqual(
            planned["items"][0]["duplicate_reason"], "imported-after-start"
        )
        self.assertTrue(planned["items"][0]["needs_user"])

    def test_dates_decide_between_candidates_and_a_clear_foreign_match_converts(self):
        from reconcile_statement import date_matches

        c = lambda entry, days, **extra: dict(
            entryId=entry, date=f"2026-01-{days + 2:02d}", dayDistance=days, **extra
        )
        # Each row's nearest entry is three or more days closer than anything else.
        self.assertEqual(
            {
                k: v["entryId"]
                for k, v in date_matches(
                    {"a": [c("e1", 0), c("e2", 31)], "b": [c("e2", 0), c("e1", 29)]},
                    {"a": "2026-01-02", "b": "2026-01-31"},
                ).items()
            },
            {"a": "e1", "b": "e2"},
        )
        # A day apart: the dates do not decide.
        self.assertEqual(
            date_matches({"a": [c("e1", 0), c("e2", 1)]}, {"a": "2026-01-02"}), {}
        )
        # Only one way to pair two close rows with two close entries.
        self.assertEqual(
            {
                k: v["entryId"]
                for k, v in date_matches(
                    {"a": [c("e1", 0), c("e2", 1)], "b": [c("e2", 0)]},
                    {"a": "2026-01-02", "b": "2026-01-03"},
                ).items()
            },
            {"a": "e1", "b": "e2"},
        )
        # Two rows, one close entry: ask.
        self.assertEqual(
            date_matches(
                {"a": [c("e1", 0)], "b": [c("e1", 1)]},
                {"a": "2026-01-02", "b": "2026-01-03"},
            ),
            {},
        )
        # Foreign-amount candidates take part only when allowed.
        self.assertEqual(
            date_matches(
                {"a": [c("e1", 0, conversion={})]},
                {"a": "2026-01-02"},
                conversions=False,
            ),
            {},
        )

        docs = self.documents()
        docs[self.root / "data/card-statements.json"] = []
        foreign = docs[self.year][1]
        foreign["postings"] = [
            posting(
                "Expenses:Test",
                "2.00",
                "USD",
                cost=dict(amount="9.50", commodity="INR", per="total"),
            ),
            posting(BANK, "-9.50"),
        ]
        row = {
            **self.member,
            "reference": None,
            "description": "FABLE shop",
            "foreignAmount": "2.00",
            "foreignCurrency": "USD",
        }
        item = bank_plan(
            docs, dict(account=BANK, periodEnd="2026-01-28", rows=[row]), self.root
        )["items"][0]
        self.assertEqual(
            (item["rule"], item["needs_user"], item["entry_id"], item["decision"]),
            (
                "foreign_currency",
                False,
                "2" * 16,
                dict(action="conversion", entry_id="2" * 16),
            ),
        )

    def test_amount_matching_checks_description_and_asks_about_ambiguous_rows(self):
        docs = self.documents()
        docs[self.root / "data/card-statements.json"] = []
        row = {**self.member, "reference": None, "description": "Cable fees"}
        statement = dict(account=BANK, periodEnd="2026-01-28", rows=[row])
        conflict = bank_plan(docs, statement, self.root)["items"][0]
        self.assertTrue(conflict["needs_user"])
        self.assertIsNone(conflict["entry_id"])
        self.assertEqual(conflict["candidates"][0]["entryId"], "2" * 16)
        row["description"] = "Fable Shop"
        for day, amount, candidates, needs_user in [
            ("2026-01-02", "10.00", ["2" * 16], False),
            ("2026-01-04", "10.00", ["2" * 16], False),
            ("2026-01-05", "10.00", ["2" * 16], True),
            ("2026-01-02", "12.00", [], True),
        ]:
            with self.subTest(day=day, amount=amount):
                row.update(date=day, amount=amount)
                item = bank_plan(docs, statement, self.root)["items"][0]
                self.assertEqual([c["entryId"] for c in item["candidates"]], candidates)
                self.assertIs(item["needs_user"], needs_user)
        row.update(date="2026-01-02", amount="10.00")
        statement["rows"].append({**row, "serial": "another", "date": "2026-01-05"})
        items = bank_plan(docs, statement, self.root)["items"]
        # Three days later, the other row does not compete with a same-day match.
        self.assertEqual(
            [(item["needs_user"], item["entry_id"]) for item in items],
            [(False, "2" * 16), (True, None)],
        )
        statement["rows"][-1]["date"] = "2026-01-04"
        items = bank_plan(docs, statement, self.root)["items"]
        self.assertTrue(
            all(item["needs_user"] and item["candidates"] for item in items)
        )
        statement["rows"].pop()
        docs[self.year].append(
            {**docs[self.year][1], "id": "5" * 16, "date": "2026-01-03"}
        )
        item = bank_plan(docs, statement, self.root)["items"][0]
        self.assertTrue(item["needs_user"])
        self.assertEqual(
            [c["entryId"] for c in item["candidates"]], ["2" * 16, "5" * 16]
        )
        row["direction"] = "Credit"
        self.assertEqual(
            bank_plan(docs, statement, self.root)["items"][0]["candidates"], []
        )
        row["direction"] = "Debit"
        docs[self.year].pop()
        docs[self.year][1]["postings"][1]["commodity"] = "USD"
        self.assertEqual(
            bank_plan(docs, statement, self.root)["items"][0]["candidates"], []
        )

    def test_read_only_bank_reconciliation_uses_general_matching(self):
        from reconcile_statement import reconcile, text_report

        documents = self.documents()
        documents[self.root / "data/card-statements.json"] = []
        row = {**self.member, "page": 1}
        documents[self.root / "data/accounts.json"]["accounts"][BANK]["statement"] = (
            dict(reader="generic-csv", identifier="BANK-ONE", options=None)
        )
        report = reconcile(
            documents,
            [row],
            start="2026-01-01",
            end="2026-01-28",
            account=BANK,
            identifier="BANK-ONE",
            root=self.root,
        )
        self.assertEqual(report["kind"], "bank")
        self.assertEqual(report["items"][0]["entry_id"], "2" * 16)
        self.assertIn("Read-only proposals", text_report(report))

    def test_different_unicode_merchants_do_not_share_an_empty_precedent_key(self):
        documents = self.documents()
        documents[self.root / "data/card-statements.json"] = []
        documents[self.year][1]["description"] = "旧商店"
        row = dict(
            date="2026-01-15",
            serial="row-2",
            description="新书店",
            amount="15.00",
            direction="Debit",
            citation=dict(sheet="CSV", row=2),
        )
        report = bank_plan(
            documents, dict(account=BANK, periodEnd="2026-01-28", rows=[row]), self.root
        )
        self.assertEqual(report["items"][0]["rule"], "needs_you")
        self.assertIsNone(report["items"][0]["postings"])


class EarlyCardMembershipTests(Fixture):
    """A normalized card statement bills purchases dated up to 31 days before its period."""

    CARD = "Liabilities:Credit Cards:Example Card"

    def setUp(self):
        super().setUp()
        card = lambda identity, day, amount, **fields: entry(
            identity,
            day,
            amount,
            description="Fable Shop",
            evidence=["Bills/card.pdf"],
            **fields,
        )
        opening = entry(
            "1" * 16,
            "2025-11-01",
            description="Opening",
            postings=[
                posting(self.CARD, "0.00"),
                posting("Equity:Opening Balances", "0.00"),
            ],
        )
        self.early, self.unbilled = (
            card("2" * 16, "2025-12-29", "10.00"),
            card("3" * 16, "2026-01-27", "5.00"),
        )
        dump(self.root / "data/expenses/2025.json", [opening, self.early])
        dump(self.year, [self.unbilled])
        self.member = dict(
            date="2025-12-29",
            serial="EX-001",
            description="Fable Shop",
            amount="10.00",
            direction="Debit",
            citation=dict(page=1, line=12),
            reference="EX-001",
            balance=None,
            disposition="recorded",
            **{"entry-id": "2" * 16, "review-candidates": []},
        )
        self.summary = dict(
            kind="bank",
            id="4" * 16,
            account=self.CARD,
            start="2026-01-01",
            end="2026-01-28",
            source="Bills/card.pdf",
            reader="personal-card",
            rows=1,
            members=[self.member],
            **{
                "source-balance-style": "debt",
                "opening-balance": "0.00",
                "closing-balance": "-10.00",
                "debits": "10.00",
                "credits": "0.00",
                "assertion-id": None,
            },
        )

    def check(self, *summaries):
        dump(self.root / "data/card-statements.json", list(summaries))
        return check_card_statements(load(self.root), self.root)

    def test_early_member_without_closing_assertion_and_unbilled_report(self):
        result = self.check(self.summary)
        self.assertEqual(result["statements"][0]["result"], "PASS")
        # Made inside the period but not billed: a later statement bills it early.
        self.assertEqual([u["id"] for u in result["unbilled"]], ["3" * 16])

    def test_date_bounds_and_single_billing(self):
        for day, problem in [
            ("2025-11-30", "more than 31 days.*page 1, line 12"),
            ("2026-01-29", "after the statement period ends"),
        ]:
            with self.subTest(day=day), self.assertRaisesRegex(ValueError, problem):
                self.check({**self.summary, "members": [{**self.member, "date": day}]})
        # Without the debt marker it is a signed account statement: strict dates.
        self.check(self.summary)
        documents = load(self.root)
        documents[self.root / "data/card-statements.json"][0][
            "source-balance-style"
        ] = None
        with self.assertRaisesRegex(
            ValueError, "before the statement period starts: page 1, line 12"
        ):
            check_bank_statements(documents, self.root)
        second = {
            **deepcopy(self.summary),
            "id": "5" * 16,
            "start": "2026-01-29",
            "end": "2026-02-28",
            "opening-balance": "-10.00",
            "closing-balance": "-20.00",
        }
        with self.assertRaisesRegex(
            ValueError, "already a member of another statement"
        ):
            self.check(self.summary, second)
