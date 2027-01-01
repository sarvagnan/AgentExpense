"""Post-save receipt readings; financial disagreements always need a human choice."""

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from hashlib import file_digest
import secrets
import re
import logging
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import threading
import unicodedata

import agent
from corrections import apply, wire_entry
from replacements import entry_hash, safe_evidence
from store import entries
from ledger_lock import ledger_lock
from transactions import payment_value, reject_invisible


def printed_payment_time(raw):
    if not isinstance(raw, str) or raw[10:11] not in ("T", " "):
        raise ValueError("Expected a date and time")
    stamp, _, zone = (raw[:10] + "T" + raw[11:]).partition(" ")
    payment = datetime.fromisoformat(stamp)
    if not zone:
        return payment
    if payment.tzinfo is not None:
        raise ValueError("Expected one time zone")
    if zone.startswith(("+", "-")):
        return datetime.fromisoformat(stamp + zone)
    if zone in ("PST", "PDT"):
        offset = -8 if zone == "PST" else -7
        return payment.replace(tzinfo=timezone(timedelta(hours=offset)))
    return payment.replace(tzinfo=ZoneInfo(zone))


# Where a printed 04/05/2026 has one usual reading. Other places print it both ways, or
# put the year first, so there the date stays unknown.
MONTH_FIRST = {"US"}
DAY_FIRST = set(
    "AE AR AT AU BD BE BR CH CL CO CZ DE DK EG ES FI FR GB GR ID IE IL IN IT LK LU MX MY NL "
    "NO NZ PE PK PL PT RO SA SG TH TR UA VN".split()
)


def usual_reading(first, second, year, locale, client_zone):
    """The day such a date names by the ledger's locale, unless that day is still to come."""
    region = re.search(r"[-_]([A-Z]{2})(?![A-Z0-9])", (locale or "").upper())
    if not region or region[1] not in MONTH_FIRST | DAY_FIRST:
        raise ValueError("Day and month could be either way round")
    month, day = (first, second) if region[1] in MONTH_FIRST else (second, first)
    result = date(year, month, day)
    zone = ZoneInfo(client_zone) if client_zone else timezone.utc
    if result > datetime.now(zone).date():
        raise ValueError("This payment date is in the future")
    return result


def validate_reading(answer, client_zone=None, locale=None):
    """Normalize uncertain printed facts independently; one bad fact never loses a receipt."""
    # Only notes are free text. Check names and printed identifiers before normalizing facts.
    reject_invisible(answer, text_fields=("answer.notes",), strict_lines=True)
    notes = answer.get("notes") or []

    def unknown(field, label):
        raw = answer.get(field)
        if raw is not None:
            readable = "".join(
                f"\\u{ord(c):04x}" if unicodedata.category(c) in ("Cc", "Cf") else c
                for c in str(raw)
            )
            notes.append(f"Receipt {label} not understood: {readable}")
        answer[field] = None

    raw = answer.get("date")
    if raw is not None:
        try:
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
                answer["date"] = date.fromisoformat(raw).isoformat()
            else:
                match = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", raw)
                if not match:
                    raise ValueError()
                first, second, year = map(int, match.groups())
                if first > 12:
                    printed = date(year, second, first)
                elif second > 12:
                    printed = date(year, first, second)
                else:
                    printed = usual_reading(first, second, year, locale, client_zone)
                answer["date"] = printed.isoformat()
        except (ValueError, TypeError, LookupError):
            unknown("date", "date")
    if answer.get("amount") is not None:
        try:
            value = Decimal(answer["amount"])
            if not value.is_finite() or value < 0:
                raise ValueError()
            answer["amount"] = format(value, "f")
        except (InvalidOperation, ValueError, TypeError):
            unknown("amount", "amount")
    if answer.get("payment_datetime") is not None:
        try:
            payment = printed_payment_time(answer["payment_datetime"])
            if payment.tzinfo is not None and client_zone:
                answer["date"] = (
                    payment.astimezone(ZoneInfo(client_zone)).date().isoformat()
                )
        except (ValueError, ZoneInfoNotFoundError, OverflowError):
            unknown("payment_datetime", "payment time")
    answer["notes"] = notes if notes else (None if answer.get("notes") is None else [])


def payment_rows(entry, accounts):
    rows = []
    for posting in entry["postings"]:
        kind = accounts.get(posting["account"], {}).get("kind")
        redeemed = kind == "points" and bool(posting["cost"])
        if (kind in ("bank", "card", "cash", "wallet") or redeemed) and Decimal(
            posting["amount"]
        ) < 0:
            code, amount = payment_value(posting, points=redeemed)
            rows.append(
                dict(posting, commodity=code, amount=format(amount, "f"))
                if redeemed
                else posting
            )
    return rows


def payment_totals(payments):
    totals = {}
    for row in payments:
        code = row["commodity"]
        totals[code] = format(
            Decimal(totals.get(code, "0")) - Decimal(row["amount"]), "f"
        )
    return totals


def printed_currency_total(entry, totals, currency):
    if not currency:
        return next(iter(totals.values())) if len(totals) == 1 else None
    if currency in totals:
        return totals[currency]
    expenses = [p for p in entry["postings"] if p["account"].startswith("Expenses:")]
    if len(expenses) == 1:
        expense = expenses[0]
        if (
            expense["commodity"] == currency
            and (expense["cost"] or {}).get("commodity") in totals
        ):
            return expense["amount"]
    return None


def amount_differs(answer, total):
    if total is None:
        return bool(answer["currency"] or answer["amount"] is not None)
    return answer["amount"] is not None and Decimal(answer["amount"]) != Decimal(total)


def compare_entry(reading, entry, accounts):
    answer = reading["answer"]
    payments = payment_rows(entry, accounts)
    totals = payment_totals(payments)
    currency = answer["currency"]
    total = printed_currency_total(entry, totals, currency)
    disagrees = (
        answer["date"]
        and answer["date"] != entry["date"]
        or amount_differs(answer, total)
        or answer["paying_account"]
        and {row["account"] for row in payments} != {answer["paying_account"]}
    )
    reading.update(
        version=entry_hash(entry),
        entry=deepcopy(entry),
        entry_totals=totals,
        state="question" if disagrees else "ready",
    )
    reading["entry_expense"] = (
        dict(amount=total, currency=currency)
        if currency and currency not in totals and total is not None
        else None
    )


def entry_changed(reading, entry, accounts):
    """Compare a waiting question with its entry as it is now."""
    compare_entry(reading, entry, accounts)
    reading.pop("refusal", None)
    reading["reask"] = "The entry changed. Check the updated details."


def recheck_questions(settings, drafts):
    """After an edit, a waiting question shows the entry as it is now, or ends when they agree."""
    from agentexpense_core import format3_committed_entry
    from ledger_manifest import SQLITE_DATABASE
    from read_cache import committed_inputs

    with drafts.mutex:
        for draft in drafts.all():
            reading = draft.get("receipt_reading", {})
            if reading.get("state") != "question" or not reading.get("version"):
                continue
            entry = format3_committed_entry(
                settings.ledger / SQLITE_DATABASE, reading["entry_id"]
            )
            if not entry or entry_hash(entry) == reading["version"]:
                continue
            path = "data/accounts.json"
            documents = committed_inputs(settings.ledger, [path])[1]
            entry_changed(reading, entry, documents[settings.ledger / path]["accounts"])
            drafts.put(draft)


def digest(path):
    with path.open("rb") as handle:
        return file_digest(handle, "sha256").hexdigest()


def filed_receipts(root, reading, entry):
    """The files attached with the payment, where its entry has them now.
    A changed date renames them, so their contents identify them. A paid bill, a statement
    and files attached later are not this payment's receipt."""

    def receipt(source):
        path = root / source
        return source in reading["sources"] or (
            source.startswith("Bills/")
            and path.is_file()
            and digest(path) in reading.get("digests", [])
        )

    return [source for source in entry["evidence"] if receipt(source)]


def resume_cancelled(worker, identity, run=None):
    with worker.drafts.mutex:
        latest = worker.drafts.get(identity, include_discarded=True)
        if latest.get("receipt_reading", {}).get("state") == "reading":
            reading = latest["receipt_reading"]
            reading.update(state="queued", consecutive_timeouts=0)
            if run:
                run.update(outcome="interrupted", error="Receipt reading interrupted")
                reading["run"] = run
            if worker.drafts.stops.stopping(identity):  # The owner's Stop still holds.
                reading["state"] = "reading"
                worker.drafts.stopped(latest)
                return
            worker.drafts.put(latest)


def read(worker, draft):
    import agent_timeouts

    settings = worker.pause.select()
    with worker.drafts.mutex:
        try:
            draft = worker.drafts.get(draft["id"])
        except FileNotFoundError:
            return
        reading = draft["receipt_reading"]
        ready = reading["state"] == "ready"
        if not ready:
            if reading["state"] != "queued":
                return
            reading.update(
                state="reading",
                run=agent.started_run(settings),
            )
            worker.drafts.put(draft)
    if ready:
        choose(settings, worker.drafts, draft, "agree")
        return
    from read_cache import committed_inputs

    documents = committed_inputs(settings.ledger)[1]
    entry = next(
        (e for e in entries(documents) if e["id"] == reading["entry_id"]), None
    )
    if entry:
        # An edit since the payment was saved may have moved or removed its receipt.
        reading["sources"] = filed_receipts(settings.ledger, reading, entry)
        if not reading["sources"]:
            reading.update(
                state="dismissed",
                message="The receipt is no longer attached to this entry.",
            )
            worker.drafts.put(draft)
            return
    for source in reading["sources"]:
        safe_evidence(settings.ledger, source)
    from agent_stop import FINISHED, SAVING

    cancel = threading.Event()
    stop = worker.drafts.agent_run(draft, cancel)
    worker.receipt_cancellations[reading["entry_id"]] = cancel
    task = {**draft, "receipt_task": reading}
    try:
        answer, run = agent.run(
            settings, task, worker.drafts.folder(draft["id"]), cancel=stop
        )
        stop.accept(run, SAVING)
    except agent.AgentFailure as exc:
        worker.receipt_cancellations.pop(reading["entry_id"], None)
        if cancel.is_set():
            resume_cancelled(worker, draft["id"], exc.record)
            return
        reading["run"] = exc.record
        reading.setdefault("runs", []).append(exc.record)
        reading.setdefault("attempt_runs", []).append(exc.record)
        if stop.settle(FINISHED):
            worker.drafts.stopped(draft)
            return
        if exc.kind == "timeout":
            if agent_timeouts.failed(reading, exc.kind):
                message = agent_timeouts.reason(settings.timeout, receipt=True)
                reading.update(state="failed", message=message)
                from outcomes import queue_outcome

                snapshot = {
                    **draft,
                    "runs": reading["attempt_runs"],
                    "error": message,
                    "result": {"sources": reading["sources"]},
                }
                queue_outcome(snapshot, "failed")
                draft["audit_pending"] = snapshot["audit_pending"]
            else:
                reading["state"] = "queued"
        elif exc.kind == "invalid_schema":
            agent_timeouts.reset(reading)
            reading.update(state="unreadable", message=str(exc))
        elif exc.kind != "bad_answer":
            agent_timeouts.reset(reading)
            worker.pause.reject(exc)
            reading["state"] = "queued"
        else:
            agent_timeouts.reset(reading)
            reading.update(
                state="unreadable",
                message="The receipt could not be read. Use Edit entry to add its details.",
            )
        worker.drafts.put(draft)
        return
    worker.receipt_cancellations.pop(reading["entry_id"], None)
    if cancel.is_set():
        resume_cancelled(worker, draft["id"])
        return
    with worker.drafts.mutex:
        latest = worker.drafts.get(draft["id"], include_discarded=True)
        if latest.get("receipt_reading", {}).get("state") == "cancelled":
            return
    agent_timeouts.reset(reading)
    validate_reading(answer, draft["client_zone"])
    reading.setdefault("runs", []).append(run)
    reading.setdefault("attempt_runs", []).append(run)
    worker.pause.success()
    reading.update(answer=answer, run=run)
    if not answer["read_ok"]:
        reading.update(
            state="unreadable",
            message="The receipt could not be read. Use Edit entry to add its details.",
        )
        worker.drafts.put(draft)
        return
    with ledger_lock(settings.ledger):
        documents = committed_inputs(settings.ledger)[1]
        entry = next(
            (e for e in entries(documents) if e["id"] == reading["entry_id"]), None
        )
        if not entry:
            return
        # Keep both sides structured; the page supplies its own date/money formats.
        compare_entry(
            reading,
            entry,
            documents[settings.ledger / "data/accounts.json"]["accounts"],
        )
        reading["operation_id"] = reading.get("operation_id") or secrets.token_hex(16)
        worker.drafts.put(draft)
    if reading["state"] == "ready":
        choose(settings, worker.drafts, draft, "agree")


def choose(settings, drafts, draft, choice, version=None):
    draft = drafts.get(draft["id"])
    reading = draft.get("receipt_reading", {})
    if choice not in ("use", "keep", "agree"):
        raise ValueError("Choose Use the receipt or Keep the entry")
    if reading.get("state") == "done":
        if reading.get("choice") not in (choice, "agree"):
            raise ValueError("This receipt question was already answered")
        return draft
    if reading.get("state") not in ("question", "ready"):
        raise ValueError("The receipt is not waiting for an answer")
    if choice == "agree" and reading["state"] != "ready":
        raise ValueError("A receipt disagreement needs a choice")
    if reading["state"] == "ready":
        choice = "agree"
    elif version != reading["version"] and (
        version is not None or reading.get("reask")
    ):
        # A replay of the old choice cannot answer the refreshed question.
        return draft

    def prepare_receipt(documents, current):
        nonlocal choice
        accounts = documents[settings.ledger / "data/accounts.json"]["accounts"]
        if entry_hash(current) != reading["version"]:
            entry_changed(reading, current, accounts)
            draft["waiting"] = None
            drafts.put(draft)
            if reading["state"] == "question":
                return None
            choice = "agree"
        return correction_body(settings, reading, choice, accounts)

    entry_id = reading["entry_id"]
    body = dict(version=reading["version"], receipt=dict(choice=choice))
    author = reading.get("run") or {}
    result = apply(
        settings,
        entry_id,
        reading["operation_id"],
        body,
        drafts=drafts,
        actor="receipt reader",
        trailer=f"Added-by: {author.get('adapter', settings.adapter)}/{author.get('model', settings.model)} (receipt details for {entry_id})",
        prepare_receipt=prepare_receipt,
    )
    if result is None:
        return draft
    # Fetch the latest draft so a failed response cannot erase a retained answer.
    try:
        draft = drafts.get(draft["id"], include_discarded=True)
        finish_reading(draft, choice, result)
        drafts.put(draft)
    except Exception:
        logging.getLogger(__name__).exception("Receipt reading completion deferred")
        finish_reading(draft, choice, result)
    return draft


def finish_reading(draft, choice, result):
    draft["receipt_reading"].pop("refusal", None)
    draft["receipt_reading"].update(
        state="done",
        choice=choice,
        result=result,
        message="Receipt details saved."
        if choice != "keep"
        else "Entry kept. Receipt notes saved.",
    )
    draft["waiting"] = None


class ReceiptEditRequired(ValueError):
    pass


def correction_body(settings, reading, choice, accounts):
    before = reading["entry"]
    answer = reading["answer"]
    proposal = wire_entry(settings, before)
    entry = proposal["entry"]
    payment_references = [
        value for value in answer.get("payment_references") or [] if value.strip()
    ]
    order_ids = [
        value for value in answer.get("merchant_order_ids") or [] if value.strip()
    ]
    existing = entry["references"]
    reference = existing["reference"] if existing else None
    if reference is None and payment_references:
        reference = payment_references[0]
    existing_order_ids = existing["order-id"] if existing else []
    order_ids = list(dict.fromkeys([*existing_order_ids, *order_ids]))
    if reference is not None or order_ids:
        entry["references"] = {"reference": reference, "order-id": order_ids}

    notes = list(entry["notes"])
    for note in [
        *(answer["notes"] or []),
        *(["Receipt payee: " + answer["payee"]] if answer["payee"] else []),
        *(
            ["Receipt payment time: " + answer["payment_datetime"]]
            if answer["payment_datetime"]
            else []
        ),
        *(
            f"Receipt reference: {value}"
            for value in payment_references
            if value != reference
        ),
        # Older pending readings did not distinguish the types of identifiers.
        *(
            f"Receipt identifier: {value}"
            for value in answer.get("references") or []
            if value.strip()
        ),
    ]:
        lines = note.split("\n")
        if not any(notes[i : i + len(lines)] == lines for i in range(len(notes))):
            notes.extend(lines)
    entry["notes"] = notes
    if choice == "use":
        payers = payment_rows(before, accounts)
        total = printed_currency_total(
            before, payment_totals(payers), answer["currency"]
        )
        financial_change = (
            amount_differs(answer, total)
            or answer["paying_account"]
            and {p["account"] for p in payers} != {answer["paying_account"]}
        )
        if financial_change and (
            len(entry["postings"]) != 2
            or len(payers) != 1
            or any(p["cost"] for p in entry["postings"])
            or len({p["commodity"] for p in entry["postings"]}) != 1
        ):
            raise ReceiptEditRequired(
                "The receipt changes a split payment or currency conversion. Use Edit entry to allocate it, or Keep the entry."
            )
        if answer["date"]:
            entry["date"] = answer["date"]
        if financial_change:
            code = answer["currency"] or payers[0]["commodity"]
            account = answer["paying_account"] or payers[0]["account"]
            if (
                accounts.get(account, {}).get("kind")
                not in ("bank", "card", "cash", "wallet")
                or accounts[account]["currency"] != code
            ):
                raise ReceiptEditRequired(
                    "Use Edit entry to change the receipt account or currency, or Keep the entry."
                )
            value = answer["amount"] or str(-Decimal(payers[0]["amount"]))
            for p in entry["postings"]:
                if p["account"] == payers[0]["account"]:
                    p.update(account=account, amount="-" + value, commodity=code)
                else:
                    p.update(amount=value, commodity=code)
    return dict(
        version=reading["version"],
        proposal=proposal,
        sources=before["evidence"],
        reason="Receipt details",
        approved_accounts=[],
        receipt=dict(
            answer=answer,
            choice=choice,
            run=reading.get("run"),
            entry_totals=reading["entry_totals"],
        ),
    )
