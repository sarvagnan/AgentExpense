"""Bank planning against mixed filed and unfiled activity."""

from pathlib import Path
from random import Random
import re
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


class FullScan:
    """The pre-index search space and precedent rule, independent of the indexes."""

    def __init__(self, previous, available, account):
        self.previous = previous
        self.available = available

    def members(self, row):
        return self.previous

    def candidates(self, row):
        return self.available

    def precedent(self, row):
        def normal(value):
            return re.sub(r"[\W_]+", " ", value.casefold()).strip()

        name = normal(row["description"])
        matches = [
            e
            for e in self.available
            if name
            and e["status"] == "confirmed"
            and e["date"] < row["date"]
            and normal(e["description"]) == name
        ]
        return max(matches, key=lambda e: e["date"], default=None)


class BankPlanningTests(unittest.TestCase):
    def test_complete_plans_match_full_scans_for_mixed_history(self):
        # The same merchant and amounts recur across overlapping exports and
        # manual entries. Vary row order, ledger ties, references and balances.
        for seed in range(40):
            rng = Random(seed)
            payments, members, rows = [], [], []
            for i in range(18):
                day = rng.randint(1, 6)
                amount = rng.choice(["10", "10.00", "15.00", "25.00"])
                name = rng.choice(["Straße_商店", "STRASSE 商店", "Rail", "Cafe"])
                ref = rng.choice([None, "POS-1", "POS-2", f"TX-{i}"])
                e = payment(
                    i,
                    day,
                    amount,
                    f"Expenses:Shop{i}",
                    description=name,
                    references={"reference": ref},
                )
                payments.append(e)
                if i < 9:
                    e["statement"] = statement_row(end="2026-01-15", serial=f"old{i}")
                    old = row(
                        f"old{i}",
                        day,
                        amount,
                        name,
                        reference=ref,
                        balance=rng.choice([None, "100.00", "90"]),
                    )
                    members.append({**old, "entry-id": e["id"]})
                    rows.append(
                        dict(
                            old,
                            serial=f"new{i}",
                            reference=rng.choice([ref, None]),
                            balance=rng.choice([old["balance"], None, "90.00"]),
                        )
                    )
            estimate = payment(20, 5, "9.50")
            estimate["postings"][0] = posting(
                "Expenses:Travel",
                "2",
                "USD",
                cost=dict(amount="9.50", commodity="INR", per="total"),
            )
            payments.append(estimate)
            rows.extend(
                [
                    row(
                        "foreign", 5, "11", foreignAmount="2.00", foreignCurrency="USD"
                    ),
                    row(
                        "alias",
                        4,
                        payments[0]["postings"][0]["amount"],
                        reference="old0",
                    ),
                    row("ordinary", 5, "10"),
                    row("prior", 5, "32", "Strasse / 商店"),
                    row("refund", 5, "15") | {"direction": "Credit"},
                ]
            )
            rng.shuffle(rows)
            options = dict(
                debt=seed % 3 == 0,
                start_date="2026-01-02",
                reserved=[payments[-2]["id"]],
            )
            with self.subTest(seed=seed):
                with patch.object(reconcile_bank, "_History", FullScan):
                    expected = plan(payments, rows, members, **options)
                self.assertEqual(plan(payments, rows, members, **options), expected)

    def test_multiple_account_postings_are_checked_only_when_eligible(self):
        split = payment(1, references={"reference": "paid"})
        split["postings"][1:] = [posting(BANK, "-4"), posting(BANK, "-6")]
        members = [{**row("filed"), "entry-id": split["id"]}]
        fixed = row("held", reference="paid")
        choice = dict(
            row=fixed,
            rule="manual",
            needs_user=False,
            decision=dict(action="match", entry_id=split["id"]),
        )
        ordinary = row("new", 3)
        # A reference on a fixed decision does not make the split eligible for
        # the other row. If that row itself carries the reference, it must fail.
        result = plan(
            [split, payment(2, 3)],
            [fixed, ordinary],
            members,
            fixed={"held": choice},
            reserved=[split["id"]],
        )
        self.assertEqual(result["items"][1]["rule"], "exact")
        with self.assertRaisesRegex(ValueError, "exactly one card posting"):
            plan(
                [split],
                [dict(ordinary, reference="paid")],
                members,
                reserved=[split["id"]],
            )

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
