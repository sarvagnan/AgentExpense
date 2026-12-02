"""Offline multi-currency proposals, settings commits and statement application."""

from copy import deepcopy
from decimal import Decimal
import json
import os
import subprocess
import sys
import threading
from unittest import skipIf
from unittest.mock import patch
from support import (
    FORMAT3,
    SERVER,
    Fixture,
    format2_only,
    ready,
    entry as store_entry,
    posting,
    meta,
)
from transactions import to_store, check, ProposalError, clean
from store import dump, load, read_json, entries
from setup_writes import plan_setup
from statement_pdf import parse_text, account_currency
from statement_fixtures import TEXT, statement_pdf
from statements import Statements
from statement_rules import convert, foreign
from agent import prompt_for, statement_result

CARD = "Liabilities:Plastic:Lumen"
BANK = "Assets:Checking:Alder"
TRAVEL = "Assets:Travel:Willow"


class CurrencyTests(Fixture):
    def setup_currencies(self):
        path = self.ledger / "data/accounts.json"
        value = read_json(path)
        value["commodities"] = ["INR", "USD", "EUR", "GBP"]
        value["accounts"].update(
            {
                CARD: meta(
                    kind="card",
                    currency="USD",
                    label="Lumen Card",
                    statement=dict(reader="example-card-pdf", identifier="5678"),
                ),
                BANK: meta(kind="bank", currency="USD"),
                TRAVEL: meta(kind="bank", currency="EUR"),
                "Equity:Opening Balances": {},
            }
        )
        dump(path, value)

    def proposal(self, original="EUR", charged="USD", cost=True):
        answer = ready(new=False)
        answer["attachment-names"] = []
        answer["entry"]["original-amount"] = dict(amount="46.80", commodity=original)
        answer["entry"]["postings"] = [
            dict(
                account="Expenses:Food",
                amount="46.80",
                commodity=original,
                cost=dict(amount="51.48", commodity=charged) if cost else None,
            ),
            dict(account=CARD, amount="-51.48", commodity=charged, cost=None),
        ]
        return answer

    def test_foreign_expense_requires_charge_and_same_currency_needs_no_conversion(
        self,
    ):
        self.setup_currencies()
        from currency_drafts import currency_request

        question = self.proposal(cost=False)
        question.update(status="question", question="Whose expense is this?")
        self.assertIsNone(
            currency_request(question, self.ledger),
            "A known charge must retain its ordinary question",
        )
        question["question"] = "How much was charged?"
        question["entry"]["postings"][1]["amount"] = "0.00"
        self.assertEqual(currency_request(question, self.ledger)["kind"], "expense")
        question["entry"]["postings"][1]["commodity"] = "EUR"
        self.assertIsNone(
            currency_request(question, self.ledger),
            "The marker must use the declared paying currency",
        )
        question["entry"]["postings"][0]["amount"] = "NaN"
        self.assertIsNone(currency_request(question, self.ledger))
        malformed = self.proposal(cost=False)
        malformed.update(status="question")
        malformed["entry"]["postings"][0]["commodity"] = "not-a-currency"
        self.assertIsNone(currency_request(malformed, self.ledger))
        with self.assertRaisesRegex(
            ProposalError, "needs the amount charged or a rate"
        ):
            to_store(self.proposal(cost=False), self.ledger, 0)
        entry, decl, _ = to_store(self.proposal(), self.ledger, 0)
        check(entry, decl, self.ledger)
        self.assertEqual(
            entry["postings"][0]["cost"],
            dict(amount="51.48", commodity="USD", per="total"),
        )
        # INR is a valid foreign commodity on a USD account too.
        entry, decl, _ = to_store(self.proposal(original="INR"), self.ledger, 0)
        check(entry, decl, self.ledger)
        answer = self.proposal(original="USD", cost=False)
        answer["entry"]["original-amount"] = None
        answer["entry"]["postings"][1]["amount"] = "-46.80"
        entry, decl, _ = to_store(answer, self.ledger, 0)
        check(entry, decl, self.ledger)
        self.assertIsNone(entry["postings"][0]["cost"])
        answer["entry"]["original-amount"] = dict(amount="46.80", commodity="USD")
        normalised, _, _ = to_store(answer, self.ledger, 0)
        self.assertIsNone(normalised["original-amount"])
        draft = dict(
            files=[], text="foreign lunch", saved_at="2026-10-31T12:00:00+00:00"
        )
        prompt, _ = prompt_for(self.settings, draft, self.base, self.base)
        prompt = " ".join(prompt.split())
        self.assertIn(
            "When neither the charged or received amount nor the rate is known, ask for one.",
            prompt,
        )
        self.assertIn(
            "keep the sent and received amounts in their respective currencies", prompt
        )

    def test_cross_currency_transfer_keeps_sent_received_and_cost(self):
        self.setup_currencies()
        answer = ready(new=False)
        answer["attachment-names"] = []
        answer["entry"]["original-amount"] = None
        answer["entry"]["postings"] = [
            dict(
                account=BANK,
                amount="-1000.00",
                commodity="USD",
                cost=dict(amount="920.00", commodity="EUR"),
            ),
            dict(account=TRAVEL, amount="920.00", commodity="EUR", cost=None),
        ]
        entry, decl, _ = to_store(answer, self.ledger, 0)
        check(entry, decl, self.ledger)
        self.assertEqual(
            [p["amount"] for p in entry["postings"]], ["-1000.00", "920.00"]
        )
        self.assertEqual([p["commodity"] for p in entry["postings"]], ["USD", "EUR"])
        answer["entry"]["postings"][1]["commodity"] = "USD"
        from transactions import AccountError

        with self.assertRaisesRegex(AccountError, "account currency EUR"):
            to_store(answer, self.ledger, 0)

    def test_settings_api_commits_verified_change_under_write_rules_and_locks_activity(
        self,
    ):
        self.setup_currencies()
        opening = store_entry(
            "1" * 16,
            "2026-10-01",
            "Opening",
            [
                posting(
                    TRAVEL,
                    "650.00",
                    "EUR",
                    **{"assert": dict(amount="650.00", commodity="EUR")},
                ),
                posting("Equity:Opening Balances", "-650.00", "EUR"),
            ],
        )
        activity = store_entry(
            "2" * 16,
            "2026-10-02",
            "Fictional purchase",
            [posting("Expenses:Food", "12.00", "USD"), posting(BANK, "-12.00", "USD")],
        )
        dump(self.ledger / "data/expenses/2026.json", [opening, activity])
        self.checkpoint("Currency settings baseline")
        with self.client(worker=False) as client:
            before = (self.view / "data/accounts.json").read_bytes()
            response = client.post(
                "/api/settings/default-currency", json={"currency": "GBP"}
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(self.ledger_clean())
            self.assertEqual((self.view / "data/accounts.json").read_bytes(), before)
            self.assertIn("Change default currency to GBP", self.last_change())
            response = client.post(
                "/api/accounts/currency", json={"account": TRAVEL, "currency": "USD"}
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(self.ledger_clean())
            row = entries(load(self.view))[0]
            self.assertEqual([p["commodity"] for p in row["postings"]], ["USD", "USD"])
            self.assertEqual(row["postings"][0]["amount"], "650.00")
            denied = client.post(
                "/api/settings/default-currency",
                json={"currency": "EUR"},
                headers={"origin": "https://foreign.invalid"},
            )
            self.assertEqual(denied.status_code, 403)
            if not FORMAT3:
                (self.ledger / "uncommitted.txt").write_text("Unfinished work")
                response = client.post(
                    "/api/settings/default-currency", json={"currency": "EUR"}
                )
                self.assertEqual(response.status_code, 409)
                self.assertIn("uncommitted", response.text)
                (self.ledger / "uncommitted.txt").unlink()
            response = client.post(
                "/api/accounts/currency", json={"account": BANK, "currency": "EUR"}
            )
            self.assertEqual(response.status_code, 409)
            self.assertIn("fixed by transaction", response.text)

    def seed_shared_opening(self):
        self.setup_currencies()
        equity = "Equity:Opening Balances"
        opening = store_entry(
            "1" * 16,
            "2026-10-01",
            "Shared opening",
            [
                posting(BANK, "40.00", "USD"),
                posting(TRAVEL, "50.00", "EUR"),
                posting(equity, "-40.00", "USD"),
                posting(equity, "-50.00", "EUR"),
            ],
        )
        dump(self.ledger / "data/expenses/2026.json", [opening])
        self.checkpoint("Shared opening in two currencies")

    def test_currency_retries_keep_the_current_revision_and_shared_opening_postings(
        self,
    ):
        self.seed_shared_opening()
        settings_records = self.ledger / "drafts/settings"
        with self.client(worker=False) as client:
            for route, body in (
                ("/api/accounts/currency", dict(account=TRAVEL, currency="USD")),
                ("/api/settings/default-currency", dict(currency="GBP")),
            ):
                with self.subTest(route=route):
                    previous = self.head()
                    first = client.post(route, json=body)
                    self.assertEqual(first.status_code, 200, first.text)
                    current = self.head()
                    self.assertNotEqual(current, previous)
                    self.assertEqual(first.json()["commit_id"], current)
                    before = self.bytes()
                    records = sorted(settings_records.rglob("*"))
                    with patch("account_currency.plan_setup", wraps=plan_setup) as plan:
                        retry = client.post(route, json=body)
                    self.assertEqual(retry.status_code, 200, retry.text)
                    self.assertEqual(retry.json()["commit_id"], current)
                    self.assertEqual(retry.json()["currency"], body["currency"])
                    self.assertEqual(retry.json()["account"], body.get("account"))
                    self.assertEqual(self.head(), current)
                    self.assertEqual(self.bytes(), before)
                    self.assertEqual(sorted(settings_records.rglob("*")), records)
                    plan.assert_not_called()
            saved = entries(load(self.view))[0]["postings"]
            self.assertEqual(
                [(p["commodity"], p["amount"]) for p in saved],
                [
                    ("USD", "40.00"),
                    ("USD", "50.00"),
                    ("USD", "-40.00"),
                    ("USD", "-50.00"),
                ],
            )

    @format2_only("format2-transaction")
    def test_repeating_account_currency_cli_keeps_the_published_shared_opening(self):
        self.seed_shared_opening()
        command = [
            "make",
            "--no-print-directory",
            "set-account-currency",
            f"ARGS='{TRAVEL}' USD",
        ]
        env = {
            **os.environ,
            "LEDGER_DIR": str(self.ledger),
            "LEDGER_PYTHON": sys.executable,
        }
        subprocess.run(
            command,
            cwd=self.application,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.checkpoint("Publish the staged currency change")
        before = self.bytes()
        retry = subprocess.run(
            command,
            cwd=self.application,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("Nothing changed", retry.stdout)
        self.assertEqual(self.bytes(), before)
        postings = entries(load(self.ledger))[0]["postings"]
        self.assertEqual(
            [(p["commodity"], p["amount"]) for p in postings],
            [("USD", "40.00"), ("USD", "50.00"), ("USD", "-40.00"), ("USD", "-50.00")],
        )

    @format2_only("format2-transaction")
    def test_account_currency_cli_refuses_the_current_points_code(self):
        account = "Assets:Points:Fern Rewards"
        path = self.ledger / "data/accounts.json"
        declared = read_json(path)
        declared["commodities"].append("FERNPTS")
        declared["accounts"][account] = meta(kind="points", currency="FERNPTS")
        dump(path, declared)
        self.checkpoint("Declare a fictional points account")
        before = self.bytes()

        command = [
            "make",
            "--no-print-directory",
            "set-account-currency",
            f"ARGS='{account}' FERNPTS",
        ]
        env = {
            **os.environ,
            "LEDGER_DIR": str(self.ledger),
            "LEDGER_PYTHON": sys.executable,
        }
        result = subprocess.run(
            command, cwd=self.application, env=env, capture_output=True, text=True
        )
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(
            "The programme code is fixed for a points account.", result.stderr
        )
        self.assertEqual(self.bytes(), before)

    @format2_only("format2-transaction")
    def test_failed_settings_verification_rolls_back(self):
        self.setup_currencies()
        self.checkpoint("Currency baseline")
        before = self.bytes()
        from currency_settings import update_currency

        with (
            patch("commit.verify", side_effect=ValueError("injected failure")),
            self.assertRaisesRegex(RuntimeError, "failed verification"),
        ):
            update_currency(self.settings, "EUR")
        self.assertEqual(self.bytes(), before)
        self.assertTrue(clean(self.ledger))

    def test_usd_statement_applies_foreign_cost_and_replaces_estimate(self):
        self.setup_currencies()
        opening = store_entry(
            "1" * 16,
            "2026-01-01",
            "Opening",
            [
                posting(CARD, "0.00", "USD"),
                posting("Equity:Opening Balances", "0.00", "USD"),
            ],
        )
        dump(self.ledger / "data/expenses/2026.json", [opening])
        self.checkpoint("USD statement baseline")
        text = TEXT.replace(
            "Statement period:", "Statement currency: USD\nStatement period:"
        ).replace("2.00 | USD", "2.00 | EUR")
        sessions = Statements(self.settings)
        session = sessions.create(statement_pdf(text), "Fictional-USD.pdf")
        with patch("agent.run") as agent:
            sessions.read(session)
            agent.assert_not_called()
        session = sessions.get(session["id"])
        self.assertEqual(session["statement"]["currency"], "USD")
        self.assertTrue(all(c["ok"] for c in session["checks"]))
        self.assertIn("USD", session["checks"][0]["text"])
        self.assertNotIn("INR", session["checks"][0]["text"])
        sessions.decide(
            session["id"], "EX-001", dict(action="account", account="Expenses:Food")
        )
        sessions.decide(session["id"], "EX-002", dict(action="account", account=BANK))
        sessions.queue_apply(session["id"])
        sessions.work(threading.Event())
        session = sessions.get(session["id"])
        self.assertEqual(session["state"], "applied", session.get("error"))
        self.assertTrue(clean(self.ledger))
        entry = next(
            e
            for e in entries(load(self.ledger))
            if (e["statement"] or {}).get("serial") == "EX-001"
        )
        self.assertEqual(
            entry["postings"][0]["cost"],
            dict(amount="120.00", commodity="USD", per="total"),
        )
        self.assertEqual(entry["postings"][1]["commodity"], "USD")
        row = {**parse_text(text)["rows"][0], "amount": "121.00"}
        self.assertEqual(foreign(entry, "USD")["commodity"], "EUR")
        convert(entry, row, CARD)
        self.assertEqual(entry["postings"][0]["cost"]["amount"], "121.00")
        self.assertEqual(entry["postings"][0]["cost"]["commodity"], "USD")
        self.assertIn("replaces 120.00 USD", entry["notes"][-1])

    def test_mixed_sign_foreign_postings_share_the_billed_amount_by_signed_size(self):
        # +100 USD with a -10 USD discount, billed 7500.00 INR: shares 8333.33 and -833.33 net exactly.
        from statement_rules import convert

        card = "Liabilities:Credit Cards:Fictional Card"

        def entry():
            return store_entry(
                "0000000000000009",
                "2026-10-29",
                "Fictional order with a discount",
                [
                    posting(
                        "Expenses:Food",
                        "100.00",
                        "USD",
                        cost=dict(amount="8000.00", commodity="INR", per="total"),
                    ),
                    posting(
                        "Expenses:Discounts",
                        "-10.00",
                        "USD",
                        cost=dict(amount="800.00", commodity="INR", per="total"),
                    ),
                    posting(card, "-7200.00", "INR"),
                ],
            )

        row = dict(
            amount="7500.00",
            foreignAmount="90.00",
            foreignCurrency="USD",
            direction="Debit",
        )
        value = entry()
        convert(value, row, card)
        self.assertEqual(
            [p["cost"] for p in value["postings"][:2]],
            [
                dict(amount="8333.33", commodity="INR", per="total"),
                dict(amount="833.33", commodity="INR", per="total"),
            ],
        )
        self.assertEqual(value["postings"][2]["amount"], "-7500.00")
        signed = sum(
            Decimal(p["cost"]["amount"]) * (1 if Decimal(p["amount"]) > 0 else -1)
            for p in value["postings"][:2]
        )
        self.assertEqual(signed + Decimal(value["postings"][2]["amount"]), 0)
        # Three equal postings: the leftover cent goes to one of them and the total stays exact.
        value = store_entry(
            "0000000000000010",
            "2026-10-29",
            "Fictional three items",
            [
                posting(
                    "Expenses:Food",
                    "30.00",
                    "USD",
                    cost=dict(amount="1.00", commodity="INR", per="total"),
                )
                for _ in range(3)
            ]
            + [posting(card, "-3.00", "INR")],
        )
        convert(
            value,
            dict(
                amount="100.00",
                foreignAmount="90.00",
                foreignCurrency="USD",
                direction="Debit",
            ),
            card,
        )
        self.assertEqual(
            sorted(p["cost"]["amount"] for p in value["postings"][:3]),
            ["33.33", "33.33", "33.34"],
        )
        # A share that can't keep its posting's sign refuses instead of writing an unbalanced entry.
        value = store_entry(
            "0000000000000011",
            "2026-10-29",
            "Fictional tiny credit",
            [
                posting(
                    "Expenses:Food",
                    "100.00",
                    "USD",
                    cost=dict(amount="1.00", commodity="INR", per="total"),
                ),
                posting(
                    "Expenses:Discounts",
                    "-0.01",
                    "USD",
                    cost=dict(amount="0.01", commodity="INR", per="total"),
                ),
                posting(card, "-1.00", "INR"),
            ],
        )
        with self.assertRaisesRegex(ValueError, "can't be split"):
            convert(
                value,
                dict(
                    amount="1.00",
                    foreignAmount="99.99",
                    foreignCurrency="USD",
                    direction="Debit",
                ),
                card,
            )
        with self.assertRaisesRegex(ValueError, "opposite ways"):
            convert(entry(), {**row, "direction": "Credit"}, card)

    def test_printed_mismatch_and_missing_foreign_currency_stop(self):
        self.setup_currencies()
        sessions = Statements(self.settings)
        session = sessions.create(
            statement_pdf(
                TEXT.replace(
                    "Statement period:", "Statement currency: EUR\nStatement period:"
                )
            ),
            "Mismatch.pdf",
        )
        with patch("agent.run") as agent:
            sessions.read(session)
        agent.assert_not_called()
        self.assertEqual(sessions.get(session["id"])["state"], "currency_mismatch")
        self.assertEqual(sessions.get(session["id"])["file_currency"], "EUR")
        with self.assertRaisesRegex(ValueError, "explicit currency"):
            parse_text(TEXT.replace("2.00 | USD", "2.00 |"))
        from statement_fixtures import statement_answer

        answer = statement_answer()
        answer["transactions"][0]["foreign_currency"] = None
        with self.assertRaisesRegex(ValueError, "explicit currency"):
            statement_result(answer)

    @skipIf(FORMAT3, "Format 3 Add is closed until R2")
    def test_currency_form_validates_rounds_commits_and_records_estimate_without_another_agent(
        self,
    ):
        self.setup_currencies()
        path = self.ledger / "data/accounts.json"
        declared = read_json(path)
        declared["commodities"].remove("EUR")
        declared["accounts"].pop(TRAVEL)
        dump(path, declared)
        self.checkpoint("Currency form baseline")
        answer = self.proposal(cost=False)
        answer.update(status="question", question="How much was charged?")
        answer["entry"]["postings"][1]["amount"] = "0.00"
        self.set_answers(answer)
        with self.client(timeout=30) as client:
            identity = self.create(client, upload=False)
            self.save(client, identity)
            draft = self.wait(client, identity, "question")
            self.assertEqual(draft["currency_request"]["currency"], "USD")
            prompt = self.calls()[0]["stdin"]
            self.assertIn("put `0.00` in the charged or receiving posting", prompt)
            self.assertIn("Use this marker only for the currency question", prompt)
            for value in ("", "0", "-1", "NaN", "Infinity", "abc", "1e4"):
                response = client.post(
                    f"/api/drafts/{identity}/currency", json={"rate": value}
                )
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(
                    client.get(f"/api/drafts/{identity}").json()["state"], "question"
                )
            response = client.post(
                f"/api/drafts/{identity}/currency",
                json={"rate": "1.1001", "estimate": True},
            )
            self.assertEqual(response.status_code, 200, response.text)
            result = self.wait(client, identity, "added")
            entry = entries(load(self.ledger))[0]
            self.assertEqual(
                entry["postings"][0]["cost"],
                dict(amount="51.48", commodity="USD", per="total"),
            )
            self.assertEqual(entry["postings"][1]["amount"], "-51.48")
            self.assertIn(
                "EUR", read_json(self.ledger / "data/accounts.json")["commodities"]
            )
            self.assertIn("estimate", entry["notes"][-1])
            self.assertEqual(len(self.calls()), 1)
            self.assertEqual(
                result["questions"][-1]["answer"], "51.48 USD charged (estimate)"
            )
            self.assertTrue(clean(self.ledger))

    @skipIf(FORMAT3, "Format 3 Add is closed until R2")
    def test_transfer_form_saves_both_amounts(self):
        self.setup_currencies()
        self.checkpoint("Transfer form baseline")
        answer = self.proposal(cost=False)
        answer.update(status="question", question="How much arrived?")
        answer["entry"]["original-amount"] = None
        answer["entry"]["postings"] = [
            dict(account=BANK, amount="-1000.00", commodity="USD", cost=None),
            dict(account=TRAVEL, amount="0.00", commodity="EUR", cost=None),
        ]
        self.set_answers(answer)
        with self.client(timeout=30) as client:
            identity = self.create(client, upload=False)
            self.save(client, identity)
            self.assertEqual(
                self.wait(client, identity, "question")["currency_request"]["kind"],
                "transfer",
            )
            response = client.post(
                f"/api/drafts/{identity}/currency",
                json={"amount": "920.125", "estimate": False},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.wait(client, identity, "added")
            entry = entries(load(self.ledger))[0]
            self.assertEqual(entry["postings"][1]["amount"], "920.13")
            self.assertEqual(entry["postings"][0]["cost"]["amount"], "920.13")
            self.assertEqual(entry["postings"][0]["amount"], "-1000.00")

    def test_statement_mismatch_reassign_and_create_account_through_verified_endpoint(
        self,
    ):
        self.setup_currencies()
        path = self.ledger / "data/accounts.json"
        declared = read_json(path)
        declared["commodities"].remove("GBP")
        dump(path, declared)
        self.checkpoint("Statement account baseline")
        sessions = Statements(self.settings)
        text = TEXT.replace(
            "Statement period:", "Statement currency: EUR\nStatement period:"
        ).replace("2.00 | USD", "2.00 | GBP")
        session = sessions.create(statement_pdf(text), "Fictional-EUR.pdf")
        sessions.read(session)
        with self.assertRaisesRegex(ValueError, "not ready"):
            sessions.queue_apply(session["id"])
        with self.assertRaisesRegex(ValueError, "statement currency"):
            sessions.assign(session["id"], CARD)
        with self.client(worker=False) as client:
            denied = client.post(
                "/api/accounts",
                json=dict(kind="card", name="Willow Card", currency="EUR"),
                headers={"origin": "https://foreign.invalid"},
            )
            self.assertEqual(denied.status_code, 403)
            for kind, name, currency in [
                ("invalid", "Willow", "EUR"),
                ("card", "../bad:name", "EUR"),
                ("card", "Willow", "ZZZ"),
            ]:
                self.assertEqual(
                    client.post(
                        "/api/accounts",
                        json=dict(kind=kind, name=name, currency=currency),
                    ).status_code,
                    409,
                )
            response = client.post(
                "/api/accounts",
                json=dict(kind="card", name="Willow Card", currency="EUR"),
            )
            self.assertEqual(response.status_code, 201, response.text)
            account = response.json()["account"]
            self.assertTrue(self.ledger_clean())
            self.assertIn("Add Willow Card account (EUR)", self.last_change())
            self.assertEqual(
                client.post(
                    "/api/accounts",
                    json=dict(kind="card", name="Willow Card", currency="EUR"),
                ).status_code,
                409,
            )
        if FORMAT3:  # Statement Apply opens in R6.
            return
        sessions.assign(session["id"], account)
        sessions.read(sessions.get(session["id"]))
        saved = sessions.get(session["id"])
        self.assertEqual(saved["state"], "found")
        self.assertEqual(saved["statement"]["account"], account)
        self.assertTrue(all(c["ok"] for c in saved["checks"]))
        self.assertIsNotNone(saved["opening"])
        self.assertFalse(
            entries(load(self.ledger)), "An opening is only proposed before Apply"
        )
        for item in saved["plan"]["items"]:
            sessions.decide(
                session["id"],
                item["row"]["serial"],
                dict(action="account", account="Expenses:Food"),
            )
        sessions.queue_apply(session["id"])
        sessions.work(threading.Event())
        applied = sessions.get(session["id"])
        self.assertEqual(applied["state"], "applied", applied.get("error"))
        opening = next(
            e
            for e in entries(load(self.ledger))
            if e["description"] == "Statement starting balance"
        )
        self.assertEqual(opening["date"], "2026-01-01")
        self.assertIn(opening["id"], applied["result"]["entry_ids"])
        self.assertTrue(clean(self.ledger))

    @format2_only("format2-transaction")
    def test_account_creation_rolls_back_verification_failure_and_rejects_dirty_ledger(
        self,
    ):
        from currency_settings import create_account

        before = self.bytes()
        with patch("commit.verify", side_effect=ValueError("injected failure")):
            with self.assertRaisesRegex(RuntimeError, "failed verification"):
                create_account(self.settings, "card", "Willow Card", "EUR")
        self.assertEqual(self.bytes(), before)
        self.assertTrue(clean(self.ledger))
        (self.ledger / "unfinished.txt").write_text("Human work")
        with self.assertRaisesRegex(ValueError, "uncommitted"):
            create_account(self.settings, "bank", "Willow Current", "EUR")


class CommittedSettingsTests(Fixture):
    @format2_only("format2-transaction")
    def test_currency_recovery_after_commit_before_main(self):
        from audit import records

        crash = """
import os, sys
from pathlib import Path
from currency_settings import update_currency
from settings import Settings
import commit

jj = commit.jj
def stop_before_bookmark(root, *args):
    if args[:2] == ('bookmark', 'set'):
        os._exit(73)
    return jj(root, *args)

commit.jj = stop_before_bookmark
update_currency(Settings(ledger=Path(sys.argv[1]), state_dir=Path(sys.argv[2])), sys.argv[3])
"""
        env = {
            **os.environ,
            "PYTHONPATH": os.pathsep.join(
                filter(None, (str(SERVER), os.environ.get("PYTHONPATH")))
            ),
        }
        with self.client(worker=False) as client:
            previous = self.head()
            audit_before = len(list(records(self.ledger)))
            ran = subprocess.run(
                [sys.executable, "-c", crash, str(self.ledger), str(self.base), "GBP"],
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(ran.returncode, 73, ran.stderr)
            self.assertEqual(self.head(), previous)
            unpublished = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
            self.assertNotEqual(unpublished, previous)
            self.jj("bookmark", "create", "keep-settings", "-r", unpublished)
            (journal,) = (self.ledger / "drafts/settings").rglob("transaction.json")
            before = journal.read_bytes()

            checked = client.get("/api/settings")
            self.assertEqual(checked.status_code, 200, checked.text)
            self.assertEqual(self.head(), previous)
            self.assertEqual(journal.read_bytes(), before)

            retry = client.post(
                "/api/settings/default-currency", json={"currency": "GBP"}
            )
            self.assertEqual(retry.status_code, 200, retry.text)
            current = self.head()
            self.assertNotIn(current, (previous, unpublished))
            self.assertEqual(retry.json()["commit_id"], current)
            self.assertEqual(
                self.jj(
                    "log",
                    "-r",
                    f"{unpublished} & ancestors(main)",
                    "--no-graph",
                    "-T",
                    "commit_id",
                ),
                unpublished,
            )
            self.assertEqual(
                self.jj("log", "-r", "keep-settings", "--no-graph", "-T", "commit_id"),
                unpublished,
            )
            self.assertFalse(journal.exists())
            self.assertEqual(len(list(records(self.ledger))), audit_before + 2)

    def test_current_settings_read_is_locked_committed_and_makes_no_commit(self):
        with self.client() as client:
            before = self.head()
            response = client.get("/api/settings")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["commit_id"], before)
            self.assertEqual(
                response.json()["name"], read_json(self.view / "ledger.json")["name"]
            )
        self.assertEqual(self.head(), before)

    def test_current_settings_can_confirm_an_uncertain_name_write_without_writing_again(
        self,
    ):
        with self.client() as client:
            saved = client.post(
                "/api/settings/name", json={"name": "Fictional acknowledged ledger"}
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            before = self.head()
            current = client.get("/api/settings").json()
            self.assertEqual(current["name"], "Fictional acknowledged ledger")
            self.assertEqual(current["commit_id"], before)
            self.assertEqual(self.head(), before)

    @format2_only("format2-transaction")
    def test_current_settings_never_acknowledges_an_uncommitted_candidate(self):
        from ledger_lock import ledger_lock

        with self.client() as client:
            with ledger_lock(self.ledger):
                path = self.ledger / "ledger.json"
                value = read_json(path)
                value["name"] = "Fictional uncommitted candidate"
                dump(path, value)
            response = client.get("/api/settings")
            self.assertEqual(response.status_code, 409, response.text)
            self.assertIn("uncommitted changes", response.json()["detail"])
            self.assertNotIn("Fictional uncommitted candidate", response.text)
