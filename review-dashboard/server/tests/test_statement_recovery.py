"""Startup filing across retained and interrupted statement sessions."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call, patch

from settings import Settings
from format3_server import finish_statements
from statements import Statements, apply_key, now


class StatementRecoveryTests(TestCase):
    def setUp(self):
        self.ledger = Path(self.enterContext(TemporaryDirectory()))
        self.sessions = Statements(Settings(ledger=self.ledger))
        self.store = Mock()
        self.summary = dict(account="Main", end="2026-01-31")
        self.documents = self.enterContext(
            patch.object(
                self.sessions,
                "documents",
                return_value={
                    self.ledger / "data/card-statements.json": [self.summary]
                },
            )
        )

    def session(self, number, state, account="Main", **extra):
        session = dict(
            id=f"{number:032x}",
            created_at=now(),
            state=state,
            statement=dict(account=account, periodEnd=self.summary["end"]),
            **extra,
        )
        self.sessions.put(session)
        self.upload(session).touch()
        return session

    def upload(self, session):
        return self.sessions.folder(session["id"]) / "read.pdf"

    def test_one_scan_and_projection_file_only_matching_attempts_once(self):
        first = self.session(1, "applied")
        second = self.session(2, "applied")
        stale = self.session(3, "applied", "Stale")
        other = self.session(4, "review", generation=3, waiting="queued")
        untouched = [
            self.session(5, "review", "Stale"),
            self.session(6, "review", discarded_until=now()),
            self.session(7, "already_filed"),
            self.session(8, "applied", discarded_until=now()),
        ]
        with patch.object(self.sessions, "all", wraps=self.sessions.all) as scan:
            finish_statements(self.store, self.sessions)
        scan.assert_called_once_with()
        self.documents.assert_called_once_with("data/card-statements.json")
        self.store.receipts.assert_not_called()
        for session in (first, second, stale, other):
            self.assertFalse(self.upload(session).exists())
        filed = self.sessions.get(other["id"])
        self.assertEqual(filed["state"], "already_filed")
        self.assertEqual(filed["filed"], self.summary)
        self.assertEqual(filed["generation"], 4)
        self.assertIsNone(filed["waiting"])
        for session in untouched:
            self.assertTrue(self.upload(session).exists())

    def test_applied_without_a_period_cleans_up_only_its_own_upload(self):
        missing = self.session(1, "applied")
        del missing["statement"]
        self.sessions.put(missing)
        partial = self.session(2, "applied")
        del partial["statement"]["periodEnd"]
        self.sessions.put(partial)
        pending = self.session(3, "review")

        finish_statements(self.store, self.sessions)

        for session in (missing, partial):
            self.assertFalse(self.upload(session).exists())
            self.assertEqual(self.sessions.get(session["id"])["state"], "applied")
        self.assertTrue(self.upload(pending).exists())
        self.assertEqual(self.sessions.get(pending["id"])["state"], "review")

    def test_interrupted_apply_without_matching_receipt_only_clears_marker(self):
        pending = self.session(1, "applying", apply_started=True, generation=2)
        queued = self.session(2, "applying")
        self.store.receipts.return_value = [
            dict(kind="format3", request_hash=apply_key(dict(pending, generation=1))),
            dict(kind="draft", request_hash=apply_key(pending)),
        ]
        finish_statements(self.store, self.sessions)
        self.store.receipts.assert_called_once_with(pending["id"])
        self.documents.assert_not_called()
        saved = self.sessions.get(pending["id"])
        self.assertEqual(saved["state"], "applying")
        self.assertFalse(saved["apply_started"])
        self.assertTrue(self.upload(pending).exists())
        self.assertTrue(self.upload(queued).exists())

    def test_first_replayed_apply_files_later_attempt_before_its_receipt(self):
        first = self.session(1, "applying", apply_started=True)
        later = self.session(2, "applying", apply_started=True)
        self.store.receipts.side_effect = [
            [
                dict(
                    kind="format3",
                    request_hash=apply_key(s),
                    result={},
                    incarnation="x",
                    change_number=i,
                )
            ]
            for i, s in enumerate((first, later), 1)
        ]
        scan = self.sessions.all
        with patch.object(
            self.sessions,
            "all",
            side_effect=lambda: sorted(scan(), key=lambda s: s["id"]),
        ):
            finish_statements(self.store, self.sessions)
        self.assertEqual(
            self.store.receipts.call_args_list, [call(first["id"]), call(later["id"])]
        )
        self.assertEqual(self.sessions.get(first["id"])["state"], "applied")
        filed = self.sessions.get(later["id"])
        self.assertEqual(filed["state"], "already_filed")
        self.assertEqual(filed["generation"], 1)
        self.assertFalse(filed["apply_started"])
        self.assertNotIn("result", filed)

    def test_projection_failure_stops_before_cleanup_and_later_receipts(self):
        first = self.session(1, "applied")
        pending = self.session(2, "applying", apply_started=True)
        self.documents.side_effect = OSError("read failed")
        with (
            patch.object(self.sessions, "all", return_value=[first, pending]),
            self.assertRaisesRegex(OSError, "read failed"),
        ):
            finish_statements(self.store, self.sessions)
        self.store.receipts.assert_not_called()
        self.assertTrue(self.upload(first).exists())
        self.assertTrue(self.sessions.get(pending["id"])["apply_started"])
