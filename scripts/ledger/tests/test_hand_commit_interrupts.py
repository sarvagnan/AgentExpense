"""Interrupted hand/audit writes, their refusal command and committed audit history."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_hand_changes as hand_cases
from test_ledger import entry
from store import dump, read_json
import audit
import audit_changes
import commit


class AuditCommitTests(unittest.TestCase):
    def setUp(self):
        self.fixture = hand_cases.HandChangeTests(
            "test_missing_actor_is_refused_before_a_commit"
        )
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        for name in ("root", "year", "jj", "save", "raw_commit", "set_start"):
            setattr(self, name, getattr(self.fixture, name))

    def test_ctrl_c_restores_the_append_and_keeps_hand_edits(self):
        dump(self.year, [entry(description="Keep the intended hand edit")])
        intended = self.year.read_bytes()
        parent = self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
        with (
            patch.object(commit, "verify", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.save()
        self.assertEqual(self.year.read_bytes(), intended)
        self.assertEqual(audit.records(self.root), [])
        self.assertEqual(
            self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id"), parent
        )
        self.save()

    def test_terminal_declaration_environment_is_ignored(self):
        dump(self.year, [entry(description="Hand change")])
        audit.append(
            self.root,
            audit.event(
                "review",
                line_id="a" * 32,
                verdict="ok",
                note="Fake claim",
                reviewer="Offline",
            ),
        )
        run = subprocess.run(
            [sys.executable, str(Path(commit.__file__))],
            text=True,
            capture_output=True,
            env={
                **os.environ,
                "LEDGER_DIR": str(self.root),
                "EXPENSES_COMMIT_MESSAGE": "Hand commit",
                "EXPENSES_COMMIT_CARRIES_AUDIT": "1",
            },
        )
        self.assertNotEqual(run.returncode, 0, run.stdout)
        self.assertIn("audit log", run.stderr)

    def test_odd_old_commit_warns_without_breaking_json(self):
        self.set_start()
        line = audit.event(
            "review", line_id="a" * 32, verdict="ok", note="Before", reviewer="Offline"
        )
        audit.append(self.root, line)
        self.raw_commit("Original line")
        path = audit.audit_path(self.root, line)
        before = path.read_bytes()
        path.write_text("Broken old JSON\n")
        dump(self.year, [entry(description="Also changed")])
        odd = self.raw_commit("Accidentally malformed old log")
        path.write_bytes(before)
        self.raw_commit("Repair old log")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            audit.main(["--root", str(self.root), "list", "--unreviewed", "--json"])
        self.assertIsInstance(json.loads(out.getvalue()), list)
        self.assertIn(odd, err.getvalue())
        self.assertIn("WARNING", err.getvalue())

    def test_current_format_dry_run_does_not_snapshot_dirty_edits(self):
        from argparse import Namespace
        from upgrade_ledger import upgrade

        dump(self.year, [entry(description="Unsnapshotted edit")])
        before = audit_changes.read_jj(
            self.root, "op", "log", "--limit", "1", "--no-graph", "-T", "id"
        )
        with redirect_stdout(io.StringIO()):
            upgrade(self.root, Namespace(dry_run=True))
        self.assertEqual(
            audit_changes.read_jj(
                self.root, "op", "log", "--limit", "1", "--no-graph", "-T", "id"
            ),
            before,
        )
        self.assertNotIn("auditStart", read_json(self.root / "ledger.json"))

    def test_schema_disallows_fields_from_other_kinds(self):
        from jsonschema import ValidationError

        dump(self.year, [entry(description="Audited")])
        self.save()
        line = audit.records(self.root)[0]
        for key, value in [
            ("outcome", "added"),
            ("verdict", "ok"),
            ("draft_id", "a" * 32),
            ("baseline", {}),
        ]:
            with self.subTest(key=key), self.assertRaises(ValidationError):
                audit.append(self.root, {**line, key: value})
        other = audit.event(
            "review", line_id="a" * 32, verdict="ok", note="Checked", reviewer="Offline"
        )
        with self.assertRaises(ValidationError):
            audit.append(self.root, {**other, "change_id": "k" * 32})

    def test_extension_requires_actor_and_refuses_unrelated_covered_edits(self):
        import test_extensions as extension_cases
        from extension_update import update

        (self.root / "extensions").mkdir()
        (self.root / "extensions/work.json").write_text(
            json.dumps(extension_cases.WORK)
        )
        value = read_json(self.root / "ledger.json")
        value["extensions"] = {"work": {"ask": True}}
        dump(self.root / "ledger.json", value)
        original = self.year.read_bytes()
        with self.assertRaisesRegex(ValueError, "by=user.*by=agent"):
            update(self.root, "work")
        self.assertEqual(self.year.read_bytes(), original)
        dump(
            self.year,
            [entry(description="Unrelated manual edit", extensions={"work": None})],
        )
        with self.assertRaisesRegex(ValueError, "only commits its own changes"):
            update(self.root, "work", actor="agent")
        self.assertEqual(
            read_json(self.year)[0]["description"], "Unrelated manual edit"
        )
