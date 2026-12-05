"""Cross-process ledger lock, including a safe handoff to a child make commit.

The inherited descriptor is checked against .lock before it can bypass acquisition.
Never unlink a lock file: waiters must all lock the same inode.

Server lock order is ledger lock → drafts.mutex → statements.mutex. Acquire only
the locks needed, in that order; release a draft/statement mutex before beginning
a ledger operation. The checker's condition must never wait for either mutex.
"""

from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager, suppress
from contextvars import ContextVar
import fcntl
import os
from pathlib import Path
from threading import Lock
import time

LOCK_FD_ENV = "EXPENSES_LEDGER_LOCK_FD"
REQUEST_LOCK_WAIT = 3
request_deadline: ContextVar[float | None] = ContextVar(
    "ledger_request_deadline", default=None
)
lock_progress: ContextVar[Callable[[str], None] | None] = ContextVar(
    "ledger_lock_progress", default=None
)
_local_holders = Counter()
_holders_mutex = Lock()


class LedgerBusy(ValueError):
    """A checked operation may retry after unrelated ledger work finishes."""


class LedgerLockTimeout(Exception):
    """A request ran out of time waiting to begin ledger work."""


def remaining_wait():
    deadline = request_deadline.get()
    return None if deadline is None else max(0, deadline - time.monotonic())


def ledger_contended(root, *, external_only=False):
    try:
        with (root / ".lock").open("rb") as handle:
            stat = os.fstat(handle.fileno())
            with _holders_mutex:
                if external_only and _local_holders[stat.st_dev, stat.st_ino]:
                    return False
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError as exc:
        return isinstance(exc, BlockingIOError)
    return False


def acquire_flock(fd, mode, *, blocking=True):
    if not blocking:
        return fcntl.flock(fd, mode | fcntl.LOCK_NB)
    observer = wait_observer
    progress = lock_progress.get() if mode == fcntl.LOCK_EX else None
    waited = False
    started = time.perf_counter() if observer is not None else 0
    try:
        if request_deadline.get() is None and progress is None:
            return fcntl.flock(fd, mode)
        while True:
            try:
                fcntl.flock(fd, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if progress and not waited:
                    with suppress(Exception):
                        progress("Waiting for the ledger")
                    waited = True
                remaining = remaining_wait()
                if remaining is None:
                    fcntl.flock(fd, mode)
                    break
                if not remaining:
                    raise LedgerLockTimeout from None
                time.sleep(min(0.05, remaining))
        if progress and waited:
            with suppress(Exception):
                progress("Writing")
    finally:
        if observer is not None:
            observer(time.perf_counter() - started)


# An optional callable that receives each blocking acquisition's wait in seconds.
# The server's step timings set it; it never changes how the lock behaves.
wait_observer = None


def inherited_lock_fd(path: Path | None = None) -> int | None:
    """Read the advertised handoff, checking the lock's identity when given its path."""
    inherited = os.environ.get(LOCK_FD_ENV)
    if not inherited:
        return None
    try:
        fd = int(inherited)
        held = os.fstat(fd)
    except (OSError, OverflowError, ValueError) as exc:
        raise ValueError(
            f"{LOCK_FD_ENV}={inherited!r} is not an open file descriptor"
        ) from exc
    if path is not None:
        try:
            expected = path.stat()
        except OSError as exc:
            raise ValueError(
                f"Cannot verify {LOCK_FD_ENV} against ledger lock {path}: {exc}"
            ) from exc
        if (held.st_dev, held.st_ino) != (expected.st_dev, expected.st_ino):
            raise ValueError(f"{LOCK_FD_ENV}={fd} does not refer to ledger lock {path}")
    return fd


@contextmanager
def ledger_read(root: Path, *, blocking=True):
    """Capture a consistent view while checked writers are excluded."""
    with (root / ".lock").open("a+b") as handle:
        acquire_flock(handle.fileno(), fcntl.LOCK_SH, blocking=blocking)
        yield


@contextmanager
def ledger_lock(root: Path, *, blocking=True):
    path = root / ".lock"
    fd = inherited_lock_fd(path)
    if fd is not None:
        yield fd
        return
    with path.open("a+b") as handle:
        stat = os.fstat(handle.fileno())
        key = stat.st_dev, stat.st_ino
        acquire_flock(handle.fileno(), fcntl.LOCK_EX, blocking=blocking)
        with _holders_mutex:
            _local_holders[key] += 1
        try:
            yield handle.fileno()
        finally:
            with _holders_mutex:
                _local_holders[key] -= 1
                if not _local_holders[key]:
                    del _local_holders[key]
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


if __name__ == "__main__":
    import subprocess
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from project_paths import ledger_root

    command = sys.argv[1:]
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        sys.exit("usage: ledger_lock.py -- COMMAND [ARG ...]")
    with ledger_lock(ledger_root()) as lock_fd:
        result = subprocess.run(
            command, env={**os.environ, LOCK_FD_ENV: str(lock_fd)}, pass_fds=(lock_fd,)
        )
    sys.exit(result.returncode)
