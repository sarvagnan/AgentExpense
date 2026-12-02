"""Optional native projections for live and revision-pinned ledger reads."""

from collections import OrderedDict
from contextlib import closing, nullcontext
from importlib.metadata import PackageNotFoundError, version
import logging
import os
import sys
from threading import Lock

from route_timing import cache_lookup

_FAILED = object()


def core_loader():
    if os.environ.get("EXPENSES_CORE") != "0":
        try:
            from agentexpense_core import load_snapshot
        except ImportError:
            return None
        return load_snapshot
    return None


def sqlite_backend(configured=None):
    if configured is None:
        configured = os.environ.get("EXPENSES_STORE_READS") == "sqlite"
    if configured and core_loader():
        import agentexpense_core

        if hasattr(agentexpense_core, "sqlite_read"):
            return agentexpense_core
    return None


def read_source():
    return "sqlite" if sqlite_backend() else "snapshot" if core_loader() else "python"


def core_status(application_version, *, active_sqlite=False):
    """Describe the wheel and the backend selected by this server interpreter."""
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
    if active_sqlite:
        try:
            from agentexpense_core import format3_identity  # noqa: F401
        except ImportError:
            source = "unavailable"
        else:
            source = "format 3 store"
    else:
        source = read_source()
    mode = {
        "sqlite": "Rust SQLite shadow",
        "snapshot": "Rust format 2 snapshot",
        "format 3 store": "Rust format 3 store",
        "python": "Python",
        "unavailable": "no backend for format 3",
    }[source]
    if os.environ.get("EXPENSES_CORE") == "0" and source == "python":
        mode += " (EXPENSES_CORE=0)"
    return matches, installed, source, f"{edition}. Server uses {mode}."


def prepare_review_shadow(root):
    if backend := sqlite_backend():
        # Grant directories are sealed by the server before the MCP process opens them.
        attempt(lambda: backend.sqlite_refresh(root))


class SqliteReads:
    """Bounded projection cache. Always read the dependencies in the query transaction."""

    def __init__(self, root):
        self.root = root
        self.values = OrderedDict()
        self.lock = Lock()

    def cached(self, view, domains, kind, key, fetch):
        ledger, changes = view.version(domains)
        address = ledger, tuple(changes), kind, key
        with self.lock:
            if address in self.values:
                self.values.move_to_end(address)
                cache_lookup(True)
                return self.values[address]
        cache_lookup(False)
        value = fetch()
        with self.lock:
            self.values[address] = value
            if len(self.values) > 128:
                self.values.popitem(last=False)
        return value

    def account(self, view, account):
        return self.cached(
            view,
            ["accounts", "entries", "rules", "statements"],
            "account",
            account,
            lambda: view.account_details_json(account),
        )

    def rule(self, view, identity, allocated, today):
        value = self.cached(
            view,
            ["accounts", "entries"],
            "rule",
            identity,
            lambda: view.rule_input(identity),
        )
        return None if value is None else value.body(identity, allocated, today)

    def review(self, view, identity):
        return self.cached(
            view,
            ["accounts", "entries", "statements"],
            "review",
            identity,
            lambda: view.review_data(identity),
        )

    def read(self, backend, project, fallback, *, sealed=False):
        from ledger_lock import ledger_lock

        def query():
            view = (
                backend.sqlite_read(self.root, sealed=True)
                if sealed
                else backend.sqlite_read(self.root, projections_only=True)
            )
            if view is None and not sealed:
                with ledger_lock(self.root):
                    backend.sqlite_refresh(self.root, inventory=False)
                    view = backend.sqlite_read(self.root)
            if view is not None:
                with closing(view):
                    return project(view)
            return _FAILED

        result = attempt(query)
        if result is not _FAILED and result is not None:
            return result
        with nullcontext() if sealed else ledger_lock(self.root):
            return fallback()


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


def read_live(cache, project, fallback, *, locked=False):
    """The ledger lock serializes snapshot rebuilds, including inside other reads."""
    from ledger_lock import ledger_lock

    loader = core_loader()
    latest = attempt(lambda: cache.hit(None, lambda _: True)) if loader else None
    if latest is not None and latest is not _FAILED:
        result = attempt(lambda: project(latest[2]))
        if result is not _FAILED and result is not None:
            cache_lookup(True)
            return result
    with nullcontext() if locked else ledger_lock(cache.root):
        if loader and latest is None:

            def query():
                # Account details reaches this code under the lock already.
                hit = None if locked else cache.hit(None, lambda _: True)
                cache_lookup(hit is not None)
                if hit is None:
                    value = loader(cache.root)
                    hit = cache.latest = None, value.signature, value
                return project(hit[2])

            result = attempt(query)
            if result is not _FAILED and result is not None:
                return result
        return fallback()
