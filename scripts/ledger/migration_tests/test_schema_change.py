"""Take a ledger's database from an older schema to this release's, with invented steps.

The steps live in a temporary folder: a test migration never belongs in `migrations/`."""

from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

APPLICATION = Path(__file__).resolve().parents[3]
sys.path[:0] = [
    str(APPLICATION / path)
    for path in ("scripts", "scripts/ledger", "scripts/fixtures")
]
from format3_store import connect, pinned_export
from ledger_manifest import SQLITE_DATABASE, SQLITE_SCHEMA_VERSION, sqlite_identity
from sqlite_ledger import build
from upgrade_ledger import (
    SCHEMA,
    STEPS,
    drop_triggers,
    pending_steps,
    rebuild,
    schema_version,
    upgrade,
)

OLDER = SQLITE_SCHEMA_VERSION - 1
# The older schema called a change's message its note and ended each one with a mark.
STEP = """
ALTER TABLE changes RENAME COLUMN note TO message;
UPDATE changes SET message = substr(message, 1, length(message) - 4);
"""


def tree(folder):
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file()
    }


class SchemaChange(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = Path(
            cls.enterClassContext(TemporaryDirectory(prefix="agentexpense-schema-"))
        ).resolve()
        cls.current = folder / "ledger"
        shutil.copytree(APPLICATION / "fixtures/ledgers/asha", cls.current)
        build(cls.current)
        with pinned_export(cls.current) as export:
            cls.before = tree(export)
        cls.identity = sqlite_identity(cls.current)

    def setUp(self):
        self.work = Path(
            self.enterContext(TemporaryDirectory(prefix="agentexpense-schema-"))
        ).resolve()
        self.root = self.work / "ledger"
        shutil.copytree(self.current, self.root)
        self.database = self.root / SQLITE_DATABASE
        self.steps = self.work / "steps"
        self.steps.mkdir()
        self.make_older()

    def make_older(self):
        text = SCHEMA.read_text()
        for current, older in (
            (f"schema_version = {SQLITE_SCHEMA_VERSION}", f"schema_version = {OLDER}"),
            (f"user_version = {SQLITE_SCHEMA_VERSION}", f"user_version = {OLDER}"),
            ("kind TEXT NOT NULL, message TEXT", "kind TEXT NOT NULL, note TEXT"),
        ):
            self.assertEqual(text.count(current), 1, current)
            text = text.replace(current, older)
        source, target = self.work / "source.sqlite3", self.work / "older.sqlite3"
        with (
            closing(sqlite3.connect(self.database)) as db,
            closing(sqlite3.connect(source, autocommit=True)) as copy,
        ):
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            db.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
            drop_triggers(copy)
            copy.execute("ALTER TABLE changes RENAME COLUMN message TO note")
            copy.execute("UPDATE changes SET note = note || ' old'")
        rebuild(source, target, text, OLDER)
        target.replace(self.database)

    def step(self, sql, name=f"{SQLITE_SCHEMA_VERSION:04}_message.sql"):
        (self.steps / name).write_text(sql)

    def test_an_older_database_keeps_every_row_and_its_revision(self):
        self.assertEqual(schema_version(self.root), OLDER)
        with self.assertRaisesRegex(ValueError, "run make upgrade-ledger"):
            sqlite_identity(self.root)
        self.step(STEP)
        self.assertEqual(upgrade(self.root, self.steps), OLDER)
        self.assertEqual(sqlite_identity(self.root), self.identity)
        with pinned_export(self.root) as export:
            self.assertEqual(tree(export), self.before)
        self.assertEqual(connect(self.root).change(2)["message"], "Fixture ledger")
        self.assertEqual(self.database.stat().st_mode & 0o777, 0o600)
        # A second run finds nothing to do.
        self.assertEqual(upgrade(self.root, self.steps), SQLITE_SCHEMA_VERSION)

    def test_a_step_that_fails_leaves_the_database_as_it_was(self):
        original = self.database.read_bytes()
        for sql, problem in (
            ("ALTER TABLE changes DROP COLUMN nothing;", "nothing"),
            ("SELECT 1;", "no place for changes.note"),
            (STEP + "UPDATE changes SET actor = NULL;", "NOT NULL"),
            (STEP + "DELETE FROM object_ids;", "integrity"),
        ):
            with self.subTest(problem=problem):
                self.step(sql)
                with self.assertRaisesRegex((ValueError, sqlite3.Error), problem):
                    upgrade(self.root, self.steps)
                self.assertEqual(self.database.read_bytes(), original)
                self.assertEqual(
                    [p.name for p in (self.root / ".format3").glob(".schema-*")], []
                )

    def test_steps_are_numbered_once_and_none_is_missing(self):
        with self.assertRaisesRegex(ValueError, "no step to database schema"):
            upgrade(self.root, self.steps)
        self.step(STEP)
        self.step(STEP, f"{SQLITE_SCHEMA_VERSION:04}_again.sql")
        with self.assertRaisesRegex(ValueError, "Two steps lead"):
            pending_steps(OLDER, self.steps)
        # Every schema after the first released one has its step in this release.
        self.assertEqual(len(pending_steps(3, STEPS)), SQLITE_SCHEMA_VERSION - 3)

    def test_a_ledger_of_json_files_is_told_to_convert_with_the_last_converter(self):
        source = self.work / "older"
        shutil.copytree(APPLICATION / "fixtures/ledgers/asha", source)
        run = subprocess.run(
            [sys.executable, APPLICATION / "scripts/ledger/upgrade_ledger.py"]
            + ["--root", source],
            text=True,
            capture_output=True,
        )
        self.assertEqual(run.returncode, 1)
        self.assertIn("Convert it with AgentExpense 0.3.17 first", run.stderr)


if __name__ == "__main__":
    unittest.main()
