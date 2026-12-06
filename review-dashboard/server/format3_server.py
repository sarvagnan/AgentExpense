"""Format 3 startup, committed reads, the post-commit hook and Queue recovery.

Saves go through `ledger_writer` (one complete save on either format)."""

from contextlib import contextmanager, nullcontext
from dataclasses import replace
from shutil import rmtree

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
        return result

    return committed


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

    for s in statements.all():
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
