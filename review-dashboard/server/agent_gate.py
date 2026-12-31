import os

"""One background isolation check shared by every use of the agent runner."""
from dataclasses import replace
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import time

import agent_check as check
from adapters.base import AdapterError, AdapterPolicyError
from agent import command_for, lookup_names
from agent_programs import PROGRAMS, ProgramUnavailable, identity, version_in

SIGNED_OUT = "The agent isn’t signed in. Run: make agent-login"
# Snapshot policy source once; Python upgrades must not change the key.
POLICY_HASH = hashlib.sha256(Path(check.__file__).read_bytes()).hexdigest()
ADAPTER_HASH = hashlib.sha256(
    b"".join(
        p.read_bytes()
        for p in sorted(Path(__file__).with_name("adapters").glob("*"))
        if p.suffix in (".py", ".mjs")
    )
).hexdigest()


class ReviewCheckBudget:
    def __init__(self, stop, cancel, timeout):
        self.stop, self.cancel = stop, cancel
        self.deadline = (
            float("inf") if timeout is None else time.monotonic() + min(timeout, 180)
        )

    def is_set(self):
        return (
            self.stop.is_set()
            or self.cancel.is_set()
            or time.monotonic() >= self.deadline
        )


def fingerprint(settings, version):
    from adapters import get_adapter, adapter_fingerprint

    adapter = get_adapter(settings)
    description = adapter.describe()
    if settings.adapter == "codex":
        command = command_for(settings, check.OFFLINE_PROMPT, [])
        values = {
            "Codex version": version,
            "isolation flags": command[2 : command.index("-m")],
            "model": settings.model,
            "allow-lists": {
                "sections": sorted(check.DEVELOPER_SECTIONS),
                "nested": sorted(check.NESTED_TOOLS),
                "lookups": sorted(lookup_names(settings)),
                "policy": POLICY_HASH,
            },
        }
    else:
        values = {
            "version": version,
            "adapter policy": adapter_fingerprint(adapter, settings),
            "lookups": sorted(lookup_names(settings)),
            "policy": POLICY_HASH,
        }
    if settings.adapter in PROGRAMS:
        # A self-update or another installation runs the check again.
        values["program"] = list(identity(settings.program()))
    # Hash source for all adapter modules, so parser/transport/extension changes
    # invalidate a cached probe even when the package version stays fixed.
    values.update(
        adapter=settings.adapter,
        pinned_version=description.pinned_version,
        interface_version=description.interface_version,
        model=settings.model,
        effort=settings.effort,
        isolation=description.isolation,
        opt_in=settings.allow_unisolated,
        adapter_sources=ADAPTER_HASH,
    )
    if settings.role == "review":
        from adapters.base import LookupTools
        from bookkeeping_policy import GENERAL, REVIEW
        from core_reads import core_loader

        lookup = LookupTools.for_settings(settings, probe=True)
        sources = [settings.application / path for path in (GENERAL, REVIEW)]
        sources.extend(
            Path(__file__).with_name(name)
            for name in (
                "review_lookup.py",
                "lookups.py",
                "lookup_server.py",
                "core_reads.py",
            )
        )
        core_digest = None
        if loader := core_loader():
            with open(sys.modules[loader.__module__].__file__, "rb") as binary:
                core_digest = hashlib.file_digest(binary, "sha256").hexdigest()
        values.update(
            role="review",
            review_inventory=list(lookup.definitions),
            review_python=lookup.command[0],
            review_core=core_digest,
            review_policy=hashlib.sha256(
                b"".join(path.read_bytes() for path in sources)
            ).hexdigest(),
        )
    return values


class AgentGate:
    def __init__(self, settings):
        self.settings = settings
        self.cache_path = settings.state_dir / (
            "agent-check-review.json"
            if settings.role == "review"
            else "agent-check.json"
        )
        self.lock = threading.Lock()
        self.status_lock = threading.Lock()
        self.stop = threading.Event()
        self.thread = None
        self.login_thread = None
        self.limited = None
        self.generation = 0
        self.login_poll_seconds = 30
        self.state = {
            "state": "unchecked" if settings.role == "review" else "checking",
            "reason": None,
        }

    def status(self):
        with self.status_lock:
            return dict(self.state)

    def set_state(self, state, reason=None):
        with self.status_lock:
            self.state = {"state": state, "reason": reason}

    def start(self):
        if self.thread is None or not self.thread.is_alive():
            self.stop.clear()
            self.thread = threading.Thread(
                target=self._background, name="expense-agent-check", daemon=True
            )
            self.thread.start()
        if self.login_thread is None or not self.login_thread.is_alive():
            self.login_thread = threading.Thread(
                target=self._watch_login, name="expense-agent-login", daemon=True
            )
            self.login_thread.start()

    def close(self):
        deadline = time.monotonic() + 5
        with self.status_lock:
            self.stop.set()
        # A later draft can own the check after the startup thread has exited.
        if self.lock.acquire(timeout=max(0, deadline - time.monotonic())):
            self.lock.release()
        for thread in (self.thread, self.login_thread):
            if thread:
                thread.join(timeout=max(0, deadline - time.monotonic()))

    def _background(self):
        try:
            self.require_ready()
        except ValueError:
            pass  # Health and draft errors expose the same safe reason.

    def _watch_login(self):
        # Signed-out clients cannot submit a draft to discover a new login. This
        # also covers a login expiring after a cached pass, not just startup.
        # Unavailable checks still retry only on the next draft.
        while not self.stop.wait(self.login_poll_seconds):
            # One watcher per server. Always recheck the currently selected Add model.
            primary = self.settings.active_primary()
            gate = self if primary == self.settings else get_gate(primary)
            if gate.status()["state"] in ("signed out", "paused"):
                try:
                    gate.require_ready(force=True)
                except ValueError:
                    pass

    def read_cache(self):
        try:
            value = json.loads(self.cache_path.read_text())
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def save_cache(self, value):
        with self.status_lock:
            if self.stop.is_set():
                raise check.CheckCancelled()
            self.settings.state_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", dir=self.settings.state_dir, delete=False
            ) as handle:
                path = Path(handle.name)
                try:
                    json.dump(value, handle, sort_keys=True)
                    handle.flush()
                    path.replace(self.cache_path)
                finally:
                    path.unlink(missing_ok=True)

    def require_ready(self, *, force=False, cancel=None):
        # The FIFO worker joins a startup check here. Version is read before each
        # run, even after a cached pass, so replacing the binary needs no restart.
        with self.status_lock:
            generation = self.generation
        while not self.lock.acquire(timeout=0.1):
            if cancel is not None and cancel.is_set():
                raise check.CheckCancelled()
        try:
            if self.stop.is_set():
                reason = str(check.CheckCancelled())
                self.set_state("unavailable", reason)
                raise ValueError(reason)
            # Reuse the result we were waiting for, even if it was signed out.
            # Only a subsequent draft retries an uncached authentication failure.
            if generation != self.generation:
                status = self.status()
                if status["state"] == "ready":
                    return
                if self.limited is not None:
                    raise AdapterError(
                        status["reason"], kind="usage_limit", **self.limited
                    )
                raise ValueError(status["reason"])
            self.limited = None
            before = self.status()
            if not force:  # A recheck keeps the reason on screen until it settles.
                self.set_state("checking")
            try:
                self._check(
                    force=force,
                    stop=self.stop
                    if cancel is None
                    else ReviewCheckBudget(
                        self.stop,
                        cancel,
                        self.settings.timeout
                        if self.settings.role == "review"
                        else None,
                    ),
                )
            except check.OfflineFailure as exc:
                if exc.signed_out:
                    reason = SIGNED_OUT + (
                        ""
                        if self.settings.adapter == "codex"
                        else " ADAPTER=" + self.settings.adapter
                    )
                    if self.settings.role == "review":
                        reason = SIGNED_OUT + " ROLE=review"
                    if self.settings.adapter in ("openai", "anthropic"):
                        reason = "The API key is not configured. Set the key environment variable or keyFile named in local.json."
                    self.set_state("signed out", reason)
                    raise ValueError(reason) from None
                self.set_state("paused", str(exc))
                raise ValueError(str(exc)) from None
            except (check.PolicyFailure, ProgramUnavailable) as exc:
                self.set_state("paused", str(exc))
                raise ValueError(str(exc)) from None
            except Exception as exc:
                if cancel is not None and cancel.is_set() and not self.stop.is_set():
                    # One item was stopped or deleted, which says nothing about the agent.
                    self.set_state(**before)
                    generation = None
                    raise check.CheckCancelled() from None
                # No process stderr, prompt contents, paths or schema values escape.
                if isinstance(exc, AdapterError) and exc.kind == "usage_limit":
                    reason = (
                        "Reviewer usage limit reached"
                        if self.settings.role == "review"
                        else "Agent usage limit reached"
                    )
                    self.set_state("unavailable", reason)
                    self.limited = dict(
                        reset_at=exc.reset_at, quota_exhausted=exc.quota_exhausted
                    )
                    raise AdapterError(reason, kind=exc.kind, **self.limited) from None
                detail = (
                    str(exc)
                    if isinstance(exc, check.DiagnosticUnavailable)
                    else type(exc).__name__
                )
                reason = "Agent check unavailable: " + detail
                self.set_state("unavailable", reason)
                raise ValueError(reason) from None
            finally:
                if generation is not None:  # Others waiting run their own check.
                    with self.status_lock:
                        self.generation += 1
        finally:
            self.lock.release()

    def _check(self, *, force=False, stop):
        settings = self.settings
        from adapters import adapter_version, checked, get_adapter, require_isolation

        adapter = get_adapter(settings)
        require_isolation(adapter, settings)
        checked.pop(settings, None)
        with tempfile.TemporaryDirectory(
            dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp"),
            prefix="expense-agent-gate-",
        ) as folder:
            work = Path(folder)
            version = adapter_version(adapter, work, stop=stop)
            values = fingerprint(settings, version)
            key = hashlib.sha256(
                json.dumps(values, sort_keys=True).encode()
            ).hexdigest()
            cached = self.read_cache()
            if (
                cached.get("key") == key
                and cached.get("state") in ("ready", "paused")
                and not (force and cached.get("state") == "paused")
            ):
                if cached["state"] == "ready" and not adapter.signed_in(
                    work, stop=stop
                ):
                    raise check.OfflineFailure([], signed_out=True)
                self.set_state(cached["state"], cached.get("reason"))
                if cached["state"] == "paused":
                    raise check.PolicyFailure(
                        cached.get("reason") or "Agent check paused"
                    )
                checked[settings] = tuple(values.get("program", ()))
                return
            changed = [
                name
                for name in values
                if cached.get("inputs", {}).get(name) != values[name]
            ]
            ledger, old, account = check.fixture(work)
            fixture_settings = replace(
                settings,
                ledger=ledger,
                old_ledger=old
                if "search_old_ledger" in lookup_names(settings)
                else None,
            )
            fixture_adapter = get_adapter(fixture_settings)
            try:
                check.check_review_transport(fixture_settings, work, stop=stop)
                fixture_adapter.offline_check(work, stop=stop)
                if not adapter.signed_in(work, stop=stop):
                    raise check.OfflineFailure([], signed_out=True)
                try:
                    fixture_adapter.live_probe(work, account, stop=stop)
                except check.CheckCancelled:
                    raise
                except Exception:
                    # Expired login during the probe is recoverable on the next
                    # draft, just like signing in after an empty-home check.
                    if not adapter.signed_in(work, stop=stop):
                        raise check.OfflineFailure([], signed_out=True) from None
                    raise
            except check.OfflineFailure as exc:
                if exc.signed_out:
                    raise
                if stop.is_set():
                    raise check.CheckCancelled() from None
                self.pause(key, values, changed, str(exc))
            except (check.PolicyFailure, AdapterPolicyError) as exc:
                if stop.is_set():
                    raise check.CheckCancelled() from None
                self.pause(key, values, changed, str(exc))
            if stop.is_set():
                raise check.CheckCancelled()
            self.save_cache(
                {"key": key, "inputs": values, "state": "ready", "reason": None}
            )
            checked[settings] = tuple(values.get("program", ()))
            self.set_state("ready")

    def pause(self, key, values, changed, detail):
        label = ""
        if program := PROGRAMS.get(self.settings.adapter):
            version = version_in(values.get("Codex version") or values.get("version"))
            label = f"{program.name} {version or 'of an unknown version'}" + (
                "" if version in program.tested else " (untested version)"
            )
            label += (
                " did not pass the isolation check. Tested versions: "
                + ", ".join(program.tested)
                + ". "
            )
        reason = (
            label
            + "Agent paused; changed: "
            + ", ".join(changed or ["isolation check"])
            + ". "
            + detail
        )
        self.save_cache(
            {"key": key, "inputs": values, "state": "paused", "reason": reason}
        )
        raise check.PolicyFailure(reason)


@lru_cache(maxsize=32)
def get_gate(settings):
    return AgentGate(settings)
