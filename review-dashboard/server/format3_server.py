"""Startup, committed reads, the post-commit hook and Queue recovery.

Saves go through `ledger_writer`."""

from contextlib import contextmanager, nullcontext
from dataclasses import replace
import json
import logging
from pathlib import Path
from shutil import rmtree
import threading
import time

from format3_store import pinned_export
from ledger_lock import ledger_lock
from ledger_writer import receipt_result, retain, store as write_store


def initialize(root, drafts, *, retention=None, statements=None, retain_handle=False):
    with ledger_lock(root):
        store = write_store(root)
        try:
            store.recover_evidence()
            store.validate()
            if retention:

                def receipts(operation):
                    assert store is not None
                    return store.receipts(operation)

                retention.settle(receipts)
            finish_drafts(store, drafts)
            if statements:
                finish_statements(store, statements)
            rmtree(drafts.root / "format3-stage", ignore_errors=True)
            if retain_handle:
                retain(root, store)
        finally:
            store = None


@contextmanager
def read_settings(settings):
    with pinned_export(settings.ledger) as generation:
        yield replace(settings, ledger=generation)


def after_commit(settings):
    """The seam's post-commit hook: publish the new revision and check it in the background."""

    def committed(result, current):
        from ledger_check import committed as check
        from data_refresh import get

        if refresh := get(settings.ledger):
            refresh.request(
                current
            )  # A replay asks again for the current revision; its receipt keeps its own commit.
            result = refresh.result(result)
        check(settings.ledger)
        sync_snapshot(settings, current)
        return result

    return committed


class Mirror:
    """The sync folder's snapshot (local.json `snapshots`), taken once saves stay quiet for `delay`."""

    def __init__(self, root, folder, delay):
        from format3_snapshot import MIRROR, MIRRORED

        self.root, self.folder, self.delay = root, Path(folder), delay
        self.mutex, self.running, self.timer = threading.Lock(), threading.Lock(), None
        self.failures, self.error, self.wait = 0, None, 0.0
        try:  # A restart does not snapshot again a revision the folder already holds.
            record = json.loads((self.folder / MIRRORED).read_bytes())
            # A 0.3.0 record names a per-revision folder: mirror into snapshot/ once.
            self.requested = (
                record["revision"] if record["snapshot"] == MIRROR else None
            )
        except (OSError, ValueError, KeyError, TypeError):
            self.requested = None

    def request(self, revision, *, retry=False):
        with self.mutex:
            if (
                revision == self.requested and not retry
            ) or time.monotonic() < self.wait:
                return
            self.requested = revision
            if self.timer:
                self.timer.cancel()
            # A retry waits at least a second, so a held lock is not polled in a loop.
            delay = max(self.delay, 1) if retry else self.delay
            self.timer = threading.Timer(delay, self.run)
            self.timer.daemon = True
            self.timer.start()

    def run(self):
        from format3_snapshot import mirror

        with self.running:
            try:
                mirror(self.root, self.folder)
                self.failures, self.error = 0, None
            except (
                BlockingIOError
            ):  # A save holds the ledger: try after another quiet period.
                self.request(self.requested, retry=True)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                if (
                    error != self.error
                ):  # Once per distinct error, then back off quietly.
                    logging.getLogger(__name__).warning(
                        "Sync snapshot deferred: %s", error
                    )
                with self.mutex:
                    self.error, self.failures = error, self.failures + 1
                    self.wait = time.monotonic() + min(30 * 2**self.failures, 3600)
                    self.requested = (
                        None  # A maintenance tick after the wait asks again.
                    )


_mirrors, _mirrors_mutex = {}, threading.Lock()


def sync_snapshot(settings, revision=None, *, retry=False):
    """After a commit, or on the worker's maintenance tick for commits made outside the server."""
    from format3_store import revision as current

    if not settings.snapshot_folder or not (
        revision := revision or current(settings.ledger)
    ):
        return
    with _mirrors_mutex:
        job = _mirrors.get(key := Path(settings.ledger).resolve())
        if job is None or (job.folder, job.delay) != (
            Path(settings.snapshot_folder),
            settings.snapshot_delay,
        ):
            job = _mirrors[key] = Mirror(
                settings.ledger, settings.snapshot_folder, settings.snapshot_delay
            )
    job.request(revision, retry=retry)


def settle_correction(drafts, draft_id, result, fields):
    with drafts.mutex:
        for draft in drafts.all():
            saved = draft.get("result") or {}
            if saved.get("entry_id") == result["entry_id"]:
                saved.update(fields)
                drafts.put(draft)
            if draft["id"] == draft_id and draft["state"] != "added":
                drafts.release_claim(draft)
                drafts.completed(draft, {**result, **fields, "outcome": "ready"})


def finish_drafts(store, drafts):
    """Replay only durable results suited to the draft or receipt being recovered."""
    from corrections import projection
    from receipts import finish_reading

    from rules_service import digest

    current = None
    for draft in drafts.all(include_discarded=True):
        if accounts := draft.pop("intake_account_pending", None):
            for file_id, spec in accounts.items():
                for row in store.receipts(
                    digest([draft["id"], file_id, "account"])[:32]
                ):
                    if row["kind"] == "format3":
                        draft.setdefault("intake_accounts", {})[file_id] = row[
                            "result"
                        ]["account"]
                        draft.setdefault("intake_account_specs", {})[file_id] = spec
            drafts.put(draft)
        if pending := draft.get("audit_pending"):
            unsettled = [
                r
                for r in pending
                if not any(
                    receipt["kind"] == "format3" and receipt["request_hash"] == r["id"]
                    for receipt in store.receipts(r["id"])
                )
            ]
            if unsettled != pending:
                draft["audit_pending"] = unsettled
                draft.pop("audit_error", None)
                drafts.put(draft)
        if operation := draft.pop("reserved_op", None):
            # An owner-message attachment: its message saved (complete the draft) or never did.
            message = next(
                (r for r in store.receipts(operation) if r["kind"] == "format3"), None
            )
            if message:
                drafts.completed(draft, dict(audit_id=message["audit"]["id"]))
            else:
                drafts.put(draft)
        if operation := draft.get("correction_save"):
            correction = next(
                (
                    receipt_result(row)
                    for row in store.receipts(operation)
                    if (row["audit"] or {}).get("kind") == "correction"
                    and not row["audit"].get("receipt")
                    and row["audit"]["entry_id"]
                    == draft.get("correction", {}).get("entry_id")
                ),
                None,
            )
            if correction:
                drafts.release_claim(draft)
                drafts.completed(draft, {**correction, "outcome": "ready"})
            else:
                draft.pop("correction_save")
                drafts.put(draft)
        if draft.get("trashed_at") or draft.get("intake_complete"):
            continue
        saved = next(
            (
                receipt_result(receipt)
                for receipt in store.receipts(draft["id"])
                if (
                    (row := receipt["audit"] or {}).get("kind") == "draft"
                    and row.get("outcome") == "added"
                )
                or (row.get("kind") == "rule" and receipt["result"].get("entry_id"))
                or (
                    draft.get("bill_request")
                    and receipt["kind"] == "format3"
                    and receipt["request_hash"] == draft["id"]
                    and receipt["result"].get("outcome") == "bill"
                )
            ),
            None,
        )
        reading = draft.get("receipt_reading", {})
        receipt = (
            next(
                (
                    (receipt["audit"]["receipt"], receipt_result(receipt))
                    for receipt in store.receipts(reading["operation_id"])
                    if (receipt["audit"] or {}).get("kind") == "correction"
                    and receipt["audit"].get("receipt")
                    and receipt["audit"]["entry_id"] == reading.get("entry_id")
                ),
                None,
            )
            if reading.get("operation_id")
            else None
        )
        with drafts.mutex:
            latest = drafts.get(draft["id"], include_discarded=True)
            if saved is not None and latest["state"] != "added":
                drafts.completed(latest, saved)
            if entry_id := (latest.get("result") or {}).get("entry_id"):
                if current is None:
                    _, documents = store.snapshot()
                    accounts = documents["data/accounts.json"]["accounts"]
                    current = {
                        entry["id"]: entry
                        for path, rows in documents.items()
                        if path.startswith("data/expenses/")
                        for entry in rows
                    }
                if entry := current.get(entry_id):
                    fields = projection(entry, accounts)
                    if any(latest["result"].get(k) != v for k, v in fields.items()):
                        latest["result"].update(fields)
                        drafts.put(latest)
            if receipt and latest.get("receipt_reading", {}).get("state") in (
                "reading",
                "ready",
                "question",
                "queued",
            ):
                details, result = receipt
                finish_reading(latest, details["choice"], result)
                drafts.put(latest)


def finish_statements(store, statements):
    """An Apply with a receipt for its session and generation is applied; without one, the marker
    clears (only here, at startup). Applied periods file their other attempts again."""
    from statements import apply_key

    sessions = statements.all()
    # Before workers start, a scan containing only completed sessions cannot
    # have another attempt to file. Mixed queues need fresh reads after each
    # Apply because filing can advance a later session's generation.
    completed_only = all(
        s.get("state") in ("applied", "already_filed") for s in sessions
    )
    for s in sessions:
        if s["state"] == "applying" and s.get("apply_started"):
            saved = next(
                (
                    receipt_result(row)
                    for row in store.receipts(s["id"])
                    if row["kind"] == "format3" and row["request_hash"] == apply_key(s)
                ),
                None,
            )
            s.update(apply_started=False)
            if saved:
                s.update(state="applied", result=saved, waiting=None)
            statements.put(s)
        if s["state"] == "applied" and not s.get("discarded_until"):
            statement = s.get("statement") or {}
            if completed_only or not (
                statement.get("account") and statement.get("periodEnd")
            ):
                statements.remove_files(s)
            else:
                statements.file_others(s)


@contextmanager
def retention_reader(retention, settings, export=None):
    import json
    from retention_service import Retention

    with (
        nullcontext(replace(settings, ledger=export))
        if export
        else read_settings(settings) as reader
    ):
        service = Retention(reader, retention.drafts, retention.clock)
        service.statements = retention.statements
        rows = json.loads((reader.ledger / "ledger-format3.json").read_bytes())[
            "tables"
        ]["entry_origins"]
        service.history.initial.update(
            row["entry_id"] for row in rows if row["first_root"]
        )
        service.history.times.update(
            (row["entry_id"], row["addition_time"])
            for row in rows
            if row["addition_time"]
        )
        yield service
