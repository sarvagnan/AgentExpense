"""A SQLite ledger's exports, sealed copies and markers, and the server on one."""

from argparse import Namespace
from contextlib import closing
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from test_store_parity import APPLICATION, FIXTURES, rust_module
from test_format3_writer import Compatibility, apply_request, die, request_for
from audit import records
from currency_settings import update_name
from drafts import Drafts
from format3_snapshot import SnapshotError, quiesced
from format3_snapshot import publish_snapshot, verify_snapshot
from format3_store import connect, pinned_export, revision
from ledger_manifest import ACTIVATION, read_manifest, sqlite_identity
from second_check import sqlite_changed_entries
from settings import Settings
from sqlite_ledger import build, ledger_files, save
from store import empty_entry, posting, read_json
from support import metadata
from update import Ledger, Updater

SNAPSHOTS = [sys.executable, str(APPLICATION / "scripts/ledger/format3_snapshot.py")]


def contents(root):
    """The ledger's files. Audit lines leave out the change that the store stamps on them."""
    files = ledger_files(root)
    for path in files:
        if path.startswith("data/additions/"):
            rows = [json.loads(line) for line in files[path].splitlines()]
            for row in rows:
                row.pop("incarnation", None)
                row.pop("change_number", None)
            files[path] = rows
    return files


class SqliteStore(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rust_module()

    def setUp(self):
        self.work = Path(
            self.enterContext(TemporaryDirectory(prefix="agentexpense-store-"))
        ).resolve()

    def ledger(self, name, **options):
        """A SQLite ledger built from one of the fictional ledgers."""
        root = self.work / name
        shutil.copytree(FIXTURES / name, root)
        build(root, **options)
        return root

    def settings(self, root, **options):
        return Settings(
            ledger=root,
            dashboard_data=self.work / "views",
            state_dir=self.work / "state",
            **options,
        )

    # Exports

    def test_an_export_holds_the_files_the_ledger_was_built_from(self):
        for fixture in sorted(path for path in FIXTURES.iterdir() if path.is_dir()):
            with self.subTest(ledger=fixture.name):
                root = self.ledger(fixture.name)
                with pinned_export(root) as view:
                    exported = contents(view)
                expected = {
                    path: data
                    for path, data in contents(fixture).items()
                    if path == "ledger.json" or path.startswith(("data/", "Bills/"))
                }
                self.assertEqual(expected.keys() - exported.keys(), set())
                self.assertEqual(
                    [path for path in expected if exported[path] != expected[path]], []
                )

    def test_ordinary_export_reuses_a_healthy_generation(self):
        root = self.ledger("empty")

        class FailingRenderer(Compatibility):
            @staticmethod
            def render(_projection):
                raise ValueError("fictional renderer failure")

        with pinned_export(root) as view:
            store = connect(root, callbacks=FailingRenderer())
            self.assertEqual(Path(store.publish(view.parent)), view)
            inode = view.stat().st_ino
        self.assertEqual(Path(store.publish(view.parent)), view)
        self.assertEqual(view.stat().st_ino, inode)

    def test_a_full_pin_replaces_an_evidence_free_generation(self):
        root = self.ledger("asha")
        evidence = next(path for path in (root / "Bills").rglob("*") if path.is_file())
        relative = evidence.relative_to(root)
        output = root / ACTIVATION / "exports"
        no_evidence = Path(connect(root).publish(output, include_evidence=False))
        self.assertTrue((no_evidence / ".no-evidence").is_file())
        with pinned_export(root) as full:
            self.assertEqual(full, no_evidence)
            self.assertFalse((full / ".no-evidence").exists())
            self.assertTrue(evidence.samefile(full / relative))

    def test_a_rebuild_for_an_older_revision_reuses_the_current_generation(self):
        root = self.ledger("empty")
        with pinned_export(root) as older:
            update_name(self.settings(root), "Fictional second revision")
            with pinned_export(root) as current:
                self.assertNotEqual(older, current)
                inode = current.stat().st_ino
                actual = connect(root).publish(
                    current.parent, rebuild_generation=older.name
                )
                self.assertEqual(Path(actual), current)
                self.assertEqual(current.stat().st_ino, inode)

    def test_rebuild_failure_leaves_the_previous_generation_at_its_path(self):
        root = self.ledger("empty")
        output = self.work / "export-for-rebuild"
        view = Path(connect(root).publish(output))
        marker = view / ".projection-complete"
        marker.write_bytes(b"damaged marker")
        inode = view.stat().st_ino

        class FailingRenderer(Compatibility):
            @staticmethod
            def render(_projection):
                raise ValueError("fictional renderer failure")

        with self.assertRaisesRegex(ValueError, "fictional renderer failure"):
            connect(root, callbacks=FailingRenderer()).publish(
                output, rebuild_generation=view.name
            )
        self.assertEqual(view.stat().st_ino, inode)
        self.assertEqual(marker.read_bytes(), b"damaged marker")
        die(self, __file__, "rebuild", "export_staged", root, output)
        self.assertEqual(view.stat().st_ino, inode)
        self.assertEqual(marker.read_bytes(), b"damaged marker")
        self.assertEqual(
            Path(connect(root).publish(output, rebuild_generation=view.name)), view
        )
        self.assertNotEqual(view.stat().st_ino, inode)
        self.assertEqual(json.loads(marker.read_bytes())["mode"], "full")
        self.assertEqual(list(output.glob(".stage-*")), [])

    def test_pinned_export_rebuilds_a_damaged_generation(self):
        root = self.ledger("asha")
        with pinned_export(root) as view:
            expected = {
                path.relative_to(view): path.read_bytes()
                for path in view.rglob("*")
                if path.is_file()
            }
        marker = view / ".projection-complete"
        table = view / "ledger-format3.json"
        journal = view / "expense_ledger.ledger"
        manifest = view / "ledger.json"
        extra = view / "extra.json"
        bill = next(view / path for path in expected if path.parts[0] == "Bills")

        def change_marker(**fields):
            value = json.loads(marker.read_bytes())
            marker.write_text(json.dumps({**value, **fields}))

        damages = {
            "wrong marker mode": lambda: change_marker(mode="no-evidence"),
            "wrong marker format": lambda: change_marker(format=2),
            "wrong marker count": lambda: change_marker(file_count=0),
            "wrong marker total": lambda: change_marker(total_bytes=-1),
            "wrong size type": lambda: change_marker(
                files=[
                    [name, float(size)]
                    for name, size in json.loads(marker.read_bytes())["files"]
                ]
            ),
            "changed evidence size": lambda: bill.unlink() or bill.write_bytes(b""),
            "missing marker": marker.unlink,
            "truncated marker": lambda: marker.write_bytes(b""),
            "truncated table": lambda: table.write_bytes(b""),
            "corrupt table with the same size": lambda: table.write_bytes(
                b"x" * len(expected[table.relative_to(view)])
            ),
            "corrupt journal with the same size": lambda: journal.write_bytes(
                b"x" * len(expected[journal.relative_to(view)])
            ),
            "missing manifest": manifest.unlink,
            "missing evidence": bill.unlink,
            "extra file": lambda: extra.write_bytes(b"[]"),
            "extra symbolic link": lambda: extra.symlink_to(manifest),
        }
        for name, damage in damages.items():
            with self.subTest(damage=name):
                damage()
                with pinned_export(root) as repaired:
                    self.assertEqual(repaired, view)
                    self.assertEqual(
                        {
                            path.relative_to(repaired): path.read_bytes()
                            for path in repaired.rglob("*")
                            if path.is_file()
                        },
                        expected,
                    )
                    self.assertFalse(extra.is_symlink())

    def test_exports_share_evidence_and_go_when_their_last_reader_leaves(self):
        root = self.ledger("asha")
        evidence = next(path for path in (root / "Bills").rglob("*") if path.is_file())
        relative = evidence.relative_to(root)
        settings = self.settings(root)
        with pinned_export(root) as first:
            self.assertTrue(evidence.samefile(first / relative))
            update_name(settings, "Fictional second revision")
            with pinned_export(root) as second:
                self.assertTrue(evidence.samefile(second / relative))
                self.assertEqual((first / relative).read_bytes(), evidence.read_bytes())
                update_name(settings, "Fictional third revision")
                with pinned_export(root) as latest:
                    self.assertEqual(
                        {
                            path.name
                            for path in latest.parent.iterdir()
                            if path.is_dir()
                        },
                        {first.name, second.name, latest.name},
                    )
                self.assertTrue(second.is_dir())
            self.assertFalse(second.exists())
            self.assertTrue(first.is_dir())
        self.assertFalse(first.exists())
        self.assertTrue(latest.is_dir())
        backup = publish_snapshot(root, self.work / "backup")
        self.assertFalse(evidence.samefile(backup / relative))

    def test_process_death_during_export_keeps_complete_exports(self):
        root = self.ledger("empty")
        for point in ("export_staged", "export_published"):
            with self.subTest(point=point):
                output = root / point
                die(self, __file__, "publish", point, root)
                complete = output / revision(root)
                self.assertEqual(complete.is_dir(), point == "export_published")
                self.assertEqual(Path(connect(root).publish(output)), complete)
                self.assertTrue((complete / "expense_ledger.ledger").is_file())
                self.assertEqual(list(output.glob(".stage-*")), [])

    def test_changed_entries_come_from_history_without_the_older_export(self):
        """hledger's check names the entries changed since the last good revision, whose
        export is gone by then."""
        root = self.ledger("empty", keep=True)
        path = root / "data/expenses/2026.json"
        cash, supplies = "Assets:Cash:Till", "Expenses:Supplies"
        accounts = read_json(FIXTURES / "empty/data/accounts.json")
        accounts["accounts"].update(
            {
                cash: metadata(cash, kind="cash", currency="USD"),
                supplies: metadata(supplies),
            }
        )

        def payment(identity, description):
            return empty_entry(
                FIXTURES / "empty",
                id=identity * 16,
                date="2026-11-29",
                description=description,
                postings=[
                    posting(supplies, "4.00", "USD"),
                    posting(cash, "-4.00", "USD"),
                ],
            )

        def trash(entry):
            return {
                "id": "f" * 32,
                "entry": entry,
                "reason": "",
                "index": 0,
                "files": [],
                "kept": [],
                "removed-at": "2026-11-29T12:00:00+00:00",
                "added-at": None,
                "rule-changes": [],
                "duplicate-links": {},
            }

        def commit(message, entries, trashed=()):
            before = ledger_files(root)
            after = {
                name: (json.dumps(value) + "\n").encode()
                for name, value in {
                    "data/accounts.json": accounts,
                    path.relative_to(root).as_posix(): entries,
                    "data/trash.json": list(trashed),
                }.items()
            }
            save(root, before, {**before, **after}, message)
            for name, data in after.items():
                (root / name).write_bytes(data)
            return revision(root)

        paint, brushes = payment("a", "Paint"), payment("b", "Brushes")
        added = commit("Add paint", [paint])
        edited = commit("Edit paint", [payment("a", "Blue paint")])
        commit("Edit it back and add brushes", [paint, brushes])
        removed = commit("Delete brushes", [paint], [trash(brushes)])
        commit("Restore brushes and edit paint", [payment("a", "Red paint"), brushes])
        with pinned_export(root) as target:

            def changed(base):
                found = sqlite_changed_entries(target, base)
                return found and [
                    (row["description"], row["accounts"], row["added"]) for row in found
                ]

            accounts_used = [cash, supplies]
            red = ("Red paint", accounts_used, False)
            back = ("Brushes", accounts_used, True)
            self.assertEqual(changed(added), [back, red])
            self.assertEqual(changed(edited), [back, red])
            self.assertEqual(changed(removed), [back, red])
            self.assertEqual(changed(target.name), [])
            incarnation, _, number = target.name.rpartition("-")
            self.assertIsNone(changed(f"{incarnation}-{int(number) + 1:020}"))
            self.assertIsNone(changed(f"{'0' * 36}-{1:020}"))

    # Markers and leases

    def test_a_marker_that_disagrees_with_the_database_is_refused(self):
        root = self.ledger("empty")
        marker = root / "ledger.json"
        active = marker.read_bytes()
        self.assertEqual(json.loads(active)["format"], 3)
        for other in (
            (FIXTURES / "empty/ledger.json").read_text(),
            json.dumps(dict(format=3, id="00000000-0000-0000-0000-000000000000")),
        ):
            marker.write_text(other)
            with self.assertRaisesRegex(ValueError, "disagree"):
                sqlite_identity(root)
        marker.write_bytes(active)
        self.assertEqual(sqlite_identity(root)[2], 2)
        (root / "ledger.sqlite3").rename(root / "missing.sqlite")
        with self.assertRaisesRegex(ValueError, "disagree"):
            sqlite_identity(root)

    def test_a_running_server_keeps_an_update_from_sealing_or_restoring(self):
        root = self.ledger("empty")
        backup = publish_snapshot(root, self.work / "backups")
        before = sqlite_identity(root)
        with quiesced(root):  # The server's worker holds the same lease.
            for action, source, destination in (
                ("publish-update", root, self.work / "sealed"),
                ("restore-update", backup, root),
            ):
                with self.subTest(action=action):
                    result = subprocess.run(
                        [*SNAPSHOTS, action, "--root", str(source)]
                        + ["--destination", str(destination)],
                        capture_output=True,
                        text=True,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("Stop the dashboard server", result.stderr)
        self.assertFalse((root / ".format3/update").exists())
        self.assertEqual(sqlite_identity(root), before)

    # Sealed copies

    def test_process_death_drops_backup_pins_and_staging_on_retry(self):
        root = self.ledger("asha")
        output = root / "backup_pinned"
        die(self, __file__, "backup", "backup_pinned", root)
        with closing(sqlite3.connect(root / "ledger.sqlite3")) as db:
            self.assertGreater(
                db.execute("SELECT count(*) FROM backup_pins").fetchone()[0], 0
            )
        self.assertTrue(list(output.glob(".stage-*")))
        store = connect(root)
        store.recover_evidence()
        self.assertTrue((Path(store.backup(output)) / "ledger.sqlite3").is_file())
        self.assertEqual(list(output.glob(".stage-*")), [])

    def test_release_rollback_restores_database_and_evidence(self):
        root = self.ledger("asha")
        before = sqlite_identity(root)
        name = read_json(FIXTURES / "asha/ledger.json")["name"]
        dashboard = root / "drafts/data-refresh.json"
        previous_view = json.dumps(dict(generation="c" * 32, ready=revision(root)))
        dashboard.write_text(previous_view)
        backup = publish_snapshot(root, self.work / "backups", release=True)
        self.assertEqual(verify_snapshot(backup), list(before))
        with closing(sqlite3.connect(backup / "ledger.sqlite3")) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("delete",))
        evidence = next(p for p in (root / "Bills").rglob("*") if p.is_file())
        original = evidence.read_bytes()
        update_name(self.settings(root), "Changed before rollback")
        evidence.write_bytes(b"changed during update")
        dashboard.write_text("{}")
        updater = Updater(Namespace(), out=io.StringIO())
        with patch.object(updater, "make"), patch.object(updater, "sqlite_checks"):
            self.assertTrue(
                updater.rollback(
                    SimpleNamespace(restore=lambda _: None),
                    dict(commit="a" * 40, branch=None),
                    Ledger(root),
                    dict(commit=backup.name, snapshot=backup),
                    dict(step="Checking the installation"),
                    None,
                    "old",
                    "new",
                    "test failure",
                )
            )
        restored = sqlite_identity(root)
        self.assertEqual(restored[::2], before[::2])
        self.assertNotEqual(restored[1], before[1])
        self.assertEqual(evidence.read_bytes(), original)
        self.assertEqual(dashboard.read_text(), previous_view)
        with pinned_export(root) as view:
            self.assertEqual(read_manifest(view)["name"], name)
        (backup / evidence.relative_to(root)).write_bytes(b"wrong bytes")
        with self.assertRaisesRegex(SnapshotError, "hashes differ"):
            verify_snapshot(backup)

    def test_sealed_checkpoint_fences_writers_and_restores_to_a_new_root(self):
        root = self.ledger("empty")
        backup = subprocess.check_output(
            [*SNAPSHOTS, "publish-update", "--root", str(root)]
            + ["--destination", str(root / "drafts/backups")],
            text=True,
        ).strip()
        store = connect(root)
        before = store.snapshot()
        with self.assertRaisesRegex(ValueError, "maintenance"):
            apply_request(store, *request_for(before))
        new = self.work / "restored"
        subprocess.run(
            [*SNAPSHOTS, "restore", "--root", backup, "--destination", str(new)],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(sqlite_identity(new)[::2], sqlite_identity(root)[::2])
        self.assertNotEqual(sqlite_identity(new)[1], sqlite_identity(root)[1])
        self.assertEqual(connect(new).snapshot()[1], before[1])

    # The server

    def test_edit_reads_match_full_documents_for_every_fixture_entry(self):
        from agentexpense_core import format3_committed_entry
        from confirmed_balances import correction_locks
        from ledger_manifest import SQLITE_DATABASE
        from store import entries

        for fixture in sorted(path for path in FIXTURES.iterdir() if path.is_dir()):
            root = self.ledger(fixture.name)
            database = root / SQLITE_DATABASE
            store = connect(root)
            versions, full, stamp = store.snapshot(include_data_version=True)
            documents = {root / path: body for path, body in full.items()}
            rows = entries(documents)
            self.assertIsNone(format3_committed_entry(database, "missing"))
            for row in rows:
                with self.subTest(ledger=fixture.name, entry=row["id"]):
                    current = format3_committed_entry(database, row["id"])
                    self.assertEqual(json.dumps(current), json.dumps(row))
                    tokens, partial, version = store.correction_snapshot(row["id"])
                    self.assertEqual((tokens, version), (versions, stamp))
                    for path in ("data/accounts.json", "data/card-statements.json"):
                        self.assertEqual(partial[path], full[path])
                    subset = {root / path: body for path, body in partial.items()}
                    self.assertEqual(
                        entries(subset),
                        [
                            e
                            for e in rows
                            if e["id"] == row["id"]
                            or any(p["assert"] for p in e["postings"])
                        ],
                    )
                    self.assertEqual(
                        correction_locks(subset, root, current),
                        correction_locks(documents, root, row),
                    )

    def test_saved_payment_and_receipt_projection_replay_once(self):
        from format3_server import finish_drafts

        drafts = Drafts(self.work)
        draft = drafts.create("Fictional queued payment")
        operation, outcome, entry_id = "a" * 32, "b" * 32, "1" * 16
        draft.update(
            state="working",
            receipt_reading={
                "state": "ready",
                "operation_id": operation,
                "entry_id": entry_id,
            },
            audit_pending=[dict(id=outcome, outcome="discarded")],
        )
        drafts.put(draft)
        incarnation = "00000000-0000-4000-8000-000000000001"
        payment = dict(
            kind="draft", outcome="added", incarnation=incarnation, change_number=2
        )
        receipt = dict(kind="correction", entry_id=entry_id, receipt={"choice": "keep"})

        def native(audit, request_hash="key"):
            return dict(
                kind="format3",
                request_hash=request_hash,
                audit=audit,
                result={"entry_id": entry_id, "sources": []},
                change_number=2,
                incarnation=incarnation,
            )

        rows = {
            draft["id"]: [native(payment)],
            operation: [native(receipt)],
            outcome: [native(None, outcome)],
        }
        documents = {
            "data/accounts.json": {"accounts": {}},
            "data/expenses/2026.json": [
                dict(
                    id=entry_id, description="Checked payment", evidence=[], postings=[]
                )
            ],
        }
        store = SimpleNamespace(
            receipts=lambda identity: rows.get(identity, []),
            snapshot=lambda: ({}, documents),
        )
        finish_drafts(store, drafts)
        after = drafts.get(draft["id"])
        self.assertEqual(after["state"], "added")
        self.assertEqual(after["result"]["commit_id"], f"{incarnation}-{2:020}")
        self.assertEqual(after["result"]["description"], "Checked payment")
        self.assertEqual(after["receipt_reading"]["state"], "done")
        self.assertEqual(after["receipt_reading"]["choice"], "keep")
        self.assertEqual(after["audit_pending"], [])
        finish_drafts(store, drafts)
        self.assertEqual(drafts.get(draft["id"]), after)

    def test_the_server_serves_saves_and_checks_without_a_repository(self):
        from app import create_app
        from fastapi.testclient import TestClient

        root = self.ledger("asha")
        tools = self.work / "tools"
        tools.mkdir()
        for name in ("git", "jj"):
            (tools / name).write_text(f"#!/bin/sh\necho {name} >> '{tools}/calls'\n")
            (tools / name).chmod(0o755)
        self.enterContext(
            patch.dict(os.environ, PATH=f"{tools}{os.pathsep}{os.environ['PATH']}")
        )
        settings = self.settings(root, codex=str(self.work / "offline-agent"), dev=True)
        with TestClient(create_app(settings)) as client:
            refresh, check = (
                client.app.state.data_refresh,
                client.app.state.ledger_check,
            )

            def assert_published():
                self.assertTrue(refresh.wait_idle(35))
                self.assertTrue(check.wait_idle(35))
                ready = client.get("/api/data-status").json()["ready"]
                self.assertEqual(ready, revision(root))
                record = check.read()
                expected = (revision(root), "pass") if check.hledger else (None, None)
                self.assertEqual(
                    (record.get("commit"), record.get("outcome")), expected
                )

            assert_published()
            response = client.post("/api/settings/name", json={"name": "River Ledger"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["commit_id"], revision(root))
            self.assertEqual(client.get("/api/settings").json()["name"], "River Ledger")
            draft = client.post("/api/drafts", json={"text": "Fictional purchase"})
            self.assertEqual(draft.status_code, 201, draft.text)
            path = f"/api/drafts/{draft.json()['id']}"
            self.assertEqual(client.post(path + "/bill", json={}).status_code, 409)
            self.assertEqual(client.get(path).json()["state"], "editing")
            for page in ("/api/review/weekly", "/api/statements"):
                self.assertEqual(client.get(page).status_code, 200, page)
            assert_published()
        with pinned_export(root) as view:
            row = records(view)[-1]
        self.assertEqual(
            (row["incarnation"], row["change_number"]), sqlite_identity(root)[1:]
        )
        self.assertNotIn("change_id", row)
        self.assertFalse((tools / "calls").exists(), "The server ran git or jj")

    def test_time_limit_save_checks_expiry_when_it_applies(self):
        from ledger_writer import Session
        from retention_service import Retention

        root = self.ledger("empty")
        before = revision(root)
        clock = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
        drafts = Drafts(root, clock=lambda: clock - timedelta(hours=12, seconds=-1))
        draft = drafts.create("Fictional saved work")
        service = Retention(self.settings(root), drafts, lambda: clock)
        planned = Session._plan

        def plan_then_wait(*args):
            nonlocal clock
            result = planned(*args)
            # The saved work expires between planning and the write.
            clock += timedelta(seconds=2)
            return result

        limits = dict(delete_days=1, trash_days=7, saved_hours=12)
        with (
            patch.object(Session, "_plan", plan_then_wait),
            self.assertRaisesRegex(ValueError, "Confirm the items affected"),
        ):
            service.operate("a" * 32, dict(action="settings", limits=limits))
        self.assertEqual(revision(root), before)
        self.assertEqual(drafts.get(draft["id"]), draft)


if __name__ == "__main__":
    mode, point, folder, *args = sys.argv[1:]
    root = Path(folder)
    store = connect(root, callbacks=Compatibility(point))
    if mode == "rebuild":
        store.publish(Path(args[0]), rebuild_generation=revision(root))
    else:
        getattr(store, mode)(root / point)
