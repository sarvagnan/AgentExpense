"""Idle-worker daily data refresh; never wait for a ledger writer."""

import gzip
import json
import logging
import os
import time

from ledger_lock import ledger_lock
from dashboard_data import check_source, ledger_today, public_data

logger = logging.getLogger(__name__)


class DailyRefresh:
    interval = 30
    failure_backoff = 10 * 60

    def __init__(self, settings, *, clock=time.monotonic, today=None):
        self.settings, self.clock = settings, clock
        self.today = today or (lambda: ledger_today(settings.ledger))
        self.next_check = 0
        self.retry_failed = False
        self.failed_version = None
        self._cached_day = None

    def _built_day(self):
        path = public_data(self.settings.dashboard_data) / "dashboard.json.gz"
        try:
            dashboard = path.open("rb")
        except FileNotFoundError:
            self._cached_day = None
            return None
        with dashboard:
            # Publication can replace the path between checks. Identify the file we read.
            stat = os.fstat(dashboard.fileno())
            identity = (
                path,
                stat.st_dev,
                stat.st_ino,
                stat.st_size,
                stat.st_mtime_ns,
                stat.st_ctime_ns,
            )
            if self._cached_day is not None and self._cached_day[0] == identity:
                return self._cached_day[1]
            self._cached_day = None
            day = json.loads(gzip.decompress(dashboard.read()))["meta"].get("today")
            if isinstance(day, str):
                self._cached_day = (identity, day)
            return day

    def tick(self):
        now = self.clock()
        if now < self.next_check:
            return
        self.next_check = now + self.interval
        try:
            today = self.today()
            from data_refresh import get

            job = get(self.settings.ledger)
            if not job:
                return
            status = job.status()
            # A running or acknowledged queued build belongs to its caller;
            # maintenance must not replace a person's Retry.
            if status["updating"]:
                return
            if status["refresh_error"] and status["version"] != self.failed_version:
                self.failed_version = status["version"]
                self.retry_failed = True
                self.next_check = now + self.failure_backoff
                logger.error(
                    "Daily dashboard refresh failed; retrying in 10 minutes: %s",
                    status["refresh_error"],
                )
                return
            if not status["data_stale"]:
                self.retry_failed = False
                self.failed_version = None
            source_matches = check_source(
                self.settings.dashboard_data, self.settings.ledger
            )
            built_today = self._built_day()
            if source_matches and built_today == today and not self.retry_failed:
                return
            try:
                with ledger_lock(self.settings.ledger, blocking=False):
                    # A local-day change affects every date-sensitive builder.
                    job.prepare_current(force=True, day=today)
                    result = job.result({})
                    if result.get("data_stale") and not result.get("data_pending"):
                        raise RuntimeError(
                            result.get("refresh_error", "Dashboard refresh failed")
                        )
                    self.retry_failed = False
            except BlockingIOError:
                return
        except Exception:
            self.retry_failed = True
            self.next_check = self.clock() + self.failure_backoff
            logger.exception("Daily dashboard refresh failed; retrying in 10 minutes")
