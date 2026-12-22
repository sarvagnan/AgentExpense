"""Disposable tests for the explicit SQLite cutover and its sealed recovery copies."""

from contextlib import closing
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from test_store_parity import APPLICATION, FIXTURES, generate_large, rust_module
from audit import event, line_bytes
from format3_activation import activate, CandidateError, quiesced, switch_back
from format3_review import parent_diff, source as historical_source
from format3_snapshot import publish_snapshot
from format3_store import connect, pinned_export, revision
from ledger_manifest import REVIEW_OBJECTS, read_manifest, sqlite_identity
from settings import Settings
from test_format3_writer import request_for, require_tools


CASE = str(Path(__file__).resolve())


def copy_fixture(name, root):
    shutil.copytree(
        FIXTURES / name,
        root,
        ignore=shutil.ignore_patterns(".lock", "drafts", "expense_ledger.ledger"),
    )
    return root


def kill_at(point, action):
    action(lambda step: os._exit(91) if point == step else None)


def fingerprint(root):
    """Include the complete repository, empty directories, modes and file bytes."""
    result = {}
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if relative.parts[0] in ("drafts", ".lock"):
            continue
        mode = path.lstat().st_mode
        if path.is_symlink():
            data = os.readlink(path)
        elif path.is_file():
            with path.open("rb") as stream:
                data = file_digest(stream, "sha256").hexdigest()
        else:
            data = None
        result[str(relative)] = (mode, data)
    return result


class Activation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rust_module()

    def setUp(self):
        require_tools(self)
        self.work = Path(
            self.enterContext(TemporaryDirectory(prefix="agentexpense-activation-"))
        ).resolve()

    def child(self, operation, point, root):
        result = subprocess.run(
            [sys.executable, CASE, operation, point, str(root)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 91, result.stderr)

    def test_activate_all_fixtures_and_generated(self):
        roots = [
            copy_fixture(p.name, self.work / p.name)
            for p in sorted(FIXTURES.iterdir())
            if p.is_dir()
        ]
        roots.append(
            generate_large(
                [
                    "--dir",
                    str(self.work / "generated"),
                    "--entries",
                    "2000",
                    "--no-repository",
                ]
            )
        )
        for root in roots:
            with self.subTest(ledger=root.name):
                original = fingerprint(root)
                raw = (root / "ledger.json").read_bytes()
                activate(root)
                before = sqlite_identity(root)
                self.assertEqual(before[2], 1)
                self.assertEqual(
                    (root / ".format3/recovery/ledger.json").read_bytes(), raw
                )
                with pinned_export(root) as generation:
                    self.assertEqual(generation.name, revision(root))
                activate(root)
                self.assertEqual(sqlite_identity(root), before)
                subprocess.run(
                    [
                        sys.executable,
                        str(APPLICATION / "scripts/ledger/upgrade_ledger.py"),
                        "--root",
                        str(root),
                        "--to",
                        "2",
                        "--from-recovery",
                    ],
                    text=True,
                    capture_output=True,
                    check=True,
                )
                self.assertIsNone(sqlite_identity(root))
                self.assertEqual(fingerprint(root), original)

    def test_process_death_and_activation_recovery(self):
        for point in (
            "prepared",
            "ignores",
            "database",
            "exports",
            "marker",
            "smoke",
            "complete",
        ):
            with self.subTest(point=point):
                root = copy_fixture("empty", self.work / point)
                original = fingerprint(root)
                marker = (root / "ledger.json").read_bytes()
                self.child("activate", point, root)
                if point == "complete":
                    self.assertEqual(sqlite_identity(root)[2], 1)
                    continue
                with self.assertRaisesRegex(ValueError, "incomplete"):
                    sqlite_identity(root)
                with self.assertRaisesRegex(CandidateError, "Incomplete activation"):
                    activate(root)
                if point == "exports":
                    activate(root, resume=True)
                    self.assertEqual(sqlite_identity(root)[2], 1)
                else:
                    activate(root, rollback=True)
                    self.assertEqual((root / "ledger.json").read_bytes(), marker)
                    self.assertIsNone(sqlite_identity(root))
                    self.assertFalse((root / ".format3").exists())
                    self.assertEqual(fingerprint(root), original)

    def test_process_death_during_rollback(self):
        for point in ("rollback_marker", "rollback_database"):
            with self.subTest(point=point):
                root = copy_fixture("empty", self.work / point)
                self.child("activate", "marker", root)
                self.child("rollback", point, root)
                with self.assertRaisesRegex(ValueError, "incomplete"):
                    sqlite_identity(root)
                activate(root, rollback=True)
                self.assertEqual(read_manifest(root)["format"], 2)

    def test_process_death_during_switch_back(self):
        for step in (
            "fenced",
            "checked",
            "moving_live",
            "removed",
            "restoring",
            "restored",
            "published",
            "complete",
        ):
            with self.subTest(step=step):
                root = copy_fixture("empty", self.work / step)
                original = fingerprint(root)
                activate(root)
                self.child("switch_back", "switch_back_" + step, root)
                if step not in ("published", "complete"):
                    with self.assertRaisesRegex(ValueError, "incomplete"):
                        sqlite_identity(root)
                switch_back(root)
                self.assertEqual(fingerprint(root), original)
                self.assertFalse((root / "drafts/.format3-switched-back").exists())
                self.assertIsNone(sqlite_identity(root))

    def test_ignore_rules_and_switch_back_restore_the_repository(self):
        from generate_large import init_repository

        root = copy_fixture("empty", self.work / "repository")
        ignore = root / ".gitignore"
        original_ignore = b"/drafts/\n/.lock\n/ledger.sqlite3*\n!/ledger.sqlite3\n# Original ignore file"
        ignore.write_bytes(original_ignore)
        init_repository(root)
        original = fingerprint(root)
        activate(root)
        private = root / ".format3"
        (private / "large-fictional-evidence").write_bytes(b"x" * (1024 * 1024 + 1))
        paths = [
            ".format3/large-fictional-evidence",
            "ledger.sqlite3",
            "ledger.sqlite3-wal",
            "ledger.sqlite3-shm",
            ".ledger.json.format3-tmp",
            ".gitignore.format3-tmp",
        ]
        ignored = subprocess.check_output(
            ["git", "check-ignore", *paths], cwd=root, text=True
        )
        self.assertEqual(ignored.splitlines(), paths)
        state = subprocess.check_output(["jj", "status"], cwd=root, text=True)
        self.assertNotIn("ledger.sqlite3", state)
        self.assertNotIn(".format3/", state)
        self.assertEqual(
            (private / "recovery/.gitignore").read_bytes(), original_ignore
        )
        switch_back(root)
        restored = fingerprint(root)
        self.assertEqual(
            [
                path
                for path in sorted(original.keys() | restored.keys())
                if original.get(path) != restored.get(path)
            ],
            [],
        )

    def test_switch_back_refuses_a_write_or_a_held_export(self):
        from currency_settings import update_name as change_name

        root = copy_fixture("empty", self.work / "written")
        # An older reconciliation file with spacing the app never writes.
        older = Path("data/statements/earlier-reconciliation.json")
        (root / older).parent.mkdir()
        (root / older).write_bytes(b'{ "rows" : [] }\n')
        activate(root)
        with patch("format3_activation.connect", return_value=object()):
            with self.assertRaisesRegex(CandidateError, "Run make core"):
                switch_back(root)
        with pinned_export(root):
            with self.assertRaisesRegex(ValueError, "export is in use"):
                switch_back(root)
        settings = Settings(ledger=root, dashboard_data=self.work / "views")
        change_name(settings, "Fictional newer name")
        state = sqlite_identity(root)
        with self.assertRaisesRegex(
            ValueError, "Export the current format 2 projection"
        ):
            switch_back(root)
        self.assertEqual(sqlite_identity(root), state)
        with pinned_export(root) as generation:
            self.assertEqual(read_manifest(generation)["name"], "Fictional newer name")
            self.assertEqual((generation / older).read_bytes(), b'{ "rows" : [] }\n')

    def test_activate_cleans_a_finished_switch_back_after_process_death(self):
        root = copy_fixture("empty", self.work / "activate-again")
        activate(root)
        self.child("switch_back", "switch_back_published", root)
        activate(root)
        self.assertFalse((root / "drafts/.format3-switched-back").exists())
        switch_back(root)
        self.assertIsNone(sqlite_identity(root))

    def test_switch_back_invalidates_an_open_writer(self):
        root = copy_fixture("empty", self.work / "stale-store")
        activate(root)
        store = connect(root)
        request = request_for(store.snapshot())
        switch_back(root)
        with self.assertRaisesRegex(ValueError, "database was replaced"):
            store.apply(*request)

    def test_smoke_failure_restores_source(self):
        root = copy_fixture("asha", self.work / "failed")
        marker = (root / "ledger.json").read_bytes()
        with patch(
            "format3_activation.smoke",
            side_effect=ValueError("Fictional private test value"),
        ):
            with self.assertRaisesRegex(CandidateError, "checkpoint was restored"):
                activate(root)
        self.assertEqual((root / "ledger.json").read_bytes(), marker)
        self.assertIsNone(sqlite_identity(root))
        self.assertFalse((root / ".format3").exists())

    def test_activation_refuses_while_the_server_runs(self):
        root = copy_fixture("empty", self.work / "running")
        original = fingerprint(root)
        with quiesced(root):
            with self.assertRaisesRegex(CandidateError, "Stop the dashboard server"):
                activate(root)
        self.assertEqual(fingerprint(root), original)

    def test_pre_cutover_open_issue_keeps_diff_and_evidence_without_jj(self):
        from audit_changes import identity
        from review_lookup import ReviewLookup, issue_grant

        root = copy_fixture("empty", self.work / "archive")
        config = self.work / "jj.toml"
        config.write_text('[user]\nname="Offline Test"\nemail="test@example.invalid"\n')
        archive = root / "Bills/archived.txt"
        archive.parent.mkdir(exist_ok=True)
        original = b"Original fictional evidence\n"
        archive.write_bytes(original)
        archive.with_name("same-bytes.txt").write_bytes(original)
        oversize = archive.with_name("oversized.txt")
        with oversize.open("wb") as stream:
            stream.truncate(25 * 1024 * 1024 + 1)
        (root / ".gitignore").write_text("/drafts/\n/.lock\n")

        def jj(*args):
            subprocess.run(
                ["jj", "--config", "snapshot.max-new-file-size=0", *args],
                cwd=root,
                capture_output=True,
                check=True,
            )

        with patch.dict(os.environ, JJ_CONFIG=str(config)):
            jj("git", "init", "--colocate")
            jj("commit", "-m", "Fictional baseline")
            archive.write_bytes(b"Second fictional evidence\n")
            jj("commit", "-m", "Change fictional evidence")
            changed = identity(root, "@-")
            line = event(
                "change",
                actor="user",
                message="Change fictional evidence",
                entries=[],
                rules=[],
                paths=[dict(path="Bills/archived.txt", status="modified")],
                change_id=changed["change_id"],
                commit=changed["commit"],
            )
            ref = dict(
                id="a" * 32, path="Bills/archived.txt", revision=changed["parents"][0]
            )
            issue = event(
                "review",
                line_id=line["id"],
                verdict="issue",
                note="Check fictional evidence",
                reviewer="offline",
                run_id="b" * 32,
                batch=1,
                decide="Check the old copy.",
                suggestion={"kind": "question-only"},
                evidence=[ref["id"]],
                evidence_refs=[ref],
            )
            audit_dir = root / "data/additions"
            audit_dir.mkdir(exist_ok=True)
            (audit_dir / (line["time"][:4] + ".jsonl")).write_bytes(
                line_bytes(line) + line_bytes(issue)
            )
            jj("commit", "-m", "Record fictional review")
            jj("bookmark", "set", "main", "-r", "@-")
            head = identity(root, "@-")["commit"]
            activate(root)
        (root / ".jj").rename(self.work / "removed-jj")
        (root / ".git").rename(self.work / "removed-git")
        diff = parent_diff(root, line["id"], 0)
        self.assertIn("Second fictional evidence", diff)
        self.assertEqual(
            historical_source(root, ref["revision"], ref["path"]), original
        )
        self.assertIsNone(
            historical_source(root, head, oversize.relative_to(root).as_posix())
        )
        work = self.work / "grant"
        work.mkdir()
        grant = issue_grant(root, work, revision(root), [line["id"]], {ref["id"]: ref})
        lookup = ReviewLookup(root, grant)
        self.assertIn(
            "Second fictional evidence", json.dumps(lookup.revision(line["id"]))
        )
        self.assertIn(
            "Original fictional evidence", json.dumps(lookup.evidence(ref["id"]))
        )
        self.assertEqual(lookup.evidence("f" * 32), {"status": "outside_grant"})
        with closing(sqlite3.connect(root / "ledger.sqlite3")) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM review_objects").fetchone(), (2,)
            )
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM review_evidence WHERE sha256=?",
                    (sha256(original).hexdigest(),),
                ).fetchone(),
                (2,),
            )
        relative = Path(REVIEW_OBJECTS) / sha256(original).hexdigest()
        with pinned_export(root) as generation:
            self.assertEqual((generation / relative).read_bytes(), original)
            self.assertTrue((generation / relative).samefile(root / relative))
        frozen = root / ".format3/recovery/Bills/same-bytes.txt"
        self.assertTrue(frozen.samefile(root / relative))
        self.assertFalse(frozen.samefile(root / "Bills/same-bytes.txt"))
        snapshot = publish_snapshot(root, self.work / "archive-backup")
        self.assertEqual((snapshot / relative).read_bytes(), original)
        restored = self.work / "archive-restored"
        subprocess.run(
            [
                sys.executable,
                str(APPLICATION / "scripts/ledger/format3_snapshot.py"),
                "restore",
                "--root",
                str(snapshot),
                "--destination",
                str(restored),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(
            historical_source(restored, ref["revision"], ref["path"]), original
        )

        # Same length rules out a check based only on the stored size.
        (root / relative).write_bytes(b"x" * len(original))
        with self.assertRaisesRegex(ValueError, "evidence_unavailable"):
            historical_source(root, ref["revision"], ref["path"])
        with self.assertRaisesRegex(ValueError, "Review evidence digest differs"):
            connect(root).validate()


if __name__ == "__main__":
    mode, point, path = sys.argv[1:]
    root = Path(path)
    if mode == "switch_back":
        kill_at(point, lambda fault: switch_back(root, fault=fault))
    else:
        kill_at(
            point,
            lambda fault: activate(root, rollback=mode == "rollback", fault=fault),
        )
