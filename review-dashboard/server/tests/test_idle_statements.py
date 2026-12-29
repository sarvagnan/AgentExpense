"""Worker scans of fictional statement checklists, without a running server."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from settings import Settings
from drafts import Drafts
from statements import MATCH_RULE_VERSION, Statements
from worker import Worker


class IdleStatements(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir="/tmp")))
        settings = Settings(ledger=root, state_dir=root / "state", dashboard_data=root)
        self.worker = Worker(settings, Drafts(root))
        self.sessions = Statements(settings)
        self.enterContext(
            patch.object(self.worker, "statements", self.sessions, create=True)
        )
        self.enterContext(
            patch.object(self.sessions, "agent_pause", self.worker.pause, create=True)
        )
        self.now = datetime.now(timezone.utc)
        self.session = dict(
            id="a" * 32,
            state="review",
            created_at=self.now.isoformat(),
            queued_at=self.now.isoformat(),
            statement=dict(account="Card", rows=[{"serial": 1}]),
            plan=dict(items=[], match_rule_version=MATCH_RULE_VERSION),
            fingerprint="original",
        )
        self.sessions.put(self.session)
        self.path = self.sessions.folder(self.session["id"]) / "session.json"

    def test_idle_lanes_skip_json_but_open_and_startup_still_see_stale_review(self):
        self.worker.flush_audits()
        read = Path.read_text

        def guard(path, *args, **kwargs):
            self.assertNotEqual(path, self.path)
            return read(path, *args, **kwargs)

        with patch.object(Path, "read_text", guard):
            self.worker.flush_audits()
            for lane in ("line", "agent"):
                self.assertFalse(self.sessions.work(self.worker.stop_event, lane=lane))
            self.worker.clock = lambda: 10
            self.assertEqual(self.worker.idle_delay(40), 30)
            self.assertFalse(self.worker.line_ahead(dict(id="later", queued_at="z")))
        with patch.object(self.sessions, "cached_fingerprint", return_value="changed"):
            self.assertTrue(self.sessions.needs_replan(self.sessions.all()[0]))
        with patch.object(self.sessions, "replan_pending") as replan:
            self.sessions.recover_work()
            replan.assert_called_once_with(self.session, blocking=False)

    def test_same_size_and_mtime_replacement_queues_agent_read(self):
        self.assertEqual(self.sessions.worker_sessions(), [])
        stat = self.path.stat()
        replacement = self.path.with_suffix(".tmp")
        active = dict(self.session, state="agent_waiting", agent_requested=True)
        replacement.write_text(json.dumps(active).ljust(stat.st_size))
        self.assertEqual(replacement.stat().st_size, stat.st_size)
        os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        replacement.replace(self.path)
        with patch.object(self.sessions, "read") as read:
            self.assertFalse(self.sessions.work(self.worker.stop_event, lane="line"))
            self.assertTrue(self.sessions.work(self.worker.stop_event, lane="agent"))
            self.assertEqual(read.call_args.args[0]["state"], "reading")

    def test_replacement_during_read_cannot_mark_new_file_idle(self):
        read = Path.read_text

        def replace(path, *args, **kwargs):
            text = read(path, *args, **kwargs)
            if path == self.path:
                self.sessions.put(dict(self.session, state="applying"), force=True)
            return text

        with patch.object(Path, "read_text", replace):
            self.sessions.worker_sessions()
        self.assertTrue(self.worker.line_ahead(dict(id="later", queued_at="z")))
        self.sessions.put(dict(self.session, state="applying", waiting="Busy"))
        self.assertEqual(self.worker.idle_delay(self.worker.clock() + 30), 0.5)

    def test_audit_and_expiry_after_idle_review(self):
        self.assertEqual(self.sessions.worker_sessions(), [])
        expired = (self.now - timedelta(hours=1)).isoformat()
        pending = dict(self.session, audit_pending=[dict(id="audit")])
        self.sessions.put(pending)
        with patch.object(self.worker, "flush_store_audits") as flush:
            self.worker.flush_audits()
            flush.assert_called_with(self.sessions, [pending])
        self.sessions.put(dict(pending, discarded_until=expired))
        self.assertFalse(self.sessions.work(self.worker.stop_event))
        self.assertTrue(self.path.exists())
        self.sessions.put(dict(self.session, discarded_until=expired))
        self.assertFalse(self.sessions.work(self.worker.stop_event))
        self.assertFalse(self.path.exists())

    def test_restore_and_completion_deadline_after_idle_review(self):
        self.assertEqual(self.sessions.worker_sessions(), [])
        identity = self.session["id"]
        discarded = self.sessions.discard(identity)
        self.assertEqual(self.sessions.worker_sessions(), [discarded])
        restored = dict(discarded, cancelled=False)
        restored.pop("discarded_until")
        self.sessions.put(restored, force=True)
        self.assertEqual(self.sessions.worker_sessions(), [])
        self.sessions.put(dict(restored, state="applied"))
        self.assertFalse(self.sessions.work(self.worker.stop_event))
        self.assertTrue(self.path.exists())
        with patch("statements.datetime", wraps=datetime) as clock:
            clock.now.return_value = self.now + timedelta(days=2)
            self.assertFalse(self.sessions.work(self.worker.stop_event))
        self.assertFalse(self.path.exists())

    def test_first_run_waiting_apply_blocks_later_import_until_replan(self):
        self.assertEqual(self.sessions.worker_sessions(), [])
        earlier = dict(
            self.session,
            first_run=True,
            state="applying",
            waiting="Busy",
            last_check=self.now.timestamp() + 60,
        )
        self.sessions.put(earlier)
        later = dict(earlier, id="b" * 32, waiting=None)
        self.sessions.put(later)
        with (
            patch("statements.fingerprint", return_value="changed"),
            patch.object(self.sessions, "first_run_replan") as replan,
        ):
            self.assertFalse(self.sessions.work(self.worker.stop_event))
            self.sessions.put(dict(earlier, waiting=None))
            self.assertTrue(self.sessions.work(self.worker.stop_event))
            self.assertEqual(replan.call_args.args[0]["id"], earlier["id"])

    def test_legacy_sessions_and_cache_overflow_use_full_reads(self):
        self.assertEqual(self.sessions.worker_sessions(), [])
        with patch("statements._session_stamp", return_value=None):
            self.assertEqual(self.sessions.worker_sessions(), [self.session])
        legacy = dict(self.session, plan=dict(items=[]))
        legacy.pop("checklist_revision")
        self.path.write_text(json.dumps(legacy))
        self.assertEqual(self.sessions.worker_sessions(), [legacy])
        self.sessions.put(self.session)
        self.sessions.put(dict(self.session, id="b" * 32, state="found"))
        with patch("statements.MAX_IDLE_CHECKLISTS", 1):
            for _ in range(2):
                self.assertEqual(len(self.sessions.worker_sessions()), 1)
                self.assertEqual(len(self.sessions._idle_checklists), 1)
        self.assertEqual(len(self.sessions.all()), 2)
