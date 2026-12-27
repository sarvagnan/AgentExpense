"""Bank planning against mixed filed and unfiled activity."""

from copy import deepcopy
import os
from pathlib import Path
from random import Random
import unittest
from unittest.mock import patch

from test_ledger import entry, posting, statement_row
import bank_plan_reference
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


def plan(payments, rows, members=(), *, debt=False, end="2026-01-28", **options):
    root = Path("fixture")
    documents = {
        root / "data/accounts.json": {"accounts": {BANK: {"currency": "INR"}}},
        root / "data/expenses/2026.json": payments,
        root / "data/card-statements.json": [
            dict(account=BANK, end="2026-01-15", members=members)
        ],
    }
    statement = dict(account=BANK, kind="bank", periodEnd=end, rows=rows)
    if debt:
        statement["sourceBalanceStyle"] = "debt"
    return reconcile_bank.bank_plan(documents, statement, root, **options)


def mixed_history(seed):
    """Generate a reproducible in-memory ledger and an overlapping statement."""
    rng = Random(seed)
    root = Path("fixture")
    currency = rng.choice(["INR", "EUR"])
    foreign = rng.choice(["USD", "GBP"])
    payments, rows = [], []
    first, second, current = [], [], []
    for i in range(rng.randint(12, 24)):
        day = rng.randint(5, 19)
        amount = rng.choice(["10", "10.00", "15.00", "25.00"])
        name = rng.choice(["Straße_商店", "STRASSE 商店", "Rail", "Cafe", "!!!"])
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
        printed = row(
            f"old{i}",
            day,
            amount,
            name,
            reference=ref,
            balance=rng.choice([None, "100.00", "90"]),
        )
        if rng.randrange(5) == 0:
            printed["direction"] = "Credit"
            e["postings"] = [
                posting("Expenses:Refund", "-" + amount),
                posting(BANK, amount),
            ]
        if i % 2:
            if rng.randrange(3) == 0:
                e["status"] = "pending"
            continue
        member = {**printed, "entry-id": e["id"]}
        if day <= 12:
            first.append(member)
        if 8 <= day <= 18:
            second.append(member)
        if day == 19:
            current.append(member)
            rows.append(printed)
        end = 12 if day <= 12 else 18 if day <= 18 else 28
        e["statement"] = statement_row(end=f"2026-01-{end}", serial=printed["serial"])
        if 8 <= day <= 18:
            rows.append(
                dict(
                    printed,
                    serial=f"new{i}",
                    reference=rng.choice([ref, None]),
                    balance=rng.choice([printed["balance"], None, "90.00"]),
                )
            )

    # A repeated signed amount makes two equally good pairings. The prior
    # description also ties on date but the categories disagree.
    for i in (30, 31):
        payments.append(
            payment(i, 21, "42", f"Expenses:Tie{i}", description="Straße_商店")
        )
        rows.append(row(f"tie{i}", 21, "42.00", "STRASSE 商店"))
    rows.append(row("prior", 22, "32", "Strasse / 商店"))
    payments.append(payment(36, 22, "39", description="Straße_商店"))
    split = payment(32, 20, "10")
    split["postings"][:1] = [posting("Expenses:A", "4"), posting("Expenses:B", "6")]
    estimate = payment(33, 20, "9.50")
    if seed % 2:
        estimate["postings"][0] = posting(
            "Expenses:Travel",
            "2",
            foreign,
            cost=dict(amount="9.50", commodity=currency, per="total"),
        )
    else:
        estimate["original-amount"] = dict(amount="-2", commodity=foreign)
    held = payment(34, 25, "10", references={"reference": "held"})
    fixed = row("held", 25, reference="held")
    if seed % 4 == 0:
        # Multiple account postings must not reject a previously filed, reserved
        # entry. The original planner checks only entries eligible for this row.
        held["postings"][1:] = [posting(BANK, "-4"), posting(BANK, "-6")]
        current.append({**fixed, "entry-id": held["id"]})
    payments.extend([split, estimate, held, payment(35, 29)])
    pending = seed % 4 == 1
    choice = dict(
        row=fixed,
        rule="manual",
        needs_user=False,
        decision=dict(action="pending", account="Expenses:Uncategorized")
        if pending
        else dict(action="match", entry_id=held["id"]),
    )
    rows.extend(
        [
            fixed,
            row("foreign", 20, "11", foreignAmount="2.00", foreignCurrency=foreign),
            row(
                "alias",
                15,
                amount=payments[0]["postings"][1]["amount"].lstrip("-"),
                reference="old0",
            ),
            row("ordinary", 20, "10"),
            row("refund", 13, "15") | {"direction": "Credit"},
        ]
    )
    debt = seed % 3 == 0
    if debt:
        # An older card statement can bill an entry without a bank member row.
        payments.append(
            payment(
                37, 17, "15", statement=statement_row(end="2026-01-18", serial="billed")
            )
        )
        rows.append(row("later", 18, "15", "Rail"))
    for e in payments:
        for p in e["postings"]:
            if p["commodity"] == "INR":
                p["commodity"] = currency
    rng.shuffle(payments)
    rng.shuffle(rows)
    documents = {
        root / "data/accounts.json": {"accounts": {BANK: {"currency": currency}}},
        root / "data/expenses/2026.json": payments,
        root / "data/card-statements.json": [
            dict(account=BANK, start="2026-01-01", end="2026-01-12", members=first),
            dict(account=BANK, start="2026-01-08", end="2026-01-18", members=second),
            dict(account=BANK, start="2026-01-08", end="2026-01-28", members=current),
        ],
    }
    statement = dict(
        account=BANK,
        kind="bank",
        periodStart="2026-01-08",
        periodEnd="2026-01-28",
        rows=rows,
    )
    if debt:
        statement["sourceBalanceStyle"] = "debt"
    options = dict(
        start_date="2026-01-10",
        fixed={"held": choice},
        reserved=[] if pending else [held["id"]],
    )
    return documents, statement, root, options


class BankPlanningTests(unittest.TestCase):
    def test_complete_plans_match_full_scans_for_mixed_history(self):
        # Increase AGENTEXPENSE_BANK_CASES for a larger offline sweep.
        cases = max(64, int(os.environ.get("AGENTEXPENSE_BANK_CASES", "64")))
        for seed in range(cases):
            with self.subTest(seed=seed):
                inputs = mixed_history(seed)
                docs, statement, root, options = deepcopy(inputs)
                expected = bank_plan_reference.bank_plan(
                    docs, statement, root, **options
                )
                docs, statement, root, options = inputs
                self.assertEqual(
                    reconcile_bank.bank_plan(docs, statement, root, **options), expected
                )

    def test_eligible_multi_posting_refusal_matches_full_scan(self):
        docs, statement, root, options = mixed_history(4)
        statement["rows"].append(row("retry", 26, reference="held"))
        with self.assertRaisesRegex(ValueError, "exactly one card posting") as expected:
            bank_plan_reference.bank_plan(docs, statement, root, **options)
        with self.assertRaises(ValueError) as actual:
            reconcile_bank.bank_plan(docs, statement, root, **options)
        self.assertEqual(actual.exception.args, expected.exception.args)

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

    def test_prior_day_excludes_same_day_and_ambiguous_history(self):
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
            [None, None, "Expenses:Earlier", None, None],
        )

    def test_category_change_or_tie_never_picks_a_winner_by_ledger_order(self):
        first = payment(1, 1, category="Expenses:Travel")
        for day in (1, 2):
            second = payment(2, day, category="Expenses:Food")
            for payments in ([first, second], [second, first]):
                item = plan(payments, [row("new", 4, "17")])["items"][0]
                self.assertTrue(item["needs_user"])
                self.assertIsNone(item["postings"])
        second = payment(2, 1, category="Expenses:Travel")
        item = plan([first, second], [row("new", 4, "17")])["items"][0]
        self.assertEqual(item["postings"][0]["account"], "Expenses:Travel")

    def test_credit_and_debit_precedents_are_independent(self):
        debit = payment(1, 1, category="Expenses:Travel")
        credit = payment(2, 2)
        credit["postings"] = [posting(BANK, "5"), posting("Income:Refund", "-5")]
        purchase = row("purchase", 3, "20")
        refund = row("refund", 3, "12") | {"direction": "Credit"}
        for past, printed in ((debit, refund), (credit, purchase)):
            item = plan([past], [printed])["items"][0]
            self.assertTrue(item["needs_user"])
            self.assertIsNone(item["postings"])
        items = plan([debit, credit], [purchase, refund])["items"]
        self.assertEqual(
            [(i["postings"][0]["account"], i["postings"][1]["amount"]) for i in items],
            [("Expenses:Travel", "-20.00"), ("Income:Refund", "12.00")],
        )

    def test_balance_alone_never_skips_a_movement_in_another_statement(self):
        old = payment(1)
        for ref in (None, "", "   "):
            member = {**row("old", balance="90", reference=ref), "entry-id": old["id"]}
            printed = row("new", balance="90.00", reference=ref)
            result = plan([old], [printed], [member])
            item = result["items"][0]
            self.assertEqual(item["rule"], "overlap")
            self.assertTrue(item["needs_user"])
            self.assertIsNone(item["entry_id"])
            self.assertEqual(item["candidates"][0]["entryId"], old["id"])
            self.assertEqual(result["unmatched"][0]["entry_id"], old["id"])

    def test_same_filed_statement_still_recognises_its_own_serial(self):
        old = payment(1)
        printed = row("local", balance="90")
        member = {**printed, "entry-id": old["id"]}
        item = plan([old], [printed], [member], end="2026-01-15")["items"][0]
        self.assertEqual((item["rule"], item["entry_id"]), ("serial", old["id"]))

    def test_overlap_requires_a_reference_unique_to_one_movement(self):
        first, other = payment(1), payment(2, 1, "5")
        printed = row("new", reference="repeated", balance="90")
        member = {**printed, "serial": "old", "entry-id": first["id"]}
        # Multiple exports can cite the very same entry. Count it once.
        same = dict(member, serial="again")
        item = plan([first], [printed], [member, same])["items"][0]
        self.assertEqual(item["rule"], "already_in_ledger")
        older = {**row("other", 1, "5", reference="repeated"), "entry-id": other["id"]}
        item = plan([first, other], [printed], [member, older])["items"][0]
        self.assertEqual(item["rule"], "overlap")
        self.assertTrue(item["needs_user"])
        duplicate = dict(printed, serial="second")
        items = plan([first], [printed, duplicate], [member])["items"]
        self.assertEqual([i["rule"] for i in items], ["overlap", "overlap"])

    def test_reused_references_cannot_fall_through_to_dates_or_precedents(self):
        recent = payment(1, 6, references={"reference": "shared"})
        older = payment(2, 1, "5", statement=statement_row(serial="shared"))
        printed = row("new", 6, reference="shared")
        for payments, rows in (
            ([recent, older], [printed]),
            ([recent], [printed, row("other", 7, "13", reference="shared")]),
            ([recent], [dict(printed, date="2026-01-20")]),
        ):
            items = plan(payments, rows)["items"]
            self.assertEqual(items[0]["candidates"][0]["entryId"], recent["id"])
            for item in items:
                self.assertTrue(item["needs_user"])
                self.assertIsNone(item["entry_id"])
                self.assertIsNone(item["postings"])
        # An alias and the printed reference on one payment are not two owners.
        recent["statement"] = statement_row(serial="shared")
        safe = plan([recent], [printed])["items"][0]
        self.assertEqual((safe["rule"], safe["entry_id"]), ("serial", recent["id"]))

    def test_reused_reference_keeps_conversion_as_a_manual_choice(self):
        estimate = payment(1, amount="9.50", references={"reference": "shop"})
        estimate["original-amount"] = dict(amount="2", commodity="USD")
        old = payment(2, 1, "5", references={"reference": "shop"})
        printed = row("new", reference="shop", foreignAmount="2", foreignCurrency="USD")
        item = plan([estimate, old], [printed])["items"][0]
        self.assertTrue(item["needs_user"])
        self.assertIsNone(item["decision"])
        self.assertIsNone(item["entry_id"])
        self.assertEqual(item["rule"], "foreign_currency")
        self.assertEqual(item["candidates"][0]["entryId"], estimate["id"])
        self.assertEqual(item["conversion"], {"old": "9.50", "billed": "10.00"})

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
                self.assertTrue(ref["needs_user"])
                self.assertIsNone(ref["entry_id"])
                self.assertEqual(ref["candidates"][0]["entryId"], billed["id"])
                self.assertEqual(ordinary["entry_id"], free["id"])
                self.assertEqual(
                    [e["entry_id"] for e in result["unmatched"]], [billed["id"]]
                )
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
