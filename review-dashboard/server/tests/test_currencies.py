"""Offline multi-currency proposals, settings commits and statement application."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import threading
from unittest.mock import patch
from support import (
    Fixture,
    ready,
    entry as store_entry,
    posting,
    meta,
    rule,
)
from transactions import to_store, check, ProposalError
from store import dump, load, read_json, entries
from setup_writes import plan_setup
from statement_pdf import parse_text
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
        self.activate_format3()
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
            to_store(self.proposal(cost=False), self.view, 0)
        entry, decl, _ = to_store(self.proposal(), self.view, 0)
        check(entry, decl, self.view)
        self.assertEqual(
            entry["postings"][0]["cost"],
            dict(amount="51.48", commodity="USD", per="total"),
        )
        # INR is a valid foreign commodity on a USD account too.
        entry, decl, _ = to_store(self.proposal(original="INR"), self.view, 0)
        check(entry, decl, self.view)
        answer = self.proposal(original="USD", cost=False)
        answer["entry"]["original-amount"] = None
        answer["entry"]["postings"][1]["amount"] = "-46.80"
        entry, decl, _ = to_store(answer, self.view, 0)
        check(entry, decl, self.view)
        self.assertIsNone(entry["postings"][0]["cost"])
        answer["entry"]["original-amount"] = dict(amount="46.80", commodity="USD")
        normalised, _, _ = to_store(answer, self.view, 0)
        self.assertIsNone(normalised["original-amount"])
        draft = dict(
            files=[], text="foreign lunch", saved_at="2026-10-31T12:00:00+00:00"
        )
        prompt, _ = prompt_for(
            self.settings, draft, self.base, self.base, view=self.view
        )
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

    def test_grouped_account_details_match_the_full_currency_check(self):
        from currency_settings import account_details, account_details_index

        self.seed_shared_opening()
        documents = load(self.ledger)
        accounts = documents[self.ledger / "data/accounts.json"]["accounts"]
        accounts["Assets:Points:Club"] = meta(kind="points", currency="CLUBPTS")
        rows = documents[self.ledger / "data/expenses/2026.json"]
        start = rows[0]["date"]
        documents[self.ledger / "ledger.json"] = dict(startDate=start)
        # Splitting a posting must not count the whole shared opening twice.
        rows[0]["postings"][0:1] = [
            posting(BANK, "35.00", "USD"),
            posting(BANK, "5.00", "USD"),
        ]
        zero = posting(
            "Assets:Cash", "0.00", **{"assert": dict(amount="0.00", commodity="INR")}
        )
        rows.append(store_entry("2" * 16, start, "Opening assertion", [zero]))
        documents[self.ledger / "data/card-statements.json"] = [dict(account=CARD)]
        documents[self.ledger / "data/forecast.json"] = [
            rule(
                identity * 16,
                start,
                "Subscription",
                [
                    posting(TRAVEL, "-10.00", "EUR"),
                    posting("Expenses:Food", "10.00", "EUR"),
                ],
            )
            for identity in ("f", "a")
        ]
        expected = {
            name: account_details(self.settings, name, documents=documents)
            for name, metadata in accounts.items()
            if metadata.get("currency")
        }
        actual = account_details_index(self.settings, documents)
        self.assertEqual(actual, expected)
        self.assertEqual(actual[BANK]["openingBalance"], "40.00")
        self.assertTrue(actual["Assets:Cash"]["currencyEditable"])
        self.assertIn("filed statement", actual[CARD]["reason"])
        self.assertIn("f" * 16, actual[TRAVEL]["reason"])

    def test_account_switch_during_cold_read_and_save_shares_the_new_revision(self):
        from currency_settings import account_details_index

        self.seed_shared_opening()
        captured, release = threading.Event(), threading.Event()
        builds = []

        def held(settings, documents):
            details = account_details_index(settings, documents)
            builds.append(details[TRAVEL]["currency"])
            if len(builds) == 1:
                captured.set()
                self.assertTrue(release.wait(120))
            return details

        def read(account):
            response = client.get("/api/accounts/details", params={"account": account})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

        with (
            self.client(worker=False) as client,
            patch("currency_settings.account_details_index", held),
            ThreadPoolExecutor(2) as pool,
        ):
            travel = pool.submit(read, TRAVEL)
            try:
                self.assertTrue(captured.wait(120))
                bank = pool.submit(read, BANK)
                saved = client.post(
                    "/api/accounts/currency", json=dict(account=TRAVEL, currency="USD")
                )
                self.assertEqual(saved.status_code, 200, saved.text)
            finally:
                release.set()
            first, second = travel.result(120), bank.result(120)
            self.assertEqual(first["currency"], "USD")
            self.assertEqual(first["openingBalance"], "50.00")
            self.assertEqual(second["openingBalance"], "40.00")
            self.assertEqual(read(TRAVEL), first)
            self.assertEqual(read(BANK), second)
            self.assertEqual(builds, ["EUR", "USD"])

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
        self.assertTrue(self.ledger_clean())
        entry = next(
            e
            for e in entries(self.load())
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
            entry = entries(self.load())[0]
            self.assertEqual(
                entry["postings"][0]["cost"],
                dict(amount="51.48", commodity="USD", per="total"),
            )
            self.assertEqual(entry["postings"][1]["amount"], "-51.48")
            self.assertIn("EUR", self.stored("data/accounts.json")["commodities"])
            self.assertIn("estimate", entry["notes"][-1])
            self.assertEqual(len(self.calls()), 1)
            self.assertEqual(
                result["questions"][-1]["answer"], "51.48 USD charged (estimate)"
            )
            self.assertTrue(self.ledger_clean())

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
            entry = entries(self.load())[0]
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
        sessions.assign(session["id"], account)
        sessions.read(sessions.get(session["id"]))
        saved = sessions.get(session["id"])
        self.assertEqual(saved["state"], "found")
        self.assertEqual(saved["statement"]["account"], account)
        self.assertTrue(all(c["ok"] for c in saved["checks"]))
        self.assertIsNotNone(saved["opening"])
        self.assertFalse(
            entries(load(self.view)), "An opening is only proposed before Apply"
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
            for e in entries(load(self.view))
            if e["description"] == "Statement starting balance"
        )
        self.assertEqual(opening["date"], "2026-01-01")
        self.assertIn(opening["id"], applied["result"]["entry_ids"])
        self.assertTrue(self.ledger_clean())


class CommittedSettingsTests(Fixture):
    def test_current_settings_read_is_committed_and_makes_no_commit(self):
        with self.client() as client:
            before = self.head()
            response = client.get("/api/settings")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["commit_id"], before)
            self.assertEqual(
                response.json()["name"], read_json(self.view / "ledger.json")["name"]
            )
        self.assertEqual(self.head(), before)

    def test_recovery_reads_only_the_requested_settings_in_one_snapshot(self):
        from agentexpense_core import format3_committed_read

        with self.client(worker=False) as client:
            expected = dict(
                name="Offline fixture", currency="INR", commit_id=self.head()
            )
            for query, paths, extra in (
                ("", ["ledger.json"], {}),
                ("?account=", ["ledger.json"], {}),
                (
                    "?account=Assets:Cash",
                    ["ledger.json", "data/accounts.json"],
                    dict(account="Assets:Cash", account_currency="INR"),
                ),
            ):
                with (
                    self.subTest(query=query),
                    patch("format3_server.pinned_export", side_effect=AssertionError),
                    patch(
                        "agentexpense_core.format3_committed_read",
                        wraps=format3_committed_read,
                    ) as read,
                ):
                    response = client.get("/api/settings" + query)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json(), expected | extra)
                    read.assert_called_once()
                    self.assertEqual(read.call_args.args[1], paths)

    def test_recovery_rejects_missing_accounts_and_categories(self):
        with self.client(worker=False) as client:
            for account in ("Assets:Missing", "Expenses:Food"):
                with self.subTest(account=account):
                    response = client.get("/api/settings", params={"account": account})
                    self.assertEqual(response.status_code, 409)
                    self.assertEqual(
                        response.json(),
                        {"detail": "Choose a declared balance-sheet account"},
                    )

    def test_recovery_ignores_uncommitted_currency_and_receipt(self):
        from currency_settings import update_currency
        from format3_store import Compatibility

        url = "/api/settings?account=Assets:Cash"
        with self.client(worker=False) as client:
            before = client.get(url).json()
            pending = []

            def read_before_commit(point):
                # All rows written, SQLite transaction still open.
                if point == "receipt":
                    pending.append(client.get(url).json())

            with patch.object(
                Compatibility, "fault", staticmethod(read_before_commit), create=True
            ):
                saved = update_currency(self.settings, "USD", "Assets:Cash")
            self.assertEqual(pending, [before])
            self.assertNotEqual(saved["commit_id"], before["commit_id"])
            self.assertEqual(
                client.get(url).json(),
                dict(before, account_currency="USD", commit_id=saved["commit_id"]),
            )

    def test_recovery_refuses_invalid_account_currency(self):
        from agentexpense_core import format3_committed_read

        def invalid_currency(*args):
            snapshot = format3_committed_read(*args)
            accounts = snapshot[1]["data/accounts.json"]["accounts"]
            accounts["Assets:Cash"]["currency"] = currency
            return snapshot

        with (
            self.client(worker=False) as client,
            patch(
                "agentexpense_core.format3_committed_read", side_effect=invalid_currency
            ),
        ):
            for currency, detail in (
                (["USD"], "data/accounts.json"),
                ("EUR", "account currency is not a declared commodity"),
            ):
                with self.subTest(currency=currency):
                    response = client.get("/api/settings?account=Assets:Cash")
                    self.assertEqual(response.status_code, 409, response.text)
                    self.assertIn(detail, response.json()["detail"])

    def test_recovery_refuses_a_pending_restore(self):
        from ledger_manifest import RESTORE_PENDING

        with self.client(worker=False) as client:
            self.assertTrue(client.app.state.data_refresh.wait_idle())
            pending = self.ledger / ".format3/pending"
            pending.touch()
            try:
                response = client.get("/api/settings")
            finally:
                pending.unlink()
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(response.json(), {"detail": RESTORE_PENDING})

    def test_recover_account_currency_after_losing_the_save_response(self):
        def drop_response(response):
            self.assertEqual(response.status_code, 200)
            raise ConnectionError("Lost save response")

        with self.client(worker=False) as client:
            url = "/api/settings?account=Assets:Cash"
            before = client.get(url).json()
            with (
                patch.dict(client.event_hooks, response=[drop_response]),
                self.assertRaisesRegex(ConnectionError, "Lost save response"),
            ):
                client.post(
                    "/api/accounts/currency",
                    json={"account": "Assets:Cash", "currency": "USD"},
                )
            saved = self.head()
            self.assertNotEqual(saved, before["commit_id"])
            self.assertEqual(
                client.get(url).json(),
                dict(before, account_currency="USD", commit_id=saved),
            )
            self.assertEqual(self.head(), saved)
