"""Server-owned review queue and recoverable, audited human decisions.

The audit log is the durable decision/history/idempotency store. Duplicate links
are canonical one-way edges on the smaller actual ID; settled edges aren't inferred
again. Import/readers can use link_pair for additional uncertainty reasons.
"""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from hashlib import sha256
import json
import os
import re
import secrets
import subprocess

from transactions import Transaction, jj, refresh, reject_invisible, payment_value
from currency_settings import SettingsRecords
from store import load, load_readonly, entries, validate, points_codes
from read_cache import activated, committed_inputs, revision_signature
from audit import records, event, append, audit_path

REASONS = {
    "amount-date-gap": "Same amount, but the dates are more than three days apart.",
    "dissimilar-name": "Same amount, but the names differ.",
    "several-candidates": "Several entries could match this expense.",
    "overlapping-statements": "Overlapping statements may contain the same row.",
    "imported-after-start": "Later imported history may repeat this expense.",
}
DOUBT_WINDOW = timedelta(days=7)
PENDING_ACTIONS = ("keep-pending", "confirm-pending")
PLACEHOLDER_CATEGORIES = {
    "uncategorized",
    "uncategorised",
    "unclassified",
    "unknown",
    "suspense",
}
ENTRY_ID_RE = re.compile(r"^([0-9a-f]{16})(?:-[A-Z]{3})?$")
MAX_EXTRA_IDS = 500


def parse_extra_ids(raw):
    if not raw:
        return ()
    seen = set()
    for part in str(raw).split(","):
        token = part.strip()
        if not token:
            continue
        match = ENTRY_ID_RE.match(token)
        if not match:
            continue
        seen.add(match.group(1))
        if len(seen) >= MAX_EXTRA_IDS:
            break
    return tuple(sorted(seen))


def digest(value):
    return sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()


def link_pair(actual, one, two, reason):
    if reason not in REASONS or one == two or one not in actual or two not in actual:
        raise ValueError("Invalid possible duplicate pair")
    owner, target = sorted((one, two))
    links = {
        link["id"]: link for link in actual[owner].get("possible-duplicate-of", [])
    }
    links[target] = dict(id=target, reason=reason)
    actual[owner]["possible-duplicate-of"] = sorted(
        links.values(), key=lambda link: link["id"]
    )


def unlink_pair(actual, one, two):
    owner, target = sorted((one, two))
    actual[owner]["possible-duplicate-of"] = [
        link for link in actual[owner]["possible-duplicate-of"] if link["id"] != target
    ]


def decision_state(lines):
    decisions, touched = {}, {}
    for line in lines:
        if line["kind"] != "review-action":
            continue
        for change in line["changes"]:
            touched[change["entry_id"]] = line["id"]
            if change.get("other_id"):
                touched[change["other_id"]] = line["id"]
            if change.get("decision"):
                decisions[change["entry_id"]] = change["decision"]
    return decisions, touched


def version(entry, touched):
    return digest([entry, touched.get(entry["id"])])


def pending_versions(lines, actual, touched):
    """Carry a keep decision across filing the cited export only.
    Compare the entire entry with its original evidence restored. A later
    financial edit, note, replacement file or decision still invalidates it.
    """
    kept = {}
    for line in lines:
        if line["kind"] == "review-action" and line["action"] == "keep-pending":
            for change in line["changes"]:
                kept[change["entry_id"]] = change["after_version"]
        elif line["kind"] == "change" and line.get("note") == "Filed historical export":
            for edit in line["entries"]:
                key = edit["id"]
                fields = edit.get("changed_fields", {})
                entry = actual.get(key)
                if key not in kept or not entry or set(fields) != {"evidence"}:
                    continue
                evidence = fields["evidence"]
                if (
                    entry["evidence"] == evidence["after"]
                    and version(dict(entry, evidence=evidence["before"]), touched)
                    == kept[key]
                ):
                    kept[key] = version(entry, touched)
    return kept


def review_postings(entry, points):
    rows = [
        p
        for p in entry["postings"]
        if p["account"].split(":")[0] in ("Expenses", "Income")
    ]
    return [p for p in rows if p["commodity"] not in points] or rows


def has_category(account):
    return account.startswith(("Expenses:", "Income:")) and not any(
        part.strip().lower() in PLACEHOLDER_CATEGORIES for part in account.split(":")
    )


def unresolved_category(account, accounts):
    return account.partition(":")[0] in ("Expenses", "Income") and (
        account not in accounts or not has_category(account)
    )


def require_resolved_categories(entry, accounts):
    if any(unresolved_category(p["account"], accounts) for p in entry["postings"]):
        raise ValueError(
            "Choose a category for every posting before confirming this entry"
        )


def added_notes(text, entry):
    existing = "\n".join(entry["notes"]).strip()
    if text == existing:
        return ""
    if existing and text.startswith(existing + "\n"):
        return text[len(existing) + 1 :]
    return text


def wait_target(notes):
    for note in notes:
        for clause in re.split(r"[.!?;,\n]", note.casefold()):
            wait = re.search(
                r"\b(?:await(?:ing)?|wait(?:ing)?\s+(?:for|until)|hold\s+until|pending|needs?)\s+"
                r"(?:(?:for|a|an|the|card|bank|missing)\s+)*(statement|receipt)\b",
                clause,
            )
            if wait and not re.search(
                r"\b(?:no|not|never|\w+n['’]t)\b", clause[: wait.start()]
            ):
                return wait[1]
    return None


def pending_account(entry, accounts, payment):
    return next(
        (
            p["account"]
            for p in entry["postings"]
            if unresolved_category(p["account"], accounts)
        ),
        entry["currentAccount"]
        or next(
            (p["account"] for p in entry["postings"] if p["account"] != payment),
            payment,
        ),
    )


def pending_details(entry, public, accounts):
    categorized = not any(
        unresolved_category(p["account"], accounts) for p in entry["postings"]
    )
    source = entry["statement"] or {}
    imported = not source.get("end") and any(
        source.get(key) is not None for key in ("source-page", "source-row")
    )
    waiting = wait_target(entry["notes"])
    if not categorized:
        reason = "Imported · category not chosen" if imported else "Category not chosen"
    elif waiting:
        reason = f"Waiting for a {waiting}"
    else:
        reason = "Imported as pending" if imported else "Still pending"
    return dict(
        pendingReason=reason,
        canConfirm=categorized,
        reviewAccount=pending_account(public, accounts, public["account"]),
    )


def summary(entry, accounts, touched, *, points=None):
    if points is None:
        points = points_codes(accounts)
    payment = next(
        (
            p
            for p in entry["postings"]
            if accounts.get(p["account"], {}).get("kind")
            in ("bank", "card", "cash", "wallet")
            and Decimal(p["amount"]) < 0
        ),
        None,
    )
    payment = payment or next(
        (p for p in entry["postings"] if p["commodity"] in points and p["cost"]), None
    )
    payment = payment or next(
        (
            p
            for p in entry["postings"]
            if accounts.get(p["account"], {}).get("currency")
        ),
        entry["postings"][-1],
    )
    review = next(iter(review_postings(entry, points)), None)
    currency, signed = payment_value(
        payment, points=payment["commodity"] in points and bool(payment["cost"])
    )
    amount = abs(signed)
    totals = {}
    for posting in entry["postings"]:
        redeemed = posting["commodity"] in points and bool(posting["cost"])
        if (
            accounts.get(posting["account"], {}).get("kind")
            in ("bank", "card", "cash", "wallet")
            or redeemed
        ):
            code, value = payment_value(posting, points=redeemed)
            totals[code] = totals.get(code, Decimal(0)) + value
    amounts = {code: str(abs(total)) for code, total in totals.items() if total}
    if currency in amounts:
        amount = Decimal(amounts[currency])
    kind = (
        "Points"
        if currency in points
        else "Expense"
        if review
        and review["account"].startswith("Expenses")
        and Decimal(review["amount"]) >= 0
        else "Refund"
        if review and review["account"].startswith("Expenses")
        else "Income"
        if review
        else "Transfer"
    )
    return dict(
        amounts=amounts or {currency: str(amount)},
        signedAmounts={code: str(-total) for code, total in totals.items() if total},
        id=entry["id"],
        version=version(entry, touched),
        date=entry["date"],
        originalDate=entry["date"],
        description=entry["description"],
        amount=str(amount),
        signedAmount=str(-totals[currency] if totals.get(currency) else -signed),
        currency=currency,
        account=payment["account"],
        accountLabel=accounts.get(payment["account"], {}).get("label")
        or payment["account"].split(":")[-1],
        currentAccount=review["account"] if review else "",
        kind=kind,
        sources=entry["evidence"],
        source=next(iter(entry["evidence"]), "Derived ledger entry"),
        sourceReference=str(
            next(
                (
                    value
                    for value in (
                        (entry["statement"] or {}).get(key)
                        for key in ("serial", "source-row", "page", "source-page")
                    )
                    if value is not None
                ),
                "",
            )
        ),
        statement=bool((entry["statement"] or {}).get("end")),
        notes=entry.get("notes", []),
        postings=entry["postings"],
        status=entry["status"],
    )


def statement_members(documents, root):
    return {
        m["entry-id"]
        for s in documents[root / "data/card-statements.json"]
        for m in s.get("members", [])
        if m.get("entry-id")
    }


def show_person_offsets(items, actual, accounts, paired):
    """A draft could be waiting for an answer when its repayment was saved.
    Show current evidence only. A matching amount cannot settle a doubt by itself.
    """
    cards = {
        item["id"]: item
        for item in items
        if item["kind"] == "doubt" and item["entries"][0]["status"] == "confirmed"
    }
    days = {item["entries"][0]["date"] for item in cards.values()}
    if not days:
        return
    groups = {}
    for entry in actual:
        if entry["date"] not in days:
            continue
        for posting in entry["postings"]:
            account = posting["account"]
            if accounts.get(account, {}).get("kind") != "person":
                continue
            amount = Decimal(posting["amount"])
            if amount:
                key = entry["date"], account, posting["commodity"], amount.copy_abs()
                groups.setdefault(key, []).append((entry, amount))
    for (_, person, _, _), group in groups.items():
        if len(group) != 2:
            continue
        (payment, credit), (purchase, debit) = sorted(group, key=lambda row: row[1])
        card = cards.get(payment["id"])
        if (
            card is None
            or credit >= 0
            or debit <= 0
            or payment["id"] == purchase["id"]
            or purchase["status"] != "confirmed"
            or purchase["id"] in paired
        ):
            continue
        if (
            sum(
                accounts.get(p["account"], {}).get("kind") == "person"
                for p in payment["postings"]
            )
            != 1
        ):
            continue
        if sum(p["account"] == person for p in purchase["postings"]) != 1:
            continue
        card["personOffset"] = dict(
            id=purchase["id"], description=purchase["description"]
        )


def saved_doubts(line):
    """Doubts about the saved proposal; the audit also keeps those earlier attempts settled."""
    proposal = line.get("proposal") or line
    return proposal.get("doubts") or []


def timed_snapshot(
    root, at, *, base=None, documents=None, lines=None, extra_ids=None, pending=None
):
    lines = records(root) if lines is None else lines
    times = (
        datetime.fromisoformat(line["time"])
        for line in lines
        if line["kind"] == "draft"
        and line.get("outcome") == "added"
        and saved_doubts(line)
    )
    # The bounds in snapshot are inclusive. A doubt ages out on the following microsecond.
    changes = [
        change for t in times for change in (t, t + DOUBT_WINDOW + timedelta.resolution)
    ]
    changes.extend(
        datetime.fromisoformat(line["time"]) + timedelta(days=1)
        for line in lines
        if line["kind"] == "draft" and (line.get("proposal") or {}).get("review-checks")
    )
    start = max((change for change in changes if change <= at), default=None)
    end = min((change for change in changes if change > at), default=None)
    return (
        snapshot(
            root,
            clock=lambda: at,
            documents=documents,
            lines=lines,
            base=base,
            full_entries=False,
            extra_ids=extra_ids,
            waiting_purchase=pending,
        ),
        start,
        end,
    )


def snapshot(
    root,
    *,
    clock=None,
    documents=None,
    lines=None,
    base=None,
    full_entries=True,
    extra_ids=None,
    waiting_purchase=None,
):
    documents = load(root) if documents is None else documents
    actual = entries(documents)
    lines = records(root) if lines is None else lines
    decisions, touched = decision_state(lines)
    accounts = documents[root / "data/accounts.json"]["accounts"]
    points = points_codes(accounts)
    by_id = {e["id"]: e for e in actual}
    kept_pending = pending_versions(lines, by_id, touched)
    bank_members = statement_members(documents, root)
    public = {}

    def entry_summary(identity):
        if identity not in public:
            item = summary(by_id[identity], accounts, touched, points=points)
            if identity in bank_members:
                item["statement"] = True
            public[identity] = item
        return public[identity]

    if full_entries:
        for identity in by_id:
            entry_summary(identity)
    at = clock() if clock else datetime.now(timezone.utc)
    cutoff = at - DOUBT_WINDOW
    reviewed = {
        c["entry_id"]
        for line in lines
        if line["kind"] == "review-action"
        for c in line["changes"]
        if c.get("decision", {}).get("status") == "resolved"
    }
    verdicts = {
        line["line_id"]: line["verdict"] for line in lines if line["kind"] == "review"
    }
    accepted_audits = {
        identity for identity, verdict in verdicts.items() if verdict == "ok"
    }
    doubts = {
        line["entry_id"]: line
        for line in lines
        if line["id"] not in accepted_audits
        and line["kind"] == "draft"
        and line.get("outcome") == "added"
        and line.get("entry_id") in by_id
        and saved_doubts(line)
        and cutoff <= datetime.fromisoformat(line["time"]) <= at
        and line["entry_id"] not in reviewed
    }
    items, paired = (
        [],
        {
            identity
            for s in documents[root / "data/card-statements.json"]
            for row in s.get("members", [])
            if row["disposition"] == "overlap-pending"
            for identity in row["review-candidates"]
        },
    )
    for entry in actual:
        for link in entry.get("possible-duplicate-of", []):
            other = entry_summary(link["id"])
            items.append(
                dict(
                    id="pair:" + entry["id"] + ":" + other["id"],
                    kind="duplicate",
                    important=True,
                    reason=REASONS[link["reason"]],
                    machineReason=link["reason"],
                    kept_id=merge_order(
                        entry,
                        by_id[other["id"]],
                        lines,
                        root,
                        documents=documents,
                    )[0]["id"],
                    entries=[entry_summary(entry["id"]), other],
                )
            )
            paired.update((entry["id"], other["id"]))
    for entry in actual:
        identity = entry["id"]
        if identity in paired or (
            entry["status"] == "pending"
            and identity in kept_pending
            and kept_pending[identity] == entry_summary(identity)["version"]
        ):
            continue
        pending = (
            pending_details(entry, entry_summary(identity), accounts)
            if entry["status"] == "pending"
            else {}
        )
        if identity in doubts:
            items.append(
                dict(
                    id=identity,
                    kind="doubt",
                    important=True,
                    reason="Added this week — the agent wasn’t sure",
                    doubts=saved_doubts(doubts[identity]),
                    added_at=doubts[identity]["time"],
                    entries=[entry_summary(identity)],
                    **pending,
                )
            )
        elif entry["status"] == "pending":
            items.append(
                dict(
                    id=identity,
                    kind="pending",
                    important=False,
                    reason=pending["pendingReason"],
                    entries=[entry_summary(identity)],
                    **pending,
                )
            )
    for statement in documents[root / "data/card-statements.json"]:
        for row in statement.get("members", []):
            if row["disposition"] == "overlap-pending":
                items.append(
                    dict(
                        id="overlap:" + statement["id"] + ":" + row["serial"],
                        kind="overlap",
                        important=True,
                        reason=REASONS["overlapping-statements"],
                        machineReason="overlapping-statements",
                        statement_id=statement["id"],
                        row_serial=row["serial"],
                        row=row,
                        entries=[
                            entry_summary(identity)
                            for identity in row["review-candidates"]
                        ],
                    )
                )
    from review_checks import observations

    automatic = observations(
        items, actual, accounts, paired, lines, at, pending=waiting_purchase
    )
    show_person_offsets(items, actual, accounts, paired)
    items.sort(key=lambda item: not item["important"])
    history = [
        {**line, "canUndo": False} for line in lines if line["kind"] == "review-action"
    ]
    weekly_history = []
    if base:
        from review_decisions import display_event, review_resolutions, source_title

        by_line_id = {line["id"]: line for line in lines}
        resolved = review_resolutions(lines)
        for line in reversed(lines):
            if (
                line.get("review_issue_id")
                and resolved.get(line["review_issue_id"]) == line["id"]
            ):
                issue = by_line_id.get(line["review_issue_id"], {})
                history_item = display_event(line, base)
                if line["kind"] == "review-message":
                    history_item.update(
                        verified=True,
                        source_href=base + "api/review/sources/" + line["id"],
                    )
                history_item["title"] = history_item.get("title") or source_title(
                    by_line_id.get(issue.get("line_id"), {})
                )
                weekly_history.append(history_item)
    if full_entries:
        scoped_entries = public
    else:
        referenced = set()
        for item in items:
            for entry_item in item.get("entries", ()):
                referenced.add(entry_item["id"])
        for key in decisions:
            referenced.add(key)
            if match := ENTRY_ID_RE.match(key):
                referenced.add(match.group(1))
        for line in lines:
            if line["kind"] != "review-action":
                continue
            for change in line["changes"]:
                for field in ("entry_id", "kept_id", "removed_id", "other_id"):
                    if value := change.get(field):
                        referenced.add(value)
        for item in weekly_history:
            if value := item.get("entry_id"):
                referenced.add(value)
        if extra_ids:
            for value in extra_ids:
                if match := ENTRY_ID_RE.match(str(value)):
                    referenced.add(match.group(1))
        scoped_entries = {
            identity: entry_summary(identity)
            for identity in by_id
            if identity in referenced
        }
    originals = {}
    for line in history:
        for change in line["changes"]:
            if change.get("original") and change["entry_id"] not in originals:
                originals[change["entry_id"]] = change["original"]
    export_entries = {
        identity: deepcopy(originals[identity])
        if identity in originals
        else deepcopy(entry_value)
        for identity, entry_value in scoped_entries.items()
    }
    return dict(
        weekly_history=weekly_history,
        **({"observations": automatic} if automatic else {}),
        export_entries=export_entries,
        count=len(items),
        important=sum(i["important"] for i in items),
        items=items,
        decisions=decisions,
        entries=scoped_entries,
        accounts=list(accounts),
        history=list(reversed(history)),
    )


def _target_state(root, documents, actual, lines, target_ids, *, clock=None):
    """Build only the entry summaries and waiting items needed for ``target_ids``."""
    _, touched = decision_state(lines)
    kept_pending = pending_versions(lines, actual, touched)
    accounts = documents[root / "data/accounts.json"]["accounts"]
    points = points_codes(accounts)
    bank_members = statement_members(documents, root)
    selected_ids = {i for i in target_ids if isinstance(i, str) and i in actual}
    public = {}
    for identity in selected_ids:
        item = summary(actual[identity], accounts, touched, points=points)
        if identity in bank_members:
            item["statement"] = True
        public[identity] = item
    paired = {
        identity
        for s in documents[root / "data/card-statements.json"]
        for row in s.get("members", [])
        if row["disposition"] == "overlap-pending"
        for identity in row["review-candidates"]
        if identity in selected_ids
    }
    if selected_ids:
        for entry in actual.values():
            links = entry.get("possible-duplicate-of")
            if not links:
                continue
            eid = entry["id"]
            if eid in selected_ids:
                paired.add(eid)
            for link in links:
                if link["id"] in selected_ids:
                    paired.add(link["id"])
    at = clock() if clock else datetime.now(timezone.utc)
    cutoff = at - DOUBT_WINDOW
    reviewed = {
        c["entry_id"]
        for line in lines
        if line["kind"] == "review-action"
        for c in line["changes"]
        if c.get("decision", {}).get("status") == "resolved"
    }
    verdicts = {
        line["line_id"]: line["verdict"] for line in lines if line["kind"] == "review"
    }
    accepted_audits = {
        identity for identity, verdict in verdicts.items() if verdict == "ok"
    }
    doubts = {
        line["entry_id"]: line
        for line in lines
        if line["id"] not in accepted_audits
        and line["kind"] == "draft"
        and line.get("outcome") == "added"
        and line.get("entry_id") in selected_ids
        and saved_doubts(line)
        and cutoff <= datetime.fromisoformat(line["time"]) <= at
        and line["entry_id"] not in reviewed
    }
    items = []
    for identity in selected_ids:
        entry = actual[identity]
        if identity in paired or (
            entry["status"] == "pending"
            and identity in kept_pending
            and kept_pending[identity] == public[identity]["version"]
        ):
            continue
        pending = (
            pending_details(entry, public[identity], accounts)
            if entry["status"] == "pending"
            else {}
        )
        if identity in doubts:
            items.append(
                dict(
                    id=identity,
                    kind="doubt",
                    important=True,
                    reason="Added this week — the agent wasn’t sure",
                    doubts=saved_doubts(doubts[identity]),
                    added_at=doubts[identity]["time"],
                    entries=[public[identity]],
                    **pending,
                )
            )
        elif entry["status"] == "pending":
            items.append(
                dict(
                    id=identity,
                    kind="pending",
                    important=False,
                    reason=pending["pendingReason"],
                    entries=[public[identity]],
                    **pending,
                )
            )
    return dict(entries=public, items=items), touched


def export_projection(entry, row):
    currency = row.get("currency", entry["currency"])
    if currency in entry.get("amounts", {}):
        return {**entry, "currency": currency, "amount": entry["amounts"][currency]}
    return entry


def same_export_field(row, entry, key):
    left, right = str(row.get(key, "")), str(entry[key])
    if key in ("description", "sourceReference"):
        # The version-2 builder compacted whitespace before exporting identity.
        left, right = " ".join(left.split()), " ".join(right.split())
    return left == right


def same_decision(first, second):
    return all(
        first.get(key) == second.get(key)
        for key in ("status", "account", "label", "notes", "postingTarget", "noteEdits")
    )


def valid_note_edits(edits):
    return (
        isinstance(edits, list)
        and all(
            isinstance(edit, dict)
            and type(edit.get("index")) is int
            and edit["index"] >= 0
            and all(
                isinstance(edit.get(key), str) and len(edit[key]) <= 100000
                for key in ("before", "after")
            )
            for edit in edits
        )
        and len(edits) == len({edit["index"] for edit in edits})
    )


def import_preview(root, payload, *, clock=None, documents=None, lines=None):
    if (
        not isinstance(payload, dict)
        or payload.get("reviewVersion", 2) != 2
        or not isinstance(payload.get("transactions"), list)
    ):
        raise ValueError("Choose a version 2 review export")
    if payload.get("conflicts") and any(payload["conflicts"].values()):
        raise ValueError("Resolve conflicts in the exporting version first")
    drafts = payload.get("drafts", {})
    if not isinstance(drafts, dict) or any(
        not key
        or not isinstance(value, dict)
        or not all(
            isinstance(value.get(field), str) for field in ("account", "label", "notes")
        )
        or ("noteEdits" in value and not valid_note_edits(value["noteEdits"]))
        for key, value in drafts.items()
    ):
        raise ValueError(
            "This export contains invalid unsent edits; correct them before importing"
        )
    state = snapshot(root, clock=clock, documents=documents, lines=lines)
    candidates, seen, unknown, changed, already = [], {}, 0, 0, 0
    rows = list(payload["transactions"])
    unmatched = payload.get("unmatched", {})
    if not isinstance(unmatched, dict):
        raise ValueError("Invalid unmatched decisions")
    rows += [dict(id=key, decision=value) for key, value in unmatched.items()]
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise ValueError("Invalid exported decision")
        decision = checked_decision(row.get("decision"), allow_unreviewed=True)
        if decision["status"] == "unreviewed":
            continue
        key = row["id"]
        if key in seen:
            if seen[key] != row:
                raise ValueError("Conflicting duplicate decisions in this export")
            continue
        seen[key] = row
        entry = state["entries"].get(row.get("storeId", key.split("|")[0]))
        if not entry:
            # Pre-application exports used derived IDs. Require a unique complete
            # identity match, never merchant/amount alone (currencies may differ).
            matches = [
                e
                for original in state["entries"].values()
                for e in [export_projection(original, row)]
                if all(
                    same_export_field(row, e, k)
                    for k in (
                        "description",
                        "originalDate",
                        "source",
                        "sourceReference",
                    )
                )
                and "amount" in row
                and Decimal(str(row["amount"])) == Decimal(e["amount"])
                and row.get("currentAccount") == e["currentAccount"]
                and (not row.get("currency") or row["currency"] == e["currency"])
            ]
            entry = matches[0] if len(matches) == 1 else None
        if not entry:
            unknown += 1
            continue
        entry = export_projection(entry, row)
        old = state["decisions"].get(entry["id"])
        if old and same_decision(old, decision):
            already += 1
            continue
        if (
            row.get("version")
            and row["version"] != entry["version"]
            or any(
                k in row and not same_export_field(row, entry, k)
                for k in (
                    "description",
                    "originalDate",
                    "source",
                    "sourceReference",
                    "currentAccount",
                    "currency",
                )
            )
            or (
                "amount" in row
                and Decimal(str(row["amount"])) != Decimal(entry["amount"])
            )
            or (
                entry["status"] != "pending"
                and not any(
                    i["kind"] == "doubt" and i["id"] == entry["id"]
                    for i in state["items"]
                )
            )
        ):
            changed += 1
            continue
        candidates.append(
            dict(entry_id=entry["id"], version=entry["version"], decision=decision)
        )
    unique = {}
    for candidate in candidates:
        prior = unique.get(candidate["entry_id"])
        if prior and not same_decision(prior["decision"], candidate["decision"]):
            raise ValueError(
                "Conflicting decisions refer to the same entry; choose one classification before importing"
            )
        unique.setdefault(candidate["entry_id"], candidate)
    candidates = list(unique.values())
    return dict(
        drafts=len(drafts),
        valid=len(candidates),
        unknown=unknown,
        changed=changed,
        already=already,
        decisions=candidates,
        token=digest(candidates),
    )


def checked_decision(value, allow_unreviewed=False):
    if not isinstance(value, dict) or not all(
        isinstance(value.get(k), str)
        for k in ("status", "account", "label", "notes", "updatedAt")
    ):
        raise ValueError("A decision needs status, account, label, notes and updatedAt")
    if value["status"] not in (
        ("resolved", "followup", "unreviewed")
        if allow_unreviewed
        else ("resolved", "followup")
    ):
        raise ValueError("Choose Resolve or Follow-up")
    decision = {
        k: value[k].strip()
        for k in ("status", "account", "label", "notes", "updatedAt")
    }
    for key in ("account", "label"):
        reject_invisible(decision[key], key)
    if decision["status"] == "resolved" and not decision["account"]:
        raise ValueError("Choose an account to resolve this entry")
    if any(len(v) > 100000 for v in decision.values()):
        raise ValueError("Decision is too long")
    if "postingTarget" in value:
        target = value["postingTarget"]
        indexes = target.get("indexes") if isinstance(target, dict) else None
        if (
            not isinstance(indexes, list)
            or not indexes
            or any(type(i) is not int or i < 0 for i in indexes)
            or len(indexes) != len(set(indexes))
            or not isinstance(target.get("account"), str)
            or not target["account"]
            or decision["status"] != "resolved"
        ):
            raise ValueError("Invalid posting in Review decision")
        decision["postingTarget"] = dict(account=target["account"], indexes=indexes)
    if "noteEdits" in value:
        edits = value["noteEdits"]
        if decision["status"] != "resolved" or not valid_note_edits(edits):
            raise ValueError("Invalid note edit in Review decision")
        decision["noteEdits"] = [
            dict(
                index=edit["index"], before=edit["before"], after=edit["after"].strip()
            )
            for edit in edits
            if edit["after"].strip() and edit["after"].strip() != edit["before"]
        ]
    return decision


class ReviewRecords(SettingsRecords):
    def __init__(self, root):
        super().__init__(root)
        self.root = root / "drafts/review"
        if self.root.is_symlink():
            raise ValueError("Review records must not be a symlink")
        self.root.mkdir(parents=True, exist_ok=True)


def plan_acknowledgement(
    root,
    body,
    documents,
    state,
    actual,
    expected,
    identity,
    request_hash,
    time,
    key,
    inputs,
):
    from review_write import plan_review

    entry_id = body.get("entry_id")
    statement_id = body.get("statement_id") or None
    statements_path = "data/card-statements.json"
    entries_path = None
    facts = {}
    if entry_id in actual:
        entry = actual[entry_id]
        entries_path = f"data/expenses/{entry['date'][:4]}.json"
        original = state["entries"][entry_id]
        facts["acknowledgement"] = dict(
            document=entries_path,
            original=original,
            before_version=original["version"],
            waiting=any(
                item["kind"] == "doubt" and item["id"] == entry_id
                for item in state["items"]
            ),
        )
    paths = ([entries_path] if entries_path else []) + (
        [statements_path] if statement_id else []
    )
    return plan_review(
        dict(
            action="acknowledge",
            entry_id=entry_id,
            expected=expected.get(entry_id),
            statement_id=statement_id,
            serial=body.get("row_serial"),
            request_hash=request_hash,
            updated_at=time,
        ),
        inputs=inputs,
        key=key,
        state=lambda: facts,
        documents={path: documents[root / path] for path in paths},
        operation=identity,
        actor="user",
    )


def plan_action(
    root,
    body,
    documents,
    state,
    actual,
    lines,
    expected,
    preview,
    request_hash,
    key,
    inputs,
):
    from ledger_manifest import read_manifest
    from review_write import plan_review

    action = body["action"]
    request = dict(kind=action)

    def needs_checked_edit(decision, entry_id):
        return (
            "postingTarget" in decision
            or "noteEdits" in decision
            or (
                entry_id in actual
                and actual[entry_id]["status"] == "pending"
                and decision.get("status") == "followup"
                and added_notes(decision["notes"], actual[entry_id])
                != decision["notes"]
            )
        )

    if action == "import":
        if any(
            needs_checked_edit(item["decision"], item["entry_id"])
            for item in preview["decisions"]
        ):
            return None  # Replay explicit posting and note targets through decide().
        request.update(
            preview_token=body.get("preview_token"), decisions=preview["decisions"]
        )
        identities = [item["entry_id"] for item in preview["decisions"]]
    else:
        request["entry_id"] = body.get("entry_id")
        identities = [request["entry_id"]]
        if action in ("resolve", "followup"):
            request["decision"] = {**body.get("decision", {})}
        else:
            request["other_id"] = body.get("other_id")
            identities.append(request["other_id"])
        if any(i is not None and not isinstance(i, str) for i in identities):
            return None  # Preserve legacy errors for malformed IDs.
        if action in ("resolve", "followup"):
            decision = request["decision"]
            if "postingTarget" in decision or "noteEdits" in decision:
                return None
            entry = actual.get(request["entry_id"])
            if (
                action == "followup"
                and entry
                and entry["status"] == "pending"
                and isinstance(decision.get("notes"), str)
            ):
                decision["notes"] = added_notes(decision["notes"].strip(), entry)

    waiting = {item["id"] for item in state["items"] if item["kind"] == "doubt"}
    selected = {i: actual[i] for i in identities if i in actual}
    facts = dict(
        entries={
            i: dict(original=state["entries"][i], waiting=i in waiting)
            for i in selected
        },
        currency=read_manifest(root)["defaultCurrency"],
    )
    paths = {
        "data/accounts.json",
        *(f"data/expenses/{e['date'][:4]}.json" for e in selected.values()),
    }
    if action == "merge":
        paths.update(
            str(path.relative_to(root))
            for path in documents
            if path.parent.name == "expenses"
        )
        paths.update(("data/forecast.json", "data/card-statements.json"))
        if (
            len(selected) == 2
            and not any(state["entries"][i]["statement"] for i in selected)
            and any(
                link["id"] in selected
                for entry in selected.values()
                for link in entry["possible-duplicate-of"]
            )
        ):
            imported, additions = merge_history(selected, lines, root)
            facts.update(imported=imported, additions=additions)
    return plan_review(
        dict(
            action="apply_action",
            action_request=request,
            request_hash=request_hash,
            expected=expected,
        ),
        inputs=inputs,
        key=key,
        state=lambda: dict(review_action=facts),
        documents={
            str(path.relative_to(root)): value
            for path, value in documents.items()
            if str(path.relative_to(root)) in paths
        },
        operation=body["request_id"],
        actor="user",
    )


def check_merge(root, documents, candidate, change, actual):
    from confirmed_balances import enforce_locks, enforce_order
    from replacements import enforce_statement

    before = actual[change["kept_id"]]
    year = root / "data/expenses" / f"{before['date'][:4]}.json"
    after = next(entry for entry in candidate[year] if entry["id"] == before["id"])
    locks = enforce_locks(before, after, documents, root)
    enforce_statement(before, after, documents, root)
    enforce_order(before, after, candidate, root, locks)


def apply(settings, body, *, clock=None):
    result = _apply(settings, body, clock)
    # Format 3 saves publish through the seam's post-commit hook (`commit_id`).
    if result.get("replayed") or not result.get("audit_id") or "commit_id" in result:
        return result
    return refresh(settings, result)


def _apply(settings, body, clock):
    if not isinstance(body, dict) or not re.fullmatch(
        "[0-9a-f]{32}", str(body.get("request_id", ""))
    ):
        raise ValueError("Use a unique request id for this action")
    root = settings.ledger
    identity, request_hash = body["request_id"], digest(body)
    store = ReviewRecords(root)
    from review_decisions import review_writer

    with review_writer(settings).session() as session:
        fd, format3 = session.fd, session.format3
        # Read the selected ledger policy on every run, including recovery.
        import bookkeeping_policy

        bookkeeping_policy.read(settings)
        for folder in [] if format3 else store.root.iterdir():
            if (folder / "transaction.json").exists():
                draft = json.loads((folder / "record.json").read_text())
                transaction = Transaction(settings, store, draft)
                transaction.marker = "Review: " + draft["id"]
                transaction.recover()
        draft = dict(id=identity)
        receipt = store.folder(identity) / "record.json"
        if receipt.is_file():
            saved = json.loads(receipt.read_text())
            if "refusal_result" in saved:
                if saved["request_hash"] != request_hash:
                    raise ValueError(
                        "This request id was already used for a different action"
                    )
                return dict(saved["refusal_result"], replayed=True)
        if format3:
            if prior := session.prior(
                identity,
                request_hash,
                mismatch="This request id was already used for a different action",
            ):
                return dict(session.committed(prior), replayed=True)
            transaction, ready = None, True
        else:
            transaction = Transaction(settings, store, draft)
            transaction.marker = "Review: " + identity
            ready = transaction.clean()
        lines = session.audit_lines()
        prior = (
            None
            if format3
            else next((r for r in lines if r.get("request_id") == identity), None)
        )
        if prior:
            if prior["request_hash"] != request_hash:
                raise ValueError(
                    "This request id was already used for a different action"
                )
            if prior.get("action") in PENDING_ACTIONS:
                return dict(
                    audit_id=prior["id"],
                    action=prior["action"],
                    changes=prior["changes"],
                    refused_entries=prior.get("refused_entries", {}),
                    replayed=True,
                )
            return dict(audit_id=prior["id"], replayed=True)
        if not ready:
            raise ValueError(
                "The ledger has uncommitted changes; finish them before reviewing"
            )
        action = body.get("action")
        if action == "merge":
            documents = (
                deepcopy(session.absolute_documents()) if format3 else load(root)
            )
            rules_before = deepcopy(documents[root / "data/forecast.json"])
            changed_paths = None
        else:
            documents = dict(
                session.absolute_documents() if format3 else load_readonly(root)
            )
            rules_before = None
            changed_paths = set()
        actual = {e["id"]: e for e in entries(documents)}
        copied_years = set()
        copied_entries = set()

        def mutable_entry(entry_id):
            if changed_paths is None:
                return actual[entry_id]
            entry = actual[entry_id]
            year_path = root / "data/expenses" / f"{entry['date'][:4]}.json"
            if year_path not in copied_years:
                documents[year_path] = list(documents[year_path])
                copied_years.add(year_path)
            rows = documents[year_path]
            if entry_id not in copied_entries:
                idx = next(i for i, row in enumerate(rows) if row["id"] == entry_id)
                entry = deepcopy(rows[idx])
                rows[idx] = entry
                actual[entry_id] = entry
                copied_entries.add(entry_id)
            changed_paths.add(year_path)
            return entry

        def mutable_accounts():
            acc_path = root / "data/accounts.json"
            if changed_paths is not None and acc_path not in changed_paths:
                acc_doc = documents[acc_path]
                documents[acc_path] = {
                    **acc_doc,
                    "accounts": dict(acc_doc["accounts"]),
                }
                changed_paths.add(acc_path)
            return documents[acc_path]["accounts"]

        def mutable_statements():
            stmt_path = root / "data/card-statements.json"
            if changed_paths is not None and stmt_path not in changed_paths:
                documents[stmt_path] = deepcopy(documents[stmt_path])
                changed_paths.add(stmt_path)
            return documents[stmt_path]

        changes = []
        refused = {}
        correction = None
        evidence_moves = []
        expected = deepcopy(body.get("versions", {}))
        if not isinstance(expected, dict):
            raise ValueError("Reload Review before applying this decision")
        preview = (
            import_preview(
                root,
                body.get("payload"),
                clock=clock,
                documents=documents,
                lines=lines,
            )
            if action == "import"
            else None
        )
        if action == "import" and preview is not None:
            target_ids = [item["entry_id"] for item in preview["decisions"]]
        elif action in PENDING_ACTIONS:
            raw_selected = body.get("entry_ids")
            target_ids = raw_selected if isinstance(raw_selected, list) else ()
        elif action in ("separate", "merge"):
            target_ids = (body.get("entry_id"), body.get("other_id"))
        else:
            target_ids = (body.get("entry_id"),)
        state, touched = _target_state(
            root, documents, actual, lines, target_ids, clock=clock
        )

        from review_checks import fact_version

        match = None
        details = (
            action == "followup"
            and isinstance(body.get("decision"), dict)
            and body["decision"].get("label") == "Repayment details"
        )
        if details or (action == "acknowledge" and "other_id" in body):
            if body.get("statement_id") or not (
                details or isinstance(body["other_id"], str)
            ):
                raise ValueError("Choose a current repayment match")
            # Rebuild from both sides of the payment under the ledger lock.
            from drafts import Drafts

            current = snapshot(
                root,
                documents=documents,
                lines=lines,
                clock=clock,
                full_entries=False,
                waiting_purchase=Drafts(settings.ledger).pending_purchase,
            )
            if details:
                if (
                    not any(
                        card["id"] == body.get("entry_id") and "matches" in card
                        for card in current["items"]
                    )
                    or not checked_decision(body["decision"])["notes"]
                ):
                    raise ValueError("Check the current repayment and add its purpose.")
            else:
                match = next(
                    (
                        choice
                        for card in current["items"]
                        if card["id"] == body.get("entry_id")
                        for choice in card.get("matches", [])
                        if choice["id"] == body["other_id"]
                    ),
                    None,
                )
                if not match or expected.get(match["id"]) != match["version"]:
                    raise ValueError("The repayment match changed. Reload Review.")

        def publish(
            planned_documents,
            record,
            result,
            message,
            moves=(),
            *,
            checked_changes=None,
        ):
            if format3:
                return save_decided(
                    session, root, planned_documents, record, result, message, moves
                )
            assert transaction is not None  # Format 2 only.
            transaction.publish(
                planned_documents,
                record,
                result,
                fd,
                message,
                moves=moves,
                audit_lines=lines,
                checked_changes=checked_changes,
                before_write=lambda: store.put(draft),
            )

        key = None
        acknowledged_at = None
        if (
            action
            in ("acknowledge", "resolve", "followup", "import", "separate", "merge")
            and os.environ.get("EXPENSES_CORE") != "0"
            and not format3
            and not match
        ):
            from review_write import audit_key

            assert transaction is not None  # Format 2 only.
            if action == "acknowledge":
                acknowledged_at = datetime.now(timezone.utc).isoformat()
            key = audit_key(event("review-action"))
            if action == "acknowledge":
                planned = plan_acknowledgement(
                    root,
                    body,
                    documents,
                    state,
                    actual,
                    expected,
                    identity,
                    request_hash,
                    acknowledged_at,
                    key,
                    transaction.inputs,
                )
            else:
                planned = plan_action(
                    root,
                    body,
                    documents,
                    state,
                    actual,
                    lines,
                    expected,
                    preview,
                    request_hash,
                    key,
                    transaction.inputs,
                )
            if planned:

                def persist(plan):
                    replacements = {
                        root / path: value for path, value in plan["documents"].items()
                    }
                    candidate = {**documents, **replacements}
                    result = plan["receipt"]["result"]
                    if action in ("resolve", "import"):
                        pending_ids = {
                            change["entry_id"]
                            for change in result["changes"]
                            if actual[change["entry_id"]]["status"] == "pending"
                        }
                        accounts = candidate[root / "data/accounts.json"]["accounts"]
                        for entry in entries(replacements):
                            if (
                                entry["id"] in pending_ids
                                and entry["status"] == "confirmed"
                            ):
                                require_resolved_categories(entry, accounts)
                    if action == "merge":
                        check_merge(
                            root, documents, candidate, result["changes"][0], actual
                        )
                    from replacements import check_documents

                    check_documents(candidate, root)
                    publish(
                        candidate,
                        plan["audit"][0],
                        result,
                        plan["message"],
                        checked_changes=replacements,
                    )
                    return result

                return planned(persist)

        def require(entry_id):
            if (
                entry_id not in actual
                or expected.get(entry_id) != state["entries"][entry_id]["version"]
            ):
                raise ValueError(
                    "These entries changed since you loaded Review. Reload and check them again."
                )
            return actual[entry_id]

        def decide(entry_id, raw, *, pending_item=None):
            entry = require(entry_id)
            decision = checked_decision(raw)
            original = state["entries"][entry_id]
            preserve_original = (
                pending_item or "postingTarget" in decision or "noteEdits" in decision
            )
            pending = entry["status"] == "pending"
            if not pending and not any(
                i["kind"] == "doubt" and i["id"] == entry_id for i in state["items"]
            ):
                raise ValueError("This entry is no longer waiting for review")
            if pending and (pending_item or decision["status"] == "followup"):
                decision["notes"] = added_notes(decision["notes"], entry)
            if decision["status"] == "resolved":
                declarations = documents[root / "data/accounts.json"]["accounts"]
                postings = review_postings(entry, points_codes(declarations))
                target = decision.get("postingTarget")
                if not postings and not (pending_item or target):
                    raise ValueError("This entry has no review posting")
                before = deepcopy(entry) if pending_item or target else None
                account = decision["account"]
                if not all(
                    part and part.strip() == part for part in account.split(":")
                ):
                    raise ValueError("Choose a valid ledger account")
                if account not in declarations:
                    from account_metadata import empty, infer_kind, is_balance_sheet
                    from ledger_manifest import read_manifest

                    metadata = empty(account)
                    if is_balance_sheet(account):
                        kind = infer_kind(account)
                        if kind is None:
                            raise ValueError(
                                "Create this account with its kind and currency before choosing it"
                            )
                        metadata = empty(
                            account,
                            kind,
                            (
                                documents[root / "ledger.json"]
                                if format3
                                else read_manifest(root)
                            )["defaultCurrency"],
                        )
                    declarations = mutable_accounts()
                    declarations[account] = metadata
                if target:
                    indexes = target["indexes"]
                    if any(
                        i >= len(entry["postings"])
                        or entry["postings"][i]["account"] != target["account"]
                        for i in indexes
                    ):
                        raise ValueError(
                            "The posting changed since this Review decision"
                        )
                else:
                    old_account = (
                        pending_item["reviewAccount"]
                        if pending_item
                        else postings[0]["account"]
                    )
                    indexes = [
                        i
                        for i, posting in enumerate(entry["postings"])
                        if posting["account"] == old_account
                        and (pending_item or posting in postings)
                    ]
                    if pending_item and indexes:
                        decision["postingTarget"] = dict(
                            account=old_account, indexes=indexes
                        )
                entry = mutable_entry(entry_id)
                for i in indexes:
                    entry["postings"][i]["account"] = account
                if pending:
                    require_resolved_categories(entry, declarations)
                entry["status"] = "confirmed"
                if decision["label"]:
                    entry["description"] = decision["label"]
                if pending_item and decision["label"] == original["description"]:
                    decision["label"] = ""
                for edit in decision.get("noteEdits", []):
                    i = edit["index"]
                    if i >= len(entry["notes"]) or entry["notes"][i] != edit["before"]:
                        raise ValueError("The note changed since this Review decision")
                    entry["notes"][i] = edit["after"]
                if decision["notes"]:
                    entry["notes"].extend(decision["notes"].splitlines())
                if not preserve_original:
                    # Legacy decisions keep the original identity and the saved
                    # notes and postings, as the Rust planner does.
                    original = dict(
                        original, notes=entry["notes"], postings=entry["postings"]
                    )
                if before:
                    from confirmed_balances import enforce_locks, enforce_order
                    from replacements import enforce_statement

                    locks = enforce_locks(before, entry, documents, root)
                    enforce_statement(before, entry, documents, root)
                    enforce_order(before, entry, documents, root, locks)
            changes.append(
                dict(
                    entry_id=entry_id,
                    before_version=state["entries"][entry_id]["version"],
                    after_version=digest(entry),
                    decision=decision,
                    original=original,
                )
            )

        if action in PENDING_ACTIONS:
            selected = body.get("entry_ids")
            if (
                not isinstance(selected, list)
                or not selected
                or any(
                    not isinstance(i, str) or not re.fullmatch("[0-9a-f]{16}", i)
                    for i in selected
                )
            ):
                raise ValueError("Select entries to review")
            raw = body.get("decision")
            if raw is not None and (action != "confirm-pending" or len(selected) != 1):
                raise ValueError("Edit one entry at a time")
            waiting = {i["id"]: i for i in state["items"] if "pendingReason" in i}
            for entry_id in dict.fromkeys(selected):
                try:
                    entry = require(entry_id)
                    if entry_id not in waiting:
                        raise ValueError("This entry is no longer waiting for review")
                    item = waiting[entry_id]
                    if item["kind"] != "pending" and selected != [body.get("entry_id")]:
                        raise ValueError("Review important entries individually")
                    original = state["entries"][entry_id]
                    if action == "keep-pending":
                        changes.append(
                            dict(entry_id=entry_id, before_version=original["version"])
                        )
                    elif raw is not None:
                        before = deepcopy(entry)
                        decide(
                            entry_id, {**raw, "status": "resolved"}, pending_item=item
                        )
                        correction = before, actual[entry_id]
                    else:
                        if not waiting[entry_id]["canConfirm"]:
                            raise ValueError(
                                "Choose a category before confirming this entry"
                            )
                        entry = mutable_entry(entry_id)
                        if len(selected) == 1:
                            correction = {**entry}, entry
                        entry["status"] = "confirmed"
                        changes.append(
                            dict(
                                entry_id=entry_id,
                                before_version=original["version"],
                                original=original,
                                decision=dict(
                                    status="resolved",
                                    account=item["reviewAccount"],
                                    label="",
                                    notes="",
                                    updatedAt=datetime.now(timezone.utc).isoformat(),
                                    postingTarget=dict(
                                        account=item["reviewAccount"],
                                        indexes=[
                                            i
                                            for i, posting in enumerate(
                                                entry["postings"]
                                            )
                                            if posting["account"]
                                            == item["reviewAccount"]
                                        ],
                                    ),
                                ),
                            )
                        )
                except ValueError as exc:
                    if raw is not None:
                        raise
                    refused[entry_id] = str(exc)
            if not changes:
                result = dict(action=action, changes=[], refused_entries=refused)
                store.put(dict(draft, request_hash=request_hash, refusal_result=result))
                return result
        elif action in ("resolve", "followup"):
            decision = {
                **body.get("decision", {}),
                "status": "resolved" if action == "resolve" else "followup",
            }
            decide(body.get("entry_id"), decision)
        elif action == "acknowledge":
            entry = require(body.get("entry_id"))
            if body.get("statement_id"):
                statement = next(
                    (
                        s
                        for s in documents[root / "data/card-statements.json"]
                        if s["id"] == body["statement_id"]
                    ),
                    None,
                )
                row = (
                    next(
                        (
                            r
                            for r in statement.get("members", [])
                            if r["serial"] == body.get("row_serial")
                            and r["disposition"] == "overlap-pending"
                        ),
                        None,
                    )
                    if statement
                    else None
                )
                if not row or entry["id"] not in row["review-candidates"]:
                    raise ValueError(
                        "This overlapping row is no longer waiting for review"
                    )
                if any(m.get("entry-id") == entry["id"] for m in statement["members"]):
                    raise ValueError("That entry is already assigned to another row")
                statements = mutable_statements()
                statement = next(
                    s for s in statements if s["id"] == body["statement_id"]
                )
                row = next(
                    r
                    for r in statement.get("members", [])
                    if r["serial"] == body.get("row_serial")
                    and r["disposition"] == "overlap-pending"
                )
                row.update(
                    disposition="already-in-ledger",
                    **{"entry-id": entry["id"], "review-candidates": []},
                )
                if statement["source"] not in entry["evidence"]:
                    entry = mutable_entry(entry["id"])
                    entry["evidence"].append(statement["source"])
                changes.append(
                    dict(
                        entry_id=entry["id"],
                        before_version=state["entries"][entry["id"]]["version"],
                        after_version=digest(entry),
                        reason="overlapping-statements",
                    )
                )
            elif entry["status"] == "pending":
                raise ValueError("Choose a category to resolve this pending entry")
            elif not any(
                i["kind"] == "doubt" and i["id"] == entry["id"] for i in state["items"]
            ):
                raise ValueError("This doubt is no longer waiting for review")
            if not body.get("statement_id"):
                changes.append(
                    dict(
                        entry_id=entry["id"],
                        before_version=state["entries"][entry["id"]]["version"],
                        after_version=digest(entry),
                        decision=dict(
                            status="resolved",
                            account=state["entries"][entry["id"]]["currentAccount"]
                            or entry["postings"][0]["account"],
                            label="",
                            notes=("Repayment for " + match["description"])
                            if match
                            else "",
                            updatedAt=acknowledged_at
                            or datetime.now(timezone.utc).isoformat(),
                        ),
                        original=state["entries"][entry["id"]],
                        **(
                            dict(
                                other_id=match["id"],
                                match_version=fact_version(
                                    "repayment", entry["id"], match["id"], actual
                                ),
                            )
                            if match
                            else {}
                        ),
                    )
                )
        elif action == "import":
            if body.get("preview_token") != preview["token"]:
                raise ValueError("The import preview changed. Preview this file again.")
            for item in preview["decisions"]:
                expected[item["entry_id"]] = item["version"]
                entry = actual[item["entry_id"]]
                decision = item["decision"]
                if (
                    entry["status"] == "confirmed"
                    and not any(
                        p["account"].split(":")[0] in ("Expenses", "Income")
                        for p in entry["postings"]
                    )
                    and decision["status"] == "resolved"
                    and decision["account"] == entry["postings"][0]["account"]
                    and not decision["label"]
                    and not decision["notes"]
                ):
                    require(entry["id"])
                    changes.append(
                        dict(
                            entry_id=entry["id"],
                            before_version=state["entries"][entry["id"]]["version"],
                            after_version=digest(entry),
                            decision=decision,
                            original=state["entries"][entry["id"]],
                        )
                    )
                else:
                    decide(item["entry_id"], decision)
            if not changes:
                raise ValueError("No valid decisions to apply")
        elif action in ("separate", "merge"):
            one, two = body.get("entry_id"), body.get("other_id")
            first, second = require(one), require(two)
            if one == two:
                raise ValueError("Choose two different entries")
            owner, target = sorted((one, two))
            link = next(
                (
                    l
                    for l in actual[owner].get("possible-duplicate-of", [])
                    if l["id"] == target
                ),
                None,
            )
            change = dict(
                entry_id=one,
                other_id=two,
                before_version=digest(
                    [state["entries"][one]["version"], state["entries"][two]["version"]]
                ),
                after_version="",
            )
            if not link:
                raise ValueError("This duplicate was already settled. Reload Review.")
            change["reason"] = link["reason"]
            if action == "separate":
                mutable_entry(owner)
            unlink_pair(actual, one, two)
            if action == "merge":
                kept, removed = merge_order(
                    first, second, lines, root, documents=documents
                )
                bank_members = statement_members(documents, root)
                if (
                    (kept["statement"] or {}).get("end") or kept["id"] in bank_members
                ) and (
                    (removed["statement"] or {}).get("end")
                    or removed["id"] in bank_members
                ):
                    raise ValueError(
                        "Both entries belong to filed statements. Reconcile their membership before merging."
                    )
                kept_before, removed_before = deepcopy(kept), deepcopy(removed)
                kept = deepcopy(kept)
                if (
                    kept.get("rule")
                    and removed.get("rule")
                    and kept["rule"] != removed["rule"]
                ):
                    raise ValueError(
                        "These entries link different rule occurrences. Reconcile their rules before merging."
                    )
                if removed.get("rule") and not kept.get("rule"):
                    kept["rule"] = deepcopy(removed["rule"])
                for rule in documents[root / "data/forecast.json"]:
                    for field in ("origin", "removal"):
                        if (rule[field] or {}).get("entry-ids"):
                            rule[field]["entry-ids"] = list(
                                dict.fromkeys(
                                    kept["id"]
                                    if identity == removed["id"]
                                    else identity
                                    for identity in rule[field]["entry-ids"]
                                )
                            )
                kept["evidence"] = list(
                    dict.fromkeys(kept["evidence"] + removed["evidence"])
                )
                kept["notes"] = list(dict.fromkeys(kept["notes"] + removed["notes"]))
                from replacements import replace_entry, entry_hash, move_evidence

                kept = replace_entry(
                    documents,
                    root,
                    kept_before,
                    kept,
                    expected=entry_hash(kept_before),
                    remove=removed_before,
                    removed_expected=entry_hash(removed_before),
                )
                actual[kept["id"]] = kept
                evidence_moves = move_evidence(documents, root, kept_before, kept)
                # Retarget other unsettled edges without leaving dangling IDs.
                edges = [
                    (e["id"], l["id"], l["reason"])
                    for e in actual.values()
                    for l in e["possible-duplicate-of"]
                ]
                for e in actual.values():
                    e["possible-duplicate-of"] = []
                for a, b, reason in edges:
                    a = kept["id"] if a == removed["id"] else a
                    b = kept["id"] if b == removed["id"] else b
                    if a != b:
                        link_pair(actual, a, b, reason)
                actual.pop(removed["id"])
                change.update(
                    kept_id=kept["id"],
                    removed_id=removed["id"],
                    sources=removed["evidence"],
                    notes=removed["notes"],
                )
            change["after_version"] = digest([actual.get(one), actual.get(two)])
            changes.append(change)
        else:
            raise ValueError("Unknown review action")
        checked_changes = None
        if not format3:  # Format 3 validates the candidate in before_apply.
            if changed_paths is not None:
                if changed_paths:
                    from replacements import check_documents

                    check_documents(documents, root)
                checked_changes = {p: documents[p] for p in changed_paths}
            else:
                validate(documents, root)
        fields = dict(
            action=action,
            request_id=identity,
            request_hash=request_hash,
            changes=changes,
        )
        if refused:
            fields["refused_entries"] = refused
        record = (
            dict(
                version=1,
                id=key["id"],
                kind="review-action",
                time=key["time"],
                **fields,
            )
            if key
            else event("review-action", **fields)
        )
        if rules_before is not None:
            from rules_service import rule_changes

            recurring_changes = rule_changes(
                rules_before, documents[root / "data/forecast.json"]
            )
            if recurring_changes:
                record["rule_changes"] = recurring_changes
        touched = dict(touched)
        for change in changes:
            touched[change["entry_id"]] = record["id"]
            if change.get("other_id"):
                touched[change["other_id"]] = record["id"]
        for change in changes:
            one = actual.get(change["entry_id"])
            if change.get("other_id"):
                two = actual.get(change["other_id"])
                change["after_version"] = digest(
                    [
                        version(one, touched) if one else None,
                        version(two, touched) if two else None,
                    ]
                )
            else:
                change["after_version"] = version(one, touched)
        result = dict(audit_id=record["id"], action=action, changes=changes)
        if action in PENDING_ACTIONS:
            result["refused_entries"] = refused
        message = f"Review: {action}\n\nReview: {identity}\nAudit: {record['id']}\nDecisions: {len(changes)}"
        if correction:
            from corrections import correction_message

            before, after = correction
            message = correction_message(before, after, identity).replace(
                f"Draft: {identity}\n", f"Draft: {identity}\nReview: {identity}\n"
            )
        saved = publish(
            documents,
            record,
            result,
            message,
            moves=evidence_moves,
            checked_changes=checked_changes,
        )
        return saved or result


def save_decided(session, root, planned, record, result, message, moves):
    """Format 3: commit the documents a Review decision changed, checked again before apply."""
    from confirmed_balances import raise_failure
    from review_write import save_format3

    if moves:
        raise ValueError("Review decisions do not move evidence on format 3")
    before = session.documents()
    changed = {
        relative: value
        for path, value in planned.items()
        if (relative := path.relative_to(root).as_posix()).startswith("data/")
        and before.get(relative) != value
    }
    candidate = {
        session.ledger / path: value for path, value in {**before, **changed}.items()
    }

    def check(_):
        session.validate_documents(candidate)
        raise_failure(candidate, session.ledger)

    return save_format3(
        session,
        dict(
            action="decided",
            documents=changed,
            record=record,
            message=message,
            result=result,
        ),
        key=record["request_hash"],
        operation=record["request_id"],
        row=record,
        actor="user",
        checks=(check,),
        mismatch="This request id was already used for a different action",
    )


@lru_cache(maxsize=4)
def committed_ranks(root, incarnation):
    # Imported history never changes within one store.
    origins = committed_inputs(root, paths=[], entry_origins=True)[4]
    return {i: position for i, _, _, position in origins if position is not None}


def entry_ranks(root):
    """The position of the old-format commit that first contained each imported entry."""
    if activated(root):
        return committed_ranks(root, revision_signature(root).rsplit("-", 1)[0])
    tables = json.loads((root / "ledger-format3.json").read_bytes())["tables"]
    positions = {
        row["commit_id"]: row["position"] for row in tables["legacy_revisions"]
    }
    return {
        row["entry_id"]: positions[row["first_revision"]]
        for row in tables["entry_origins"]
        if row["first_revision"]
    }


def merge_history(identities, lines, root):
    # Existing imported entries have no addition event and predate live additions.
    additions = {
        line["entry_id"]: (line["time"], index)
        for index, line in enumerate(lines)
        if line["kind"] == "draft"
        and line.get("outcome") == "added"
        and line.get("entry_id") in identities
    }
    imported = {}
    if root is not None and any(i not in additions for i in identities):
        # The server primes this cached read-only history at startup; maintenance
        # refreshes it. Comparing a pair never scans the repository per request.
        from retention_service import history_for

        ranks = (
            entry_ranks(root)
            if activated(root) or (root / "ledger-format3.json").is_file()
            else history_for(root).first_commits
        )
        imported = {i: ranks[i] for i in identities if i in ranks}
    return imported, additions


def merge_order(first, second, lines, root=None, *, documents=None):
    bank_members = (
        statement_members(load(root) if documents is None else documents, root)
        if root
        else set()
    )
    first_member, second_member = (
        bool((first["statement"] or {}).get("end")) or first["id"] in bank_members,
        bool((second["statement"] or {}).get("end")) or second["id"] in bank_members,
    )
    if first_member != second_member:
        return (first, second) if first_member else (second, first)
    imported, additions = merge_history({first["id"], second["id"]}, lines, root)

    def order(entry):
        if entry["id"] in imported:
            return (0, imported[entry["id"]], entry["id"])
        return (1, *additions.get(entry["id"], ("", -1)), entry["id"])

    return (first, second) if order(first) < order(second) else (second, first)
