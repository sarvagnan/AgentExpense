"""Daily rebuild decisions use an injected clock, never real delays or agents."""

from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
import gzip
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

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
        # The server's data job; `refresh` is its one rebuild request.
        self.refresh, answer = Mock(side_effect=self.rebuild), {}
        self.enterContext(
            patch(
                "data_refresh.get",
                return_value=SimpleNamespace(
                    status=lambda: dict(
                        updating=False, refresh_error=None, version=0, data_stale=True
                    ),
                    prepare_current=lambda **options: answer.update(
                        self.refresh(**options)
                    ),
                    result=lambda result: result | answer,
                ),
            )
        )

    def write(self, value):
        self.path.write_bytes(gzip.compress(json.dumps(value).encode()))

    def rebuild(self, *, force, day):
        self.write({"meta": {"today": self.today}})
        return dict(data_stale=False, refresh_error=None)

    def test_unchanged_dashboard_is_read_once_even_across_rollover(self):
        self.write({"meta": {"today": self.today}})
        with patch("daily_refresh.gzip.decompress", wraps=gzip.decompress) as decode:
            self.job.tick()
            self.time = 30
            self.job.tick()
            self.refresh.assert_not_called()
            self.today = "2026-11-02"
            self.time = 60
            self.job.tick()
            self.refresh.assert_called_once_with(force=True, day=self.today)
            decode.assert_called_once()

    def test_same_size_replacement_with_preserved_mtime_rechecks_day(self):
        self.write({"meta": {"today": self.today}})
        self.job.tick()
        original = self.path.stat()
        replacement = self.path.with_suffix(".tmp")
        replacement.write_bytes(gzip.compress(b'{"meta": {"today": "2026-10-31"}}'))
        self.assertEqual(replacement.stat().st_size, original.st_size)
        os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
        replacement.replace(self.path)
        self.time = 30
        self.job.tick()
        self.refresh.assert_called_once_with(force=True, day=self.today)

    def test_corrupt_dashboard_after_cache_hit_backs_off_then_recovers(self):
        self.write({"meta": {"today": self.today}})
        self.job.tick()
        self.path.write_bytes(b"bad gzip")
        self.time = 30
        with self.assertLogs("daily_refresh", level="ERROR"):
            self.job.tick()
        self.assertEqual(self.job.next_check, 630)
        self.write({"meta": {"today": self.today}})
        self.time = 629
        self.job.tick()
        self.refresh.assert_not_called()
        self.time = 630
        self.job.tick()
        self.refresh.assert_called_once_with(force=True, day=self.today)
        self.assertFalse(self.job.retry_failed)

    def test_startup_then_thirty_second_checks_and_local_day_rollover(self):
        self.job.tick()
        self.refresh.assert_called_once_with(force=True, day=self.today)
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
        self.time = 30
        self.job.tick()
        self.refresh.assert_called_once()

    def test_rebuild_request_holds_shared_lock(self):
        def rebuild(**options):
            with (
                self.assertRaises(BlockingIOError),
                ledger_lock(self.settings.ledger, blocking=False),
            ):
                pass
            return self.rebuild(**options)

        self.refresh.side_effect = rebuild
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

    def test_missing_or_old_metadata_rebuilds_and_bad_json_backs_off(self):
        self.write({"meta": {"today": self.today}})
        self.job.tick()
        self.path.unlink()
        self.time = 30
        self.job.tick()
        self.refresh.assert_called_once()
        self.write({"meta": {}})
        self.time = 60
        self.job.tick()
        self.assertEqual(self.refresh.call_count, 2)
        self.path.write_bytes(gzip.compress(b"{"))
        self.time = 90
        with self.assertLogs("daily_refresh", level="ERROR"):
            self.job.tick()
        self.assertEqual(self.job.next_check, 690)
        self.refresh.assert_called_with(force=True, day=self.today)

    def test_partially_published_refresh_still_retries_after_backoff(self):
        def partial(**options):
            self.rebuild(**options)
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
        self.write({"meta": {"today": self.today}})
        self.job.tick()
        stamp = self.settings.dashboard_data / "app/data/.source-ledger.json"
        stamp.parent.mkdir(parents=True)
        stamp.write_text(
            json.dumps({"format": 1, "ledger": str(self.settings.ledger / "another")})
        )
        self.time = 30
        with self.assertLogs("daily_refresh", level="ERROR"):
            self.job.tick()
        self.refresh.assert_not_called()
        self.assertTrue(self.job.retry_failed)
        self.assertEqual(self.job.next_check, 630)

    def test_explicit_source_replacement_rebuilds_even_when_the_other_data_is_fresh(
        self,
    ):
        stamp = self.settings.dashboard_data / "app/data/.source-ledger.json"
        stamp.parent.mkdir(parents=True)
        stamp.write_text(
            json.dumps({"format": 1, "ledger": str(self.settings.ledger / "another")})
        )
        self.write({"meta": {"today": self.today}})

        def replace_source(**options):
            stamp.write_text(
                json.dumps({"format": 1, "ledger": str(self.settings.ledger.resolve())})
            )
            return self.rebuild(**options)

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
