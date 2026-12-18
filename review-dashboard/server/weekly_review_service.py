"""One weekly review per ledger, with FIFO turns between calls and commits."""

from collections import Counter
from datetime import date, datetime, timedelta
import logging
import os
from pathlib import Path
import secrets
import shutil
from tempfile import TemporaryDirectory
from threading import RLock

import agent_timeouts
import audit
from adapters.base import AdapterError
from audit_changes import identity
from daily_refresh import local_today
from format3_store import RevisionMoved, at_latest
from ledger_lock import ledger_lock
from ledger_manifest import module_settings, read_manifest
from read_cache import main_commit
from review_lookup import committed_snapshot
from review_decisions import safe_review_diagnostics
from ledger_writer import revision as committed_revision
from review_write import audit_key, plan_review, save_format3
from rules_service import digest
from store import activated, read_json
from transactions import Transaction, clean
from weekly_review_batch import freeze_run, period, run_batch, save
from weekly_review_report import display_report, report_input, summarize


DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
WAITING = "Waiting for a clean ledger"
FINISHED = ("completed", "empty", "partial")


def due_slot(modules, today, satisfied):
    if not modules["weeklyReview"]:
        return None
    current = date.fromisoformat(today)
    weekday = DAYS.index(modules.get("weeklyReviewDay", "Monday"))
    due = current - timedelta(days=(current.weekday() - weekday) % 7)
    slot = (due - timedelta(days=weekday)).isoformat()
    if due.isoformat() >= modules.get("weeklyReviewEnabledOn", "") and slot > (
        satisfied or ""
    ):
        return slot


def split(batch):
    """Keep each shared rule with the last of its source lines."""
    singles = (
        [{k: v for k, v in batch.items() if k != "carry"}]
        if batch.get("linked_lines")
        else [
            dict(
                lines=[line],
                rules={
                    rule: sources
                    for rule, sources in batch["rules"].items()
                    if line == next(s for s in reversed(batch["lines"]) if s in sources)
                },
            )
            for line in batch["lines"]
        ]
    )
    if not singles and batch["rules"]:
        singles.append(dict(lines=[], rules=batch["rules"]))
    return singles + [
        dict(lines=[], rules={}, carry=[item]) for item in batch.get("carry", [])
    ]


class WeeklyReview:
    def __init__(self, settings, pause, stop, *, clock, today=local_today):
        from agent_gate import get_gate

        self.settings, self.pause, self.stop = settings, pause, stop
        self.root = settings.ledger
        self.folder = self.root / "drafts/weekly-review"
        self.path = self.folder / "state.json"
        self.mutex = RLock()
        self.clock, self.today = clock, today
        self.next_check = 0
        self.ready = False
        self.waiting = None
        self.cached = None
        reviewer = settings.for_role("review")
        self.call_settings = settings
        self.gate = get_gate(reviewer)
        self.profile = reviewer.pause_key()
        self.reviewer = dict(
            adapter=reviewer.adapter, model=reviewer.model, effort=reviewer.effort
        )

    def state(self):
        return (
            safe_review_diagnostics(read_json(self.path))
            if self.path.exists()
            else {"requests": {}, "active": None}
        )

    def write(self, state):
        # A turn works from a snapshot while owner requests can save a newer one.
        with self.mutex:
            generation = state.get("generation", 0)
            if generation != self.state().get("generation", 0):
                return
            self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            save(self.path, {**state, "generation": generation + 1})

    def reschedule(self, *, invalidate=False):
        with self.mutex:
            if invalidate:
                self.write(self.state())
            self.next_check = 0

    def published(self):
        return at_latest(self._published)

    def _published(self):
        from format3_store import revision as sqlite_revision
        from review_decisions import _remember_published

        revision = sqlite_revision(self.root) or main_commit(self.root)
        cached = self.cached
        if cached and cached[0] == revision:
            return cached
        with TemporaryDirectory(
            dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp")
        ) as folder:
            snapshot = committed_snapshot(
                self.root, Path(folder), revision, audit_only=True
            )
            modules, rows = read_manifest(snapshot)["modules"], audit.records(snapshot)
        _remember_published(self.root, revision, rows)
        published = revision, modules, rows
        self.cached = published
        return published

    def plan_path(self, run):
        return self.folder / run["run_id"] / "plan.json"

    def diagnostics(self, run):
        path = self.plan_path(run)
        plan = read_json(path) if path.exists() else {}
        return {key: plan.get(key, []) for key in ("missing_actors", "history_errors")}

    @staticmethod
    def progress(run, rows):
        markers = [
            row
            for row in rows
            if row["kind"] == "weekly-review-run"
            and row["run_id"] == run["run_id"]
            and row["status"] == "batch"
        ]
        return dict(
            checked=sum(row["checked"] for row in markers),
            issues=sum(row["issues"] for row in markers),
            period=period(
                [t for row in markers for t in row["period"] if t is not None]
            ),
        )

    def status(self, offset, limit):
        if activated(self.root):
            from read_cache import committed_inputs, live_then_committed

            state, (_, docs, rows, *_) = live_then_committed(
                self.root,
                self.state,
                lambda: committed_inputs(self.root, ["ledger.json"], audit=True),
            )
            modules = module_settings(docs[self.root / "ledger.json"])
        else:
            state = self.state()
            _, modules, rows = self.published()
        run = state["active"]
        history = sorted(
            (
                row
                for row in rows
                if row["kind"] == "weekly-review-run" and row["status"] in FINISHED
            ),
            key=lambda row: (datetime.fromisoformat(row["ended"]), row["id"]),
            reverse=True,
        )
        proposals = Counter(
            row["run_id"]
            for row in rows
            if row["kind"] == "rule-review"
            and row.get("run_id")
            and row["rule_verdict"] == "propose-removal"
        )
        carried = Counter(
            row["run_id"] for row in rows if row["kind"] == "review-carry-over"
        )
        reports = {
            row["run_id"]: row["report"]
            for row in rows
            if row["kind"] == "weekly-review-summary"
        }
        if run and not any(row["run_id"] == run["run_id"] for row in history):
            waiting = self.waiting
            active = {
                key: run[key]
                for key in ("run_id", "trigger", "slot", "started", *self.reviewer)
            }
            active.update(
                self.progress(run, rows),
                **self.diagnostics(run),
                batch_count=len(run.get("batches", [])),
                committed_batches=sum(
                    row["kind"] == "weekly-review-run"
                    and row["run_id"] == run["run_id"]
                    and row["status"] == "batch"
                    for row in rows
                ),
                rule_proposals=proposals[run["run_id"]],
                carried=carried[run["run_id"]],
                state="failed"
                if run.get("error")
                else "closing"
                if run.get("closing")
                else "report-pending"
                if run.get("report_pending")
                else "waiting"
                if waiting or self.pause.blocked()
                else "running",
                reason=run.get("error") or waiting,
            )
            if run.get("report_pending"):
                active.update(
                    stage="summary",
                    retry_action="retry-summary" if run.get("error") else None,
                )
        else:
            active = None
        return dict(
            enabled=modules["weeklyReview"],
            day=modules.get("weeklyReviewDay", "Monday"),
            enabled_on=modules.get("weeklyReviewEnabledOn"),
            active=active,
            agent_pause=self.pause.status(),
            gate=self.gate.status(),
            history=[
                {
                    **row,
                    **self.diagnostics(row),
                    "rule_proposals": proposals[row["run_id"]],
                    "carried": carried[row["run_id"]],
                    "report": display_report(
                        reports[row["run_id"]], rows, self.settings.base_path
                    )
                    if row["run_id"] in reports
                    else None,
                }
                for row in history[offset : offset + limit]
            ],
            next_offset=offset + limit if offset + limit < len(history) else None,
        )

    def new_run(self, trigger, slot):
        primary = self.settings.for_role("review").active_primary()
        self.ready = False
        return dict(
            run_id=secrets.token_hex(16),
            trigger=trigger,
            slot=slot,
            started=audit.stamp(),
            adapter=primary.adapter,
            model=primary.model,
            effort=primary.effort,
            profile=primary.pause_key(),
            index=0,
        )

    def slot(self, modules, rows):
        satisfied = max(
            (
                row["slot"]
                for row in rows
                if row["kind"] == "weekly-review-run"
                and row["status"] in FINISHED
                and row["slot"]
            ),
            default=None,
        )
        return due_slot(modules, self.today(), satisfied)

    def transaction(self, run, *, finish=False):
        folder = self.plan_path(run).parent / (
            "finish" if finish else str(run["index"] + 1)
        )
        return Transaction(
            self.settings,
            None,
            {"id": run["run_id"]},
            journal=folder / "transaction.json",
        )

    def action(self, action, request_id, run_id):
        with self.mutex:
            return self._action(action, request_id, run_id)

    def _action(self, action, request_id, run_id):
        state = self.state()
        request = [action, run_id]
        if request_id in state["requests"]:
            previous, result = state["requests"][request_id]
            if request != previous:
                raise ValueError("This weekly review request changed")
            return result
        run = state["active"]
        if action == "start":
            if not run:
                _, modules, rows = self.published()
                run = self.new_run("manual", self.slot(modules, rows))
        elif (
            action == "retry"
            and not run
            and (old := state.get("replaced"))
            and old["run_id"] == run_id
        ):
            run = self.new_run("manual", old["slot"])
            if self.plan_path(old).exists():
                plan = read_json(self.plan_path(old))
                plan.update(
                    run_id=run["run_id"],
                    trigger=run["trigger"],
                    started=run["started"],
                    batches=old.get("batches", plan["batches"])[old["index"] :],
                    previous_runs=[*plan.get("previous_runs", []), old["run_id"]],
                )
                path = self.plan_path(run)
                path.parent.mkdir(mode=0o700, parents=True)
                save(path, plan)
            state.pop("replaced")
        elif not run or run_id != run["run_id"]:
            raise ValueError("This weekly review run has changed")
        elif action in ("retry", "retry-summary"):
            if action == "retry-summary" and not run.get("report_pending"):
                raise ValueError("This weekly review is not preparing a report")
            if run.get("closing") and not run.get("error"):
                raise ValueError("This weekly review is closing")
            attempt = self.transaction(run).journal.with_name("attempt.json")
            if run.get("error") and attempt.exists():
                value = read_json(attempt)
                save(
                    attempt,
                    {
                        **value,
                        "error": "",
                        "failures": 0,
                        "prose_failures": 0,
                        "missing": {},
                    },
                )
            run.pop("error", None)
            run.pop("invalid_reports", None)
            agent_timeouts.reset(run)
        elif action == "close-partial":
            if any(
                self.transaction(run, finish=finish).journal.exists()
                for finish in (False, True)
            ):
                raise ValueError("Recover the interrupted weekly review batch first")
            run.update(closing=True, error=None)
        self.next_check, self.waiting = 0, None
        result = {"run_id": run["run_id"]}
        state["requests"][request_id] = [request, result]
        self.write({**state, "active": run})
        return result

    def recover(self):
        """Clear an owned interrupted append before foreground writers inspect the ledger."""
        state = self.state()
        if not (run := state["active"]) or activated(self.root):
            return (
                True  # Format 3 has no journals: a receipt or marker replays the save.
            )
        for finish in (False, True):
            tx = self.transaction(run, finish=finish)
            if not tx.journal.exists():
                continue
            try:
                with ledger_lock(self.root, blocking=False):
                    if not tx.journal.exists():
                        continue
                    revision, _, rows = self.published()
                    if any(
                        row["run_id"] == run["run_id"]
                        and row.get("batch") == (None if finish else run["index"] + 1)
                        for row in rows
                        if row["kind"] == "weekly-review-run"
                    ):
                        tx.finish_commit()
                    else:
                        tx.recover_audit(revision)
            except BlockingIOError:
                return False
            except Exception:
                reason = "Weekly review recovery could not finish. Preserve transaction.json and check the ledger."
                if run.get("error") != reason:
                    logging.exception("Weekly review recovery failed")
                    run["error"] = reason
                    self.write(state)
        return True

    def sweep_workspaces(self):
        for pattern in ("work-*", "*/work-*", "*/*/work-*"):
            for folder in self.folder.glob(pattern):
                if folder.is_dir() and not folder.is_symlink():
                    shutil.rmtree(folder)

    def finish(self, run, rows, revision, report=None):
        summary = self.progress(run, rows)
        diagnostics = self.diagnostics(run)
        reviewed = any(
            row["kind"] == "weekly-review-run"
            and row["run_id"] == run["run_id"]
            and row["status"] == "batch"
            for row in rows
        )
        status = (
            "partial"
            if run.get("closing") or any(diagnostics.values())
            else "completed"
            if reviewed
            else "empty"
        )

        def finish_command():
            fields = {
                key: run[key]
                for key in ("run_id", "trigger", "slot", "started", *self.reviewer)
            }
            marker = audit.event(
                "weekly-review-run",
                **fields,
                **summary,
                ended=audit.stamp(),
                status=status,
            )
            events = (
                []
                if report is None
                else [
                    audit.event(
                        "weekly-review-summary", run_id=run["run_id"], report=report
                    )
                ]
            )
            command = dict(
                action="finish",
                marker=dict(**fields, **summary, ended=marker["ended"], status=status),
                summary=dict(key=audit_key(events[0]), report=report)
                if events
                else None,
            )
            return marker, events, command

        if activated(self.root):
            # Replayed by (run, finish): a crash before state.json finds the receipt or the marker.
            from review_decisions import review_writer

            key = digest([run["run_id"], "finish"])[:32]
            with review_writer(self.settings).session(blocking=False) as session:
                if session.revision != revision and not session.prior(key, key):
                    self.waiting = WAITING
                    return False
                marker, _, command = finish_command()
                save_format3(session, command, key=key, operation=key, row=marker)
            return True
        with ledger_lock(self.root, blocking=False) as fd:
            tx = self.transaction(run, finish=True)
            if not tx.clean() or tx.baseline["parents"] != [revision]:
                self.waiting = WAITING
                return False
            tx.journal.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            marker, events, command = finish_command()
            if planned := plan_review(
                command,
                inputs=tx.inputs,
                key=audit_key(marker),
                operation=run["run_id"],
            ):
                planned(
                    lambda plan: tx.publish_audit(plan["audit"], plan["message"], fd)
                )
            else:
                tx.publish_audit([*events, marker], "Finish weekly review", fd)
        return True

    def report_turn(self, state, run, rows, revision, verdicts, decisions):
        if not self.can_call():
            return False
        self.waiting = None
        counts = {
            key: value
            for key, value in self.progress(run, rows).items()
            if key != "period"
        }
        counts.update(
            rule_proposals=sum(
                r.get("rule_verdict") == "propose-removal" for r in verdicts
            ),
            carried=sum(r["kind"] == "review-carry-over" for r in verdicts),
        )
        try:
            run["report_answer"] = summarize(
                self, revision, counts, verdicts, decisions
            )
            reporter = self.call_settings.for_role("review")
            run.update(
                adapter=reporter.adapter, model=reporter.model, effort=reporter.effort
            )
            run["report_decisions"] = [r["id"] for r in decisions]
            agent_timeouts.reset(run)
            self.pause.success()
        except AdapterError as exc:
            if self.stop.is_set():
                return False
            if agent_timeouts.failed(run, exc.kind):
                run["error"] = (
                    "The reviewer reached its deadline three times. Retry summary."
                )
            elif exc.kind == "invalid_schema":
                run["error"] = str(exc)
            elif exc.kind == "bad_answer":
                run["invalid_reports"] = run.get("invalid_reports", 0) + 1
            elif exc.kind != "timeout":
                self.pause.reject(exc)
                self.ready = False
        except RevisionMoved:
            raise
        except (ValueError, TypeError, RecursionError):
            agent_timeouts.reset(run)
            run["invalid_reports"] = run.get("invalid_reports", 0) + 1
        if run.get("invalid_reports", 0) >= 3:
            run["error"] = (
                "The reviewer could not produce a checked report. Retry summary."
            )
        self.write(state)
        return not run.get("error")

    def delay(self):
        return max(0, self.next_check - self.clock())

    def tick(self):
        state = None
        try:
            with self.mutex:
                if self.delay():
                    return False
                self.next_check = self.clock() + 30
                state = self.state()
            again = self.advance(state)
        except BlockingIOError:
            self.waiting = WAITING
            return False
        except RevisionMoved:
            self.reschedule()  # A save landed as this step opened the ledger.
            return False
        except Exception:
            logging.exception("Weekly review failed")
            current = self.state()
            if state is not None and (run := current["active"]):
                run["error"] = (
                    "Weekly review could not continue. Retry after checking the ledger."
                )
                self.write({**current, "generation": state.get("generation", 0)})
            return False
        if again:
            self.reschedule()
        return again

    def advance(self, state):
        from review_followup import capped, evidence_waits, job_for, pending, turn
        from review_decisions import published

        run = state["active"]
        # A web selection changes the next call, not the work already in flight.
        # Keep the frozen plan and committed batches. The batch signature binds
        # unfinished evidence passes to the reviewer that actually read them.
        primary = self.settings.for_role("review").active_primary()
        self.profile = primary.pause_key()
        if (
            run
            and run["profile"] != self.profile
            and self.accepts_profile(run["profile"])
        ):
            run["profile"] = self.profile
            run.pop("batch_profile", None)
            self.write(state)
            return True
        format3 = activated(self.root)
        if format3 or (
            (self.root / ".jj").is_dir() and (self.root / "data/additions").is_dir()
        ):
            pinned = committed_revision(self.root, format3)
            audit_rows = published(self.root, pinned)
            parked = evidence_waits(audit_rows, state)
            ready = [
                row
                for issue, row in pending(audit_rows).items()
                if issue not in parked
                and not job_for(state, row).get("error")
                and not capped(audit_rows, issue, self.today())
            ]
            owner = min(
                ready, key=lambda row: datetime.fromisoformat(row["time"]), default=None
            )
            if owner and (
                not run
                or run.get("error")
                or datetime.fromisoformat(owner["time"])
                <= datetime.fromisoformat(run.get("queued_at", run["started"]))
            ):
                return turn(self, state, pinned, audit_rows, owner)
        if (
            not run
            and not format3
            and (
                not (self.root / "ledger.json").is_file()
                or not read_manifest(self.root)["modules"]["weeklyReview"]
            )
        ):
            return False
        revision, modules, rows = self.published()
        finished = [
            row
            for row in rows
            if row["kind"] == "weekly-review-run" and row["status"] in FINISHED
        ]
        if not run:
            if not (slot := self.slot(modules, finished)):
                return False
            state["active"] = self.new_run("scheduled", slot)
            self.write(state)
            return True
        if (
            run["profile"] != self.profile
            and not run.get("closing")
            and not any(
                self.transaction(run, finish=finish).journal.exists()
                for finish in (False, True)
            )
        ):
            run.update(closing=True, error=None)
            state["replaced"] = run
            self.write(state)
            return True
        recorded = any(row["run_id"] == run["run_id"] for row in finished)
        exhausted = "batches" in run and run["index"] == len(run["batches"])
        if recorded or run.get("closing") or exhausted:
            if not recorded:
                if run.get("error"):
                    return False
                verdicts, decisions = report_input(
                    run["run_id"], rows, self.root, revision
                )
                if exhausted and not run.get("closing") and verdicts:
                    if not run.get("report_pending"):
                        run["report_pending"] = True
                        self.write(state)
                        return True
                    if not run.get("report_answer") or run["report_decisions"] != [
                        r["id"] for r in decisions
                    ]:
                        return self.report_turn(
                            state, run, rows, revision, verdicts, decisions
                        )
                    if not self.finish(run, rows, revision, run["report_answer"]):
                        return False
                elif not self.finish(run, rows, revision):
                    return False
            state["active"] = None
            self.waiting = None
            self.write(state)
            return True
        if run.get("error"):
            return False
        path = self.plan_path(run)
        if not path.exists():
            with ledger_lock(self.root, blocking=False):
                if (
                    committed_revision(self.root, True) != revision
                    if format3
                    else not clean(self.root)
                    or identity(self.root, "@-")["commit"] != revision
                ):
                    self.waiting = WAITING
                    return False
            freeze_run(
                self.settings,
                run=run["run_id"],
                trigger=run["trigger"],
                slot=run["slot"],
                started=run["started"],
                state=state,
            )
            return True
        if "batches" not in run:
            run["batches"] = read_json(path)["batches"]
            self.write(state)
            return True

        batch = run["batches"][run["index"]]
        # The owner may park a finding after this run was planned. The
        # selected batch signature also invalidates any prepared answer.
        if batch.get("carry") and (waiting := evidence_waits(rows, state)):
            batch = dict(
                batch, carry=[i for i in batch["carry"] if i["id"] not in waiting]
            )
        attempt = self.transaction(run).journal.with_name("attempt.json")
        prepared = read_json(attempt) if attempt.exists() else {}
        needs_call = not prepared.get("answer") or prepared.get("repairs")
        if not needs_call:
            self.route(run.get("batch_profile"), prepared=True)
        elif not self.can_call(run.get("batch_profile")):
            return False
        self.waiting = None
        try:
            current = self.call_settings.for_role("review")
            run["batch_profile"] = current.pause_key()
            run.update(
                adapter=current.adapter, model=current.model, effort=current.effort
            )
            status = run_batch(
                self.call_settings,
                path,
                run["index"] + 1,
                batch=batch,
                one_turn=True,
                cancel=self.stop,
            )
        except AdapterError as exc:
            if self.stop.is_set():
                return False
            if exc.kind == "invalid_schema":
                run["error"] = str(exc)
            elif exc.kind != "timeout":
                agent_timeouts.reset(run)
                self.pause.reject(exc)
                self.ready = False
            elif (
                not (attempt.exists() and read_json(attempt).get("stage") == "evidence")
                and len(parts := split(batch)) > 1
            ):
                run["batches"][run["index"] : run["index"] + 1] = parts
                agent_timeouts.reset(run)
            elif agent_timeouts.failed(run, exc.kind):
                run["error"] = (
                    "The reviewer reached its deadline three times. Retry this batch."
                )
        else:
            if status["status"] in ("busy", "dirty"):
                self.waiting = WAITING
                return False
            if status["status"] in ("prepared", "progress", "retry", "failed"):
                self.pause.success()
            agent_timeouts.reset(run)
            if status["status"] in ("committed", "empty"):
                run.pop("batch_profile", None)
                run["index"] += 1
                run["queued_at"] = audit.stamp()
            if status["status"] == "failed":
                run["error"] = status["error"]
        self.write(state)
        return not run.get("error")

    def accepts_profile(self, key):
        if key == self.profile:
            return True
        # An operator removing a profile must still invalidate old work.
        from settings import profile_allowed, selected_profiles

        reviewer = self.settings.for_role("review").profile_snapshot()
        profiles = reviewer.available_profiles
        return bool(selected_profiles(self.root, profiles)) and any(
            profile_allowed(dict(p), "review")
            and reviewer.approved_profile(i).pause_key() == key
            for i, p in enumerate(profiles)
        )

    def route(self, pin=None, *, prepared=False):
        from dataclasses import replace
        from agent_gate import get_gate

        reviewer = self.pause.select(pin, prepared=prepared)
        if reviewer is None or reviewer == self.call_settings.for_role("review"):
            return
        self.ready = False
        self.gate = get_gate(reviewer)
        # Preserve the primary identity of the run. Each actual batch signature
        # still binds prepared answers and evidence passes to its own reviewer.
        self.call_settings = replace(
            self.settings,
            review_profile=tuple(
                (key, getattr(reviewer, key))
                for key in (
                    "model",
                    "effort",
                    "adapter",
                    "custom_adapter",
                    "api_options",
                    "allow_unisolated",
                    "quota_group",
                    "restrict_catalog",
                )
            ),
        )

    def can_call(self, pin=None):
        pause = self.pause.status()
        if pause:
            remaining = (
                datetime.fromisoformat(pause["resumes_at"]) - self.pause.clock()
            ).total_seconds()
            if remaining > 0:
                self.waiting = pause["reason"]
                with self.mutex:
                    self.next_check = min(self.next_check, self.clock() + remaining)
                return False
        self.route(pin)
        if self.ready:
            self.waiting = None  # A wait from an earlier step is over.
            return True
        try:
            force = (
                bool(pause and pause["kind"] == "auth")
                or self.gate.status().get("state") == "paused"
            )
            self.gate.require_ready(force=force, cancel=self.stop)
        except ValueError as exc:
            if isinstance(exc, AdapterError) and exc.kind == "usage_limit":
                self.pause.reject(exc)
                if self.pause.status() is None:
                    self.reschedule()
            self.waiting = str(exc)
        else:
            if pause and pause["kind"] == "auth":
                self.pause.success()
            self.ready, self.waiting = True, None
            self.reschedule()
        return False
