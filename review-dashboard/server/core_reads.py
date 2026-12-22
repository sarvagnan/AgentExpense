"""Native projections for revision-pinned lookup reads, and the wheel's status."""

from importlib.metadata import PackageNotFoundError, version
import logging
import os
import sys
from threading import Lock

_FAILED = object()


def core_loader():
    if os.environ.get("EXPENSES_CORE") != "0":
        try:
            from agentexpense_core import load_snapshot
        except ImportError:
            return None
        return load_snapshot
    return None


def core_status(application_version):
    """Describe the wheel this server interpreter uses."""
    from check_version import wheel_version

    try:
        installed = version("agentexpense-core")
    except PackageNotFoundError:
        installed = None
    matches = installed == wheel_version(application_version)
    edition = (
        f"{installed} matches app {application_version}"
        if matches
        else f"{installed} differs from app {application_version}"
        if installed
        else f"wheel unavailable for app {application_version}"
    )
    try:
        from agentexpense_core import format3_identity  # noqa: F401
    except ImportError:
        source, mode = "unavailable", "no backend for the SQLite ledger"
    else:
        source, mode = "format 3 store", "Rust format 3 store"
    return matches, installed, source, f"{edition}. Server uses {mode}."


def attempt(query):
    from ledger_lock import LedgerLockTimeout

    try:
        return query()
    except LedgerLockTimeout:
        raise
    except Exception as exc:
        changed = getattr(sys.modules.get("agentexpense_core"), "SnapshotChanged", ())
        if not isinstance(exc, changed):
            # Errors can contain private document fields. A request needs one log line.
            logging.getLogger(__name__).warning(
                "Rust ledger read failed (%s); using Python", type(exc).__name__
            )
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
