"""Step durations of one save, for the server log only; never written into a ledger.

The server's saves report each step to an observer. A terminal command appends one JSON
line per step to the file that EXPENSES_STEP_TIMINGS names; without it nothing is recorded."""

from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
import json
import os
import time

ENV = "EXPENSES_STEP_TIMINGS"
observer = ContextVar("ledger_step_observer", default=None)
commit_observer: ContextVar[Callable[[float, bool], None] | None] = ContextVar(
    "ledger_commit_observer", default=None
)


def record(step: str, seconds: float) -> None:
    if callback := observer.get():
        callback(step, seconds)
    path = os.environ.get(ENV)
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(
                json.dumps({"step": step, "seconds": round(seconds, 6)}) + "\n"
            )


@contextmanager
def timed(step: str):
    start = time.perf_counter()
    try:
        yield
    finally:
        record(step, time.perf_counter() - start)
