"""Varying-payment arithmetic and real hledger forecast contracts."""

from copy import deepcopy
from decimal import Decimal
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from recurring import (
    recompute_estimate,
    payment_history,
    varying_details,
    read_only_pass,
    simple_payment,
    advance,
)
from generate_ledger import forecast_templates, render_entry
from test_recurring import amount_check

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ledger import (
    entry as format2_entry,
    posting as full_posting,
    rule as format2_rule,
)

ACCOUNTS = {"Assets:Purse": {"kind": "cash", "currency": "EUR"}}


def payment(number, day, value, **extra):
    return format2_entry(
        f"{number:016x}",
        day,
        description="Willow Energy",
        postings=[
            full_posting("Expenses:Utilities", value, "EUR"),
            full_posting("Assets:Purse", "-" + value, "EUR"),
        ],
        **extra,
    )


def rule():
    value = format2_rule(
        "f000000000000001",
        "2026-11-12",
        description="Willow Energy",
        notes=["Keep these notes."],
        postings=payment(1, "2026-11-12", "50.00")["postings"],
    )
    value["amount"] = "varies"
    return value


class VaryingTests(unittest.TestCase):
    def test_median_outlier_fewer_none_links_and_history_identity(self):
        r = rule()
        rows = [
            payment(1, "2026-08-12", "40.00"),
            payment(2, "2026-09-12", "180.00"),
            payment(3, "2026-10-12", "48.00"),
        ]
        recompute_estimate(r, rows, ACCOUNTS)
        self.assertEqual(r["postings"][0]["amount"], "48.00")
        self.assertEqual(r["notes"], ["Keep these notes."])
        recompute_estimate(r, rows[:2], ACCOUNTS)
        self.assertEqual(Decimal(r["postings"][0]["amount"]), Decimal("110"))
        recompute_estimate(r, rows[:1], ACCOUNTS)
        self.assertEqual(r["postings"][0]["amount"], "40.00")
        recompute_estimate(r, [], ACCOUNTS)
        self.assertEqual(r["postings"][0]["amount"], "40.00")
        unrelated = payment(4, "2026-10-20", "5000.00")
        unrelated["description"] = "Other payee"
        linked = deepcopy(unrelated)
        linked["rule"] = {"id": r["id"], "occurrence": "2026-10-12"}
        self.assertEqual(len(payment_history(r, [*rows, unrelated], ACCOUNTS)), 3)
        self.assertEqual(payment_history(r, [*rows, linked], ACCOUNTS)[0], linked)
        linked["rule"]["id"] = "f000000000000002"
        self.assertEqual(len(payment_history(r, [*rows, linked], ACCOUNTS)), 3)
        wrong = payment(5, "2026-11-01", "50.00")
        wrong["postings"][0]["commodity"] = "GBP"
        self.assertEqual(len(payment_history(r, [*rows, wrong], ACCOUNTS)), 3)
        stats = varying_details(r, rows, ACCOUNTS)["varying"]
        self.assertEqual((stats["min"], stats["max"]), ("40.00", "180.00"))
        paid = payment_history(r, rows, ACCOUNTS)
        self.assertEqual(
            varying_details(r, [], ACCOUNTS, paid=paid),
            varying_details(r, rows, ACCOUNTS),
        )

    def test_foreign_purchase_counts_only_its_settled_debit(self):
        r = rule()
        foreign = payment(1, "2026-08-12", "53.00")
        foreign["postings"][0].update(
            commodity="USD",
            amount="8.00",
            cost=dict(commodity="EUR", amount="53.00", per="total"),
        )
        rows = [
            foreign,
            payment(2, "2026-09-12", "49.00"),
            payment(3, "2026-10-12", "48.01"),
        ]
        self.assertFalse(simple_payment(foreign, ACCOUNTS))
        recompute_estimate(r, rows, ACCOUNTS)
        self.assertEqual(r["postings"][0]["amount"], "49.00")
        with read_only_pass():
            stats = varying_details(r, rows, ACCOUNTS)["varying"]
            self.assertEqual(stats["history"][-1]["amount"], "53.00")
            self.assertEqual(stats["max"], "53.00")
            self.assertIsNone(amount_check(r, "104.00", rows, ACCOUNTS))
        for bad in ("cost", "payer", "assert", "split"):
            other = deepcopy(foreign)
            main, payer = other["postings"]
            if bad == "cost":
                main["cost"]["commodity"] = "GBP"
            elif bad == "payer":
                payer["commodity"] = main["cost"]["commodity"] = "GBP"
            elif bad == "assert":
                main["assert"] = {"amount": "8.00"}
            else:
                other["postings"].append(deepcopy(main))
            self.assertEqual(payment_history(r, [other], ACCOUNTS), [], bad)

    def test_last_six_strict_amount_boundaries_and_fixed_noop(self):
        r = rule()
        rows = [payment(i, f"2026-{i:02d}-12", f"{i * 10}.00") for i in range(1, 8)]
        # The old 10 is outside the most recent six (20..70).
        for value in ("10.00", "140.00"):
            self.assertIsNone(amount_check(r, value, rows, ACCOUNTS))
        for value in ("9.99", "140.01"):
            self.assertEqual(
                amount_check(r, value, rows, ACCOUNTS),
                dict(amount=value, min="20.00", max="70.00", currency="EUR"),
            )
        fixed = deepcopy(r)
        fixed["amount"] = "fixed"
        before = deepcopy(fixed)
        recompute_estimate(fixed, rows, ACCOUNTS)
        self.assertEqual(fixed, before)
        self.assertIsNone(amount_check(fixed, "1000.00", rows, ACCOUNTS))
        broken = deepcopy(r)
        broken["postings"].append(full_posting("Expenses:Fees", "1.00", "EUR"))
        with self.assertRaisesRegex(ValueError, "two-posting"):
            recompute_estimate(broken, rows, ACCOUNTS)

    def forecast(self, r, start, end):
        text = "\n".join(
            [
                "commodity EUR",
                "account Expenses:Utilities",
                "account Assets:Purse",
                "",
                *(
                    line
                    for template in forecast_templates(r)
                    for line in render_entry(template)
                ),
            ]
        )
        run = subprocess.run(
            [
                os.environ.get("HLEDGER_BIN") or shutil.which("hledger"),
                "-f",
                "-",
                "print",
                f"--forecast={start}..{end}",
            ],
            input=text,
            text=True,
            capture_output=True,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        return run.stdout

    def test_bill_replaces_one_occurrence_and_keeps_estimates_unbounded(self):
        r = rule()
        plain = self.forecast(r, "2026-11-01", "2027-02-01")
        self.assertIn("2026-11-12", plain)
        self.assertEqual(plain.count("50.00 EUR"), 6)
        for pay_by in (None, "2026-11-20", "2026-12-16"):
            with self.subTest(pay_by=pay_by):
                r["bill"] = {
                    "amount": "77.00",
                    "received": "2026-11-01",
                    "pay-by": pay_by,
                    "occurrence": "2026-11-12",
                    "evidence": [],
                }
                output = self.forecast(r, "2026-11-01", "2027-02-01")
                self.assertIn(pay_by or "2026-11-12", output)
                self.assertEqual(output.count("77.00 EUR"), 2)
                self.assertEqual(output.count("50.00 EUR"), 4)
                if pay_by:
                    self.assertNotIn("2026-11-12", output)
        # Clamped month-end advances must not emit the paid occurrence again.
        r = advance(
            dict(
                rule(),
                date="2026-01-31",
                schedule={
                    "every": "month",
                    "from": "2026-01-31",
                    "interval": 1,
                    "anchor-day": None,
                },
            ),
            "2026-01-31",
        )
        r["bill"] = {
            "amount": "77.00",
            "received": "2026-02-01",
            "pay-by": None,
            "occurrence": r["date"],
            "evidence": [],
        }
        output = self.forecast(r, "2026-02-01", "2026-05-01")
        self.assertIn("2026-02-28", output)
        self.assertIn("2026-03-31", output)
        self.assertEqual(output.count("77.00 EUR"), 2)

    def test_same_day_order_and_linked_pending_payment_are_retained(self):
        r = rule()
        rows = [payment(i, "2026-10-12", f"{i}.00") for i in range(1, 5)]
        self.assertEqual(
            [e["id"] for e in payment_history(r, rows, ACCOUNTS)],
            [e["id"] for e in reversed(rows)],
        )
        rows[-1]["status"] = "pending"
        rows[-1]["rule"] = {"id": r["id"], "occurrence": "2026-10-12"}
        recompute_estimate(r, rows, ACCOUNTS)
        self.assertEqual(r["postings"][0]["amount"], "3.00")

    def test_bill_bounds_clamped_quarterly_main_rule_after_its_occurrence(self):
        r = rule()
        r.update(
            date="2026-11-30",
            schedule={
                "every": "month",
                "interval": 3,
                "from": "2026-11-30",
                "anchor-day": 31,
            },
        )
        r["bill"] = {
            "amount": "77.00",
            "received": "2026-11-01",
            "pay-by": None,
            "occurrence": r["date"],
            "evidence": [],
        }
        output = self.forecast(r, "2026-11-01", "2027-08-01")
        self.assertEqual(output.count("2026-11-30"), 1)
        self.assertIn("2027-02-28", output)
        self.assertIn("2027-05-31", output)
        self.assertEqual(output.count("50.00 EUR"), 4)
        # The same phases remain unbounded well beyond the first forecast year.
        future = self.forecast(r, "2099-11-01", "2101-08-01")
        self.assertIn("2100-02-28", future)
        self.assertIn("2100-05-31", future)
        self.assertIn("2101-02-28", future)
        self.assertNotIn("77.00 EUR", future)
