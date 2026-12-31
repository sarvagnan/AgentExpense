"""Atomic, ignored draft records, protected from concurrent API/worker updates."""

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from hashlib import file_digest
import json
import os
import re
import secrets
import shutil
import threading

from agent import now, stopped
from agent_stop import AgentStops
import agent_timeouts
from draft_time import client_context, ensure_context


MAX_RUNS = 50
UNLOCKED_LIFETIME = timedelta(hours=1)
PAYMENT_FILES_CHANGED = "The attachments changed since this payment was accepted. Restore the accepted files before Retry. For a usual payment, you can also choose Finish it yourself."


class Drafts:
    def __init__(self, root, clock=None):
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.root = root / "drafts"
        self.root.mkdir(exist_ok=True, parents=True)
        # Server order: ledger lock → drafts.mutex → statements.mutex. Never
        # acquire the ledger lock while holding this mutex (including responses).
        self.mutex = threading.RLock()
        self.changed = threading.Condition(self.mutex)
        self.stops = AgentStops(self.changed)
        self.save_progress = None
        self.review_generation = 0
        self.review_dependencies = set()
        self.prepared_adds = OrderedDict()
        self.save_requests = {}

    def folder(self, identity):
        if not re.fullmatch("[0-9a-f]{32}", identity):
            raise FileNotFoundError("Unknown item")
        folder = self.root / identity
        if folder.is_symlink():
            raise FileNotFoundError("Invalid item")
        return folder

    def get(self, identity, *, include_discarded=False, release_expired_claim=True):
        with self.mutex:
            draft = json.loads((self.folder(identity) / "draft.json").read_text())
            if (
                draft.get("trashed_at") or draft.get("discarded_until")
            ) and not include_discarded:
                raise FileNotFoundError("Item in Trash")
            if (
                release_expired_claim
                and draft.get("claim")
                and datetime.fromisoformat(draft["claim"]["expires_at"]) <= self.clock()
            ):
                self.release_claim(draft)
                self.put(draft)
            return ensure_context(draft)

    def pending_purchase(self, identity):
        with self.mutex:
            try:
                draft = self.get(identity, release_expired_claim=False)
            except (OSError, ValueError):
                return False
            if draft["state"] in ("question", "queued", "working") and not draft.get(
                "discard_requested"
            ):
                self.review_dependencies.add(identity)
                return True
            return False

    def put(self, draft):
        with self.mutex:
            # Keep recent diagnostics for both Add and saved receipt readings.
            for item in (draft, draft.get("receipt_reading", {})):
                for key in ("runs", "attempt_runs"):
                    if key in item:
                        item[key] = item[key][-MAX_RUNS:]
            if self.stops.stopping(draft["id"]):
                draft["stop_requested"] = True  # A restart still finds the Stop.
            folder = self.folder(draft["id"])
            folder.mkdir(exist_ok=True)
            path = folder / "draft.json"
            if draft["state"] == "editing":
                previous = json.loads(path.read_text()) if path.exists() else None
                if previous is None or any(
                    previous.get(key) != draft.get(key)
                    for key in ("text", "pieces", "files")
                ):
                    draft["updated_at"] = self.clock().isoformat()
            temporary = path.with_suffix(".tmp")
            with temporary.open("w") as handle:
                json.dump(draft, handle, indent=2, ensure_ascii=False, allow_nan=False)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(path)
            if draft["id"] in self.review_dependencies:
                self.review_dependencies.remove(draft["id"])
                self.review_generation += 1
            self.changed.notify_all()
            if self.save_progress:
                self.save_progress.notify("drafts/" + draft["id"])

    def create(self, text="", pieces=None, client_time=None, client_zone=None):
        draft = dict(
            id=secrets.token_hex(16),
            state="editing",
            text=text,
            pieces=pieces,
            created_at=self.clock().isoformat(),
            saved_at=None,
            queued_at=None,
            files=[],
            runs=[],
            questions=[],
            check_errors=[],
            result=None,
            error=None,
            waiting=None,
            **client_context(client_time, client_zone),
        )
        with self.mutex:
            self.put(draft)
            (self.folder(draft["id"]) / "files").mkdir()
        return draft

    def save_time(self, draft, client_time=None, client_zone=None):
        context = client_context(client_time, client_zone)
        draft.update(saved_at=now(), **context)

    def all(self, *, include_discarded=False, release_expired_claim=True):
        with self.mutex:
            records = [
                self.get(
                    path.parent.name,
                    include_discarded=True,
                    release_expired_claim=release_expired_claim,
                )
                for path in sorted(self.root.glob("*/draft.json"))
            ]
            return (
                records
                if include_discarded
                else [
                    d
                    for d in records
                    if not d.get("discarded_until") and not d.get("intake_complete")
                ]
            )

    def payment_paths(self, draft):
        uploads = self.folder(draft["id"]) / "files"
        return {file["id"]: uploads / file["name"] for file in draft["files"]}

    def payment_files(self, draft):
        result = {}
        for file_id, path in self.payment_paths(draft).items():
            if path.is_symlink():
                raise ValueError(PAYMENT_FILES_CHANGED)
            try:
                with path.open("rb") as handle:
                    result[file_id] = file_digest(handle, "sha256").hexdigest()
            except OSError as exc:
                raise ValueError(PAYMENT_FILES_CHANGED) from exc
        return result

    def check_payment_files(self, draft):
        if (
            "payment_attachments" in draft
            and draft["state"] != "added"
            and (
                draft.get("usual_payment")
                or draft.get("bill_request")
                or draft.get("selected_choice")
            )
            and self.payment_files(draft) != draft["payment_attachments"]
        ):
            raise ValueError(PAYMENT_FILES_CHANGED)

    def unlocked_folder(self, draft):
        return self.folder(draft["id"]) / "files" / "unlocked"

    def remove_unlocks(self, draft):
        shutil.rmtree(self.unlocked_folder(draft), ignore_errors=True)

    def locked_receipts(self, draft):
        unlocked = self.unlocked_folder(draft)
        requires_password = draft.get("intake_receipts", {})
        return [
            file
            for file in draft["files"]
            if requires_password.get(file["id"])
            and not (unlocked / file["name"]).is_file()
        ]

    def expire_unlocks(self, draft, at):
        deadline = (at - UNLOCKED_LIFETIME).timestamp()
        unlocked = self.unlocked_folder(draft)
        if unlocked.is_dir():
            for path in unlocked.iterdir():
                if path.stat().st_mtime <= deadline:
                    path.unlink()

    def purge(self, at=None):
        at = at or datetime.now(timezone.utc)
        uploads = []
        with self.mutex:
            for draft in self.all(include_discarded=True):
                if draft["state"] in ("editing", "added") or draft.get(
                    "discarded_until"
                ):
                    self.remove_unlocks(draft)
                elif draft["state"] == "failed":
                    self.expire_unlocks(draft, at)
                if draft.get("intake_complete"):
                    if datetime.fromisoformat(
                        draft["updated_at"]
                        if "updated_at" in draft
                        else draft["created_at"]
                    ) <= at - timedelta(hours=24):
                        shutil.rmtree(self.folder(draft["id"]))
                    continue
                if draft.get("trashed_at"):
                    continue  # The checked retention service owns expiry and audit.
                if draft.get("discarded_until"):
                    if datetime.fromisoformat(draft["discarded_until"]) <= at:
                        if not draft.get("discard_audit_queued"):
                            from outcomes import queue_outcome

                            queue_outcome(draft, "discarded")
                            draft["discard_audit_queued"] = True
                            self.put(draft)
                        if not draft.get("audit_pending"):
                            shutil.rmtree(self.folder(draft["id"]))
                    continue
                if draft["state"] == "added":
                    folder = self.folder(draft["id"])
                    if draft.get("statement_file"):
                        continue
                    retained = draft.get("audit_pending") or draft.get(
                        "receipt_reading", {}
                    ).get("state") in (
                        "queued",
                        "reading",
                        "ready",
                        "question",
                        "failed",
                    )
                    if not retained and datetime.fromisoformat(
                        draft["completed_at"]
                    ) <= at - timedelta(hours=24):
                        shutil.rmtree(folder)
                    elif (folder / "files").exists():
                        uploads.append(folder / "files")
        for folder in uploads:
            shutil.rmtree(folder, ignore_errors=True)

    def completed(self, draft, result):
        with self.mutex:
            self.remove_unlocks(draft)
            draft.pop("correction_save", None)
            draft.update(
                state="added",
                result=result,
                completed_at=now(),
                waiting=None,
                error=None,
            )
            if result.get("outcome") == "not_expense":
                from outcomes import queue_outcome

                queue_outcome(draft, "not_expense")
            # The payment's own files are filed first; those of a bill it paid follow.
            receipts = (result.get("sources") or [])[: len(draft["files"])]
            if (
                draft.get("usual_payment")
                and result.get("entry_id")
                and receipts
                and not draft.get("receipt_reading")
            ):
                from receipts import digest

                filed = [self.root.parent / source for source in receipts]
                draft["receipt_reading"] = dict(
                    state="queued",
                    queued_at=now(),
                    sources=receipts,
                    digests=[digest(path) for path in filed if path.is_file()],
                    entry_id=result["entry_id"],
                )
            self.put(draft)  # The worker's next purge removes uploads.

    def agent_run(self, draft, *signals):
        """The Stop of the agent's work on this item (its queued time names the attempt)."""
        reading = draft.get("receipt_reading", {})
        item = reading if reading.get("state") == "reading" else draft
        return self.stops.open(draft["id"], item.get("queued_at"), *signals)

    def stopped(self, draft):
        """The owner stopped the agent: the item waits for them, and nothing failed."""
        with self.mutex:
            self.stops.close(draft["id"])
            draft.pop("stop_requested", None)
            reading = draft.get("receipt_reading", {})
            if reading.get("state") == "reading":
                run = reading.get("run")
                if run and run["end"] is None:
                    stopped(run)
                    reading.setdefault("runs", []).append(run)
                reading.update(
                    state="failed",
                    stopped=True,
                    message="You stopped the agent. The payment and its receipt are saved.",
                )
                agent_timeouts.reset(reading)
                self.put(draft)
                return
            for run in draft["runs"]:
                if run["end"] is None:
                    stopped(run)
            agent_timeouts.reset(draft)
            draft.update(state="failed", stopped=True, error=None, waiting=None)
            for task in ("words", "ledger_fix"):
                if draft.get(task):
                    draft[task]["state"] = "failed"
            self.put(draft)

    def release_claim(self, draft):
        draft.pop("claim", None)
        draft.pop("account_consent", None)
        draft.pop("hand_checks", None)

    def claim(self, draft, token=None, previous_token=None):
        with self.mutex:
            if draft["state"] not in ("queued", "failed", "question"):
                raise ValueError(
                    "Only queued, failed or question items can be finished by hand"
                )
            previous = draft.get("claim")
            if (
                previous
                and previous["token"] != token
                and previous["token"] != previous_token
            ):
                raise ValueError("Another page is finishing this item")
            if token is not None and (
                not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token)
            ):
                raise ValueError("Invalid form claim token")
            draft["claim"] = dict(
                token=token or secrets.token_hex(32),
                expires_at=(self.clock() + timedelta(minutes=30)).isoformat(),
            )
            self.put(draft)
            return draft["claim"]["token"]

    def require_claim(self, draft, token, *, renew=True):
        if (
            not isinstance(token, str)
            or not token.isascii()
            or not draft.get("claim")
            or not secrets.compare_digest(draft["claim"]["token"], token)
        ):
            raise ValueError(
                "This page no longer owns the item; reopen Finish it yourself"
            )
        if renew:
            self.claim(draft, token)
