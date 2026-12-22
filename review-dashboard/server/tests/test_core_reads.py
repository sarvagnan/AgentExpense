"""Every fictional ledger answers the app's and the agent's reads from SQLite."""

from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from app import create_app
from audit import records
from format3_store import pinned_export
from review_lookup import probe_grant
from settings import APPLICATION, Settings
from store import entries, load
from support import build


PERSONA_SENSITIVE = True
ASHA = APPLICATION / "fixtures/ledgers/asha"
NOW = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)


class ReadsFixture(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)

    def copy(self, source, label=None):
        return shutil.copytree(
            source,
            self.work / (label or source.name),
            ignore=shutil.ignore_patterns(".lock", "drafts"),
        )

    def client(self, root):
        settings = Settings(
            ledger=root,
            state_dir=self.work / "state",
            dashboard_data=self.work / "dashboard",
            dev=True,
            ledger_check=False,
        )
        return TestClient(
            create_app(settings, start_worker=False, agent_clock=lambda: NOW)
        )

    def mcp(self, root, enabled, options, calls, source="snapshot"):
        requests = "".join(
            json.dumps(
                dict(id=i, method="tools/call", params=dict(name=name, arguments=args))
            )
            + "\n"
            for i, (name, args) in enumerate(calls)
        )
        process = subprocess.run(
            [
                sys.executable,
                str(APPLICATION / "review-dashboard/server/lookup_server.py"),
                "--ledger",
                str(root),
                *options,
            ],
            input=requests.encode(),
            capture_output=True,
            check=True,
            env={
                **os.environ,
                "EXPENSES_CORE": enabled,
                "EXPENSES_STORE_READS": source,
            },
        )
        self.assertEqual(process.stderr, b"")
        self.assertTrue(
            all(
                not json.loads(line)["result"]["isError"]
                for line in process.stdout.splitlines()
            )
        )
        return process.stdout


class SqliteReadsTests(ReadsFixture):
    def answers(self, reply):
        return [
            json.loads(line)["result"]["content"][0]["text"]
            for line in reply.splitlines()
        ]

    def test_every_persona_answers_http_and_agent_reads_from_the_store(self):
        for source in sorted(ASHA.parent.iterdir()):
            if not (source / "ledger.json").is_file():
                continue
            with self.subTest(persona=source.name):
                self.check(self.copy(source))

    def check(self, root):
        # The readable files are gone, so a read of them fails.
        build(root)
        client = self.client(root)
        body = dict(kind="cash", name="Reading float", currency="EUR")
        response = client.post("/api/accounts", json=body)
        self.assertEqual(201, response.status_code, response.text)
        with pinned_export(root) as view:
            documents = load(view)
            accounts = documents[view / "data/accounts.json"]["accounts"]
            self.assertIn("Assets:Cash:Reading float", accounts)
            for account, declared in accounts.items():
                if declared.get("currency"):
                    response = client.get(
                        "/api/accounts/details", params={"account": account}
                    )
                    self.assertEqual(200, response.status_code, response.text)
                    self.assertEqual(declared["currency"], response.json()["currency"])
            saved = entries(documents)[:3]
            with patch("rules_service.today", return_value=NOW.date().isoformat()):
                for entry in saved:
                    response = client.get("/api/rules/from-entry/" + entry["id"])
                    self.assertEqual(200, response.status_code, response.text)
                unknown = client.get("/api/rules/from-entry/" + "0" * 16)
            self.assertEqual(404, unknown.status_code, unknown.text)

            # The agent's lookup server reads a pinned export.
            grant = replace(
                probe_grant(view), lines=tuple(row["id"] for row in records(view)[:1])
            )
            config = self.work / "grant.json"
            config.write_text(json.dumps(dict(grant=asdict(grant), visuals={})))
            calls = [("list_accounts", {"contains": "reading"})]
            for entry in saved[:1]:
                calls += [
                    ("search_entries", {"query": entry["description"]}),
                    ("review_entry", {"entry_id": entry["id"]}),
                ]
            replies = self.answers(
                self.mcp(view, "1", ["--review-grant", str(config)], calls)
            )
        self.assertIn("Assets:Cash:Reading float", replies[0])
        for reply in replies[1:]:
            self.assertIn(saved[0]["id"], reply)
