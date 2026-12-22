"""A ledger from `make new-ledger` in the server: it starts in SQLite, with no JSON files or repository."""

from contextlib import ExitStack
from dataclasses import replace
from datetime import date
from importlib.util import find_spec
import os
import shutil
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch

from support import Fixture, ready
from settings import APPLICATION
from audit import records
from setup import new_ledger
from store import entries, load
from test_first_run import card_pdf

needs_core = unittest.skipUnless(
    find_spec("agentexpense_core"), "optional core wheel unavailable"
)


class NewLedger(Fixture):
    def use(self, root):
        """Serve `root`, which is already a SQLite ledger."""
        self.ledger = root
        self.settings = replace(self._settings, ledger=root)
        self.format3_files = {}
        self.format3_leases = ExitStack()
        self.addCleanup(self.format3_leases.close)

    def create_ledger(self, name="new-ledger"):
        with patch.dict(os.environ, LEDGER_PYTHON=sys.executable):
            return new_ledger.create(
                self.base / name, " Cedar Ledger ", "INR", "en-IN", date(2026, 10, 1)
            )

    def open_cash(self, client):
        about = client.post(
            "/api/setup/about", json=dict(name="Cedar Household", currency="INR")
        )
        self.assertEqual(about.status_code, 200, about.text)
        opening = client.post(
            "/api/setup/opening",
            json=dict(
                start="2026-10-01",
                accounts=[
                    dict(kind="cash", label="Cash", currency="INR", balance="500")
                ],
            ),
        )
        self.assertEqual(opening.status_code, 200, opening.text)

    def saved(self):
        return [row["description"] for row in entries(load(self.view))]

    @needs_core
    def test_setup_first_save_history_snapshot_and_restore(self):
        from format3_store import connect

        created = self.create_ledger()
        self.assertEqual(created["name"], "Cedar Ledger")
        self.use(self.base / "new-ledger")
        first = self.head()
        answer = ready()
        del answer["entry"]["extensions"]  # A new ledger lists none.
        self.set_answers(answer)
        with self.client() as client:
            self.assertEqual(
                client.get("/api/setup").json(), dict(fresh=True, accounts=[])
            )
            self.open_cash(client)
            self.assertFalse(client.get("/api/setup").json()["fresh"])
            identity = self.create(client)
            self.save(client, identity)
            asked = self.wait(client, identity, "question")["account_question"]
            approved = client.post(
                f"/api/drafts/{identity}/approve-accounts",
                json=dict(proposal_hash=asked["proposal_hash"]),
            )
            self.assertEqual(approved.status_code, 200, approved.text)
            self.wait(client, identity, "added")
            self.assertTrue(client.app.state.data_refresh.wait_idle(30))
            self.assertFalse(client.app.state.data_refresh.status()["data_stale"])
        self.assertEqual(self.saved(), ["Opening balance", "Cafe — lunch — cash"])
        self.assertEqual(
            [row["kind"] for row in records(self.view)], ["change", "change", "draft"]
        )
        # Saves are numbered changes after the creation, which is change 1.
        incarnation = first.rsplit("-", 1)[0]
        self.assertEqual(first, f"{incarnation}-{1:020}")
        self.assertEqual(self.head(), f"{incarnation}-{4:020}")
        store = connect(self.ledger)
        self.assertRegex(
            store.change(1)["message"], "^Create ledger from the AgentExpense template"
        )
        self.assertIn("Add Cafe", store.change(4)["message"])
        self.assertEqual(store.legacy_revisions(), [])
        self.assertFalse((self.ledger / "data").exists())
        self.assertFalse((self.ledger / ".jj").exists())

        tool = [
            sys.executable,
            str(APPLICATION / "scripts/ledger/format3_snapshot.py"),
        ]
        snapshot = subprocess.check_output(
            [
                *tool,
                *("publish", "--root", str(self.ledger)),
                *("--destination", str(self.base / "snapshots")),
            ],
            text=True,
        ).strip()
        restored = self.base / "restored"
        subprocess.run(
            [*tool, "restore", "--root", snapshot, "--destination", str(restored)],
            check=True,
            capture_output=True,
        )
        before = self.saved()
        bills = {path.name for path in (self.ledger / "Bills").rglob("*.*")}
        self.format3_leases.close()
        self.use(restored)
        self.assertEqual(self.saved(), before)
        self.assertEqual(
            {path.name for path in (restored / "Bills").rglob("*.*")}, bills
        )
        self.assertTrue((restored / "AGENTS.md").is_file())
        # The restored folder takes over the first one's dashboard output.
        with (
            patch.dict(os.environ, DASHBOARD_DATA_REPLACE="1"),
            self.client(worker=False) as client,
        ):
            self.assertFalse(client.get("/api/setup").json()["fresh"])
            self.assertTrue(self.ledger_clean())

    @needs_core
    def test_setup_can_start_from_a_past_statement(self):
        self.create_ledger()
        self.use(self.base / "new-ledger")
        rows = [("2026-10-03", "Paper Kite Market", "12.40")]
        data = card_pdf("INR", "2026-10-01", "2026-10-28", 0, rows, "LO")

        def work(client):
            while client.app.state.statements.work(threading.Event()):
                pass

        with self.client(worker=False) as client:
            uploaded = client.post(
                "/api/statements",
                files={"file": ("lumen-october.pdf", data, "application/pdf")},
            )
            self.assertEqual(uploaded.status_code, 201, uploaded.text)
            identity = uploaded.json()["id"]
            work(client)
            card = client.post(
                "/api/setup/accounts",
                json=dict(kind="card", label="Lumen Card", currency="INR"),
            )
            self.assertEqual(card.status_code, 201, card.text)
            assigned = client.post(
                f"/api/setup/statements/{identity}/account",
                json=dict(account=card.json()["account"]),
            )
            self.assertEqual(assigned.status_code, 200, assigned.text)
            work(client)
            queued = client.post("/api/setup/import", json=dict(sessions=[identity]))
            self.assertEqual(queued.status_code, 202, queued.text)
            work(client)
            statement = client.get(f"/api/statements/{identity}").json()
            self.assertEqual(statement["state"], "applied", statement.get("error"))
            self.assertFalse(client.get("/api/setup").json()["fresh"])
        self.assertEqual(
            self.saved(), ["Statement starting balance", "Paper Kite Market"]
        )

    @needs_core
    def test_a_failed_creation_leaves_nothing(self):
        with patch.object(
            new_ledger, "verify", side_effect=new_ledger.SetupError("injected")
        ):
            with self.assertRaisesRegex(new_ledger.SetupError, "injected"):
                self.create_ledger("absent")
            self.assertFalse((self.base / "absent").exists())
            (self.base / "present").mkdir()
            with self.assertRaisesRegex(new_ledger.SetupError, "injected"):
                self.create_ledger("present")
            self.assertEqual(list((self.base / "present").iterdir()), [])

    @needs_core
    def test_a_folder_without_its_marker_is_not_a_ledger(self):
        from ledger_manifest import activated, sqlite_identity

        with patch.object(new_ledger, "verify"):
            self.create_ledger("stopped")
        root = self.base / "stopped"
        self.assertTrue(activated(root))
        (root / "ledger.json").unlink()
        self.assertFalse(activated(root))
        with self.assertRaises(ValueError):
            sqlite_identity(root)
        shutil.rmtree(root)
