"""First-run screens: name, accounts, opening balances and statement import.

Every ledger is a fictional disposable fixture; no model runs (the fake adapter
answers statement readings).
"""

from datetime import date, timedelta
import json
import threading
from unittest import skipIf
from unittest.mock import patch

from support import FORMAT3, Fixture, format2_only
from statement_fixtures import statement_pdf
from cited_statement_fixtures import answer, file_bytes
from store import dump, entries, load, read_json
from audit import records
from transactions import clean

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
        self.jj("commit", "-m", "Fresh fictional ledger")
        self.jj("bookmark", "set", "main", "-r", "@-")

    def test_about_and_opening_balances_are_two_verified_commits(self):
        manifest = read_json(self.ledger / "ledger.json")
        manifest["auditStart"] = {
            "after": self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        }
        dump(self.ledger / "ledger.json", manifest)
        self.jj("commit", "-m", "Start audit coverage for fictional setup")
        self.jj("bookmark", "set", "main", "-r", "@-")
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
            if not FORMAT3:
                from audit_changes import unrecorded

                self.assertEqual(unrecorded(view, records(view)), [])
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

    @format2_only("format2-transaction")
    def test_verification_failure_rolls_back_every_file(self):
        before = self.bytes()
        import subprocess
        from first_run import save_opening

        with patch("commit.verify", side_effect=ValueError("injected failure")):
            with self.assertRaisesRegex(RuntimeError, "failed verification"):
                save_opening(
                    self.settings,
                    date.today().isoformat(),
                    [
                        dict(
                            kind="bank",
                            label="Alder Checking",
                            currency="USD",
                            balance="1.00",
                        )
                    ],
                )
        self.assertEqual(self.bytes(), before)
        self.assertTrue(clean(self.ledger))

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
            self.assertEqual(
                response.status_code, 409 if FORMAT3 else 404, response.text
            )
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

    @skipIf(FORMAT3, "Format 3 first-run statement import is closed")
    def test_import_creates_accounts_reads_files_and_applies_each_statement_in_order(
        self,
    ):
        january = card_pdf(
            "USD",
            "2026-01-01",
            "2026-01-28",
            0,
            [
                ("2026-01-03", "Paper Kite Market", "12.40"),
                ("2026-01-09", "Copper Finch Cafe", "8.60"),
            ],
            "LJ",
        )
        february = card_pdf(
            "USD",
            "2026-01-29",
            "2026-02-28",
            21.00,
            [("2026-02-04", "Lantern Printworks", "30.00")],
            "LF",
        )
        travel = card_pdf(
            "EUR",
            "2026-01-01",
            "2026-01-28",
            0,
            [("2026-01-05", "Juniper Table", "46.80")],
            "WT",
        )
        with self.client(worker=False) as client:
            later, earlier, euro = (
                self.upload(client, february, "lumen-february.pdf"),
                self.upload(client, january, "lumen-january.pdf"),
                self.upload(client, travel, "willow-travel.pdf"),
            )
            self.work(client)
            states = {
                i: client.get(f"/api/statements/{i}").json()
                for i in (later, earlier, euro)
            }
            # No account exists yet, so each file waits with its printed currency.
            self.assertEqual(
                {s["state"] for s in states.values()}, {"currency_mismatch"}
            )
            self.assertEqual(states[euro]["file_currency"], "EUR")
            refused = client.post(
                "/api/setup/accounts",
                json=dict(kind="wallet", label="Lumen Card", currency="USD"),
            )
            self.assertEqual(refused.status_code, 409)
            card = client.post(
                "/api/setup/accounts",
                json=dict(kind="card", label="Lumen Card", currency="USD"),
            )
            self.assertEqual(card.status_code, 201, card.text)
            card = card.json()["account"]
            self.assertEqual(card, "Liabilities:Credit Cards:Lumen Card")
            self.assertIn(
                "Add Lumen Card account (USD) in first run", self.last_change()
            )
            again = client.post(
                "/api/setup/accounts",
                json=dict(kind="card", label="Lumen Card", currency="USD"),
            )
            self.assertIn("already exists", again.json()["detail"])
            # A mismatching assignment never starts a reading.
            wrong = client.post(
                f"/api/setup/statements/{euro}/account", json=dict(account=card)
            )
            self.assertEqual(wrong.status_code, 409)
            travel_account = client.post(
                "/api/setup/accounts",
                json=dict(kind="card", label="Willow Travel", currency="EUR"),
            ).json()["account"]
            for identity, account in (
                (later, card),
                (earlier, card),
                (euro, travel_account),
            ):
                response = client.post(
                    f"/api/setup/statements/{identity}/account",
                    json=dict(account=account),
                )
                self.assertEqual(response.status_code, 200, response.text)
            self.work(client)
            found = {
                i: client.get(f"/api/statements/{i}").json()
                for i in (later, earlier, euro)
            }
            self.assertEqual(
                {s["state"] for s in found.values()},
                {"found"},
                [s.get("error") for s in found.values()],
            )
            self.assertTrue(
                all(
                    s["plan"]["items"]
                    and all(i["needs_user"] for i in s["plan"]["items"])
                    for s in found.values()
                )
            )
            # An unready file cannot be imported.
            pending = self.upload(client, january, "not-ready.pdf")
            self.assertEqual(
                client.post(
                    "/api/setup/import", json=dict(sessions=[earlier, pending])
                ).status_code,
                409,
            )
            client.delete(f"/api/statements/{pending}")
            queued = client.post(
                "/api/setup/import", json=dict(sessions=[later, earlier, euro])
            )
            self.assertEqual(queued.status_code, 202, queued.text)
            self.assertEqual(
                [s["id"] for s in queued.json()["sessions"]][0],
                earlier,
                "Statements are applied in period order",
            )
            self.work(client)
            applied = {
                i: client.get(f"/api/statements/{i}").json()
                for i in (later, earlier, euro)
            }
            self.assertEqual(
                {s["state"] for s in applied.values()},
                {"applied"},
                [s.get("error") for s in applied.values()],
            )
            self.assertEqual(client.get("/api/setup").json()["fresh"], False)
            review = client.get("/api/review").json()
            self.assertEqual(review["count"], 4)
        documents = load(self.ledger)
        rows = [e for e in entries(documents) if e["status"] == "pending"]
        self.assertEqual(len(rows), 4)
        self.assertTrue(
            all(
                any(p["account"] == "Expenses:Uncategorized" for p in e["postings"])
                for e in rows
            )
        )
        filed = documents[self.ledger / "data/card-statements.json"]
        self.assertEqual(
            sorted(s["end"] for s in filed if s["account"] == card),
            ["2026-01-28", "2026-02-28"],
        )
        audit = [r for r in records(self.ledger) if r["kind"] == "statement"]
        self.assertEqual(len(audit), 3)
        self.assertTrue(
            all(
                d.get("by") == "first run" and d["action"] == "pending"
                for r in audit
                for d in r["decisions"]
            )
        )
        self.assertTrue(clean(self.ledger))

    @skipIf(FORMAT3, "Format 3 first-run statement import is closed")
    def test_several_imports_rejoin_on_check_completion_without_a_maintenance_wait(
        self,
    ):
        from datetime import datetime, timezone
        from dataclasses import replace
        from fastapi.testclient import TestClient
        from app import create_app

        app = create_app(self.settings, start_worker=False)
        worker, statements, check = (
            app.state.worker,
            app.state.statements,
            app.state.ledger_check,
        )
        held, releases = threading.Condition(), []
        hold = [False]

        def runner(root, commit, base):
            if hold[0]:
                release = threading.Event()
                with held:
                    releases.append(release)
                    held.notify_all()
                if not release.wait(20):
                    raise RuntimeError("import check was not released")
            return dict(ok=True, seconds=0)

        check.runner = runner
        with TestClient(app) as client:
            account = client.post(
                "/api/setup/accounts",
                json=dict(kind="card", label="Fictional import card", currency="USD"),
            ).json()["account"]
            identities = []
            for month, previous, amount in [(1, 0, 1), (2, 1, 2), (3, 3, 3)]:
                identity = self.upload(
                    client,
                    card_pdf(
                        "USD",
                        f"2026-{month:02d}-01",
                        f"2026-{month:02d}-28",
                        previous,
                        [
                            (
                                f"2026-{month:02d}-05",
                                "Fictional import payment",
                                f"{amount:.2f}",
                            )
                        ],
                        f"FI{month}",
                    ),
                    f"fictional-{month}.pdf",
                )
                identities.append(identity)
            self.work(client)
            for identity in identities:
                assigned = client.post(
                    f"/api/setup/statements/{identity}/account",
                    json=dict(account=account),
                )
                self.assertEqual(assigned.status_code, 200, assigned.text)
            self.work(client)
            for identity in identities:
                session = statements.get(identity)
                self.assertEqual(session["state"], "found", session.get("error"))
            check.settings = replace(self.settings, ledger_check=True)
            check.hledger = "/bin/false"
            check.start()
            self.assertTrue(check.wait_idle(10))
            hold[0] = True
            response = client.post("/api/setup/import", json=dict(sessions=identities))
            self.assertEqual(response.status_code, 202, response.text)
            wall = [datetime.now(timezone.utc)]

            class Clock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return (
                        wall[0].astimezone(tz) if tz else wall[0].replace(tzinfo=None)
                    )

            worker.clock = lambda: 100
            worker.daily_refresh.next_check = float("inf")
            event, delays = threading.Event(), []

            class Event:
                def set(self):
                    event.set()

                def clear(self):
                    event.clear()

                def wait(self, delay):
                    if all(statements.get(i)["state"] == "applied" for i in identities):
                        worker.stop_event.set()
                        return
                    delays.append(delay)
                    self_case.assertLessEqual(
                        delay,
                        0.5,
                        "First-run import fell back to the maintenance deadline: "
                        + str(
                            [
                                {
                                    key: statements.get(i).get(key)
                                    for key in ("state", "waiting", "error")
                                }
                                for i in identities
                            ]
                        ),
                    )
                    with held:
                        self_case.assertTrue(held.wait_for(lambda: bool(releases), 10))
                    release = releases.pop(0)
                    release.set()
                    self_case.assertTrue(check.wait_idle(10))
                    self_case.assertTrue(
                        event.is_set(),
                        "Check completion did not wake the import worker",
                    )
                    wall[0] += timedelta(seconds=0.5)

            self_case = self
            worker.wake = Event()
            try:
                with patch("statements.datetime", Clock):
                    worker.loop()
                self.assertEqual(
                    {statements.get(i)["state"] for i in identities}, {"applied"}
                )
                self.assertGreaterEqual(len(delays), 2)
            finally:
                hold[0] = False
                for release in releases:
                    release.set()

    @skipIf(FORMAT3, "Format 3 first-run statement import is closed")
    def test_agent_reading_in_another_currency_waits_and_is_reused_for_the_right_account(
        self,
    ):
        self.set_answers(answer("EUR"))
        with self.client(worker=False) as client:
            identity = self.upload(
                client, file_bytes("EUR", "csv"), "travel-export.csv"
            )
            self.work(client)
            session = client.get(f"/api/statements/{identity}").json()
            self.assertEqual(session["state"], "account_needed")
            usd = client.post(
                "/api/setup/accounts",
                json=dict(kind="bank", label="Alder Checking", currency="USD"),
            ).json()["account"]
            self.assertEqual(
                client.post(
                    f"/api/setup/statements/{identity}/account", json=dict(account=usd)
                ).status_code,
                200,
            )
            self.work(client)
            session = client.get(f"/api/statements/{identity}").json()
            self.assertEqual(
                (session["state"], session.get("file_currency")),
                ("currency_mismatch", "EUR"),
                session.get("error"),
            )
            self.assertEqual(len(self.calls()), 1)
            eur = client.post(
                "/api/setup/accounts",
                json=dict(kind="bank", label="Willow Travel", currency="EUR"),
            ).json()["account"]
            self.assertEqual(
                client.post(
                    f"/api/setup/statements/{identity}/account", json=dict(account=eur)
                ).status_code,
                200,
            )
            self.work(client)
            session = client.get(f"/api/statements/{identity}").json()
            self.assertEqual(session["state"], "found", session.get("error"))
            self.assertEqual(session["statement"]["account"], eur)
            self.assertTrue(session["agent_verified"])
            self.assertEqual(
                len(self.calls()),
                1,
                "The checked answer is reused rather than asking the agent again",
            )
            # Moving a read file to another account reads it again.
            other = client.post(
                "/api/setup/accounts",
                json=dict(kind="bank", label="Birch Travel", currency="EUR"),
            ).json()["account"]
            self.assertEqual(
                client.post(
                    f"/api/setup/statements/{identity}/account",
                    json=dict(account=other),
                ).json()["state"],
                "reading",
            )
            self.work(client)
            session = client.get(f"/api/statements/{identity}").json()
            self.assertEqual(
                (session["state"], session["statement"]["account"]), ("found", other)
            )
            self.assertEqual(len(self.calls()), 1)
            self.assertEqual(
                client.post(
                    "/api/setup/import", json=dict(sessions=[identity])
                ).status_code,
                202,
            )
            self.work(client)
            self.assertEqual(
                client.get(f"/api/statements/{identity}").json()["state"], "applied"
            )
        self.assertTrue(clean(self.ledger))

    @skipIf(FORMAT3, "Format 3 first-run statement import is closed")
    def test_replanning_never_asks_the_agent(self):
        self.set_answers(answer("USD"))
        with self.client(worker=False) as client:
            account = client.post(
                "/api/setup/accounts",
                json=dict(kind="bank", label="Alder Checking", currency="USD"),
            ).json()["account"]
            identity = self.upload(client, file_bytes("USD", "csv"), "alder-export.csv")
            self.work(client)
            client.post(
                f"/api/setup/statements/{identity}/account", json=dict(account=account)
            )
            self.work(client)
            self.assertEqual(
                client.get(f"/api/statements/{identity}").json()["state"], "found"
            )
            # Another write changes the ledger before Finish: the checklist is rebuilt from the saved answer.
            client.post(
                "/api/setup/accounts",
                json=dict(kind="card", label="Lumen Card", currency="USD"),
            )
            self.assertEqual(
                client.post(
                    "/api/setup/import", json=dict(sessions=[identity])
                ).status_code,
                202,
            )
            sessions = client.app.state.statements
            published = []
            original_put = sessions.put

            def observed_put(session, **options):
                original_put(session, **options)
                published.append(sessions.get(identity)["state"])

            with (
                patch(
                    "agent.run", side_effect=AssertionError("agent asked again")
                ) as run,
                patch.object(sessions, "put", side_effect=observed_put),
            ):
                self.work(client)
                run.assert_not_called()
            self.assertNotIn(
                "found",
                published,
                "A poll must never mistake an intermediate replan for a terminal result",
            )
            self.assertEqual(
                client.get(f"/api/statements/{identity}").json()["state"], "applied"
            )
            self.assertEqual(len(self.calls()), 1)
