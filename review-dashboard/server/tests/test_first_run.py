"""First-run screens: name, accounts, opening balances and statement import.

Every ledger is a fictional disposable fixture; no model runs (the fake adapter
answers statement readings).
"""

from datetime import date, timedelta
import threading

from support import Fixture
from statement_fixtures import statement_pdf
from store import dump, entries, load, read_json
from audit import records

CARD_TEXT = """Example Card Statement
Statement currency: {currency}
Statement period: {start} to {end}
Card last four digits: 4321
Previous balance: {previous}
Purchases: {purchases}
Cash advances: 0.00
Credits: 0.00
Total due: {due}
Minimum due: 1.00
Due date: 2026-03-15
Date | Serial | Description | Amount | Direction | Foreign amount | Currency
{rows}
"""


def card_pdf(currency, start, end, previous, rows, prefix):
    purchases = sum(float(amount) for _, _, amount in rows)
    text = CARD_TEXT.format(
        currency=currency,
        start=start,
        end=end,
        previous=f"{previous:.2f}",
        purchases=f"{purchases:.2f}",
        due=f"{previous + purchases:.2f}",
        rows="\n".join(
            f"{day} | {serial} | {name} | {amount} | Debit | |"
            for day, serial, name, amount in [
                (d, f"{prefix}-{i:03d}", n, a) for i, (d, n, a) in enumerate(rows, 1)
            ]
        ),
    )
    return statement_pdf(text)


class FirstRun(Fixture):
    def setUp(self):
        super().setUp()
        # A ledger fresh from the template: no accounts, no entries.
        dump(self.ledger / "data/accounts.json", {"commodities": [], "accounts": {}})
        self.checkpoint("Fresh fictional ledger")

    def test_about_and_opening_balances_are_two_verified_commits(self):
        with self.client(worker=False) as client:
            self.assertEqual(
                client.get("/api/setup").json(), dict(fresh=True, accounts=[])
            )
            response = client.post(
                "/api/setup/about", json=dict(name="Jordan Lee", currency="USD")
            )
            self.assertEqual(response.status_code, 200, response.text)
            manifest = read_json(self.view / "ledger.json")
            self.assertEqual(
                (manifest["name"], manifest["defaultCurrency"]), ("Jordan Lee", "USD")
            )
            self.assertIn("Set name and main currency in first run", self.last_change())
            self.assertTrue(self.ledger_clean())
            unchanged = client.post(
                "/api/setup/about", json=dict(name="Jordan Lee", currency="USD")
            ).json()
            self.assertTrue(unchanged["unchanged"])
            today = date.today().isoformat()
            rows = [
                dict(
                    kind="bank",
                    label="Alder Checking",
                    currency="USD",
                    balance="1840.25",
                ),
                dict(
                    kind="bank", label="Meadow Savings", currency="EUR", balance="4650"
                ),
                dict(kind="card", label="Lumen Card", currency="USD", balance="337.50"),
                dict(
                    kind="person", label="Casey Morgan", currency="USD", balance="-75"
                ),
                dict(kind="cash", label="Cash", currency="USD", balance="0"),
            ]
            response = client.post(
                "/api/setup/opening", json=dict(start=today, accounts=rows)
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(client.app.state.data_refresh.wait_idle(30))
            self.assertFalse(client.app.state.data_refresh.status()["data_stale"])
            self.assertIn(
                "Record opening balances for 5 accounts in first run",
                self.last_change(),
            )
            self.assertTrue(self.ledger_clean())
            view = self.view
            documents = load(view)
            declared = documents[view / "data/accounts.json"]
            self.assertEqual(
                declared["accounts"]["Assets:Bank:Meadow Savings"],
                dict(
                    kind="bank",
                    currency="EUR",
                    label="Meadow Savings",
                    aliases=["meadow savings"],
                    statement=None,
                ),
            )
            self.assertEqual(
                declared["accounts"]["Assets:People:Casey Morgan"]["kind"], "person"
            )
            self.assertIn("Assets:Cash", declared["accounts"])
            self.assertIn("Equity:Opening Balances", declared["accounts"])
            self.assertEqual(sorted(declared["commodities"]), ["EUR", "USD"])
            opened = {
                e["postings"][0]["account"]: e["postings"][0]
                for e in entries(documents)
            }
            self.assertEqual(
                opened["Liabilities:Credit Cards:Lumen Card"]["assert"],
                dict(amount="-337.50", commodity="USD"),
            )
            self.assertEqual(
                opened["Assets:Bank:Meadow Savings"]["assert"],
                dict(amount="4650.00", commodity="EUR"),
            )
            self.assertEqual(opened["Assets:People:Casey Morgan"]["amount"], "-75.00")
            self.assertTrue(all(e["date"] == today for e in entries(documents)))
            self.assertEqual(read_json(view / "ledger.json")["startDate"], today)
            change = next(
                r for r in records(view) if r["kind"] == "change" and r["entries"]
            )
            self.assertEqual(len(change["entries"]), 5)
            self.assertTrue(all(e["action"] == "added" for e in change["entries"]))
            # Setup is over once entries exist: every first-run write refuses.
            self.assertEqual(client.get("/api/setup").json()["fresh"], False)
            for path, body in [
                ("about", dict(name="Other", currency="USD")),
                ("opening", dict(start=today, accounts=rows[:1])),
                ("accounts", dict(kind="bank", label="Other", currency="USD")),
            ]:
                refused = client.post("/api/setup/" + path, json=body)
                self.assertEqual(refused.status_code, 409, refused.text)
                self.assertIn("setup is finished", refused.json()["detail"])

    def test_opening_operation_replays_its_committed_result_before_freshness_check(
        self,
    ):
        body = dict(
            operation_id="a" * 32,
            start=date.today().isoformat(),
            accounts=[
                dict(kind="bank", label="Willow", currency="USD", balance="100.00")
            ],
        )
        with self.client(worker=False) as client:
            first = client.post("/api/setup/opening", json=body)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(
                client.post(
                    "/api/settings/name", json={"name": "Another fictional ledger"}
                ).status_code,
                200,
            )
            before = self.bytes()
            replay = client.post("/api/setup/opening", json=body)
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(replay.json()["commit_id"], first.json()["commit_id"])
            read = client.get("/api/setup/operations/" + body["operation_id"])
            self.assertEqual(read.status_code, 200, read.text)
            self.assertEqual(read.json()["commit_id"], first.json()["commit_id"])
            changed = {
                **body,
                "accounts": [
                    dict(kind="bank", label="Other", currency="USD", balance="20.00")
                ],
            }
            refused = client.post("/api/setup/opening", json=changed)
            self.assertEqual(refused.status_code, 409)
            self.assertEqual(
                refused.json()["detail"],
                "This setup request changed. Check the saved accounts before starting again.",
            )
            self.assertEqual(self.bytes(), before)

    def test_refused_openings_leave_the_ledger_unchanged(self):
        today = date.today()
        good = dict(
            kind="bank", label="Alder Checking", currency="USD", balance="10.00"
        )
        with self.client(worker=False) as client:
            before = self.bytes()
            for start, rows, message in [
                ((today + timedelta(days=3)).isoformat(), [good], "future"),
                ("not-a-date", [good], "calendar date"),
                (today.isoformat(), [], "one and a hundred"),
                (today.isoformat(), [{**good, "balance": "10.001"}], "decimal places"),
                (today.isoformat(), [{**good, "balance": "ten"}], "not an amount"),
                (today.isoformat(), [{**good, "balance": ""}], "Enter a balance"),
                (today.isoformat(), [good, {**good, "kind": "card"}], "Two accounts"),
                (today.isoformat(), [{**good, "label": " "}], "name for every account"),
                (
                    today.isoformat(),
                    [{**good, "currency": "ZZZ"}],
                    "supported currency",
                ),
                (today.isoformat(), [{**good, "kind": "shop"}], "kind"),
                (today.isoformat(), [{**good, "extra": 1}], "kind, name"),
            ]:
                response = client.post(
                    "/api/setup/opening", json=dict(start=start, accounts=rows)
                )
                self.assertEqual(response.status_code, 409, (rows, response.text))
                self.assertIn(message, response.json()["detail"])
            for body in [
                dict(name="", currency="USD"),
                dict(name="Jordan\nLee", currency="USD"),
                dict(name="Jordan", currency="usd"),
            ]:
                self.assertEqual(
                    client.post("/api/setup/about", json=body).status_code, 409
                )
        self.assertEqual(self.bytes(), before)
        self.assertTrue(self.ledger_clean())

    def test_accounts_declared_earlier_are_opened_without_declaring_them_again(self):
        import setup_ledger

        changes, account = setup_ledger.account_changes(
            self.ledger,
            kind="bank",
            label="Alder Checking",
            currency="USD",
            aliases=["checking"],
        )
        for path, value in changes.items():
            dump(path, value)
        self.checkpoint("Account declared from the command line")
        with self.client() as client:
            self.assertEqual(
                client.get("/api/setup").json(), dict(fresh=True, accounts=[account])
            )
            mismatch = client.post(
                "/api/setup/opening",
                json=dict(
                    start=date.today().isoformat(),
                    accounts=[
                        dict(
                            kind="bank",
                            label="Alder Checking",
                            currency="EUR",
                            balance="5",
                        )
                    ],
                ),
            )
            self.assertEqual(mismatch.status_code, 409)
            self.assertIn("already a bank account in USD", mismatch.json()["detail"])
            response = client.post(
                "/api/setup/opening",
                json=dict(
                    start=date.today().isoformat(),
                    accounts=[
                        dict(
                            kind="bank",
                            label="Alder Checking",
                            currency="USD",
                            balance="5",
                        )
                    ],
                ),
            )
            self.assertEqual(response.status_code, 200, response.text)
        declared = read_json(self.view / "data/accounts.json")["accounts"][account]
        self.assertEqual(declared["aliases"], ["checking"])

    def test_first_run_import_remains_gated(self):
        with self.client(worker=False) as client:
            before = self.head()
            response = client.post("/api/setup/import", json={"sessions": ["a" * 32]})
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(self.head(), before)

    def work(self, client, rounds=20):
        sessions = client.app.state.statements
        for _ in range(rounds):
            if not sessions.work(threading.Event()):
                return

    def upload(self, client, data, name):
        response = client.post(
            "/api/statements", files={"file": (name, data, "application/octet-stream")}
        )
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["id"]
