"""Terminal verification never consumes changes made by another editor."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import audit
import test_hand_changes as hand_cases
from test_ledger import entry
from store import dump


class InterruptedWorkTests(unittest.TestCase):
    def setUp(self):
        self.case = hand_cases.HandChangeTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)

    def test_unpublished_parent_can_be_published_and_missing_audit_is_reported(self):
        from audit_changes import unrecorded

        self.case.set_start()
        dump(self.case.year, [entry(description="Unpublished earlier work")])
        self.case.jj("commit", "-m", "Unpublished work")
        earlier = self.case.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        dump(self.case.year, [entry(description="Later hand edit")])
        saved = self.case.year.read_bytes()
        self.case.save()
        self.assertEqual(self.case.year.read_bytes(), saved)
        self.assertIn(
            earlier,
            [
                row["commit"]
                for row in unrecorded(self.case.root, audit.records(self.case.root))
            ],
        )
