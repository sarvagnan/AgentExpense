"""Daily rebuild decisions use an injected clock, never real delays or agents."""

from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
import gzip
import json
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from dashboard_data import public_data
from daily_refresh import DailyRefresh, local_today
from ledger_lock import ledger_lock
from support import Fixture


class DailyRefreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            prefix="daily-refresh-", dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp")
        )
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.settings = SimpleNamespace(
            application=root, ledger=root, dashboard_data=root / "review-dashboard"
        )
        self.path = root / "review-dashboard/public/data/dashboard.json.gz"
        self.path.parent.mkdir(parents=True)
        self.write({"meta": {"today": "2026-10-31"}})
        self.time = 0
        self.today = "2026-11-01"
        self.job = DailyRefresh(
            self.settings, clock=lambda: self.time, today=lambda: self.today
        )
        self.clean = self.enterContext(patch("daily_refresh.clean", return_value=True))
        self.refresh = self.enterContext(
            patch("daily_refresh.refresh", side_effect=self.rebuild)
        )

    def write(self, value):
        self.path.write_bytes(gzip.compress(json.dumps(value).encode()))

    def rebuild(self, settings, result):
        self.write({"meta": {"today": self.today}})
        return dict(data_stale=False)

    def test_startup_then_thirty_second_checks_and_local_day_rollover(self):
        self.job.tick()
        self.refresh.assert_called_once_with(self.settings, {})
        self.time = 29
        self.today = "2026-11-02"
        self.job.tick()
        self.assertEqual(self.refresh.call_count, 1)
        self.time = 30
        self.job.tick()
        self.assertEqual(self.refresh.call_count, 2)
        self.time = 60
        self.job.tick()
        self.assertEqual(self.refresh.call_count, 2)

    def test_busy_lock_skips_without_waiting_then_retries(self):
        with ledger_lock(self.settings.ledger):
            self.job.tick()
        self.refresh.assert_not_called()
        self.clean.assert_not_called()
        self.time = 30
        self.job.tick()
        self.refresh.assert_called_once()

    def test_dirty_ledger_skips_and_clean_rebuild_holds_shared_lock(self):
        self.clean.return_value = False
        self.job.tick()
        self.refresh.assert_not_called()

        def rebuild(settings, result):
            with (
                self.assertRaises(BlockingIOError),
                ledger_lock(settings.ledger, blocking=False),
            ):
                pass
            return self.rebuild(settings, result)

        self.clean.return_value = True
        self.refresh.side_effect = rebuild
        self.time = 30
        self.job.tick()
        self.refresh.assert_called_once()

    def test_refresh_failure_backoff_is_ten_minutes_and_never_escapes(self):
        for error in [
            RuntimeError("build failed"),
            {"data_stale": True, "refresh_error": "build failed"},
        ]:
            with self.subTest(error=type(error).__name__):
                self.write({"meta": {"today": "2026-10-31"}})
                self.time = 0
                self.job.next_check = 0
                self.refresh.reset_mock()
                if isinstance(error, Exception):
                    self.refresh.side_effect = error
                else:
                    self.refresh.side_effect = None
                    self.refresh.return_value = error
                with self.assertLogs("daily_refresh", level="ERROR") as log:
                    self.job.tick()
                self.assertIn("10 minutes", log.output[0])
                for value in [30, 599]:
                    self.time = value
                    self.job.tick()
                self.assertEqual(self.refresh.call_count, 1)
                self.refresh.side_effect = self.rebuild
                self.time = 600
                self.job.tick()
                self.assertEqual(self.refresh.call_count, 2)

    def test_a_ledger_jj_cannot_read_backs_off_with_one_line(self):
        # A fixture that is not a jj repository: one warning line, no traceback, same backoff.
        failure = subprocess.CalledProcessError(
            1,
            [
                "jj",
                "--config",
                "snapshot.max-new-file-size=0",
                "-R",
                "/tmp/fixture",
                "diff",
                "--summary",
            ],
            output="",
            stderr='Error: There is no jj repo in "/tmp/fixture"\n',
        )
        self.clean.side_effect = failure
        with self.assertLogs("daily_refresh", level="WARNING") as log:
            self.job.tick()
        self.assertEqual(len(log.records), 1)
        self.assertEqual(log.records[0].levelname, "WARNING")
        self.assertIsNone(log.records[0].exc_info)
        self.assertEqual(
            log.records[0].getMessage(),
            "Daily dashboard refresh deferred; retrying in 10 minutes: "
            'jj -R /tmp/fixture diff --summary exited 1: Error: There is no jj repo in "/tmp/fixture"',
        )
        self.assertTrue(self.job.retry_failed)
        self.assertEqual(self.job.next_check, 600)
        self.refresh.assert_not_called()

    def test_missing_or_old_metadata_rebuilds_and_bad_json_backs_off(self):
        self.path.unlink()
        self.job.tick()
        self.refresh.assert_called_once()
        self.write({"meta": {}})
        self.time = 30
        self.job.tick()
        self.assertEqual(self.refresh.call_count, 2)
        self.path.write_bytes(gzip.compress(b"{"))
        self.time = 60
        with self.assertLogs("daily_refresh", level="ERROR"):
            self.job.tick()
        self.assertEqual(self.job.next_check, 660)
        self.refresh.assert_called_with(self.settings, {})

    def test_partially_published_refresh_still_retries_after_backoff(self):
        def partial(settings, result):
            self.rebuild(settings, result)
            return dict(data_stale=True, refresh_error="later document failed")

        self.refresh.side_effect = partial
        with self.assertLogs("daily_refresh", level="ERROR"):
            self.job.tick()
        self.time = 600
        self.refresh.side_effect = self.rebuild
        self.job.tick()
        self.assertEqual(self.refresh.call_count, 2)
        self.assertFalse(self.job.retry_failed)

    def test_freshness_uses_redirected_output_instead_of_the_application_copy(self):
        self.settings.dashboard_data = self.settings.application / "redirected"
        self.path = self.settings.dashboard_data / "public/data/dashboard.json.gz"
        self.path.parent.mkdir(parents=True)
        self.write({"meta": {"today": self.today}})
        self.job.tick()
        self.refresh.assert_not_called()

    def test_fresh_data_from_another_ledger_still_refuses(self):
        stamp = self.settings.dashboard_data / "app/data/.source-ledger.json"
        stamp.parent.mkdir(parents=True)
        stamp.write_text(
            json.dumps({"format": 1, "ledger": str(self.settings.ledger / "another")})
        )
        self.write({"meta": {"today": self.today}})
        with self.assertLogs("daily_refresh", level="ERROR"):
            self.job.tick()
        self.refresh.assert_not_called()
        self.assertTrue(self.job.retry_failed)
        self.assertEqual(self.job.next_check, 600)

    def test_explicit_source_replacement_rebuilds_even_when_the_other_data_is_fresh(
        self,
    ):
        stamp = self.settings.dashboard_data / "app/data/.source-ledger.json"
        stamp.parent.mkdir(parents=True)
        stamp.write_text(
            json.dumps({"format": 1, "ledger": str(self.settings.ledger / "another")})
        )
        self.write({"meta": {"today": self.today}})

        def replace_source(settings, result):
            stamp.write_text(
                json.dumps({"format": 1, "ledger": str(settings.ledger.resolve())})
            )
            return self.rebuild(settings, result)

        self.refresh.side_effect = replace_source
        with patch.dict(os.environ, {"DASHBOARD_DATA_REPLACE": "1"}):
            self.job.tick()
            self.refresh.assert_called_once()
            self.time = 30
            self.job.tick()
            self.refresh.assert_called_once()

    def test_server_local_date_and_test_pin(self):
        from datetime import date

        with patch.dict(os.environ, {"DASHBOARD_TODAY": ""}):
            self.assertEqual(local_today(), date.today().isoformat())
        with patch.dict(os.environ, {"DASHBOARD_TODAY": "2026-11-01"}):
            self.assertEqual(local_today(), "2026-11-01")
        with patch.dict(os.environ, {"DASHBOARD_TODAY": "2026-02-30"}):
            with self.assertRaises(ValueError):
                local_today()


class ServerDailyRefreshTests(Fixture):
    """The day change rebuilds through the server's data job (from the store on format 3)."""

    def test_local_day_change_rebuilds_the_published_data(self):
        with self.client(worker=False) as client:
            settings = client.app.state.settings
            job = client.app.state.data_refresh
            self.assertTrue(job.wait_idle(60))
            path = public_data(settings.dashboard_data) / "dashboard.json.gz"
            day = json.loads(gzip.decompress(path.read_bytes()))["meta"]["today"]
            later = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
            with patch.dict(os.environ, DASHBOARD_TODAY=later):
                DailyRefresh(settings, clock=lambda: 0).tick()
                self.assertTrue(job.wait_idle(60))
            self.assertFalse(job.status()["data_stale"], job.status())
            published = json.loads(gzip.decompress(path.read_bytes()))
            self.assertEqual(published["meta"]["today"], later)
