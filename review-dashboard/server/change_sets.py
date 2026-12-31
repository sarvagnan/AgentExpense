"""Several entry and rule changes as one operation: a preview, the owner's approval, one save.

Every record goes through the checks of a single edit (corrections, rules_service). Only
the checks that span records wait until all the changes are in place, so a payment and
the balance check that covers it can move together (docs/SAVES.md).
"""

from collections import defaultdict
from copy import deepcopy
from datetime import date
from decimal import Decimal
import re

import audit
from check_store import check_card_statements
from confirmed_balances import BalanceRefusal, correction_locks, enforce_together
from corrections import wire_entry
from format3_server import after_commit
from ledger_writer import LedgerWriter
from replacements import (
    check_documents,
    citations,
    entry_hash,
    move_evidence,
    safe_evidence,
)
from review import has_category, review_postings
from rules_service import (
    CHANGE_SET,
    EDIT_FIELDS,
    digest,
    ignored_entries,
    not_counted,
    policy,
    prepare_edit,
    snapshot_inputs,
)
from store import entries, held_models, points_codes, is_expense_year
from transactions import Transaction, payment_details

LIMIT = 100
FIELDS = {
    "category": "category",
    "date": "date",
    "description": "description",
    "note": "notes",
}
STALE = "Something in this preview changed. Preview the changes again before saving."


def rows_by_id(documents, root):
    return (
        {e["id"]: e for e in entries(documents)},
        {
            r["id"]: r
            for r in documents[root / "data/forecast.json"]
            if r["lifecycle"] != "removed"
        },
    )


def plan(settings, documents, lines, changes, *, check_source=safe_evidence, move=True):
    """The documents after every change, and the evidence files that move with them.

    A change names its record (`kind`, `target`), the `version` it was made from and the
    complete `form` of Edit entry or the rule editor."""
    root, before = settings.ledger, documents
    rules_path = root / "data/forecast.json"
    documents = {**before, rules_path: deepcopy(before[rules_path])}
    if len({c["target"] for c in changes}) != len(changes):
        raise ValueError("List each record once.")
    original, _ = rows_by_id(before, root)
    changed = []

    def due(change):
        link = original.get(change["target"], {}).get("rule")
        return link["occurrence"] if link else "9999"

    # Payments without a link first, so they stop counting for a rule. Then the newest due
    # date first, so each payment that leaves its rule takes the rule back past the ones
    # that left with it, whatever order they were picked in.
    changes = sorted(changes, key=lambda c: (due(c), c["target"]), reverse=True)
    # Rules first: a payment that changes with its rule still matches it and stays linked.
    for change in sorted(changes, key=lambda c: c["kind"] != "rule"):
        if change["kind"] == "rule":
            rule = rows_by_id(documents, root)[1].get(change["target"])
            if not rule or digest(rule) != change["version"]:
                raise ValueError(STALE)
            ignored = ignored_entries(lines)
            prepare_edit(
                documents,
                root,
                rule,
                change["form"],
                [e for e in original.values() if e["id"] not in ignored],
                documents[root / "data/accounts.json"]["accounts"],
                not_counted(root, documents, list(original.values()), lines),
            )
            continue
        entry = original.get(change["target"])
        if not entry or entry_hash(entry) != change["version"]:
            raise ValueError(STALE)
        draft = dict(
            id=entry["id"],
            files=[],
            hand_form=change["form"],
            correction=dict(
                entry_id=entry["id"], version=change["version"], together=True
            ),
        )
        prepared = Transaction(settings, None, draft).prepare(
            change["form"],
            person=True,
            check_source=check_source,
            documents=documents,
        )
        if prepared["new_accounts"]:
            raise ValueError("Use existing accounts when changing several records.")
        documents, _, after, _ = prepared["replacement"]
        changed.append((entry, after))
    # Entries that share a day keep their order, also with the entries that did not move.
    order = {identity: index for index, identity in enumerate(original)}
    for path, rows in documents.items():
        if is_expense_year(path) and rows is not before.get(path):
            rows.sort(key=lambda e: (e["date"], order[e["id"]]))
    try:
        enforce_together(changed, before, documents, root)
        check_documents(documents, root, manifest=documents.get(root / "ledger.json"))
    except BalanceRefusal as exc:
        refusal = exc.refusal
        raise ValueError(
            f"The balance of {refusal['account_label']} was confirmed on "
            f"{refusal['date']}, and these changes would break it. "
            "Leave out the payments it covers, or move the balance check with them."
        ) from None
    check_card_statements(documents, root)
    moves, used = [], set()
    if move and any(old["date"] != after["date"] for old, after in changed):
        cites = citations(documents)
        for old, after in changed:
            moves += move_evidence(documents, root, old, after, used, cites)
    return documents, moves


def with_category(postings, account, points):
    """These postings with their one category replaced, or None for a split or a transfer."""
    chosen = [id(p) for p in review_postings(dict(postings=postings), points)]
    current = {p["account"] for p in postings if id(p) in chosen}
    if len(current) != 1 or current.pop().split(":")[0] != account.split(":")[0]:
        return None
    return [dict(p, account=account) if id(p) in chosen else p for p in postings]


def selected(settings, documents, lines, request):
    """One field of the chosen entries, as changes, and the entries it leaves alone."""
    root, field, value = settings.ledger, request["field"], request["value"].strip()
    actual, rules = rows_by_id(documents, root)
    accounts = documents[root / "data/accounts.json"]["accounts"]
    points = points_codes(accounts)
    if not value:
        raise ValueError(f"Enter the new {field}.")
    if field == "date":
        try:
            valid = date.fromisoformat(value).isoformat() == value
        except ValueError:
            valid = False
        if not valid:
            raise ValueError("Choose a real calendar date.")
    if field == "category" and (value not in accounts or not has_category(value)):
        raise ValueError("Choose an existing category.")
    chosen = list(dict.fromkeys(request["entries"]))
    if not actual.keys() >= set(chosen):
        raise ValueError("One of these entries no longer exists. Select them again.")
    if field == "date" and request["linked"]:
        for identity in list(chosen):
            entry = actual[identity]
            chosen += [
                lock["entry_id"]
                for lock in correction_locks(documents, root, entry)
                if lock["end"] == entry["date"] and lock["entry_id"] not in chosen
            ]
    changes, skipped = [], []
    for identity in chosen:
        entry = actual[identity]
        form = wire_entry(settings, entry)
        wire, reason = form["entry"], "Already set"
        saved = deepcopy(wire)
        if field == "category":
            postings = with_category(wire["postings"], value, points)
            if postings is None:
                postings = wire["postings"]
                reason = "Split, a transfer or another kind of category"
            wire["postings"] = postings
            rule = rules.get((entry["rule"] or {}).get("id"))
            if (
                request["linked"]
                and rule
                and wire != saved
                and rule["id"] not in {c["target"] for c in changes}
                and (updated := with_category(rule["postings"], value, points))
                and updated != rule["postings"]
            ):
                changes.append(
                    dict(
                        kind="rule",
                        target=rule["id"],
                        version=digest(rule),
                        form={
                            **{k: deepcopy(rule[k]) for k in EDIT_FIELDS},
                            "postings": updated,
                        },
                    )
                )
        elif field == "note":
            if value not in wire["notes"]:
                wire["notes"].append(value)
        else:
            wire[field] = value
        if wire == saved:
            skipped.append(
                dict(
                    id=identity,
                    description=entry["description"],
                    date=entry["date"],
                    reason=reason,
                )
            )
        else:
            changes.append(
                dict(
                    kind="entry",
                    target=identity,
                    version=entry_hash(entry),
                    form=form,
                )
            )
    return changes, skipped


def check_request(request):
    shapes = (
        {"suggestion", "issue"},
        {"draft", "issue"},
        {"entries", "field", "value", "linked", "issue"},
    )
    if (
        set(request) not in shapes
        or not isinstance(request["issue"], str)
        or "draft" in request
        and request["issue"]
        or "suggestion" in request
        and not isinstance(request["suggestion"], str)
        or "entries" in request
        and (
            not isinstance(request["entries"], list)
            or not all(isinstance(i, str) for i in request["entries"])
            or not 1 <= len(request["entries"]) <= LIMIT
            or request["field"] not in FIELDS
            or not isinstance(request["value"], str)
            or type(request["linked"]) is not bool
        )
    ):
        raise ValueError(f"Choose up to {LIMIT} entries and one detail to change.")


def described(settings, before, after, moves):
    """What the owner approves: each changed record before and after, in its form's fields."""
    root = settings.ledger
    (old_entries, old_rules), (new_entries, new_rules) = (
        rows_by_id(documents, root) for documents in (before, after)
    )
    accounts = before[root / "data/accounts.json"]["accounts"]
    files = defaultdict(list)
    for source, target in moves:
        files[str(target.relative_to(root))].append(source.name)

    def link(entry):
        rule = entry["rule"] and old_rules.get(entry["rule"]["id"])
        return (
            f"{rule['description']}, due {entry['rule']['occurrence']}"
            if rule
            else None
        )

    shown, versions = [], []
    for identity, new in new_entries.items():
        old = old_entries[identity]
        if new == old:
            continue
        versions.append([old, new])
        totals, _ = payment_details(old, accounts)
        checks = [p for p in old["postings"] if p["assert"]]
        shown.append(
            dict(
                kind="entry",
                id=identity,
                description=old["description"],
                date=old["date"],
                totals={code: str(amount) for code, amount in totals.items()},
                balance_check=bool(checks)
                and not any(Decimal(p["amount"]) for p in old["postings"]),
                before=wire_entry(settings, old),
                after=wire_entry(settings, new),
                link=[link(old), link(new)] if old["rule"] != new["rule"] else None,
                files=[n for path in new["evidence"] for n in files.get(path, [])],
            )
        )
    for identity, new in new_rules.items():
        old = old_rules[identity]
        if new == old:
            continue
        versions.append([old, new])
        shown.append(
            dict(
                kind="rule",
                id=identity,
                description=old["description"],
                date=old["date"],
                before={k: old[k] for k in EDIT_FIELDS},
                after={k: new[k] for k in EDIT_FIELDS},
            )
        )
    return shown, versions


def planned(settings, documents, lines, request, *, proposed=None):
    from review_decisions import STALE as OUTDATED, current_suggestion
    from review_decisions import entry_issues, open_issues

    issue, skipped = request["issue"], []
    if "suggestion" in request:
        suggestion = current_suggestion(
            lines,
            dict(review_issue_id=issue, review_suggestion_id=request["suggestion"]),
        )
        if suggestion["kind"] != "changes":
            raise ValueError(OUTDATED)
        changes = suggestion["changes"]
        message = f"Apply a weekly review suggestion to {len(changes)} records"
    elif "draft" in request:
        from fix_in_words import compiled, saved_message

        fields, words = proposed or ([], [])
        changes = compiled(settings, documents, fields)
        message = saved_message(len(changes), words)
    else:
        with held_models(settings.ledger):
            changes, skipped = selected(settings, documents, lines, request)
        related = entry_issues(lines) if issue else {}
        if issue and (
            issue not in open_issues(lines)
            or not any(issue in related.get(i, ()) for i in request["entries"])
        ):
            raise ValueError("This finding is already closed or changed. Reload it.")
        message = f"Change the {FIELDS[request['field']]} of several entries"
    if not changes:
        raise ValueError("Nothing would change. " + skipped[0]["reason"] + ".")
    with held_models(settings.ledger):
        after, moves = plan(settings, documents, lines, changes)
        shown, versions = described(settings, documents, after, moves)
    if not shown:
        raise ValueError("Nothing would change.")
    root = settings.ledger
    paths = [[str(p.relative_to(root)) for p in pair] for pair in moves]
    return dict(
        message=message,
        documents={
            path.relative_to(root).as_posix(): value
            for path, value in after.items()
            if documents.get(path) != value
        },
        moves=[dict(source=source, target=target) for source, target in paths],
        preview=dict(
            changes=shown,
            skipped=skipped,
            version=digest([request, versions, paths]),
        ),
    )


def proposed_by(proposal, request):
    return proposal(request["draft"]) if proposal and "draft" in request else None


def preview(settings, request, *, proposal=None):
    """`proposal` reads the fields a Fix in words request proposes (fix_in_words)."""
    check_request(request)
    documents, lines = snapshot_inputs(settings)
    proposed = proposed_by(proposal, request)
    return planned(settings, documents, lines, request, proposed=proposed)["preview"]


def apply(settings, body, *, proposal=None):
    """Save the approved preview once: a repeated request returns the saved result."""
    if (
        not {"operation", "version"} <= set(body)
        or not isinstance(body["operation"], str)
        or not re.fullmatch("[0-9a-f]{32}", body["operation"])
    ):
        raise ValueError("Preview the changes before saving them.")
    request = {k: v for k, v in body.items() if k not in ("operation", "version")}
    check_request(request)
    operation, key = body["operation"], digest(body)
    writer = LedgerWriter(settings.ledger, post_commit=(after_commit(settings),))
    with writer.session() as session:
        if saved := session.prior(operation, key):
            return session.committed(dict(saved, replayed=True))
        policy(settings)
        result = planned(
            settings,
            session.absolute_documents(),
            session.audit_lines(),
            request,
            proposed=proposed_by(proposal, request),
        )
        if result["preview"]["version"] != body["version"]:
            raise ValueError(STALE)
        change = audit.event("change")
        resolution = request["issue"] and audit.event(
            "review-resolution",
            review_issue_id=request["issue"],
            note="Applied the suggested changes."
            if "suggestion" in request
            else "Changed the records of this finding together.",
        )
        return session.plan(
            "setup",
            dict(
                action="commit_settings",
                description=result["message"],
                documents=result["documents"],
                moves=result["moves"],
                resolution=resolution or None,
                audit_note=CHANGE_SET,
                result=dict(
                    audit_id=change["id"],
                    changed=len(result["preview"]["changes"]),
                ),
            ),
            lambda: dict(
                versions=session.versions("ledger"),
                documents=session.documents(*result["documents"]),
            ),
            lambda: dict(
                actor="user",
                operation_id=operation,
                audit_id=change["id"],
                time=change["time"],
            ),
            key=key,
        )()
