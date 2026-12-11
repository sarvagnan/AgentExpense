"""Ordinary jj parents and publication bound to the verified commit."""

import os
from pathlib import Path
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import audit
from project_paths import APPLICATION_ROOT
from store import dump
from test_ledger import entry
import test_hand_changes as hand_cases


class PublicationTests(unittest.TestCase):
    def case(self):
        case = hand_cases.HandChangeTests()
        case.setUp()
        self.addCleanup(case.doCleanups)
        return case

    def test_make_commit_after_plain_new(self):
        for count in (1, 2):
            with self.subTest(count=count):
                case = self.case()
                for _ in range(count):
                    case.jj("new")
                dump(case.year, [entry(description="Saved after routine jj new")])
                run = subprocess.run(
                    [
                        "make",
                        "commit",
                        "m=Fictional hand change",
                        "by=user",
                        "LEDGER_PYTHON=" + sys.executable,
                    ],
                    cwd=APPLICATION_ROOT,
                    env={**os.environ, "LEDGER_DIR": str(case.root)},
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertIn(
                    "Saved after routine jj new",
                    case.jj(
                        "file",
                        "show",
                        "-r",
                        "main",
                        str(case.year.relative_to(case.root)),
                    ),
                )
                self.assertEqual(audit.records(case.root)[-1]["actor"], "user")

    def test_described_or_nonempty_parent_does_not_stop_saving(self):
        for kind in ("described", "nonempty"):
            with self.subTest(kind=kind):
                case = self.case()
                if kind == "described":
                    case.jj("describe", "-m", "Unpublished description")
                else:
                    (case.root / "unpublished-note.txt").write_text(
                        "Keep unpublished work"
                    )
                case.jj("new")
                case.save()
                if kind == "nonempty":
                    self.assertEqual(
                        (case.root / "unpublished-note.txt").read_text(),
                        "Keep unpublished work",
                    )
