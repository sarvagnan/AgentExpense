"""Bank planning against mixed filed and unfiled activity."""

from pathlib import Path
import unittest
from unittest.mock import patch

from test_ledger import entry, posting, statement_row
import reconcile_bank

BANK = "Assets:Bank:Savings Account"


def payment(identity, day=2, amount="10.00", category="Expenses:Test", **fields):
    return entry(
        f"{identity:016x}",
        f"2026-01-{day:02d}",
        postings=[posting(category, amount), posting(BANK, "-" + amount)],
        **fields,
    )


def row(serial, day=2, amount="10.00", description="Purchase", **fields):
    return dict(
        serial=serial,
        date=f"2026-01-{day:02d}",
        amount=amount,
        direction="Debit",
        description=description,
        **fields,
    )


def plan(payments, rows, members=(), *, debt=False, **options):
    root = Path("fixture")
    documents = {
        root / "data/accounts.json": {"accounts": {BANK: {"currency": "INR"}}},
        root / "data/expenses/2026.json": payments,
        root / "data/card-statements.json": [
            dict(account=BANK, end="2026-01-15", members=members)
        ],
    }
    statement = dict(account=BANK, kind="bank", periodEnd="2026-01-28", rows=rows)
    if debt:
        statement["sourceBalanceStyle"] = "debt"
    return reconcile_bank.bank_plan(documents, statement, root, **options)


class BankPlanningTests(unittest.TestCase):
    def test_prior_day_first_tie_and_unsuitable_latest_precedent(self):
        name = "Straße_商店"
        earlier = payment(1, 1, description=name, category="Expenses:Earlier")
        first = payment(2, 3, description=name, category="Expenses:First")
        later = payment(3, 3, description=name, category="Expenses:Later")
        split = payment(4, 6, description=name)
        split["postings"][:1] = [posting("Expenses:A", "4"), posting("Expenses:B", "6")]
        payments = [
            split,
            first,
            earlier,
            later,
            payment(5, 4, description=name, status="pending"),
            payment(6, 1, description="!!!"),
        ]
        rows = [row(str(d), d, "20", "STRASSE / 商店") for d in (7, 5, 3, 1)]
        rows.append(row("empty", 9, "20", "..."))
        items = plan(payments, rows, [{**row("old", 3), "entry-id": first["id"]}])[
            "items"
        ]
        self.assertEqual(
            [i["postings"][0]["account"] if i["postings"] else None for i in items],
            [None, "Expenses:First", "Expenses:Earlier", None, None],
        )

    def test_overlaps_keep_missing_identifiers_and_distinguish_conflicts(self):
        payments = [payment(i) for i in range(1, 5)]
        members = [
            {**row("a", reference="A", balance="90.00"), "entry-id": payments[0]["id"]},
            {**row("b", reference="B", balance="90.00"), "entry-id": payments[1]["id"]},
            {**row("c", balance="91.00"), "entry-id": payments[2]["id"]},
        ]
        rows = [
            row("exact", amount="10", reference="A", balance="90"),
            row("missing", reference="B"),
            row("ambiguous", balance="90"),
        ]
        exact, missing, ambiguous = plan(payments, rows, members)["items"]
        self.assertEqual(
            (exact["rule"], exact["entry_id"]), ("already_in_ledger", payments[0]["id"])
        )
        for item, expected in ((missing, payments[1:3]), (ambiguous, payments[:2])):
            self.assertEqual(item["rule"], "overlap")
            self.assertEqual(
                [c["entryId"] for c in item["candidates"]], [p["id"] for p in expected]
            )

    def test_filed_alias_reserved_decision_and_unmatched_order(self):
        billed = payment(1, statement=statement_row(end="2026-01-15", serial="alias"))
        held, free, future = payment(2), payment(3), payment(4, 29)
        members = [{**row("member"), "entry-id": billed["id"]}]
        rows = [row("fixed"), row("ref", 3, reference="alias"), row("ordinary", 3)]
        choice = dict(
            row=rows[0],
            rule="manual",
            needs_user=False,
            decision=dict(action="match", entry_id=held["id"]),
        )
        for debt in (False, True):
            result = plan(
                [billed, held, free, future],
                rows,
                members,
                debt=debt,
                fixed={"fixed": choice},
                reserved=[held["id"]],
            )
            fixed, ref, ordinary = result["items"]
            self.assertIs(fixed, choice)
            if debt:
                self.assertTrue(ref["needs_user"] and ordinary["needs_user"])
                self.assertEqual(
                    [e["entry_id"] for e in result["unmatched"]], [free["id"]]
                )
            else:
                self.assertEqual(
                    (ref["rule"], ref["entry_id"]), ("serial", billed["id"])
                )
                self.assertEqual(ordinary["entry_id"], free["id"])
                self.assertEqual(result["unmatched"], [])
        result = plan([free, billed, held, future], [], members)
        self.assertEqual(
            [e["entry_id"] for e in result["unmatched"]],
            [free["id"], billed["id"], held["id"]],
        )

    def test_exact_and_foreign_candidates_are_distinct_and_signed(self):
        original = {"original-amount": dict(commodity="USD", amount="-2.00")}
        exact = payment(1, **original)
        foreign = payment(2, amount="9.50", references={"reference": "ref"}, **original)
        credit = payment(3, amount="9.50", **original)
        credit["postings"] = [posting(BANK, "9.50"), posting("Expenses:Test", "-9.50")]
        members = [{**row("filed", amount="9.50"), "entry-id": foreign["id"]}]
        printed = row("new", reference="ref", foreignAmount="2", foreignCurrency="USD")
        item = plan([exact, credit, foreign], [printed], members)["items"][0]
        self.assertTrue(item["needs_user"])
        self.assertEqual(
            [(c["entryId"], c.get("conversion")) for c in item["candidates"]],
            [(foreign["id"], dict(old="9.50", billed="10.00")), (exact["id"], None)],
        )

    def test_large_mixed_history_only_scores_relevant_entries(self):
        payments = [payment(i, amount=str(1000 + i)) for i in range(10000)]
        members = [
            {**row(str(i), amount=str(1000 + i)), "entry-id": p["id"]}
            for i, p in enumerate(payments[:5000])
        ]
        rows = [row(str(i), 3, str(1000 + i)) for i in range(100)]
        rows.append(row("unfiled", 3, "10999.00"))
        with (
            patch.object(
                reconcile_bank, "row_candidates", wraps=reconcile_bank.row_candidates
            ) as score,
            patch.object(
                reconcile_bank,
                "possible_overlap",
                wraps=reconcile_bank.possible_overlap,
            ) as overlap,
            patch.object(
                reconcile_bank, "_normal", wraps=reconcile_bank._normal
            ) as normal,
        ):
            result = plan(payments, rows, members)
        self.assertEqual(result["counts"], {"booked_before": 100, "exact": 1})
        self.assertEqual(len(result["unmatched"]), 9999)
        self.assertEqual(sum(len(call.args[1]) for call in score.call_args_list), 1)
        self.assertEqual(overlap.call_count, 0)
        self.assertLessEqual(normal.call_count, len(payments) + len(rows))
