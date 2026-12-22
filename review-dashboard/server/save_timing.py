"""Structured server save timings, never ledger data.

The in-process checks report store/schema/strict steps through step_timings.observer. `committed` pins the real commit boundary; operation total
ends at the saved response. Dashboard builds log separate data-timing lines.
The bench joins those builds outside its response measurement. Terminal callers
can still use EXPENSES_STEP_TIMINGS without importing the server.
"""

from __future__ import annotations

from contextlib import contextmanager
import contextvars
from datetime import datetime
import json
import logging
import os
import sys
import time

import route_timing
from settings import APPLICATION

sys.path.insert(0, str(APPLICATION / "scripts/ledger"))
import ledger_lock as _ledger_lock  # noqa: E402
import step_timings  # noqa: E402

LOG = logging.getLogger("expenses.timing")
STEPS = (
    "intake",
    "queue_wait",
    "pickup",
    "before_snapshot",
    "agent",
    "prepare",
    "lock_wait",
    "baseline",
    "snapshot",
    "candidate_write",
    "rules",
    "evidence",
    "compression_small",
    "compression_medium",
    "compression_large",
    "commit",
    "verify",
    "journal",
    "store_check",
    "schema",
    "strict_check",
    "hledger",
    "commit_preflight",
    "precommit_tree",
    "commit_write",
    "committed_tree",
    "bookmark",
    "commit_jj",
    "jj",
    "data_snapshot",
    "response_tail",
    "index",
    "data",
)
_current = contextvars.ContextVar("expenses_save_timing", default=None)
request_started = contextvars.ContextVar("expenses_save_request_started", default=None)


def queued():
    timing = _current.get()
    return (timing.start if timing else request_started.get(), time.perf_counter())


class Timing:
    def __init__(self, name, queue):
        self.name, self.steps, self.active = name, {}, set()
        self.worker_start = time.perf_counter()
        self.start = (
            (queue[0] or queue[1])
            if queue
            else (request_started.get() or self.worker_start)
        )
        if queue:
            self.add("intake", queue[1] - self.start)
            self.add("queue_wait", self.worker_start - queue[1])
        elif self.start != self.worker_start:
            self.add("intake", self.worker_start - self.start)

    def add(self, step, seconds):
        self.steps[step] = self.steps.get(step, 0.0) + seconds

    def line(self, outcome):
        end = time.perf_counter()
        if hasattr(self, "commit_start"):
            snapshot_start = getattr(self, "snapshot_start", self.commit_start)
            snapshot_end = getattr(self, "snapshot_end", snapshot_start)
            self.add("before_snapshot", snapshot_start - self.worker_start)
            self.add("candidate_write", self.commit_start - snapshot_end)
            self.add("response_tail", end - self.commit_start - self.steps["commit"])
        steps = {
            name: round(self.steps[name], 4)
            for name in (*STEPS, *sorted(set(self.steps) - set(STEPS)))
            if name in self.steps
        }
        return dict(
            operation=self.name,
            outcome=outcome,
            total=round(end - self.start, 4),
            steps=steps,
            **(
                {"committed": round(self.committed, 4)}
                if hasattr(self, "committed")
                else {}
            ),
        )


def configure_log():
    """Send timing lines to stderr (the service log) unless a handler exists already.

    EXPENSES_TIMING_LOG=0 keeps them out of stderr; the logger still runs, so a
    caller can attach its own handler (the offline tests and `make bench-save`).
    """
    LOG.setLevel(logging.INFO)
    LOG.propagate = False
    if os.environ.get("EXPENSES_TIMING_LOG", "1") == "0" or any(
        getattr(h, "expenses_timing", False) for h in LOG.handlers
    ):
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.expenses_timing = True
    LOG.addHandler(handler)


def _lock_wait(seconds):
    record("lock_wait", seconds)
    route_timing.lock_wait(seconds)


_ledger_lock.wait_observer = _lock_wait


@contextmanager
def operation(name, *, queued_at=None, queue=None):
    """Time one save; nested operations belong to the outer one."""
    if _current.get() is not None:
        yield _current.get()
        return
    timing = Timing(name, queue)
    if queued_at:
        try:
            timing.add(
                "pickup",
                max(time.time() - datetime.fromisoformat(queued_at).timestamp(), 0.0),
            )
        except (TypeError, ValueError):
            pass
    token = _current.set(timing)
    commit_token = step_timings.commit_observer.set(native_commit)
    outcome = "ok"
    try:
        yield timing
    except BaseException:
        outcome = "error"
        raise
    finally:
        step_timings.commit_observer.reset(commit_token)
        _current.reset(token)
        if "commit" in timing.steps:
            payload = timing.line(outcome)
            LOG.info(
                "save-timing %s",
                json.dumps(payload, separators=(", ", ": ")),
                extra={"save_timing": payload},
            )


def rename(name):
    timing = _current.get()
    if timing is not None:
        timing.name = name


def record(step, seconds):
    timing = _current.get()
    if timing is not None:
        timing.add(step, seconds)


def native_commit(started, fresh):
    """Record a native receipt before publication and other response work."""
    if timing := _current.get():
        at = time.perf_counter()
        timing.commit_start = started
        timing.add("commit", at - started)
        if fresh:
            timing.committed = at - timing.start


@contextmanager
def step(name):
    """Add this block's wall time to `name`; an inner block of the same name adds nothing."""
    timing = _current.get()
    if timing is None or name in timing.active:
        yield
        return
    timing.active.add(name)
    start = time.perf_counter()
    if name == "snapshot":
        timing.snapshot_start = start
    try:
        yield
    finally:
        timing.active.discard(name)
        end = time.perf_counter()
        timing.add(name, end - start)
        if name == "snapshot":
            timing.snapshot_end = end
