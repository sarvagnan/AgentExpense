"""Compare whole card plans to independent scans on fictional inputs.

For a larger offline sweep, run from review-dashboard/server in its environment:
CARD_PLAN_CASES=5000 python -m unittest discover -s tests -p test_card_plan_equivalence.py
"""

from collections import Counter
from copy import deepcopy
from decimal import Decimal
import os
from random import Random

from support import Fixture, entry, posting
from card_plan_reference import plan as reference_plan
from statement_rules import plan
from store import held_models


CARD = "Liabilities:Plastic:Main"
OTHER = "Liabilities:Plastic:Other"
DAY = "2026-01-05"


def card_case(root, rng):
    purchases, rows = [], []

    def purchase(label, amount, *, day=DAY, card=CARD, **fields):
        # Different proportions make the selected precedent visible even on ties.
        part = Decimal(rng.randrange(1, int(Decimal(amount) * 100))) / 100
        posts = [
            posting("Expenses:Food", f"{part:.2f}"),
            posting("Expenses:Travel", f"{Decimal(amount) - part:.2f}"),
            posting(card, "-" + amount),
        ]
        item = entry(f"{len(purchases):016x}", day, label, posts, **fields)
        purchases.append(item)
        return item

    def row(serial, label, amount, direction="Debit", **fields):
        rows.append(
            dict(
                date=DAY,
                serial=serial,
                description=label,
                amount=amount,
                direction=direction,
                page=1,
                **fields,
            )
        )

    # The same normalized name occurs as a whole description, a suffix and
    # competing merchant notes. Shuffle equal-date entries before planning.
    names = ["Fable Shop", "FABLE.shop", "Lunch — Till — Fable/Shop"]
    aliases = ["ALIAS!", "alias", "Straße", "STRASSE", "!!!", "दवा", "रेस्तरां"]
    for i in range(rng.randint(4, 12)):
        label = rng.choice(names + ["Unrelated", "!!!", "Other — Straße"])
        notes = [
            "statement merchant: " + rng.choice(aliases),
            "Statement merchant: Alias",
        ]
        if i < 2:
            label, notes = names[i + 1], ["statement merchant: Alias"]
        old = purchase(
            label,
            "10.00",
            day="2025-12-23" if i < 2 else rng.choice(["2025-12-22", "2025-12-23"]),
            statement=dict(
                end="2025-12-31" if i < 2 else rng.choice(["2025-12-29", "2025-12-31"]),
                serial=f"filed{i}",
                page=1,
            ),
            notes=notes,
        )
        if rng.randrange(4):
            old["postings"] = [
                posting(rng.choice(["Expenses:Food", "Expenses:Travel"]), "10.00"),
                posting(CARD, "-10.00"),
            ]
        if rng.randrange(6) == 0:
            old["postings"][0]["date"] = old["date"]
    purchase(
        "Fable Shop",
        "10.00",
        day="2025-12-30",
        card=OTHER,
        statement=dict(end="2025-12-31"),
    )
    purchase("Fable Shop", "10.00", statement=dict(end="2026-01-31"))
    row("name", "Fable shop", "13.27")
    row("alias", "Alias", "3.11", rng.choice(["Debit", "Credit"]))
    row("foreign", "Fable.shop", "22.00", foreignAmount="0.25", foreignCurrency="USD")

    # Include unique reversals, duplicate debits and credits, and partial refunds.
    for serial in ("charge1", "charge2")[: rng.randint(1, 2)]:
        purchase("Oak Market", "40.00", statement=dict(serial=serial))
        row(serial, "Oak-Market", "40.00")
    if rng.randrange(2):
        row("unknown", "Oak market", "40.00")
    row("refund", "Oak/Market", rng.choice(["40.00", "40.0"]), "Credit")
    if rng.randrange(2):
        row("partial", "Oak Market", rng.choice(["0.01", "19.99", "39.99"]), "Credit")
    purchase("Bakery", "6.25")
    row("clear", "Bakery", "6.25")
    if rng.randrange(2):
        row("precision", "Oak Market", "40.0", "Credit")

    # Date ties, open candidates, unmatched entries and a foreign conversion.
    for i in range(2):
        purchase("Bus", "15.00")
        row(f"bus{i}", "Bus", "15.00")
        purchase("Train", "25.00")
    row("train", "Train", "25.00")
    for _ in range(rng.randint(1, 2)):
        overseas = purchase("Overseas", "80.00")
        overseas["postings"] = [
            posting(
                "Expenses:Travel",
                "1.00",
                "USD",
                cost=dict(amount="80.00", commodity="INR", per="total"),
            ),
            posting(CARD, "-80.00"),
        ]
    row("overseas", "Overseas", "81.00", foreignAmount="1.00", foreignCurrency="USD")

    for i in range(rng.randrange(9)):
        row(
            f"extra{i}",
            rng.choice(names + aliases + ["Oak Market", "New shop"]),
            rng.choice(["40.00", "4.00", "7.13"]),
            rng.choice(["Credit", "Debit"]),
        )
    rng.shuffle(purchases)
    rng.shuffle(rows)
    documents = {
        root / "data/accounts.json": {
            "accounts": {
                CARD: dict(kind="card", currency="INR"),
                OTHER: dict(kind="card", currency="INR"),
                "Expenses:Food": {},
                "Expenses:Travel": {},
                "Expenses:Uncategorized": {},
            }
        },
        root / "data/card-statements.json": [
            {"account": CARD, "end": "2025-12-31", "total-due": "0.00"}
        ],
        root / "data/expenses/2025.json": [p for p in purchases if p["date"] < "2026"],
        root / "data/expenses/2026.json": [p for p in purchases if p["date"] >= "2026"],
    }
    statement = dict(
        kind="card",
        account=CARD,
        periodStart="2026-01-01",
        periodEnd="2026-01-31",
        totalDue=None,
        rows=rows,
    )
    return documents, statement


def choices(items, rng):
    fixed = {}
    for item in items:
        if not item["needs_user"]:
            continue
        serial = item["row"]["serial"]
        if serial != "train" and rng.choice([True, False]):
            continue
        if item["candidates"]:
            candidate = rng.choice(item["candidates"])
            action = "conversion" if candidate.get("conversion") else "match"
            decision = dict(action=action, entry_id=candidate["entryId"])
        elif rng.choice([True, False]):
            decision = dict(action="pending", account="Expenses:Uncategorized")
        else:
            decision = dict(action="account", account="Expenses:Food")
        fixed[serial] = dict(item, decision=decision)
    return fixed


class CardPlanEquivalenceTests(Fixture):
    def test_unambiguous_purchases_still_agree_with_the_original_planner(self):
        with held_models(self.ledger):
            for seed in range(32):
                documents, statement = card_case(self.ledger, Random(seed))
                documents[self.ledger / "data/expenses/2025.json"] = [
                    entry(
                        "f" * 16,
                        "2025-12-01",
                        "Fable Shop",
                        [posting("Expenses:Food", "10.00"), posting(CARD, "-10.00")],
                        statement=dict(end="2025-12-31"),
                    )
                ]
                statement["rows"] = [
                    row
                    for row in statement["rows"]
                    if row["serial"] in {"name", "charge1", "train", "overseas"}
                ]
                self.assertEqual(
                    plan(documents, statement, self.ledger),
                    reference_plan(documents, statement, self.ledger, legacy=True),
                    f"seed {seed}",
                )

    def test_full_card_plans_before_and_after_saved_choices(self):
        cases = max(128, int(os.environ.get("CARD_PLAN_CASES", "128")))
        counts = Counter()
        with held_models(self.ledger):
            for seed in range(cases):
                with self.subTest(seed=seed):
                    rng = Random(seed)
                    documents, statement = card_case(self.ledger, rng)
                    initial = reference_plan(documents, statement, self.ledger)
                    fixed = choices(initial["items"], rng)
                    revised = reference_plan(
                        documents, statement, self.ledger, fixed=fixed
                    )
                    for saved, expected in (({}, initial), (fixed, revised)):
                        # Independent copies prevent shared rows or saved decisions
                        # from concealing a mutation in the optimized planner.
                        actual = plan(
                            deepcopy(documents),
                            deepcopy(statement),
                            self.ledger,
                            fixed=deepcopy(saved),
                        )
                        self.assertEqual(actual, expected, f"saved rows {list(saved)}")
                        counts.update(actual["counts"])
        self.assertTrue(
            {
                "booked_before",
                "familiar_merchant",
                "reversal",
                "serial",
                "needs_you",
                "exact",
                "foreign_currency",
            }
            <= counts.keys()
        )
        if cases > 128:
            print(
                f"Compared {cases * 2} card plans, {counts.total()} rows: {dict(counts)}"
            )
