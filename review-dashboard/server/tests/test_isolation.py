from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from isolation import assert_unchanged, forbid_application_store, snapshot


class IsolationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(
            prefix="expense-guard-", dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp")
        )
        self.addCleanup(temporary.cleanup)
        self.application = Path(temporary.name)
        self.ledger = self.application / "ledger"
        self.ledger.mkdir()

    def database(self):
        path = self.ledger / "ledger.sqlite3"
        db = self.enterContext(closing(sqlite3.connect(path, autocommit=True)))
        db.execute("PRAGMA journal_mode=WAL")
        return path, db

    def test_sqlite_changes_are_caught_in_wal_and_database_files(self):
        path, db = self.database()
        db.execute("CREATE TABLE fixture (value TEXT)")
        before = snapshot(self.application)
        db.execute("INSERT INTO fixture VALUES ('test write')")
        with self.assertRaisesRegex(AssertionError, r"ledger/ledger\.sqlite3"):
            assert_unchanged(before, self.application)
        db.close()
        before = snapshot(self.application)
        self.assertEqual(list(self.ledger.iterdir()), [path])
        path.unlink()
        with self.assertRaisesRegex(AssertionError, r"ledger/ledger\.sqlite3"):
            assert_unchanged(before, self.application)

    def test_checked_writer_cannot_target_application_ledger(self):
        import agentexpense_core

        with forbid_application_store(self.application):
            with self.assertRaisesRegex(
                AssertionError, r"protected ledger/ledger\.sqlite3"
            ):
                agentexpense_core.SqliteCandidate(
                    self.ledger / "ledger.sqlite3", self.ledger, self.application, None
                )

    def test_sqlite_accepts_an_audited_revision_advance_but_no_unrecorded_write(self):
        _, db = self.database()
        db.executescript(
            """PRAGMA application_id = 0x41455833;
               CREATE TABLE ledger_state (uuid TEXT, incarnation TEXT, change_number INTEGER);
               CREATE TABLE changes (number INTEGER PRIMARY KEY, incarnation TEXT);
               CREATE TABLE fixture (value TEXT);
               INSERT INTO changes VALUES (1, 'original');
               INSERT INTO ledger_state VALUES ('fixture', 'original', 1);"""
        )
        before = snapshot(self.application)
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert_unchanged(before, self.application)
        db.executescript(
            """BEGIN;
               INSERT INTO fixture VALUES ('server save');
               INSERT INTO changes VALUES (2, 'original');
               UPDATE ledger_state SET change_number = 2;
               COMMIT;"""
        )
        assert_unchanged(before, self.application)
        before = snapshot(self.application)
        db.execute("INSERT INTO fixture VALUES ('test write without a change record')")
        with self.assertRaisesRegex(AssertionError, r"ledger/ledger\.sqlite3"):
            assert_unchanged(before, self.application)

    def test_dashboard_outputs_and_legacy_files_stay_strict(self):
        names = [
            "review-dashboard/app/data/dashboard.json",
            "review-dashboard/public/data/dashboard.json.gz",
            "review-dashboard/dist/index.html",
            "ledger/data/expenses/2026.json",
        ]
        for name in names:
            path = self.application / name
            path.parent.mkdir(parents=True)
            path.write_bytes(b"original\n")
        before = snapshot(self.application)
        (self.application / names[0]).write_bytes(b"changed\n")
        (self.application / names[1]).unlink()
        (self.application / names[2]).unlink()
        (self.application / names[2]).symlink_to("other.html")
        (self.application / names[3]).write_bytes(b"changed\n")
        with self.assertRaises(AssertionError) as error:
            assert_unchanged(before, self.application)
        for name in names:
            self.assertIn(name, str(error.exception))
