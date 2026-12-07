"""Compare wire responses with and without the optional Rust reader."""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import closing, nullcontext, redirect_stdout
from dataclasses import asdict, replace
from datetime import datetime, timezone
from importlib.util import find_spec
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from app import create_app
from audit import records
from format3_activation import activate
from format3_store import pinned_export
from ledger_lock import ledger_lock
from lookups import LookupStore
from review_lookup import ReviewLookup, probe_grant
from settings import APPLICATION, Settings
from store import entries, load
from support import format2_only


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


@format2_only("format2-reader-modes")
@unittest.skipUnless(find_spec("agentexpense_core"), "optional core wheel unavailable")
class CoreReadsTests(ReadsFixture):
    def test_fixture_http_and_mcp_response_bytes(self):
        for source in sorted(ASHA.parent.iterdir()):
            if not (source / "ledger.json").is_file():
                continue
            with self.subTest(persona=source.name):
                root = self.copy(source)
                documents = load(root)
                accounts = documents[root / "data/accounts.json"]["accounts"]
                actual = entries(documents)
                points = {
                    meta["currency"]
                    for meta in accounts.values()
                    if meta.get("kind") == "points"
                }
                sample = [entry for entry in actual if entry.get("statement")][
                    :1
                ] + actual[:2]
                sample += [
                    entry
                    for entry in actual
                    if any(p["commodity"] in points for p in entry["postings"])
                ]
                ids = list(
                    dict.fromkeys([*(entry["id"] for entry in sample), "0" * 16])
                )
                results = []
                for enabled, mode in (
                    ("0", "snapshot"),
                    ("1", "snapshot"),
                    ("1", "sqlite"),
                ):
                    with (
                        patch.dict(
                            os.environ, EXPENSES_CORE=enabled, EXPENSES_STORE_READS=mode
                        ),
                        patch(
                            "rules_service.today", return_value=NOW.date().isoformat()
                        ),
                        patch(
                            "store.secrets.token_hex",
                            side_effect=lambda n: "e" * (n * 2),
                        ),
                    ):
                        client = self.client(root)
                        responses = [
                            client.get(
                                "/api/accounts/details", params={"account": account}
                            )
                            for account, data in accounts.items()
                            if data.get("currency")
                        ]
                        responses += [
                            client.get(
                                "/api/accounts/details",
                                params={"account": "Expenses:Unknown"},
                            )
                        ]
                        responses += [
                            client.get("/api/rules/from-entry/" + identity)
                            for identity in ids
                        ]
                        results.append(
                            [
                                (response.status_code, response.content)
                                for response in responses
                            ]
                        )
                self.assertEqual(results[0], results[1])
                self.assertEqual(results[0], results[2])

                scope = (
                    ["--cutoff", actual[0]["date"], "--exclude", actual[0]["id"]]
                    if actual
                    else []
                )
                calls = [
                    ("list_accounts", {}),
                    ("list_accounts", {"contains": "cash", "limit": -1}),
                ]
                self.assertEqual(
                    self.mcp(root, "0", scope, calls), self.mcp(root, "1", scope, calls)
                )
                pinned = self.copy(root, root.name + "-review")
                audit = records(pinned)
                grant = replace(
                    probe_grant(pinned), lines=tuple(row["id"] for row in audit[:1])
                )
                config = self.work / "grant.json"
                config.write_text(json.dumps(dict(grant=asdict(grant), visuals={})))
                if actual:
                    calls += [
                        (
                            "search_entries",
                            {"query": actual[0]["description"], "limit": 20},
                        ),
                        ("review_entry", {"entry_id": actual[0]["id"]}),
                    ]
                calls += [("review_entry", {"entry_id": "0" * 16})]
                options = ["--review-grant", str(config)]
                from agentexpense_core import sqlite_refresh

                sqlite_refresh(pinned)
                reply = self.mcp(root, "1", options, calls)
                self.assertEqual(reply, self.mcp(root, "1", options, calls, "sqlite"))
                self.assertEqual(self.mcp(root, "0", options, calls), reply)
                if actual:
                    response = json.loads(reply.splitlines()[-2])["result"]["content"][
                        0
                    ]["text"]
                    self.assertEqual(json.loads(response)["status"], "available")
                if source == ASHA:
                    identity = audit[0]["entry_id"]
                    year = pinned / "data/expenses/2026.json"
                    rows = json.loads(year.read_text())
                    next(row for row in rows if row["id"] == identity)["notes"] = [
                        "Fictional note 🧾 " * 1200
                    ]
                    year.write_text(json.dumps(rows, ensure_ascii=False))
                    call = ("review_entry", {"entry_id": identity})
                    sqlite_refresh(pinned)
                    first = self.mcp(root, "1", options, [call])
                    self.assertEqual(
                        first, self.mcp(root, "1", options, [call], "sqlite")
                    )
                    self.assertEqual(first, self.mcp(root, "0", options, [call]))
                    cursor = json.loads(
                        json.loads(first)["result"]["content"][0]["text"]
                    )["next"]
                    self.assertTrue(cursor)
                    second = [
                        ("review_entry", {"entry_id": identity, "cursor": cursor})
                    ]
                    self.assertEqual(
                        self.mcp(root, "1", options, second),
                        self.mcp(root, "0", options, second),
                    )
                    self.assertEqual(
                        self.mcp(root, "1", options, second),
                        self.mcp(root, "1", options, second, "sqlite"),
                    )
                    with patch.dict(
                        os.environ, EXPENSES_CORE="1", EXPENSES_STORE_READS="snapshot"
                    ):
                        lookup = LookupStore(root, review=ReviewLookup(root, grant))
                        self.assertIsInstance(
                            lookup.call("review_entry", call[1], wire_id="0"), bytes
                        )

    def test_shared_snapshot_and_fallback_wait_for_the_writer(self):
        from agentexpense_core import load_snapshot

        root = self.copy(ASHA)
        account = "/api/accounts/details?account=Assets:Cash"
        rule = "/api/rules/from-entry/0000000000000003"
        declarations = root / "data/accounts.json"
        with (
            patch.dict(os.environ, EXPENSES_CORE="1", EXPENSES_STORE_READS="snapshot"),
            patch("agentexpense_core.load_snapshot", wraps=load_snapshot) as build,
        ):
            client = self.client(root)
            with patch(
                "currency_settings.account_details",
                side_effect=AssertionError("Python response"),
            ):
                self.assertEqual(client.get(account).status_code, 200)
            self.assertEqual(build.call_count, 1)
            with ThreadPoolExecutor() as pool:
                with ledger_lock(root):
                    with patch(
                        "rules_service.from_entry",
                        side_effect=AssertionError("Python response"),
                    ):
                        self.assertEqual(
                            pool.submit(client.get, rule).result(timeout=5).status_code,
                            200,
                        )
                    with patch(
                        "currency_settings.account_details",
                        side_effect=AssertionError("Python response"),
                    ):
                        self.assertEqual(
                            pool.submit(client.get, account)
                            .result(timeout=5)
                            .status_code,
                            200,
                        )
                    self.assertEqual(build.call_count, 1)
                    declarations.write_text(
                        declarations.read_text().replace(
                            '"label": "Cash"', '"label": "Pocket cash"'
                        )
                    )
                    started = Event()

                    def read():
                        started.set()
                        return client.get(account)

                    cold = pool.submit(read)
                    self.assertTrue(started.wait(5))
                    with self.assertRaises(TimeoutError):
                        cold.result(timeout=0.05)
                self.assertEqual(cold.result(timeout=5).json()["label"], "Pocket cash")
            self.assertEqual(build.call_count, 2)

        with (
            patch.dict(os.environ, EXPENSES_CORE="1", EXPENSES_STORE_READS="snapshot"),
            patch(
                "agentexpense_core.load_snapshot",
                side_effect=ValueError("fixture refusal"),
            ),
        ):
            with self.assertLogs("core_reads", level="WARNING") as logged:
                fallback = self.client(root).get(account)
            self.assertEqual(len(logged.records), 1)
            self.assertNotIn("fixture refusal", logged.output[0])
        with patch.dict(os.environ, EXPENSES_CORE="0"):
            python = self.client(root).get(account)
        self.assertEqual(
            (fallback.status_code, fallback.content),
            (python.status_code, python.content),
        )

    def test_signature_change_during_native_load_falls_back_quietly(self):
        from store import store_signature

        for replacement in ("valid", "unreadable by Rust", "invalid manifest"):
            with (
                self.subTest(replacement=replacement),
                patch.dict(
                    os.environ, EXPENSES_CORE="1", EXPENSES_STORE_READS="snapshot"
                ),
            ):
                root = self.copy(ASHA, replacement)
                destination = root / (
                    "ledger.json"
                    if replacement == "invalid manifest"
                    else "data/accounts.json"
                )
                staged = destination.with_suffix(".new")
                staged.write_text(
                    destination.read_text().replace(
                        '"label": "Cash"', '"label": "Pocket cash"'
                    )
                    if replacement == "valid"
                    else "{}"
                )
                client = self.client(root)

                def signature(path):
                    value = store_signature(path)
                    if staged.exists():
                        staged.replace(destination)
                    return value

                with (
                    patch("store.store_signature", side_effect=signature),
                    patch(
                        "currency_settings.account_details",
                        return_value={"label": "Python fallback"},
                    ) as fallback,
                ):
                    with self.assertNoLogs("core_reads", level="WARNING"):
                        response = client.get(
                            "/api/accounts/details?account=Assets:Cash"
                        )
                self.assertEqual(response.json(), {"label": "Python fallback"})
                fallback.assert_called_once()

    def test_aliases_use_python_and_keep_the_scope_captured_before_a_save(self):
        root = self.copy(ASHA)
        with (
            patch.dict(os.environ, EXPENSES_CORE="1", EXPENSES_STORE_READS="snapshot"),
            patch("agentexpense_core.load_snapshot") as build,
        ):
            lookup = LookupStore(root)
            declarations = root / "data/accounts.json"
            declarations.write_text(
                declarations.read_text().replace(
                    '"label": "Cash"', '"label": "Pocket cash 🧾"'
                )
            )
            call = {"contains": "cash"}
            original = lookup.call("list_accounts", call, wire_id="1")
            latest = LookupStore(root).call("list_accounts", call, wire_id="1")
            review = LookupStore(root, review=ReviewLookup(root, probe_grant(root)))
            self.assertIn("Cash", [account.get("label") for account in original])
            self.assertIn(
                "Pocket cash 🧾", [account.get("label") for account in latest]
            )
            self.assertEqual(review.call("list_accounts", call, wire_id="1"), latest)
            build.assert_not_called()
            request = [("list_accounts", call)]
            self.assertEqual(
                self.mcp(root, "0", [], request), self.mcp(root, "1", [], request)
            )

    def test_sqlite_price_refresh_preserves_projection_versions_and_reads_a_held_save(
        self,
    ):
        from agentexpense_core import sqlite_read, sqlite_refresh

        root = self.copy(ASHA)
        account = "/api/accounts/details?account=Assets:Cash"
        rule = "/api/rules/from-entry/0000000000000003"
        domains = [
            "accounts",
            "extensions",
            "entries",
            "rules",
            "statements",
            "audit",
            "prices",
            "evidence",
        ]
        path = root / "data/prices/mutual-funds.prices"
        with patch.dict(os.environ, EXPENSES_CORE="1", EXPENSES_STORE_READS="sqlite"):
            client = self.client(root)
            with (
                patch(
                    "currency_settings.account_details",
                    side_effect=AssertionError("Python fallback"),
                ),
                patch(
                    "rules_service.from_entry",
                    side_effect=AssertionError("Python fallback"),
                ),
            ):
                original = client.get(account)
                self.assertEqual(original.status_code, 200)
                self.assertEqual(client.get(rule).status_code, 200)
                with closing(sqlite_read(root)) as old:
                    uuid, before = old.version(domains)
                    with path.open("ab") as price:
                        price.write(b'P 2026-11-01 "DEMOFUND" 106.0000 INR\n')
                    with ThreadPoolExecutor() as pool, ledger_lock(root):
                        self.assertEqual(
                            pool.submit(client.get, account).result(timeout=5).content,
                            original.content,
                        )
                        self.assertEqual(
                            pool.submit(client.get, rule).result(timeout=5).status_code,
                            200,
                        )
                        self.assertIsNone(sqlite_read(root))
                        with closing(
                            sqlite_read(root, projections_only=True)
                        ) as projected:
                            self.assertEqual(projected.version(domains), (uuid, before))
                    with ledger_lock(root):
                        sqlite_refresh(root)
                    with closing(sqlite_read(root)) as refreshed:
                        changed_uuid, after = refreshed.version(domains)
                    self.assertEqual(old.version(domains), (uuid, before))
                self.assertEqual(changed_uuid, uuid)
                self.assertEqual(after, [before[0]] * 6 + [before[6] + 1, before[7]])
                self.assertTrue(all(change == before[0] for change in before))
                with ThreadPoolExecutor() as pool:
                    with ledger_lock(root):
                        self.assertEqual(
                            pool.submit(client.get, account).result(timeout=5).content,
                            original.content,
                        )
                        self.assertEqual(
                            pool.submit(client.get, rule).result(timeout=5).status_code,
                            200,
                        )
                        declarations = root / "data/accounts.json"
                        declarations.write_text(
                            declarations.read_text().replace(
                                '"label": "Cash"', '"label": "Pocket cash"'
                            )
                        )
                        started = Event()

                        def read():
                            started.set()
                            return client.get(account)

                        changed = pool.submit(read)
                        self.assertTrue(started.wait(5))
                        with self.assertRaises(TimeoutError):
                            changed.result(timeout=0.05)
                    self.assertEqual(
                        changed.result(timeout=5).json()["label"], "Pocket cash"
                    )

            # A verified sealed grant reads the index without Python's entry list.
            audit = records(root)
            grant = replace(probe_grant(root), lines=(audit[0]["id"],))
            sqlite_refresh(root)
            with (
                patch.object(
                    ReviewLookup, "entry", side_effect=AssertionError("Python fallback")
                ),
                patch.object(
                    LookupStore,
                    "ALL",
                    new=property(lambda _: self.fail("Whole-store entry read")),
                ),
            ):
                lookup = LookupStore(root, review=ReviewLookup(root, grant))
                call = ("review_entry", {"entry_id": audit[0]["entry_id"]})
                reply = lookup.call(*call, wire_id="1")
                self.assertIsInstance(reply, bytes)

    def test_sqlite_refused_refresh_keeps_previous_transaction(self):
        from agentexpense_core import sqlite_read, sqlite_refresh

        root = self.copy(ASHA)
        sqlite_refresh(root)
        path = root / "data/accounts.json"
        with closing(sqlite_read(root)) as view:
            original = view.account_details_json("Assets:Cash")
            path.write_text("{}")
            with self.assertRaises(ValueError):
                sqlite_refresh(root)
            self.assertIsNone(sqlite_read(root))
            self.assertEqual(view.account_details_json("Assets:Cash"), original)


@unittest.skipUnless(find_spec("agentexpense_core"), "optional core wheel unavailable")
class Format3ReadsTests(ReadsFixture):
    """An activated copy of every persona answers HTTP and MCP reads with format 2's bytes."""

    def save_and_mirror(self, roots, currency):
        """Add an account on format 3 with its root files frozen as the F3 test mode does, so a
        stray read of the old files fails, then copy the changed projection to the format 2 copy."""
        for path in (roots[1] / "data").rglob("*"):
            if path.is_file() and path.relative_to(roots[1]).parts[:2] != (
                "data",
                "trash-files",
            ):
                path.chmod(0)
        for path in (roots[1] / "extensions").rglob("*"):
            if path.is_file():
                path.chmod(0)
        body = dict(kind="cash", name="Format three float", currency=currency)
        response = self.client(roots[1]).post("/api/accounts", json=body)
        self.assertEqual(201, response.status_code, response.text)
        changed = []
        with pinned_export(roots[1]) as view:
            for path in sorted((view / "data").rglob("*")):
                target = roots[0] / path.relative_to(view)
                if path.is_file() and (
                    not target.is_file() or target.read_bytes() != path.read_bytes()
                ):
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, target)
                    changed.append(path.relative_to(view).as_posix())
        self.assertIn("data/accounts.json", changed)

    def test_activated_fixture_http_and_mcp_response_bytes(self):
        for source in sorted(ASHA.parent.iterdir()):
            if not (source / "ledger.json").is_file():
                continue
            with self.subTest(persona=source.name):
                roots = [self.copy(source, f"{source.name}-{n}") for n in (2, 3)]
                with redirect_stdout(io.StringIO()):
                    activate(roots[1])
                declared = load(roots[0])[roots[0] / "data/accounts.json"]["accounts"]
                currency = next(
                    (d["currency"] for d in declared.values() if d.get("currency")),
                    "USD",
                )
                with patch.dict(os.environ, EXPENSES_CORE="1"):
                    self.save_and_mirror(roots, currency)
                documents = load(roots[0])
                accounts = documents[roots[0] / "data/accounts.json"]["accounts"]
                self.assertIn("Assets:Cash:Format three float", accounts)
                actual = entries(documents)
                audit = records(roots[0])
                calls = [("list_accounts", {}), ("list_accounts", {"contains": "cash"})]
                if actual:
                    calls += [
                        ("search_entries", {"query": actual[0]["description"]}),
                        ("review_entry", {"entry_id": actual[0]["id"]}),
                    ]
                calls += [("review_entry", {"entry_id": "0" * 16})]
                ids = [entry["id"] for entry in actual[:3]] + ["0" * 16]
                results = []
                for root, pinned in zip(
                    roots, (nullcontext, pinned_export), strict=True
                ):
                    with (
                        patch.dict(os.environ, EXPENSES_CORE="1"),
                        patch(
                            "rules_service.today", return_value=NOW.date().isoformat()
                        ),
                        patch(
                            "store.secrets.token_hex",
                            side_effect=lambda n: "e" * (n * 2),
                        ),
                    ):
                        client = self.client(root)
                        responses = [
                            client.get(
                                "/api/accounts/details", params={"account": account}
                            )
                            for account, data in accounts.items()
                            if data.get("currency")
                        ]
                        responses += [
                            client.get("/api/rules/from-entry/" + identity)
                            for identity in ids
                        ]
                    # The agent's lookup server reads a pinned export of a format 3 ledger.
                    with pinned(root) as view:
                        grant = replace(
                            probe_grant(view),
                            lines=tuple(row["id"] for row in audit[:1]),
                        )
                        config = self.work / "grant.json"
                        config.write_text(
                            json.dumps(dict(grant=asdict(grant), visuals={}))
                        )
                        reply = self.mcp(
                            view, "1", ["--review-grant", str(config)], calls
                        )
                    results.append(
                        ([(r.status_code, r.content) for r in responses], reply)
                    )
                self.assertEqual(results[0], results[1])
