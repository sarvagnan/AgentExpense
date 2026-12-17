"""One durable FIFO worker per ledger, independent of HTTP request lifetimes."""

from contextlib import suppress
from datetime import datetime, timedelta
from decimal import Decimal
import fcntl
import logging
from pathlib import Path
import subprocess
import threading
import time

from starlette.exceptions import HTTPException

import agent
import agent_timeouts
from daily_refresh import DailyRefresh
from outcomes import queue_outcome, OutcomeTransaction
from agent import now
from transactions import (
    BalanceRefusal,
    Transaction,
    AccountError,
    ProposalError,
    LedgerBusy,
    clean,
    command_failure,
    ledger_lock,
    refresh,
)
from ledger_lock import (
    LedgerLockTimeout,
    REQUEST_LOCK_WAIT,
    ledger_contended,
    lock_progress,
    remaining_wait,
    request_deadline,
)
from ledger_writer import LedgerWriter, StoreBusy, supported
import route_timing
import save_timing
from save_progress import observe_lock


# FileNotFoundError passes through too: endpoints answer a missing item with their own 404 or 409.
# So does HTTPException, which an operation raises for its own answer (intake's state checks).
REFUSALS = (
    ValueError,
    TypeError,
    KeyError,
    ArithmeticError,
    FileNotFoundError,
    HTTPException,
    LedgerLockTimeout,
)


def draft_kind(draft):
    """The user action a queued draft saves (its save timing kind)."""
    return (
        "ledger-fix"
        if draft.get("ledger_fix")
        else "edit"
        if draft.get("correction")
        else "bill"
        if draft.get("bill_request")
        else "usual"
        if draft.get("usual_payment")
        else "hand-add"
        if draft.get("finished_by")
        else "add"
    )


# The page's visible-response limit: a call still waiting then says so.
ANNOUNCE_AFTER = 0.1


def earlier_adds(drafts, current, *, identities=None):
    """Read a bounded hint afresh for each Add attempt, including owner replies."""
    if not current.get("saved_at") or draft_kind(current) != "add":
        return []
    submitted = datetime.fromisoformat(current["saved_at"])
    waiting = []
    for draft in drafts.all(release_expired_claim=False):
        if (
            draft["state"] != "question"
            or draft["id"] == current["id"]
            or draft_kind(draft) != "add"
            or not draft.get("runs")
            or not draft.get("saved_at")
            or draft.get("trashed_at")
            or draft.get("discard_requested")
            or draft.get("committed_result")
        ):
            continue
        earlier = datetime.fromisoformat(draft["saved_at"])
        if submitted - timedelta(days=1) <= earlier < submitted:
            waiting.append((earlier, draft))
    hints = []
    for _, draft in sorted(waiting, key=lambda pair: pair[0], reverse=True)[:5]:
        description = draft.get("description") or draft.get("text") or ""
        if identities is not None:
            identities.append(draft["id"])
        hints.append(
            dict(submitted=draft["client_time"][:10], summary=description[:160])
        )
    return hints


def prepare_add_choices(
    transaction: Transaction, answer: dict
) -> tuple[dict, list[dict]]:
    """Only simple purchases whose complete differences fit on the card."""
    pair = answer.get("entry")
    if not isinstance(pair, dict) or set(pair) != {"first", "second"}:
        return answer, []
    question = dict(answer, entry=None)
    if answer.get("new-accounts") or answer.get("billing-period"):
        return question, []
    choices: list[dict] = []
    for key in ("first", "second"):
        candidate: dict = dict(answer, status="ready", question=None, entry=pair[key])
        try:
            prepared = transaction.prepare(candidate, person=False)
        except (ValueError, TypeError, ArithmeticError, KeyError):
            return question, []
        entry = candidate["entry"]
        lines = entry["postings"]
        if (
            prepared["new_accounts"]
            or entry["status"] != "confirmed"
            or len(lines) != 2
            or any(line["cost"] for line in lines)
            or lines[0]["commodity"] != lines[1]["commodity"]
            or not lines[0]["account"].startswith("Expenses:")
            or not lines[1]["account"].startswith(("Assets:", "Liabilities:"))
            or Decimal(lines[1]["amount"]) >= 0
            or entry.get("original-amount")
            or entry.get("classification")
            or any((entry.get("extensions") or {}).values())
        ):
            return question, []
        choices.append(candidate)
    a, b = (choice["entry"] for choice in choices)
    if any(
        a.get(k) != b.get(k)
        for k in a.keys() | b.keys()
        if k not in ("date", "postings")
    ):
        return question, []
    if a["postings"][0]["commodity"] != b["postings"][0]["commodity"]:
        return question, []
    differences = [
        a["date"] != b["date"],
        Decimal(a["postings"][0]["amount"]) != Decimal(b["postings"][0]["amount"]),
        *(
            left["account"] != right["account"]
            for left, right in zip(a["postings"], b["postings"], strict=True)
        ),
    ]
    if sum(differences) != 1:
        return question, []
    return question, choices


def needs_agent(draft):
    """A queued draft whose next step is an agent run (the agent lane's work)."""
    return bool(
        draft.get("ledger_fix")
        or not (draft.get("proposal") or draft.get("bill_request"))
    )


class SaveFailed(ValueError):
    """A checked operation failed outside its own refusals (a failed verification or jj
    command, a file error). Its transaction has rolled back; the request answers 409 with
    this one-line reason instead of a bare 500, and the log keeps the traceback."""


def refusal(exc, kind):
    """The exception a worker.call endpoint answers with: refusals as they are, anything else
    as SaveFailed with a one-line reason."""
    if isinstance(exc, REFUSALS):
        return exc
    import logging

    logging.getLogger(__name__).error("%s failed and was not saved", kind, exc_info=exc)
    if isinstance(exc, subprocess.CalledProcessError):
        reason = command_failure(exc)
    else:
        reason = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:300]
    return SaveFailed(
        f"The ledger could not save this change ({reason}). Try again; if it fails again, run make doctor."
    )


class Wake(threading.Event):
    """The worker's producer event, which also wakes the agent lane."""

    def __init__(self, lane):
        super().__init__()
        self.lane = lane

    def set(self):
        super().set()
        self.lane.set()


class Worker:
    def __init__(self, settings, drafts):
        self.settings, self.drafts = settings, drafts
        # The agent lane runs model work beside this FIFO line (start); the slot keeps
        # one agent run per ledger at a time.
        self.agent_wake, self.agent_thread = threading.Event(), None
        self.agent_slot, self.barrier = threading.Lock(), None
        # The draft each thread is running ("line", "agent"), set as start_draft claims it.
        self.running = {}
        self.stop_event = threading.Event()
        self.wake: threading.Event = Wake(self.agent_wake)
        self.thread = None
        self.clock = time.monotonic
        self.calls = []
        self.receipt_cancellations = {}
        self.active_sqlite = False
        self.retry_interval = 30
        self.daily_refresh = DailyRefresh(settings)
        from agent_pause import AgentPause

        self.pause = AgentPause(settings.ledger, settings=settings)
        self.review_pause = AgentPause(
            settings.ledger,
            settings=settings.for_role("review"),
            quotas=self.pause.quotas,
        )
        self.pause.on_finished = lambda: self.wake.set()
        from weekly_review_service import WeeklyReview

        self.weekly = WeeklyReview(
            settings, self.review_pause, self.stop_event, clock=lambda: self.clock()
        )

    def here(self, operation, kind="call"):
        """Run a human operation on the calling thread with call's timing and refusals:
        only for work that commits nothing, so it need not wait for the FIFO."""
        try:
            with save_timing.operation(kind):
                return operation()
        except Exception as exc:
            raise refusal(exc, kind) from exc

    def call(self, operation, kind="call", *, after_reply=(), announce=False):
        """Run a checked human operation on this ledger's FIFO worker.

        The service owns locking/recovery/audit. An unsent or interrupted HTTP
        request can retry its durable idempotency key. Offline hosts without a
        worker execute synchronously through the same service. `kind` names the
        operation in its save timing line. `announce` reports the wait after
        ANNOUNCE_AFTER instead of after the request's lock wait.
        """
        if not self.thread:
            return self.here(operation, kind)
        done = threading.Event()
        job = dict(
            queued_at=now(),
            operation=operation,
            done=done,
            kind=kind,
            after_reply=after_reply,
            timing=save_timing.queued(),
            route_timing=route_timing.current.get(),
            request=request_deadline.get() is not None,
        )
        with self.drafts.mutex:
            if self.stop_event.is_set():
                raise ValueError("The server is stopping; retry this action")
            self.calls.append(job)
            job["progress"] = lock_progress.get()
        self.wake.set()
        if announce and not done.wait(ANNOUNCE_AFTER):
            with self.drafts.mutex:
                if job in self.calls and (notify := job["progress"]):
                    job["waiting"] = True
                    with suppress(Exception):
                        notify("Waiting for the earlier action.")
        wait = remaining_wait()
        contended_once = False
        while not done.wait(wait):
            contended = ledger_contended(self.settings.ledger, external_only=True)
            with self.drafts.mutex:
                if job not in self.calls:
                    break
                if contended and contended_once:
                    self.calls.remove(job)
                    raise LedgerLockTimeout
                if (notify := job["progress"]) and not job.get("waiting"):
                    job["waiting"] = True
                    with suppress(Exception):
                        notify("Waiting for the earlier action.")
            contended_once = contended
            wait = 1 if contended else REQUEST_LOCK_WAIT
        done.wait()  # A picked-up operation reports its checked result.
        error = job.get("error")
        if isinstance(error, Exception):
            raise refusal(error, kind) from error
        return job["result"]

    def cancel_receipt(self, entry_id):
        with self.drafts.mutex:
            signal = self.receipt_cancellations.get(entry_id)
            if signal:
                signal.set()

    def start(self):
        self.lease = (self.drafts.root / ".worker.lock").open("a+b")
        try:
            fcntl.flock(self.lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lease.close()
            raise RuntimeError("Another expense worker already owns this ledger")
        from corrections import recover_pending
        from review_decisions import owner_transaction, recover_owner

        try:
            from ledger_manifest import sqlite_identity

            if bool(sqlite_identity(self.settings.ledger)) != self.active_sqlite:
                raise ValueError(
                    "The ledger format changed. Restart the dashboard server."
                )
            if not self.active_sqlite:
                owner = owner_transaction(self.settings)
                if owner.journal.exists():
                    with ledger_lock(owner.root):
                        recover_owner(owner)
                recover_pending(self.settings, self.drafts)
                self.cleanup_saved_journals()
            self.weekly.sweep_workspaces()
        except BaseException:
            self.lease.close()
            raise
        if not self.active_sqlite:
            self.recover_queue()
        self.sqlite_ready = threading.Event() if self.active_sqlite else None
        self.sqlite_error = None
        self.thread = threading.Thread(
            target=self.loop, name="expense-drafts", daemon=True
        )
        # Named before the loop starts, so the loop never runs an agent itself.
        self.agent_thread = threading.Thread(
            target=self.agent_loop, name="expense-agent", daemon=True
        )
        if statements := getattr(self, "statements", None):
            statements.defer_agent = lambda: (
                threading.current_thread() is not self.agent_thread
            )
        self.thread.start()
        if self.sqlite_ready:
            self.sqlite_ready.wait()
            if self.sqlite_error:
                self.thread.join()
                self.lease.close()
                raise self.sqlite_error
        # After recovery: the lane takes queued agent work the loop leaves to it.
        self.agent_thread.start()

    def recover_queue(self):
        self.drafts.purge()
        if statements := getattr(self, "statements", None):
            statements.recover_work()
        for draft in self.drafts.all():
            if draft.pop("discard_requested", None):
                self.drafts.put(draft)
            if draft.get("receipt_reading", {}).get("state") == "reading":
                reading = draft["receipt_reading"]
                reading.update(state="queued", consecutive_timeouts=0)
                if reading.get("run", {}).get("end") is None and reading.get("run"):
                    reading["run"].update(
                        end=now(),
                        outcome="interrupted",
                        error="Server restarted during receipt reading",
                    )
                    reading.setdefault("runs", []).append(reading["run"])
                self.drafts.put(draft)
            if (
                draft["state"] != "added"
                and draft.get("ledger_fix", {}).get("state") == "resolved"
            ):
                draft.update(state="question", error=None)
                self.drafts.put(draft)
            if draft["state"] == "working":
                draft["state"] = "queued"
                for run in draft["runs"]:
                    if run["end"] is None:
                        run.update(
                            end=now(),
                            outcome="interrupted",
                            error="Server restarted during agent run",
                        )
                        agent_timeouts.reset(draft)
                self.drafts.put(draft)

    def close(self):
        self.stop_event.set()
        for signal in self.receipt_cancellations.values():
            signal.set()
        self.wake.set()
        with self.drafts.mutex:
            for job in self.calls:
                job["error"] = ValueError(
                    "The server stopped before this action; retry it"
                )
                job["done"].set()
            self.calls.clear()
        if self.thread:
            # Keep the worker lease until the thread exits. No detached second
            # worker may start while an agent or ledger transaction is still running.
            self.thread.join()
        if self.agent_thread and self.agent_thread.ident:
            self.agent_thread.join()
        if self.pause.check_thread:
            self.pause.check_thread.join()
        self.lease.close()

    def sweep_retention(self):
        if not getattr(self, "retention", None):
            return
        import logging

        try:
            with save_timing.operation("retention-sweep"):
                self.retention.sweep()
        except subprocess.CalledProcessError as exc:
            # jj could not read the ledger (for example a test fixture that is not a
            # repository): the sweep retries in 30 s, and says why in one line.
            logging.warning("Retention sweep deferred: %s", command_failure(exc))
        except Exception:
            logging.exception("Retention sweep deferred")

    def cleanup_saved_journals(self):
        stores = [(self.drafts, "added")]
        statements = getattr(self, "statements", None)
        if statements:
            stores.append((statements, "applied"))
        for store, state in stores:
            for journal in store.root.glob("*/transaction.json"):
                try:
                    with ledger_lock(self.settings.ledger, blocking=False):
                        draft = store.get(journal.parent.name)
                        if draft["state"] == state and draft.get("committed_result"):
                            Transaction(self.settings, store, draft).finish_saved()
                            if store is statements:
                                statements.remove_files(draft)
                except BlockingIOError:
                    return
                except FileNotFoundError:
                    continue
                except Exception:
                    logging.getLogger(__name__).exception(
                        "Saved transaction journal recovery deferred"
                    )

    def idle_delay(self, next_maintenance):
        """Sleep until the earliest condition that has no queue producer event."""
        from datetime import datetime

        delays = [max(0, next_maintenance - self.clock())]
        if pause := self.pause.status():
            remaining = (
                datetime.fromisoformat(pause["resumes_at"]) - self.pause.clock()
            ).total_seconds()
            if remaining > 0:
                delays.append(remaining)
        with self.drafts.mutex:
            at = self.drafts.clock()
            for draft in self.drafts.all():
                if claim := draft.get("claim"):
                    delays.append(
                        max(
                            0,
                            (
                                datetime.fromisoformat(claim["expires_at"]) - at
                            ).total_seconds(),
                        )
                    )
                elif (
                    draft["state"] == "queued"
                    and not (
                        self.agent_thread
                        and (
                            needs_agent(draft)
                            or self.barrier
                            and (draft["queued_at"], draft["id"]) > self.barrier
                        )
                    )
                    and not draft.get("discard_requested")
                    and supported(draft_kind(draft), self.active_sqlite)
                    and (
                        draft.get("bill_request")
                        or draft.get("finished_by")
                        or draft.get("proposal")
                        or not self.pause.blocked()
                    )
                ):
                    # all() can expire a claim between work inspection and this
                    # deadline calculation. Rescan that now-ready item at once.
                    delays.append(0)
        if statements := getattr(self, "statements", None):
            with statements.mutex:
                if supported("statement-apply", self.active_sqlite) and any(
                    s["state"] == "applying"
                    and s.get("waiting")
                    and not s.get("discarded_until")
                    for s in statements.all()
                ):
                    delays.append(0.5)
        return min(delays)

    def loop(self):
        if self.active_sqlite:
            try:
                from format3_server import initialize

                retention = getattr(self, "retention", None)
                initialize(
                    self.settings.ledger,
                    self.drafts,
                    retention=retention,
                    statements=getattr(self, "statements", None),
                    retain_handle=True,
                )
                self.recover_queue()
                if retention:
                    # Lifespan starts data publication after sqlite_ready, so this sweep owns the lock first.
                    self.sweep_retention()
                    retention.next_sweep = time.monotonic() + 30
            except BaseException as exc:
                self.sqlite_error = exc
                return
            finally:
                self.sqlite_ready.set()
        next_maintenance = 0
        while not self.stop_event.is_set():
            # Clear before inspecting work. A producer setting the event during
            # inspection is retained through wait; no poll and no lost wakeup.
            self.wake.clear()
            self.agent_wake.set()
            weekly = getattr(self, "weekly", None)
            if weekly and not weekly.recover():
                self.wake.wait(0.5)
                continue
            maintenance = self.clock() >= next_maintenance
            if maintenance:
                next_maintenance = self.clock() + 30
                if not self.active_sqlite:
                    self.cleanup_saved_journals()
                self.sweep_retention()
                from data_refresh import get as data_job

                data = data_job(self.settings.ledger)
                if not self.active_sqlite or data:
                    self.daily_refresh.tick()
                if data:
                    try:
                        data.tick()
                    except Exception:
                        import logging

                        logging.exception("Dashboard data refresh deferred")
                if self.active_sqlite:
                    try:
                        from format3_server import sync_snapshot

                        sync_snapshot(self.settings)
                    except Exception:
                        import logging

                        logging.exception("Sync snapshot deferred")
            if getattr(self, "ledger_check", None):
                try:
                    self.ledger_check.tick()
                except Exception:
                    import logging

                    logging.exception("Ledger check deferred")
            if getattr(self, "update_notice", None):
                try:
                    self.update_notice.tick()
                except Exception:
                    import logging

                    logging.exception("Update check deferred")
            self.drafts.purge()
            # The line thread must not overwrite the agent lane's in-flight model.
            self.pause.tick()
            if supported("outcome", self.active_sqlite):
                self.flush_audits()
            draft, job, reading, before = self.next_work(
                "line" if self.agent_thread else None
            )
            # Statement extraction/apply can take time. Keep draft reads and
            # cancellation available while this single worker performs it.
            if (
                supported("statement-apply", self.active_sqlite)
                and (statements := getattr(self, "statements", None))
                and statements.work(
                    self.stop_event,
                    before=before,
                    lane="line" if self.agent_thread else None,
                )
            ):
                continue
            if reading:
                self.run_reading(reading)
                continue
            if job:
                with self.drafts.mutex:
                    if job not in self.calls:
                        continue
                    self.calls.remove(job)
                token = request_deadline.set(
                    time.monotonic() + REQUEST_LOCK_WAIT if job["request"] else None
                )
                route_token = route_timing.current.set(job["route_timing"])
                progress_token = lock_progress.set(job["progress"])
                try:
                    if job.get("waiting") and (notify := lock_progress.get()):
                        with suppress(Exception):
                            notify("Saving…")
                    while not self.stop_event.is_set():
                        try:
                            with save_timing.operation(
                                job["kind"],
                                queued_at=job["queued_at"],
                                queue=job["timing"],
                            ):
                                job["result"] = job["operation"]()
                            break
                        except LedgerBusy:
                            remaining = remaining_wait()
                            if remaining == 0:
                                raise LedgerLockTimeout from None
                            self.stop_event.wait(
                                self.retry_interval
                                if remaining is None
                                else min(self.retry_interval, remaining)
                            )
                    if "result" not in job:
                        raise ValueError(
                            "The server stopped before this correction; retry it"
                        )
                except Exception as exc:
                    job["error"] = exc
                finally:
                    lock_progress.reset(progress_token)
                    route_timing.current.reset(route_token)
                    request_deadline.reset(token)
                    job["done"].set()
                if "result" in job:
                    for project in job["after_reply"]:
                        try:
                            project()
                        except Exception:
                            import logging

                            logging.exception("Saved draft projection failed")
                continue
            timing = None
            if draft:
                draft, timing = self.start_draft(
                    draft, lane="line" if self.agent_thread else None
                )
                if not draft:
                    continue
            if not draft:
                if weekly and not self.agent_thread and weekly.tick():
                    continue
                delay = self.idle_delay(next_maintenance)
                if weekly and not self.agent_thread:
                    delay = min(delay, weekly.delay())
                self.wake.wait(delay)
                continue
            try:
                self.run_draft(draft, timing)
            finally:
                self.running.pop("line", None)

    def runnable(self, d):
        # Format 3 leaves items of unopened actions queued; they neither spin a loop nor block others.
        return (
            d["state"] == "queued"
            and not d.get("claim")
            and not d.get("discard_requested")
            and supported(draft_kind(d), self.active_sqlite)
            and (
                d.get("bill_request")
                or d.get("finished_by")
                or d.get("proposal")
                or not self.pause.blocked()
            )
        )

    def next_work(self, lane):
        """The oldest work for a lane: "agent" (model runs), "line" (everything else)
        or None (one thread for both, as when a test drives loop() directly)."""
        runnable = self.runnable
        with self.drafts.mutex:
            # The oldest runnable agent draft is the line's barrier: its agent judges the
            # ledger before later drafts and statement work, so they commit after it. While
            # an agent draft runs, the line starts no draft or statement work at all.
            barrier = None
            if lane == "line":
                self.barrier = barrier = (
                    ("", "")
                    if self.running.get("agent")
                    else min(
                        (
                            (d["queued_at"], d["id"])
                            for d in self.drafts.all()
                            if needs_agent(d) and runnable(d)
                        ),
                        default=None,
                    )
                )
            queued = sorted(
                (
                    d
                    for d in self.drafts.all()
                    if runnable(d)
                    and lane != ("line" if needs_agent(d) else "agent")
                    and (barrier is None or (d["queued_at"], d["id"]) < barrier)
                ),
                key=lambda d: (d["queued_at"], d["id"]),
            )
            draft = queued[0] if queued else None
            job = self.calls[0] if self.calls and lane != "agent" else None
            if job and draft and draft["queued_at"] <= job["queued_at"]:
                job = None
            before = job["queued_at"] if job else draft["queued_at"] if draft else None
            readings = sorted(
                (
                    d
                    for d in self.drafts.all()
                    if d.get("receipt_reading", {}).get("state")
                    in {"line": ("ready",), "agent": ("queued",)}.get(
                        lane, ("queued", "ready")
                    )
                    and not self.pause.blocked()
                    and supported("receipt-details", self.active_sqlite)
                ),
                key=lambda d: (d["receipt_reading"]["queued_at"], d["id"]),
            )
            reading = (
                readings[0]
                if readings
                and (not before or readings[0]["receipt_reading"]["queued_at"] < before)
                else None
            )
            if reading:
                before = reading["receipt_reading"]["queued_at"]
            if barrier and (before is None or barrier[0] < before):
                before = barrier[0]  # "" while an agent draft runs: no statement work.
        return draft, job, reading, before

    def run_reading(self, reading):
        try:
            from receipts import read

            with save_timing.operation(
                "receipt-details",
                queued_at=reading["receipt_reading"].get("queued_at"),
            ):
                read(self, reading)
        except LedgerBusy:
            try:
                reading = self.drafts.get(reading["id"], include_discarded=True)
            except FileNotFoundError:
                return
            reading["receipt_reading"]["state"] = "ready"
            reading["waiting"] = (
                "Waiting for a clean ledger before saving receipt details"
            )
            self.drafts.put(reading)
            self.stop_event.wait(self.retry_interval)
        except Exception as exc:
            try:
                reading = self.drafts.get(reading["id"], include_discarded=True)
            except FileNotFoundError:
                return
            reading["waiting"] = None
            reading["receipt_reading"].update(
                state="unreadable",
                message="The receipt details could not be saved. Use Edit entry.",
                error=str(exc),
            )
            self.drafts.put(reading)

    def start_draft(self, draft, lane=None):
        with self.drafts.mutex:
            try:
                draft = self.drafts.get(draft["id"])
            except FileNotFoundError:
                return None, None
            if (
                draft["state"] != "queued"
                or draft.get("claim")
                or draft.get("discard_requested")
                or lane == "agent"
                and self.line_ahead(draft)
                or lane == "line"
                and self.running.get("agent")
            ):
                return None, None
            timing = self.drafts.save_requests.pop(draft["id"], None)
            draft.update(state="working", waiting=None)
            self.drafts.put(draft)
            if lane:
                self.running[lane] = draft["id"]
        return draft, timing

    def run_draft(self, draft, timing):
        try:
            kind = draft_kind(draft)
            target = f"drafts/{draft['id']}@{draft.get('save_attempt') or draft['queued_at']}"
            with (
                observe_lock(self.drafts.save_progress, target),
                save_timing.operation(
                    kind, queued_at=draft.get("queued_at"), queue=timing
                ),
            ):
                self.process(draft)
        except Exception as exc:
            with self.drafts.mutex:
                if draft.get("ledger_fix"):
                    # The proposer merges a fresh draft while the checker can resolve it.
                    draft = self.drafts.get(draft["id"], include_discarded=True)
                    if (
                        draft["ledger_fix"].get("state") == "resolved"
                        or draft.get("discard_requested")
                        or draft.get("trashed_at")
                    ):
                        return
                if self.stop_event.is_set() and isinstance(exc, agent.AgentFailure):
                    # Cancellation during shutdown is interrupted work, not an
                    # expense failure. Resume this FIFO position after restart.
                    draft.update(state="queued", error=None, waiting=None)
                    agent_timeouts.reset(draft)
                    if draft["runs"]:
                        draft["runs"][-1].update(
                            outcome="interrupted",
                            error="Server stopped during agent run",
                        )
                    self.drafts.put(draft)
                    return
                if isinstance(exc, agent.AgentFailure) and exc.kind == "timeout":
                    exhausted = agent_timeouts.failed(draft, exc.kind)
                    if not exhausted:
                        draft.update(state="queued", error=None, waiting=None)
                        self.drafts.put(draft)
                        return
                    exc = ValueError(
                        agent_timeouts.reason(
                            self.settings.timeout,
                            fix=bool(draft.get("ledger_fix")),
                            attachments=bool(draft.get("files")),
                        )
                    )
                    if draft.get("ledger_fix"):
                        draft["ledger_fix"].update(state="failed", message=str(exc))
                elif isinstance(exc, agent.AgentFailure):
                    agent_timeouts.reset(draft)
                if isinstance(exc, agent.AgentFailure) and exc.kind not in (
                    "bad_answer",
                    "invalid_schema",
                ):
                    self.pause.reject(exc)
                    draft.update(state="queued", error=None, waiting=None)
                    self.drafts.put(draft)
                    return
                if isinstance(exc, BalanceRefusal):
                    draft["refusal"] = exc.refusal
                draft.update(state="failed", error=str(exc), waiting=None)
                queue_outcome(draft, "failed")
                self.drafts.put(draft)

    def agent_loop(self):
        """Model work beside the FIFO line: human operations and ready commits never
        wait for an agent's thinking; its result commits under the ledger lock."""
        try:
            while not self.stop_event.is_set():
                self.agent_wake.clear()
                draft = worked = None
                try:
                    with self.agent_slot:
                        if self.stop_event.is_set():
                            break  # After a stop the lane starts no new item.
                        draft, _, reading, before = self.next_work("agent")
                        worked = self.agent_item(draft, reading, before)
                except Exception:
                    logging.exception("Agent lane item failed; the lane continues")
                    if draft:
                        self.fail_stuck(draft["id"])
                if worked:
                    self.wake.set()  # Line work behind this item may run now.
                else:
                    self.agent_wake.wait(self.weekly.delay() or (30 if draft else 0.5))
        finally:
            self.wake.set()  # A stop seen here reaches the line at once.

    def agent_item(self, draft, reading, before):
        if (
            supported("statement-apply", self.active_sqlite)
            and (statements := getattr(self, "statements", None))
            and statements.work(self.stop_event, before=before, lane="agent")
        ):
            return True
        if reading:
            self.run_reading(reading)
            return True
        if draft:
            draft, timing = self.start_draft(draft, lane="agent")
            if not draft:
                return False  # The line wakes the lane after its next item.
            try:
                self.run_draft(draft, timing)
            finally:
                self.running.pop("agent", None)
            return True
        return not self.weekly.delay() and self.weekly.recover() and self.weekly.tick()

    def line_ahead(self, draft):
        """Line work queued before this agent draft, or running: it commits first, so the
        agent judges the ledger after it (under drafts.mutex, as start_draft claims)."""
        key = (draft["queued_at"], draft["id"])
        if self.running.get("line") or any(
            not needs_agent(d) and self.runnable(d) and (d["queued_at"], d["id"]) < key
            for d in self.drafts.all()
        ):
            return True
        if not (statements := getattr(self, "statements", None)):
            return False
        with statements.mutex:
            return any(
                s["state"] == "applying"
                and not s.get("waiting")
                and not s.get("discarded_until")
                and s["id"] not in statements.discard_pending
                and (s["queued_at"], s["id"]) < key
                for s in statements.all()
            )

    def fail_stuck(self, identity):
        """A lane item that raised past its own handling: Failed with Retry, as usual."""
        with self.drafts.mutex:
            try:
                draft = self.drafts.get(identity, include_discarded=True)
            except FileNotFoundError:
                return
            if draft["state"] != "working":
                return
            draft.update(
                state="failed",
                error="This item stopped on an unexpected server error. Retry it.",
                waiting=None,
            )
            with suppress(Exception):
                queue_outcome(draft, "failed")
            self.drafts.put(draft)

    def flush_audits(self):
        self.flush_store_audits(self.drafts, self.drafts.all(include_discarded=True))
        if statements := getattr(self, "statements", None):
            self.flush_store_audits(statements, statements.all())

    def writer(self):
        from format3_server import after_commit

        return LedgerWriter(
            self.settings.ledger, post_commit=(after_commit(self.settings),)
        )

    def flush_store_audits(self, store, items):
        for draft in items:
            if not draft.get("audit_pending"):
                continue
            try:
                lock = (
                    self.writer().session()
                    if self.active_sqlite
                    else ledger_lock(self.settings.ledger)
                )
                with lock as held:
                    if not self.active_sqlite:
                        for record in draft["audit_pending"]:
                            OutcomeTransaction(
                                self.settings, store, draft, record
                            ).recover_record()
                        if not clean(self.settings.ledger):
                            continue
                    while True:
                        with store.mutex:
                            current = store.get(draft["id"], include_discarded=True)
                            if not current.get("audit_pending"):
                                break
                            record = current["audit_pending"][0]
                        # Ledger verification/commit holds the ledger lock, but
                        # must not block autosave, answers or handover requests.
                        with save_timing.operation("audit-record"):
                            outcome = OutcomeTransaction(
                                self.settings, store, current, record
                            )
                            if self.active_sqlite:
                                outcome.apply_sqlite(held)
                            else:
                                outcome.apply_record(held)
                        with store.mutex:
                            latest = store.get(draft["id"], include_discarded=True)
                            latest["audit_pending"] = [
                                r
                                for r in latest.get("audit_pending", [])
                                if r["id"] != record["id"]
                            ]
                            latest.pop("audit_error", None)
                            store.put(latest)
            except FileNotFoundError:
                continue
            except Exception as exc:
                with store.mutex:
                    try:
                        latest = store.get(draft["id"], include_discarded=True)
                    except FileNotFoundError:
                        continue
                    latest["audit_error"] = str(exc)
                    store.put(latest)

    def process(self, draft):
        if draft.get("ledger_fix"):
            # Ask the agent to fix the ledger check: a proposal for Edit entry, never a save.
            from ledger_check import propose

            return propose(self, draft)
        transaction = Transaction(self.settings, self.drafts, draft)
        writer = self.writer() if self.active_sqlite else None
        if writer:
            with writer.session() as session:
                recovered = session.saved(draft["id"], draft["id"])
                if recovered:
                    recovered = session.committed(recovered)
        else:
            with ledger_lock(self.settings.ledger):
                recovered = transaction.recover(defer_cleanup=True)
        result = draft.get("committed_result") or recovered
        if result:
            self.complete_add(draft, result)
            return
        if (
            draft.get("usual_payment") or draft.get("bill_request")
        ) and "payment_attachments" not in draft:
            from add_intake import validate_payment_files

            draft["payment_attachments"] = validate_payment_files(
                self.settings, self.drafts, draft
            )
            self.drafts.put(draft)
        else:
            self.drafts.check_payment_files(draft)
        if not (draft.get("finished_by") or draft.get("proposal")) and (
            locked := self.drafts.locked_receipts(draft)
        ):
            raise ValueError(
                f"Enter the password again for {locked[0]['original_name']}."
            )
        if draft.get("bill_request"):
            from rules_service import operate

            while not self.stop_event.is_set():
                try:
                    result = operate(
                        self.settings, draft["id"], draft["bill_request"]["operation"]
                    )
                except LedgerBusy:
                    draft["waiting"] = (
                        "Waiting for a clean ledger before saving the bill"
                    )
                    self.drafts.put(draft)
                    self.stop_event.wait(self.retry_interval)
                    continue
                if self.active_sqlite:
                    self.complete_add(draft, result)
                else:
                    self.drafts.completed(
                        draft,
                        refresh(self.settings, result)
                        if result.get("replayed")
                        else result,
                    )
                return
            return
        if not draft.get("proposal"):
            from statements import recognised
            from statement_pdf import extract_text
            from pypdf import PdfReader

            for file in draft["files"]:
                if file.get("extension") != ".pdf" or file["id"] in draft.get(
                    "intake_receipts", {}
                ):
                    continue
                path = self.drafts.folder(draft["id"]) / "files" / file["name"]
                try:
                    reader = PdfReader(path)
                    locked = reader.is_encrypted and not reader.decrypt("")
                    detected = locked or recognised(extract_text(path))
                except Exception:
                    detected = False
                if detected:
                    draft["statement_file"] = file["id"]
                    self.drafts.completed(
                        draft,
                        dict(
                            outcome="not_expense",
                            explanation="This is a card statement. Continue in Drafts to reconcile its rows.",
                        ),
                    )
                    return
        answer = draft.get("proposal")
        # A queued proposal is the person's (a hand form or usual payment) only when they finished the draft.
        from_agent = not draft.get("finished_by")
        while not self.stop_event.is_set():
            if answer is None and threading.current_thread() is self.thread:
                if self.agent_thread:
                    # The agent lane runs it, in the same FIFO position.
                    draft.update(state="queued", proposal=None, waiting=None)
                    self.drafts.put(draft)
                    self.agent_wake.set()
                    return
            if answer is None:
                from_agent = True
                for attempt in range(2):
                    selected = self.pause.select()
                    pending = dict(
                        start=now(),
                        end=None,
                        model=selected.model,
                        effort=selected.effort,
                        outcome=None,
                        question=None,
                        doubts=[],
                        error=None,
                        duration=None,
                        usage={},
                        lookups=[],
                    )
                    draft["runs"].append(pending)
                    self.drafts.put(draft)
                    try:
                        with save_timing.step("agent"):
                            # Never persist another submission on this draft or its audit line.
                            identities = []
                            hints = earlier_adds(
                                self.drafts, draft, identities=identities
                            )
                            answer, record = agent.run(
                                selected,
                                {**draft, "_earlier_adds": hints} if hints else draft,
                                self.drafts.folder(draft["id"]),
                                cancel=self.stop_event,
                            )
                    except agent.AgentFailure as exc:
                        draft["runs"][-1] = exc.record
                        if exc.kind != "timeout" and not self.stop_event.is_set():
                            agent_timeouts.reset(draft)
                        if exc.kind == "bad_answer" and not self.stop_event.is_set():
                            draft["answer_failures"] = (
                                draft.get("answer_failures", 0) + 1
                            )
                        self.drafts.put(draft)
                        if (
                            exc.kind != "bad_answer"
                            or self.stop_event.is_set()
                            or draft.get("answer_failures", 0) >= 2
                            or not exc.retryable
                        ):
                            raise
                    else:
                        agent_timeouts.reset(draft)
                        self.pause.success()
                        draft["answer_failures"] = 0
                        checks = record.pop("_checks", [])
                        draft.pop("review_checks", None)
                        if checks:
                            from review import digest

                            for check in checks:
                                index = check.pop("waiting", 0)
                                if 0 < index <= len(identities):
                                    check["pending"] = identities[index - 1]
                            draft["review_checks"] = dict(
                                proposal=digest(answer), checks=checks
                            )
                        draft["runs"][-1] = record
                        draft["proposal"] = answer
                        self.drafts.put(draft)
                        break
            from answers import AnswerError, check as check_answer, person_amounts

            options = []
            if answer is None:
                raise ProposalError("No entry was returned.")
            if from_agent and answer.get("status") == "question":
                answer, options = prepare_add_choices(transaction, answer)
            try:
                # Agent output always meets the answer model; only the person's form uses the form model.
                check_answer(
                    answer if from_agent else person_amounts(answer),
                    self.settings.ledger,
                    form=not from_agent,
                )
            except AnswerError as exc:
                # The existing correction path: the agent sees this under "Server check failures to correct".
                draft["check_errors"].append(str(exc))
                if draft["runs"]:
                    draft["runs"][-1].update(outcome="check_failed", error=str(exc))
                draft["last_proposal"] = answer
                draft["proposal"] = None
                self.drafts.put(draft)
                if (
                    draft.get("finished_by")
                    or draft.get("usual_payment")
                    or draft.get("selected_choice")
                    or len(draft["check_errors"]) > 1
                ):
                    raise ProposalError(str(exc))
                answer = None
                continue
            if answer.get("entry"):
                draft["description"] = answer["entry"]["description"]
            if answer["status"] == "question":
                draft["questions"].append(
                    dict(question=answer["question"], answer=None, asked_at=now())
                )
                from currency_drafts import currency_request

                draft.pop("prepared_choices", None)
                if options:
                    from proposal_consent import proposal_hash

                    files = self.drafts.payment_files(draft)
                    draft["prepared_choices"] = [
                        dict(
                            key=proposal_hash(
                                [draft["id"], draft["questions"], files, option]
                            ),
                            proposal=option,
                        )
                        for option in options
                    ]
                request = currency_request(answer, self.settings.ledger)
                if request:
                    draft.update(currency_request=request, currency_proposal=answer)
                draft.update(state="question", last_proposal=answer, proposal=None)
                self.drafts.put(draft)
                return
            if answer["status"] == "not_expense":
                if "statement" in (answer.get("explanation") or "").casefold():
                    pdf = next(
                        (f for f in draft["files"] if f.get("extension") == ".pdf"),
                        None,
                    )
                    if pdf:
                        draft["statement_file"] = pdf["id"]
                self.drafts.completed(
                    draft,
                    dict(outcome="not_expense", explanation=answer["explanation"]),
                )
                return
            try:
                lock = writer.session() if writer else ledger_lock(self.settings.ledger)
                with lock as held:
                    if writer or transaction.clean():
                        prepared = transaction.prepared_add(
                            answer,
                            person=not from_agent,
                            consume=True,
                            documents=held.absolute_documents() if writer else None,
                        )
                        required = prepared["accounts_requiring_consent"]
                        consent = draft.get("account_consent") or {}
                        if required and (
                            consent.get("proposal_hash") != prepared["proposal_hash"]
                            or set(required) - set(consent.get("accounts", []))
                        ):
                            draft.update(
                                state="question",
                                account_proposal=answer,
                                account_question=dict(
                                    proposal_hash=prepared["proposal_hash"],
                                    accounts=required,
                                    postings=answer["entry"]["postings"],
                                ),
                                proposal=None,
                            )
                            draft["questions"].append(
                                dict(
                                    question="Create these new accounts and add this entry?",
                                    answer=None,
                                    asked_at=now(),
                                )
                            )
                            self.drafts.put(draft)
                            return
                        if from_agent and not draft.get("usual_payment"):
                            from rules_service import payment_choice

                            prepared["update_rule"] = payment_choice(
                                self.settings.ledger, draft, prepared
                            )
                            if prepared["update_rule"] is None:
                                draft["proposal"] = answer
                                self.drafts.put(draft)
                                return
                        draft["waiting"] = None
                        self.drafts.put(draft)
                        result = transaction.apply(
                            answer,
                            held.fd if writer else held,
                            person=not from_agent,
                            prepared=prepared,
                            **({"session": held} if writer else {}),
                        )
                    else:
                        result = None
                        draft["waiting"] = (
                            "Waiting for a clean ledger; checking again in 30 seconds"
                        )
                        self.drafts.put(draft)
                if draft["waiting"]:
                    self.stop_event.wait(self.retry_interval)
                    continue
            except StoreBusy:
                draft["waiting"] = "Waiting for ledger evidence before saving"
                self.drafts.put(draft)
                self.stop_event.wait(self.retry_interval)
                continue
            except BalanceRefusal as exc:
                draft["refusal"] = exc.refusal
                draft["check_errors"].append(str(exc))
                if draft["runs"]:
                    draft["runs"][-1].update(outcome="check_failed", error=str(exc))
                raise
            except AccountError as exc:
                draft.update(state="question", last_proposal=answer, proposal=None)
                # Only a successfully prepared proposal can be approved as-is.
                # Keep the rejected proposal available to the checked hand form.
                draft.pop("account_proposal", None)
                draft.pop("account_question", None)
                message = str(exc)
                if (
                    exc.field
                    and exc.field.startswith("account-metadata.")
                    and exc.field.endswith(".kind")
                ):
                    message = (
                        "Choose the kind of account for "
                        + exc.field[len("account-metadata.") : -len(".kind")]
                        + ". Select Finish it yourself, then save to review the new account."
                    )
                draft["questions"].append(
                    dict(question=message, answer=None, asked_at=now())
                )
                self.drafts.put(draft)
                return
            except ProposalError as exc:
                draft["check_errors"].append(str(exc))
                if draft["runs"]:
                    draft["runs"][-1].update(outcome="check_failed", error=str(exc))
                if (
                    draft.get("finished_by")
                    or draft.get("usual_payment")
                    or draft.get("selected_choice")
                ):
                    raise
                draft["last_proposal"] = answer
                draft["proposal"] = None
                self.drafts.put(draft)
                if len(draft["check_errors"]) > 1:
                    raise
                answer = None
                continue
            self.complete_add(draft, result)
            return

    def complete_add(self, draft, result):
        if not self.active_sqlite:
            self.drafts.completed(draft, refresh(self.settings, result))
            return
        while not self.stop_event.is_set():
            try:
                self.drafts.completed(draft, result)
                return
            except Exception:
                logging.exception("Saved item needs its Queue completion retried")
                self.stop_event.wait(0.5)
