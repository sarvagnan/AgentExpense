"""The save seam on format 3, and the oracle comparing one request sequence on both formats.

Every test activates its own disposable ledger, so the module runs the same in both test modes."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
import gzip
from importlib.util import find_spec
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from support import Fixture, entry, ledger_files, posting
from app import create_app
from audit import stamp
from ledger_lock import lock_progress
from ledger_writer import (
    ACTIONS,
    LedgerWriter,
    activation_gate,
    revision,
)
from store import FrozenFile, dump, read_json

# Every test here activates a format 3 ledger, which needs the optional Rust core.
needs_core = unittest.skipUnless(
    find_spec("agentexpense_core"), "optional core wheel unavailable"
)


class WriterFixture(Fixture):
    def activate_any(self):
        """Activate this test's ledger in either test mode; later checkpoints seed through the writer."""
        if self.format3_files is not None:
            return
        from format3_activation import activate

        if self.jj("diff", "--summary"):
            self.checkpoint("Fixture setup before format 3 activation")
        with redirect_stdout(io.StringIO()):
            activate(self.ledger)
        self.format3_files = ledger_files(self.ledger)
        self.format3_leases = ExitStack()
        self.addCleanup(self.format3_leases.close)

    def file_evidence(self, identity, day, name):
        path = f"Bills/{day}/{name}"
        (self.ledger / path).parent.mkdir(parents=True, exist_ok=True)
        (self.ledger / path).write_bytes(f"Fictional receipt {identity}\n".encode())
        rows = (
            read_json(self.ledger / "data/expenses/2026.json")
            if self.format3_files is None
            else []
        )
        if self.format3_files is not None:
            self.freeze(0o644)
            rows = read_json(self.view / "data/expenses/2026.json")
        rows.append(
            entry(
                identity,
                day,
                "Fictional cafe",
                [posting("Expenses:Food", "100.00"), posting("Assets:Cash", "-100.00")],
                evidence=[path],
            )
        )
        if self.format3_files is None:
            dump(self.ledger / "data/expenses/2026.json", rows)
        else:  # Raw JSON: after activation the root manifest is the marker, which lists no extensions.
            (self.ledger / "data/expenses/2026.json").write_text(json.dumps(rows))

    def rename(self, session, name, operation, key):
        return session.plan(
            "setup",
            dict(action="change_name", name=name),
            lambda: dict(
                versions=session.versions("ledger"),
                documents=session.documents("ledger.json"),
                setup=dict(change_id="", canonical_manifest=True),
            ),
            lambda: dict(
                time=stamp(),
                actor="user",
                operation_id=operation,
                audit_id=secrets.token_hex(16),
            ),
            key=key,
        )


@needs_core
class LedgerWriterTests(WriterFixture):
    def foreign_sql(self, sql, query=""):
        # Run foreign SQLite edits in this subprocess to keep CPython and native file locks separate.
        script = """import json, sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    db.executescript(sys.argv[2])
    print(json.dumps(db.execute(sys.argv[3]).fetchall() if sys.argv[3] else None))
"""
        output = subprocess.check_output(
            [
                sys.executable,
                "-I",
                "-c",
                script,
                str(self.ledger / "ledger.sqlite3"),
                sql,
                query,
            ],
            text=True,
        )
        return json.loads(output)

    def replay_document(self, store, before, path, body, operation, *, evidence=()):
        plan = dict(
            versions={"ledger": before[0]["ledger"]},
            documents={path: body},
            text_files={},
            audit=[],
            message="Write fixture",
            evidence=evidence,
            actor="user",
            time=stamp(),
            receipt=dict(operation_id=operation, request_hash=operation, result={}),
        )
        return store.replay_plan(json.dumps(plan))

    def test_scoped_snapshots_refuse_to_mix_revisions(self):
        from agentexpense_core import WriteConflict

        self.activate_any()
        with LedgerWriter(self.ledger).session() as session:
            versions, documents = session.snapshot("ledger.json")
            self.assertEqual(list(documents), ["ledger.json"])
            self.assertEqual(session.store.snapshot([]), [versions, {}])
            self.rename(session, "River Ledger", secrets.token_hex(16), "key")()
            with self.assertRaises(WriteConflict):
                session.snapshot("data/accounts.json")

    def test_scoped_snapshots_refuse_to_mix_physical_snapshots(self):
        from agentexpense_core import WriteConflict

        dump(self.ledger / "data/recurring-settings.json", {"never-automatic": []})
        self.activate_any()
        with LedgerWriter(self.ledger).session() as session:
            versions, _ = session.snapshot("ledger.json")
            self.foreign_sql(
                "INSERT INTO never_automatic(prefix) VALUES ('Fictional:')"
            )
            with self.assertRaises(WriteConflict):
                session.snapshot("data/recurring-settings.json")
            self.assertEqual(session.store.snapshot([])[0], versions)

    def test_save_refuses_a_same_revision_edit_after_planning(self):
        from agentexpense_core import WriteConflict

        self.activate_any()
        with LedgerWriter(self.ledger).session() as session:
            operation = secrets.token_hex(16)
            save = self.rename(session, "River Ledger", operation, "key")
            before = session.store.snapshot([])[0]
            self.foreign_sql(
                "UPDATE ledger_settings SET body=json_set(body,'$.name','Fictional outside edit')"
            )
            with self.assertRaises(WriteConflict):
                save()
            versions, documents = session.store.snapshot(["ledger.json"])
            self.assertEqual(versions, before)
            self.assertEqual(documents["ledger.json"]["name"], "Fictional outside edit")
            self.assertEqual(session.store.receipts(operation), [])

    def test_rename_still_checks_manifest(self):
        self.activate_any()
        with LedgerWriter(self.ledger).session() as session:
            store = session.store
            store.validate()
            before = store.snapshot()
            operation = secrets.token_hex(16)
            with self.assertRaisesRegex(ValueError, "Expected a nonempty name"):
                self.replay_document(
                    store,
                    before,
                    "ledger.json",
                    dict(before[1]["ledger.json"], name=" "),
                    operation,
                )
            self.assertEqual(store.snapshot(), before)
            self.assertEqual(store.receipts(operation), [])

    def test_warm_write_rechecks_entry_models_and_their_extension_definitions(self):
        self.file_evidence("0000000000000a01", "2026-10-29", "first.txt")
        path, definition_path = "data/expenses/2026.json", "extensions/marker.json"
        field = {
            "type": "text",
            "filled-by": "person",
            "description": "Fictional marker",
            "journal-tag": "fixture-marker",
        }
        definition = dict(
            name="marker", description="Fictional marker", fields={"value": field}
        )
        (self.ledger / definition_path).parent.mkdir()
        (self.ledger / definition_path).write_text(json.dumps(definition))
        manifest, rows = (
            read_json(self.ledger / name) for name in ("ledger.json", path)
        )
        manifest["extensions"]["marker"] = {"ask": False}
        rows[0]["extensions"]["marker"] = {"value": "Fictional"}
        dump(self.ledger / "ledger.json", manifest)
        dump(self.ledger / path, rows)
        self.activate_any()
        with LedgerWriter(self.ledger).session() as session:
            store = session.store
            store.validate()
            before = store.snapshot()
            invalid_entry = dict(
                before[1][path][0], postings=[posting("Assets:Cash", "-10.00")]
            )
            for document, body, message in (
                (path, [invalid_entry], "postings do not balance"),
                (
                    path,
                    [dict(before[1][path][0], description="7" * 400_001)],
                    "decimal exponent range",
                ),
                (
                    "ledger.json",
                    dict(before[1]["ledger.json"], extensions={}),
                    "extensions.*fuel",
                ),
                (
                    definition_path,
                    dict(definition, fields={"value": dict(field, type="decimal")}),
                    "extensions.*marker.*value",
                ),
            ):
                operation = secrets.token_hex(16)
                with (
                    self.subTest(document=document),
                    self.assertRaisesRegex(ValueError, message),
                ):
                    self.replay_document(store, before, document, body, operation)
                self.assertEqual(store.snapshot(), before)
                self.assertEqual(store.receipts(operation), [])

    def test_warm_add_checks_unchanged_evidence_again(self):
        self.file_evidence("0000000000000a01", "2026-10-29", "first.txt")
        self.activate_any()
        with LedgerWriter(self.ledger).session() as session:
            store = session.store
            store.validate()
            before = store.snapshot()
            path = "data/expenses/2026.json"
            old = before[1][path][0]
            second = dict(
                old, id="0000000000000a02", description="Fictional second expense"
            )
            self.replay_document(
                store, before, path, [old, second], secrets.token_hex(16)
            )
            before = store.snapshot()
            new = dict(old, id="0000000000000a03", evidence=[])
            receipt = self.ledger / old["evidence"][0]
            moved = receipt.with_suffix(".moved")
            receipt.rename(moved)
            for message in ("missing or invalid evidence path", "symbolic link"):
                operation = secrets.token_hex(16)
                with (
                    self.subTest(message=message),
                    self.assertRaisesRegex(ValueError, message),
                ):
                    self.replay_document(
                        store, before, path, [old, second, new], operation
                    )
                self.assertEqual(store.snapshot(), before)
                self.assertEqual(store.receipts(operation), [])
                if not receipt.is_symlink():
                    receipt.symlink_to(moved.name)

    def test_other_connection_write_drops_warm_cache(self):
        self.activate_any()
        with LedgerWriter(self.ledger).session() as session:
            session.store.validate()
            before = session.store.snapshot()
            self.foreign_sql(
                "UPDATE ledger_settings SET body=json_set(body,'$.name','Other snapshot')"
            )
            self.assertEqual(
                session.store.snapshot(["ledger.json"])[1]["ledger.json"]["name"],
                "Other snapshot",
            )
            self.replay_document(
                session.store,
                before,
                "ledger.json",
                before[1]["ledger.json"],
                secrets.token_hex(16),
            )
            self.assertEqual(
                session.store.snapshot()[1]["ledger.json"]["name"],
                before[1]["ledger.json"]["name"],
            )

    def test_off_scope_trigger_refuses_write_and_reopen(self):
        from format3_store import connect

        dump(self.ledger / "data/recurring-settings.json", {"never-automatic": []})
        self.activate_any()
        with LedgerWriter(self.ledger).session() as session:
            before = session.store.snapshot()
            self.foreign_sql("""CREATE TRIGGER alter_settings AFTER UPDATE ON ledger_settings BEGIN
                                INSERT INTO never_automatic(prefix) VALUES ('Fictional:'); END""")
            operation = secrets.token_hex(16)
            with self.assertRaisesRegex(
                ValueError, 'trigger "alter_settings".*Restore a known-good'
            ):
                self.rename(session, "River Ledger", operation, operation)()
            with self.assertRaisesRegex(
                ValueError, 'trigger "alter_settings".*Restore a known-good'
            ):
                connect(self.ledger)
            self.assertEqual(session.store.snapshot(), before)
            self.assertEqual(session.store.receipts(operation), [])
            self.assertEqual(
                self.foreign_sql("", "SELECT prefix FROM never_automatic"), []
            )

    def test_sqlite_statistics_allow_write_on_open_handle(self):
        self.activate_any()
        with LedgerWriter(self.ledger).session() as session:
            session.store.validate()
            stats = self.foreign_sql(
                "ANALYZE", "SELECT name FROM sqlite_schema WHERE name='sqlite_stat1'"
            )
            self.assertEqual(stats, [["sqlite_stat1"]])
            self.rename(session, "River Ledger", secrets.token_hex(16), "key")()
            self.assertEqual(
                session.store.snapshot(["ledger.json"])[1]["ledger.json"]["name"],
                "River Ledger",
            )

    def prepare_evidence_copy(self, callbacks):
        from format3_store import connect

        self.activate_any()
        upload, target = "drafts/fictional.txt", "Bills/2026-12-01/fictional.txt"
        (self.ledger / upload).write_text("Fictional evidence")
        store = connect(self.ledger, callbacks=callbacks)
        before, operation = store.snapshot(), secrets.token_hex(16)
        path = "data/expenses/2026.json"
        row = entry(
            secrets.token_hex(8),
            "2026-12-01",
            "Fictional cafe",
            [posting("Expenses:Food", "100.00"), posting("Assets:Cash", "-100.00")],
            evidence=[target],
        )

        def apply():
            return self.replay_document(
                store,
                before,
                path,
                [*before[1][path], row],
                operation,
                evidence=[dict(action="copy", upload=upload, target=target)],
            )

        return store, before, operation, self.ledger / target, apply

    def test_late_evidence_collision_preserves_file_and_cancels_intent(self):
        from format3_store import Compatibility, connect

        class OccupyDestination(Compatibility):
            def fault(self, point):
                if point == "evidence_staged":
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_text("Unrelated file")

        store, before, operation, destination, apply = self.prepare_evidence_copy(
            OccupyDestination()
        )
        with self.assertRaisesRegex(
            ValueError, "destination (already exists|is occupied)"
        ):
            apply()
        self.assertEqual(store.snapshot(), before)
        self.assertEqual(store.receipts(operation), [])
        self.assertEqual(
            self.foreign_sql("", "SELECT state FROM evidence_operations"),
            [["cancelled"]],
        )
        self.assertFalse(
            (self.ledger / f"drafts/format3-evidence/{operation}-0").exists()
        )
        del store, apply
        connect(self.ledger).recover_evidence()
        self.assertEqual(destination.read_text(), "Unrelated file")

    def test_replay_by_intake_key_and_refusal_of_another_request(self):
        self.activate_any()
        writer, operation = LedgerWriter(self.ledger), secrets.token_hex(16)
        with writer.session() as session:
            self.assertIsNone(session.prior(operation, "first key"))
            saved = self.rename(session, "River Ledger", operation, "first key")()
        self.assertEqual(saved["commit_id"], revision(self.ledger))
        with writer.session() as session:
            self.assertEqual(session.prior(operation, "first key"), saved)
            with self.assertRaisesRegex(ValueError, "used for a different action"):
                session.prior(operation, "another key")
            # The native recheck refuses the same operation with another key, with nothing written.
            with self.assertRaisesRegex(ValueError, "different request"):
                self.rename(session, "Other Ledger", operation, "another key")()
        self.assertEqual(read_json(self.view / "ledger.json")["name"], "River Ledger")

    def test_imported_receipts_match_in_python_and_never_block_a_native_write(self):
        self.activate_any()
        # Seed the imported receipts with a foreign subprocess even before opening the writer.
        operation = "a" * 32
        self.foreign_sql(f"""INSERT INTO operation_receipts VALUES ('rule','{operation}',NULL,NULL,'{{"kept":true}}');
            INSERT INTO operation_receipts VALUES ('retention','{operation}',NULL,'body digest','{{"limits":{{}}}}');""")
        writer = LedgerWriter(self.ledger)
        with writer.session() as session:
            self.assertEqual(session.prior("a" * 32, "body digest"), {"limits": {}})
            with self.assertRaisesRegex(ValueError, "used for a different action"):
                session.prior("a" * 32, "another digest")
            # Two imported kinds and a null hash: Rust rechecks native rows only.
            saved = self.rename(session, "River Ledger", "a" * 32, "native key")()
        with writer.session() as session:
            kinds = sorted(row["kind"] for row in session.store.receipts("a" * 32))
            self.assertEqual(kinds, ["format3", "retention", "rule"])
            self.assertEqual(session.saved("a" * 32, "native key"), saved)

    def test_an_error_after_the_commit_finds_the_receipt(self):
        self.activate_any()
        from format3_store import Compatibility

        def fault(point):
            if point == "committed":
                raise RuntimeError("Injected failure after the commit")

        with (
            patch.object(Compatibility, "fault", staticmethod(fault), create=True),
            LedgerWriter(self.ledger).session() as session,
        ):
            saved = self.rename(session, "River Ledger", secrets.token_hex(16), "key")()
        self.assertEqual(saved["commit_id"], revision(self.ledger))
        self.assertEqual(read_json(self.view / "ledger.json")["name"], "River Ledger")

    def test_a_write_waits_for_an_export_holding_the_evidence_guard_without_the_gil(
        self,
    ):
        self.file_evidence("0000000000000a01", "2026-10-29", "first.txt")
        self.activate_any()
        from format3_store import Compatibility, connect

        holding, release = threading.Event(), threading.Event()

        class Holding(Compatibility):
            @staticmethod
            def file_sha256(path):
                if not holding.is_set():
                    holding.set()
                    release.wait(20)
                return Compatibility.file_sha256(path)

        output = self.base / "held-exports"
        output.mkdir()

        def export():
            store = connect(self.ledger, callbacks=Holding())
            try:
                store.publish(output)
            finally:
                del store  # The handle belongs to this thread.

        exporter = threading.Thread(target=export)
        exporter.start()
        self.assertTrue(holding.wait(20))
        # The timer needs the GIL while this thread's write waits for the guard inside Rust.
        threading.Timer(0.4, release.set).start()
        self.file_evidence("0000000000000a02", "2026-10-30", "second.txt")
        started = time.monotonic()
        stages = []
        with lock_progress.set(stages.append):
            self.checkpoint("File a copy while an export holds the evidence guard")
        waited = time.monotonic() - started
        exporter.join(20)
        self.assertEqual(stages, ["Waiting for the ledger", "Writing"])
        self.assertGreater(waited, 0.3)
        self.assertLess(waited, 9)
        self.assertTrue((self.view / "Bills/2026-10-30/second.txt").is_file())

    def test_frozen_files_refuse_also_through_a_link_and_exports_pass(self):
        self.activate_any()
        self.freeze(0o644)  # The guard refuses before any file access.
        (self.ledger / "extensions").mkdir(exist_ok=True)
        (self.ledger / "extensions/fictional.json").write_text("{}")
        (self.ledger / "Bills/alias.json").symlink_to(
            self.ledger / "data/accounts.json"
        )
        for path in (
            "ledger.json",
            "data/accounts.json",
            "extensions/fictional.json",
            "Bills/alias.json",
        ):
            with self.subTest(path=path), self.assertRaises(FrozenFile):
                read_json(self.ledger / path)
        from audit import records

        with self.assertRaises(FrozenFile):
            records(self.ledger)
        (self.ledger / "Bills/plain.json").write_text('{"fictional": true}')
        (self.ledger / "drafts").mkdir(exist_ok=True)
        (self.ledger / "drafts/note.json").write_text('{"fictional": true}')
        for path in ("Bills/plain.json", "drafts/note.json"):
            self.assertEqual(read_json(self.ledger / path), {"fictional": True})
        self.assertEqual(
            read_json(self.view / "data/accounts.json")["commodities"], ["INR", "USD"]
        )
        self.assertEqual(records(self.view), [])

    def test_a_failing_post_commit_step_never_refuses_and_a_replay_keeps_its_own_commit(
        self,
    ):
        self.activate_any()
        seen = []

        def failing(result, current):
            seen.append(current)
            raise RuntimeError("Injected post-commit failure")

        writer, first = (
            LedgerWriter(self.ledger, post_commit=(failing,)),
            secrets.token_hex(16),
        )
        with writer.session() as session, self.assertLogs("ledger_writer", "ERROR"):
            saved = self.rename(session, "River Ledger", first, "first key")()
        with writer.session() as session, self.assertLogs("ledger_writer", "ERROR"):
            later = self.rename(
                session, "Willow Ledger", secrets.token_hex(16), "second key"
            )()
        with writer.session() as session, self.assertLogs("ledger_writer", "ERROR"):
            replayed = self.rename(session, "River Ledger", first, "first key")()
        self.assertEqual(replayed, saved)
        self.assertNotEqual(saved["commit_id"], later["commit_id"])
        self.assertEqual(
            seen, [saved["commit_id"], later["commit_id"], later["commit_id"]]
        )
        self.assertEqual(read_json(self.view / "ledger.json")["name"], "Willow Ledger")

    def test_the_add_hint_reads_the_committed_store(self):
        self.activate_any()
        with self.client(worker=False) as client:
            response = client.post(
                "/api/add/interpret", json={"text": "Fictional lunch 120 cash"}
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["kind"], "expense")

    def test_a_same_name_rename_saves_nothing(self):
        self.activate_any()
        with self.client(worker=False) as client:
            first = client.post(
                "/api/settings/name", json={"name": "River Ledger"}
            ).json()
            again = client.post("/api/settings/name", json={"name": "  River Ledger "})
            self.assertEqual(again.status_code, 200, again.text)
            self.assertEqual(
                (again.json()["name"], again.json()["commit_id"]),
                ("River Ledger", first["commit_id"]),
            )
            self.assertEqual(revision(self.ledger), first["commit_id"])
            self.assertTrue(client.app.state.data_refresh.wait_idle(60))

    def test_the_queue_review_read_keeps_its_revision_through_a_save_and_prune(self):
        self.activate_any()
        import review_followup
        from format3_store import pinned_export

        original = review_followup.queue

        def during(*args, **kwargs):
            with LedgerWriter(self.ledger).session() as session:
                self.rename(session, "River Ledger", secrets.token_hex(16), "key")()
            with pinned_export(self.ledger):
                pass  # Publishes the new revision and prunes every generation no reader holds.
            return original(*args, **kwargs)

        with (
            self.client(worker=False) as client,
            patch.object(review_followup, "queue", during),
        ):
            response = client.get("/api/drafts?include_review=true")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotEqual(
                response.json()["review"]["revision"], revision(self.ledger)
            )
            self.assertTrue(client.app.state.data_refresh.wait_idle(60))

    def upgrade(self, *options):
        import upgrade_ledger

        output = io.StringIO()
        argv = ["upgrade_ledger", "--root", str(self.ledger), "--to", "3", *options]
        with (
            patch.object(sys, "argv", argv),
            redirect_stdout(io.StringIO()),
            patch("sys.stderr", output),
        ):
            try:
                upgrade_ledger.main()
            except SystemExit as exit:
                return exit.code, output.getvalue()
        return 0, output.getvalue()

    def test_activation_waits_for_every_action_and_finished_setup(self):
        from ledger_manifest import sqlite_identity
        import ledger_writer

        self.assertEqual(ACTIONS, ledger_writer.ALL_ACTIONS)
        with patch.object(ledger_writer, "ACTIONS", ACTIONS - {"ledger-fix"}):
            self.assertEqual(
                activation_gate(),
                ["Format 3 cannot save 1 action yet (ledger-fix)"],
            )
        if self.jj("diff", "--summary"):
            self.checkpoint("Fictional empty ledger")
        code, message = self.upgrade()
        self.assertEqual(code, 1)
        self.assertEqual(
            message,
            "FAIL · Setup is not finished: add an entry or import a statement in the "
            "dashboard first. To try format 3 on a disposable copy, add --disposable\n",
        )
        self.assertIsNone(sqlite_identity(self.ledger))
        self.assertEqual(self.upgrade("--disposable")[0], 0)
        self.assertIsNotNone(sqlite_identity(self.ledger))
        self.format3_files = ledger_files(self.ledger)
        self.format3_leases = ExitStack()
        self.addCleanup(self.format3_leases.close)
        with self.client(worker=False) as client:
            response = client.post("/api/setup/import", json={"sessions": ["a" * 32]})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()["detail"],
            "Statement import during setup is not available on format 3.",
        )

    def test_a_ledger_with_entries_may_activate(self):
        cafe = entry(
            "0000000000000a01",
            "2026-10-29",
            "Fictional cafe",
            [posting("Expenses:Food", "1.00"), posting("Assets:Cash", "-1.00")],
        )
        dump(self.ledger / "data/expenses/2026.json", [cafe])
        self.assertEqual(activation_gate(self.ledger), [])

    def test_dashboard_inputs_share_a_snapshot_during_another_commit(self):
        from format3_store import Compatibility, connect
        from outcomes import draft_event

        self.activate_any()
        entered, release = threading.Event(), threading.Event()

        class PauseAfterDocuments(Compatibility):
            def fault(self, point):
                if point == "dashboard_documents":
                    entered.set()
                    if not release.wait(30):
                        raise TimeoutError("Fictional commit did not finish")

        output = self.base / "staged"
        output.mkdir()
        older = revision(self.ledger)
        with ThreadPoolExecutor(max_workers=1) as pool:
            staged = pool.submit(
                lambda: connect(
                    self.ledger, callbacks=PauseAfterDocuments()
                ).dashboard_inputs(output)
            )
            try:
                self.assertTrue(entered.wait(30))
                with LedgerWriter(self.ledger).session() as session:
                    versions, documents = session.store.snapshot()
                    operation, now = secrets.token_hex(16), stamp()
                    new = entry(
                        "0000000000000a01",
                        "2026-10-29",
                        "Fictional cafe",
                        [
                            posting("Expenses:Food", "100.00"),
                            posting("Assets:Cash", "-100.00"),
                        ],
                    )
                    audit = draft_event(
                        dict(
                            id=operation,
                            text="Fictional cafe",
                            saved_at=now,
                            client_time=now,
                            client_zone="UTC",
                            files=[],
                            questions=[],
                            runs=[],
                            check_errors=[],
                        ),
                        "added",
                        dict(entry_id=new["id"]),
                    )
                    plan = dict(
                        versions={"ledger": versions["ledger"]},
                        documents={
                            "ledger.json": dict(
                                documents["ledger.json"], name="River Ledger"
                            ),
                            "data/expenses/2026.json": [new],
                        },
                        text_files={},
                        audit=[audit],
                        message="Write fixture",
                        evidence=[],
                        actor="user",
                        time=now,
                        receipt=dict(
                            operation_id=operation, request_hash=operation, result={}
                        ),
                    )
                    session.store.replay_plan(json.dumps(plan))
            finally:
                release.set()
            self.assertEqual(staged.result(timeout=30), older)
        self.assertNotEqual(revision(self.ledger), older)
        self.assertEqual(read_json(output / "ledger.json")["name"], "Offline fixture")
        self.assertEqual(read_json(output / "data/expenses/2026.json"), [])
        self.assertFalse(
            any(
                audit["id"] in file.read_text()
                for file in (output / "data/additions").glob("*.jsonl")
            )
        )
        self.assertEqual(
            self.foreign_sql(
                "", f"SELECT count(*) FROM audit_events WHERE id='{audit['id']}'"
            ),
            [[1]],
        )

    def test_dashboard_inputs_match_export_and_keep_the_pinned_builtin(self):
        from data_refresh import DataRefresh
        from format3_store import pinned_export

        self.activate_any()
        refresh = DataRefresh(self.settings)
        with LedgerWriter(self.ledger).session() as session:
            saved = self.rename(session, "River Ledger", secrets.token_hex(16), "key")()
        staged = refresh.snapshot()
        self.assertEqual(staged["revision"], saved["commit_id"])
        builtin = self.application / "extensions/fuel.json"
        with pinned_export(self.ledger, staged["revision"]) as export:
            inputs = set(export.glob("data/*.json")) | {
                file
                for folder in (
                    "data/expenses",
                    "data/prices",
                    "data/additions",
                    "extensions",
                )
                for file in (export / folder).rglob("*")
                if file.is_file()
            }
            expected = {
                file.relative_to(export).as_posix(): file
                for file in inputs
                if file != export / "data/prices/fund-sources.json"
            }
            expected["ledger.json"] = export / "ledger.json"
            expected["@extensions/fuel.json"] = builtin
            self.assertEqual(set(staged["inputs"]), set(expected))
            for name, file in expected.items():
                actual = staged["source"] / name
                read = read_json if file.suffix == ".json" else Path.read_bytes
                self.assertEqual(read(actual), read(file), name)
        published = staged["work"] / "app/data/dashboard.json"
        refresh.build(staged)
        before = read_json(published)["meta"]["extensions"]
        self.assertEqual(before[0]["description"], read_json(builtin)["description"])
        builtin.write_text(
            json.dumps(
                dict(read_json(builtin), description="Fictional later definition")
            )
        )
        refresh.build(staged)
        self.assertEqual(read_json(published)["meta"]["extensions"], before)

    def stage_dashboard_rename(self):
        from data_refresh import DataRefresh

        self.activate_any()
        refresh = DataRefresh(self.settings)
        first = refresh.snapshot()
        refresh.build(first)
        refresh.generation, refresh.inputs, refresh.provenance = (
            first["id"],
            first["inputs"],
            first["provenance"],
        )
        with LedgerWriter(self.ledger).session() as session:
            self.rename(session, "River Ledger", secrets.token_hex(16), "key")()
        rename = refresh.snapshot()
        self.assertTrue(rename["rename_only"])
        self.assertEqual(rename["builders"], [])
        return refresh, first, rename

    def test_name_only_dashboard_build_matches_full_build(self):
        clock = self.base / "freeze.cjs"
        clock.write_text("""
const Clock = Date;
global.Date = class extends Clock {
  constructor(...args) { super(...(args.length ? args : ['2026-12-01T12:00:00Z'])); }
};
""")
        with patch.dict(
            os.environ,
            {"NODE_OPTIONS": f"--require={clock}", "DASHBOARD_TODAY": "2026-12-01"},
        ):
            refresh, first, _ = self.stage_dashboard_rename()
            (first["work"] / "public/data/add-patterns.json.gz").write_bytes(
                gzip.compress(b"{}")
            )
            rename = refresh.snapshot()
            self.assertTrue(rename["rename_only"])
            with patch("data_refresh.subprocess.run", wraps=subprocess.run) as calls:
                refresh.build(rename)
            node_calls = [
                call
                for call in calls.call_args_list
                if call.args[0][:2]
                == ["node", "review-dashboard/scripts/build-data.mjs"]
            ]
            self.assertEqual(
                len(node_calls),
                1,
                "Rename build should pass whole validation without a full retry",
            )
            full = refresh.snapshot(force=True)
            self.assertFalse(full["rename_only"])
            refresh.build(full)

            def payloads(candidate):
                work = candidate["work"]
                return {
                    file.relative_to(work): file.read_bytes()
                    for folder in ("app/data", "public/data")
                    for file in (work / folder).iterdir()
                    if not file.name.startswith(".")
                }

            expected = payloads(full)
            self.assertEqual(payloads(rename), expected)

            (rename["work"] / "app/data/add-patterns.json").write_text("{}\n")
            with (
                self.assertLogs("data_refresh", level="WARNING") as log,
                patch("data_refresh.subprocess.run", wraps=subprocess.run) as calls,
            ):
                refresh.build(rename)
            self.assertIn(
                "Add patterns match the selected expense store", "\n".join(log.output)
            )
            node_calls = [
                call
                for call in calls.call_args_list
                if call.args[0][:2]
                == ["node", "review-dashboard/scripts/build-data.mjs"]
            ]
            self.assertEqual(
                len(node_calls),
                2,
                "Whole validation should force a rebuild of invalid reused data",
            )
            self.assertEqual(payloads(rename), expected)

    def test_name_only_dashboard_rebuilds_after_plain_fuel_log_is_replaced(self):
        dump(
            self.ledger / "data/fuel-log.json",
            {
                "meta": {},
                "entries": [
                    dict(
                        id="reading",
                        date="2026-12-01",
                        ledgerStatus="Unlinked",
                        litres=1,
                        tripKm=10,
                        cost=100,
                        currency="INR",
                    ),
                ],
            },
        )
        refresh, first, _ = self.stage_dashboard_rename()
        fuel = "app/data/fuel-log.json"
        published = first["work"] / fuel
        original = published.read_bytes()
        expected = json.loads(original)
        self.assertEqual(len(expected["entries"]), 1)
        dump(published, {"meta": {}, "entries": []})
        rename = refresh.snapshot()
        self.assertFalse(rename["rename_only"])
        self.assertEqual(len(rename["builders"]), 4)
        refresh.build(rename)
        self.assertEqual(read_json(rename["work"] / fuel), expected)
        published.write_bytes(original)
        baseline = first["work"] / "rename-inputs.json"
        metadata = read_json(baseline)
        del metadata["outputs"]
        dump(baseline, metadata)
        self.assertFalse(refresh.snapshot()["rename_only"])

    def test_publication_installs_only_the_newest_request(self):
        """Preparation of save A is held while B saves or Retry runs; A then finishes or fails."""
        self.activate_any()
        with self.client(worker=False) as client:
            refresh = client.app.state.data_refresh
            self.assertTrue(refresh.wait_idle(60))
            original = refresh.snapshot
            for outcome in ("finishes", "fails", "retry", "fails-retry"):
                with self.subTest(outcome=outcome):
                    entered, release, calls = threading.Event(), threading.Event(), []

                    def held(**options):
                        calls.append(options)
                        if len(calls) > 1:
                            return original(**options)
                        candidate = original(**options)
                        entered.set()
                        release.wait(30)
                        if outcome.startswith("fails"):
                            raise OSError("Fictional preparation failure")
                        return candidate

                    refresh.error = "Earlier fictional failure"
                    with patch.object(refresh, "snapshot", held):
                        older = client.post(
                            "/api/settings/name", json={"name": f"Older {outcome}"}
                        ).json()
                        self.assertTrue(entered.wait(30))
                        # The reply while preparation is held: saved, with data on its way.
                        self.assertEqual(
                            (older["data_stale"], older["data_pending"]), (True, True)
                        )
                        if outcome.endswith("retry"):
                            self.assertEqual(
                                client.post("/api/data-refresh").status_code, 200
                            )
                            newest = older["commit_id"]
                        else:
                            newest = client.post(
                                "/api/settings/name", json={"name": f"Newer {outcome}"}
                            ).json()["commit_id"]
                        release.set()
                        self.assertTrue(refresh.wait_idle(60))
                    status = refresh.status()
                    self.assertEqual(
                        (
                            status["ready"],
                            status["refresh_error"],
                            status["data_stale"],
                        ),
                        (newest, None, False),
                    )
                    self.assertEqual(len(calls), 2)
                    if outcome.endswith("retry"):
                        self.assertEqual(refresh.satisfied_force, refresh.force_version)

    def test_teardown_right_after_a_save_stops_the_preparer_and_builder(self):
        """What close() guarantees; unused folders stay for the 10-minute prune, as in format 2."""
        self.activate_any()
        with self.client(worker=False) as client:
            refresh = client.app.state.data_refresh
            self.assertEqual(
                client.post(
                    "/api/settings/name", json={"name": "River Ledger"}
                ).status_code,
                200,
            )
            preparer = refresh.preparer
        self.assertTrue(refresh.closed)
        self.assertIsNone(refresh.preparer)
        self.assertFalse(preparer is not None and preparer.is_alive())
        self.assertFalse(refresh.thread is not None and refresh.thread.is_alive())
        self.assertFalse(refresh.running)


@needs_core
class Format3OracleTests(WriterFixture):
    """One request sequence on a format 2 ledger and on its activated twin: the same public results,
    documents, audit rows, save messages and Queue after a restart, apart from these representations."""

    # IDs, clock times, the jj or store revision and data publication state. Format 3 lists hand-change
    # history diagnostics from its activation cutover, so the Queue comparison leaves those items out.
    REPRESENTATION = {
        "id",
        "time",
        "audit_id",
        "change_id",
        "commit",
        "commit_id",
        "incarnation",
        "change_number",
        "operation_id",
        "revision",
        "data_stale",
        "data_pending",
        "refresh_error",
    }
    maxDiff = None
    HEX = re.compile(r"\b[0-9a-f]{32}\b")

    def strip(self, value):
        if isinstance(value, dict):
            return {
                key: self.strip(item)
                for key, item in value.items()
                if key not in self.REPRESENTATION
            }
        if isinstance(value, list):
            return [self.strip(item) for item in value]
        return self.HEX.sub("<operation>", value) if isinstance(value, str) else value

    def run_format(self, root, requests):
        settings = replace(
            self.settings,
            ledger=root,
            dashboard_data=root.parent / f"{root.name}-dashboard",
            state_dir=root.parent / f"{root.name}-state",
        )
        settings.dashboard_data.mkdir()
        with TestClient(create_app(settings, start_worker=False)) as client:
            responses = [
                [response.status_code, response.json()]
                for response in (
                    client.post(path, json=body) for path, body in requests
                )
            ]
        with TestClient(
            create_app(settings, start_worker=False)
        ) as client:  # Queue state after a restart
            after = {
                path: client.get(path).json()
                for path in (
                    "/api/drafts?include_review=true",
                    "/api/settings",
                    "/api/settings/retention",
                )
            }
        review = after["/api/drafts?include_review=true"]["review"]
        history = [
            item for item in review["items"] if item["kind"] == "history-diagnostic"
        ]
        review.update(
            items=[item for item in review["items"] if item not in history],
            needs_you=review["needs_you"] - len(history),
        )
        return self.strip(responses), self.strip(after)

    def effects(self, files, messages, baseline):
        documents = {
            path: data
            for path, data in files.items()
            if path == "ledger.json"
            or path.startswith("data/")
            and not path.startswith("data/additions/")
        }
        audit = [
            self.strip(json.loads(line))
            for path, data in sorted(files.items())
            if path.startswith("data/additions/")
            for line in data.decode().splitlines()
        ][baseline:]
        return (
            documents,
            audit,
            [self.HEX.sub("<operation>", message) for message in messages],
        )

    def test_rename_and_time_limits_match_on_both_formats(self):
        twin = self.base / "format3-twin"
        if self.jj("diff", "--summary"):
            self.checkpoint("Fixture setup before the oracle")
        shutil.copytree(self.ledger, twin, symlinks=True)
        from format3_activation import activate

        with redirect_stdout(io.StringIO()):
            activate(twin)
        operation, limits = (
            secrets.token_hex(16),
            dict(delete_days=30, trash_days=30, saved_hours=168),
        )
        body = dict(
            action="settings",
            limits=limits,
            reason='Fictional "limits"',
            client_time="2026-11-07T10:00:00+05:30",
            client_zone="Asia/Kolkata",
        )
        requests = [
            ("/api/settings/name", {"name": "  River Ledger  "}),
            ("/api/retention/operations/" + operation, body),
            ("/api/retention/operations/" + operation, body),
            (
                "/api/retention/operations/" + operation,
                {**body, "reason": "Another fictional reason"},
            ),
        ]
        audit_before = len(read_json_lines(self.ledger))
        old = self.run_format(self.ledger, requests)
        new = self.run_format(twin, requests)
        self.assertEqual(new, old)
        self.assertEqual([status for status, _ in old[0]], [200, 200, 200, 409])
        log = self.jj(
            "log",
            "-r",
            "main--..main",
            "--no-graph",
            "--reversed",
            "-T",
            'description ++ "\\0"',
        )
        format2 = self.effects(
            ledger_files(self.ledger),
            [m.strip() for m in log.split("\0") if m.strip()],
            audit_before,
        )
        from format3_store import pinned_export

        with pinned_export(twin) as export:
            changes = json.loads((export / "ledger-format3.json").read_bytes())[
                "tables"
            ]["changes"][1:]
            format3 = self.effects(
                ledger_files(export),
                [change["message"].strip() for change in changes],
                audit_before,
            )
        self.assertEqual(format3[0], format2[0])
        self.assertEqual(format3[1], format2[1])
        self.assertEqual(format3[2], format2[2])


def read_json_lines(root):
    return [
        line
        for path in sorted((root / "data/additions").glob("*.jsonl"))
        for line in path.read_text().splitlines()
    ]
