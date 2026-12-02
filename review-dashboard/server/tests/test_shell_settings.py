"""Settings writes and read-only shell state, using only disposable ledgers."""

from unittest.mock import patch
import subprocess
from support import FORMAT3, Fixture, entry, format2_only, metadata, posting
from store import dump, read_json
from transactions import clean


class ShellSettingsTests(Fixture):
    def test_weekly_schedule_replays_its_revision_after_another_save(self):
        body = dict(enabled=False, day="Friday", request_id="b" * 32)
        with self.client() as client:
            saved = client.post("/api/settings/weekly-review", json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(
                read_json(self.view / "ledger.json")["modules"]["weeklyReviewDay"],
                "Friday",
            )
            other = client.post(
                "/api/settings/name", json={"name": "Another fictional ledger"}
            )
            self.assertEqual(other.status_code, 200, other.text)
            self.assertEqual(
                client.post("/api/settings/weekly-review", json=body).json()[
                    "commit_id"
                ],
                saved.json()["commit_id"],
            )
            refused = client.post(
                "/api/settings/weekly-review", json={**body, "day": "Monday"}
            )
            self.assertEqual(refused.status_code, 409)
            self.assertEqual(
                refused.json()["detail"],
                "This setup request changed. Check the saved accounts before starting again.",
            )
            self.assertEqual(self.head(), other.json()["commit_id"])

    def test_name_commits_and_preserves_accounts_under_existing_access_rules(self):
        before = (self.ledger / "data/accounts.json").read_bytes()
        with self.client(worker=False) as client:
            response = client.post(
                "/api/settings/name", json={"name": "  River Ledger  "}
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(
                read_json(self.view / "ledger.json")["name"], "River Ledger"
            )
            self.assertTrue(self.ledger_clean())
            self.assertEqual((self.view / "data/accounts.json").read_bytes(), before)
            self.assertIn("Change ledger name", self.last_change())
            for name in ("   ", "Two\nlines"):
                self.assertEqual(
                    client.post("/api/settings/name", json={"name": name}).status_code,
                    409,
                )
            self.assertEqual(
                client.post(
                    "/api/settings/name",
                    json={"name": "Denied"},
                    headers={"origin": "https://foreign.invalid"},
                ).status_code,
                403,
            )
            if not FORMAT3:  # Format 3 has no working copy for unfinished hand edits.
                (self.ledger / "unfinished.txt").write_text("Unfinished")
                self.assertEqual(
                    client.post(
                        "/api/settings/name", json={"name": "Denied"}
                    ).status_code,
                    409,
                )
        self.assertEqual(read_json(self.view / "ledger.json")["name"], "River Ledger")

    @format2_only("format2-transaction")
    def test_name_verification_failure_rolls_back(self):
        from currency_settings import update_name

        before = self.bytes()
        with (
            patch("commit.verify", side_effect=ValueError("injected failure")),
            self.assertRaisesRegex(RuntimeError, "failed verification"),
        ):
            update_name(self.settings, "River Ledger")
        self.assertEqual(self.bytes(), before)
        self.assertTrue(clean(self.ledger))

    def test_status_read_never_rechecks_or_runs_agent(self):
        with self.client(worker=False) as client:
            gate = client.app.state.agent_gate
            gate.close()
            for state, reason in [
                ("ready", None),
                ("signed out", "Run: make agent-login"),
                ("paused", "Capability changed"),
                ("unavailable", "Check interrupted"),
            ]:
                gate.set_state(state, reason)
                with patch.object(
                    gate,
                    "require_ready",
                    side_effect=AssertionError("Read started an agent check"),
                ):
                    for _ in range(2):
                        status = client.get("/api/agent-status").json()
                        self.assertEqual(
                            {k: status[k] for k in ("state", "reason")},
                            dict(state=state, reason=reason),
                        )
                        self.assertEqual(status["adapter"]["id"], "codex")
                        self.assertEqual(status["login_command"], "make agent-login")
                        self.assertTrue(status["adapter"]["isolation"])

    def test_account_details_share_currency_write_rules(self):
        with self.client(worker=False) as client:
            before = self.bytes()
            response = client.get(
                "/api/accounts/details", params={"account": "Assets:Cash"}
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["currencyEditable"], True)
            self.assertEqual(response.json()["openingBalance"], "0")
            self.assertEqual(self.bytes(), before)
            self.assertEqual(
                client.get(
                    "/api/accounts/details", params={"account": "Expenses:Food"}
                ).status_code,
                409,
            )

    def test_person_posting_remains_available_to_ledger_reads(self):
        person = "Assets:Reimbursements:Finch"
        accounts_path = self.ledger / "data/accounts.json"
        accounts = read_json(accounts_path)
        accounts["accounts"][person] = metadata(person, kind="person", currency="INR")
        dump(accounts_path, accounts)
        dump(
            self.ledger / "data/expenses/2026.json",
            [
                entry(
                    "00000000000000f1",
                    "2026-10-01",
                    "Shared lunch",
                    [posting(person, "12.00"), posting("Assets:Cash", "-12.00")],
                )
            ],
        )
        self.checkpoint("Seed reimbursement")
        with self.client(worker=False) as client:
            response = client.get("/api/accounts/details", params={"account": person})
            self.assertEqual(response.status_code, 200, response.text)
            details = response.json()
            self.assertEqual(details["kind"], "person")
            self.assertFalse(details["currencyEditable"])
