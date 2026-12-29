"""Ledger-wide durable outage episodes. Clock is injected by offline tests."""

import hashlib
from datetime import datetime, timedelta, timezone
import json
import os
import threading


def quota_key(profile):
    # Effort changes and role changes do not create a new allowance.
    identity = (
        ["group", profile.quota_group]
        if profile.quota_group
        else [
            profile.adapter,
            profile.model,
            profile.api_options,
            str(profile.agent_home),
        ]
    )
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


class Quotas:
    """Shared by both lanes of the one worker that owns the ledger."""

    def __init__(self, root):
        self.path = root / "drafts/agent-quotas.json"
        self.lock = threading.RLock()
        try:
            self.limits = json.loads(self.path.read_text())
        except FileNotFoundError:
            self.limits = {}

    def update(self, key, value):
        with self.lock:
            if value is None:
                self.limits.pop(key, None)
            else:
                self.limits[key] = value
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix(".tmp")
            with temp.open("w") as handle:
                json.dump(self.limits, handle)
                handle.flush()
                os.fsync(handle.fileno())
            temp.replace(self.path)


def deadline(now, delay, reset_at):
    if reset_at:
        try:
            reset = datetime.fromisoformat(reset_at.replace("Z", "+00:00"))
            if reset.tzinfo and reset > now:
                return reset
        except (ValueError, AttributeError):
            pass
    return now + timedelta(seconds=delay)


class AgentPause:
    def __init__(self, root, clock=None, *, settings=None, quotas=None):
        self.primary = self.current = settings
        self.quotas = quotas or Quotas(root)
        review = settings is not None and settings.role == "review"
        self.path = (
            root
            / "drafts"
            / ("weekly-review/agent-pause.json" if review else "agent-pause.json")
        )
        self.profile = settings.pause_key() if settings else None
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.mutex = threading.RLock()
        self.check_thread = None
        self.on_finished = lambda: None
        try:
            self.value = json.loads(self.path.read_text())
        except FileNotFoundError:
            self.value = {}
        if (
            self.profile
            and self.value.get("profile", None if review else self.profile)
            != self.profile
        ):
            self.value = {}

    def write(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        with temp.open("w") as handle:
            value = (
                {**self.value, "profile": self.profile} if self.profile else self.value
            )
            json.dump(value, handle)
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(self.path)

    def candidates(self, selection=None, profiles=None):
        from settings import profile_selection

        primary = self.primary
        if not primary or not primary.available_profiles:
            yield primary
            return
        if profiles is None:
            primary = primary.profile_snapshot()
        else:
            from dataclasses import replace

            primary = replace(primary, available_profiles=profiles, catalog=None)
        pair, chains = selection or profile_selection(
            primary.ledger, primary.available_profiles
        )
        yield primary.chosen_primary(pair)
        for index in chains.get(primary.role, []):
            yield primary.approved_profile(index)

    def routes(self, selection=None, profiles=None):
        now = self.clock()
        choices = []
        with self.quotas.lock:
            for candidate in self.candidates(selection, profiles):
                limit = self.quotas.limits.get(quota_key(candidate))
                if limit and datetime.fromisoformat(limit["resumes_at"]) <= now:
                    limit = None
                choices.append((candidate, limit))
        return choices

    def select(self, pin=None, *, prepared=False):
        """Only the worker selects. Status reads must never change an in-flight job."""
        if not self.primary or not self.primary.available_profiles:
            return self.primary
        choices = self.routes()
        # Keep the attempted primary with this call, even if Settings changes
        # before the provider reports a failure.
        primary = choices[0][0]
        self.profile = primary.pause_key()
        eligible = [c for c, limit in choices if not limit]
        self.current = next(
            (
                c
                for c, limit in choices
                if pin == c.pause_key() and (prepared or not limit)
            ),
            eligible[0] if eligible else primary,
        )
        return self.current

    def details(self, selection=None, profiles=None):
        from agent_gate import get_gate
        from adapters import status_details

        if not self.primary:
            return {}
        if not self.primary.available_profiles:
            return {**get_gate(self.primary).status(), **status_details(self.primary)}
        from settings import profile_display

        if profiles is None:
            profiles = self.primary.profile_snapshot().available_profiles
        display = profile_display(profiles)
        choices = self.routes(selection, profiles)
        available = next((c for c, limit in choices if not limit), None)
        primary = choices[0][0]
        selected = available or primary
        effective = {**get_gate(selected).status(), **status_details(selected)}
        if selected != primary:
            # ROLE=review and the unqualified login both resolve the primary.
            effective["login_command"] = "make agent-login ADAPTER=" + selected.adapter
        return dict(
            **effective,
            routing=[
                dict(
                    **display(vars(c)),
                    until=limit["resumes_at"] if limit else None,
                    active=c == available,
                    state=get_gate(c).status()["state"],
                )
                for c, limit in choices
            ],
        )

    def reject(self, exc):
        if (
            exc.kind != "usage_limit"
            or not self.primary
            or not self.primary.available_profiles
            or not getattr(exc, "quota_exhausted", True)
        ):
            self.fail(exc.kind, exc.reset_at)
            return
        key = quota_key(self.current)
        with self.quotas.lock:
            count = self.quotas.limits.get(key, {}).get("attempt", 0) + 1
            reset = deadline(
                self.clock(), (900, 1800, 3600)[min(count - 1, 2)], exc.reset_at
            )
            self.quotas.update(
                key,
                dict(
                    kind="usage_limit",
                    reason="usage limit",
                    attempt=count,
                    resumes_at=reset.isoformat(),
                ),
            )
        with self.mutex:
            if self.value:
                self.value = {}
                self.write()

    def status(self):
        episode = self.episode()
        if episode and (
            episode["kind"] == "auth"
            or self.clock() < datetime.fromisoformat(episode["resumes_at"])
        ):
            return episode
        if self.primary and self.primary.available_profiles and self.quotas.limits:
            choices = self.routes()
            if all(limit for _, limit in choices):
                return dict(
                    min(
                        (v for _, v in choices),
                        key=lambda v: datetime.fromisoformat(v["resumes_at"]),
                    )
                )
        return episode

    def episode(self):
        with self.mutex:
            if not self.value.get("kind"):
                return None
            if (
                self.primary
                and self.primary.available_profiles
                and self.value.get("profile", self.primary.pause_key())
                != self.primary.active_primary().pause_key()
            ):
                return None
            return {
                key: self.value.get(key)
                for key in ("kind", "reason", "resumes_at", "attempt")
            }

    def fail(self, kind, reset_at=None, reason=None):
        if kind == "bad_answer":
            return
        with self.mutex:
            attempt = (
                self.value.get("attempt", 0) + 1
                if self.value.get("kind") == kind
                and self.value.get("profile") == self.profile
                else 1
            )
            delay = (
                (900, 1800, 3600)[min(attempt - 1, 2)]
                if kind == "usage_limit"
                else (5, 15, 45, 900)[(attempt - 1) % 4]
                if kind == "transient"
                else 30
            )
            resume = deadline(self.clock(), delay, reset_at)
            self.value = dict(
                profile=self.profile,
                kind=kind,
                attempt=attempt,
                resumes_at=resume.isoformat(),
                reason=reason
                or {
                    "usage_limit": "usage limit",
                    "transient": "connection interrupted",
                    "auth": "sign-in or self-check needed",
                }[kind],
            )
            self.write()

    def blocked(self, gate=None):
        value = self.status() or {}
        if not value.get("kind"):
            return False
        if self.clock() < datetime.fromisoformat(value["resumes_at"]):
            return True
        if value["kind"] != "auth":
            return False
        if gate is None:
            return True
        # Gate checks can take time; never hold the pause mutex across diagnostics.
        try:
            gate.require_ready(force=True)
        except ValueError as exc:
            if getattr(exc, "kind", None) == "usage_limit":
                self.reject(exc)
                return True
            self.fail("auth", reason=value["reason"])
            return True
        self.success()
        return False

    def tick(self, gate=None):
        with self.mutex:
            episode = self.episode()
            due = (
                episode
                and episode["kind"] == "auth"
                and self.clock() >= datetime.fromisoformat(episode["resumes_at"])
            )
            if due and (not self.check_thread or not self.check_thread.is_alive()):
                if gate is None:
                    from agent_gate import get_gate

                    gate = get_gate(self.select())

                def recheck():
                    try:
                        self.blocked(gate)
                    finally:
                        self.on_finished()

                self.check_thread = threading.Thread(
                    target=recheck, name="expense-pause-recheck", daemon=True
                )
                self.check_thread.start()

    def success(self):
        if self.current and self.quotas.limits:
            key = quota_key(self.current)
            with self.quotas.lock:
                limit = self.quotas.limits.get(key)
                if (
                    limit
                    and datetime.fromisoformat(limit["resumes_at"]) <= self.clock()
                ):
                    self.quotas.update(key, None)
        with self.mutex:
            if self.value:
                self.value = {}
                self.write()
