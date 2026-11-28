"""Optional native projections for live and revision-pinned ledger reads."""
from contextlib import nullcontext
import logging
import os
import sys
from threading import Lock


_FAILED = object()


def core_loader():
    if os.environ.get('EXPENSES_CORE') != '0':
        try:
            from agentexpense_core import load_snapshot
        except ImportError:
            return None
        return load_snapshot
    return None


def attempt(query):
    try:
        return query()
    except Exception as exc:
        changed = getattr(sys.modules.get('agentexpense_core'), 'SnapshotChanged', ())
        if not isinstance(exc, changed):
            # Errors can contain private document fields. A request needs one log line.
            logging.getLogger(__name__).warning('Rust ledger read failed (%s); using Python', type(exc).__name__)
        return _FAILED


class PinnedCore:
    """Use the same file revision as a lookup's captured Python view."""

    def __init__(self, root):
        self.root = root
        self.loader = core_loader()
        self.snapshot = None
        self.lock = Lock()
        self.stamp = attempt(self.signature) if self.loader else _FAILED

    def signature(self):
        from store import store_signature
        return store_signature(self.root)

    def read(self, project, fallback):
        def query():
            if self.snapshot is None:
                with self.lock:
                    if self.snapshot is None:
                        try:
                            current = self.signature()
                        except FileNotFoundError:
                            return _FAILED
                        if current != self.stamp:
                            return _FAILED
                        value = self.loader(self.root)
                        if value.signature != self.stamp:
                            return _FAILED
                        self.snapshot = value
            return project(self.snapshot)

        result = attempt(query) if self.stamp is not _FAILED else _FAILED
        return fallback() if result is _FAILED else result


def read_live(cache, project, fallback, *, locked=False):
    """The ledger lock serializes snapshot rebuilds, including inside other reads."""
    from ledger_lock import ledger_lock

    loader = core_loader()
    latest = attempt(lambda: cache.hit(None, lambda _: True)) if loader else None
    if latest is not None and latest is not _FAILED:
        result = attempt(lambda: project(latest[2]))
        if result is not _FAILED and result is not None:
            return result
    with nullcontext() if locked else ledger_lock(cache.root):
        if loader and latest is None:
            def query():
                # Account details reaches this code under the lock already.
                hit = None if locked else cache.hit(None, lambda _: True)
                if hit is None:
                    value = loader(cache.root)
                    hit = cache.latest = None, value.signature, value
                return project(hit[2])
            result = attempt(query)
            if result is not _FAILED and result is not None:
                return result
        return fallback()
