"""Payment references allowed in review prose, scoped to source expenses.

This server-side check never changes the reviewer's lookup grant. Historical
structured changes retain references after an expense is edited; free text,
owner messages and findings are never a source of reference permissions.
"""

import re

from review_decisions import ID_PROSE
from review_lookup import identifiers, line_entry_ids


def record_ids(value):
    """Exclude real identifiers even when a payment reference collides with one."""
    if isinstance(value, dict):
        for key, child in value.items():
            # A receipt reading may repeat the order number saved on the
            # expense. Only the scoped references below can authorize it.
            if key in {"order-id", "merchant_order_ids"}:
                continue
            if key in {"id", "commit", "version", "digest"} or key.endswith(
                ("_id", "-id", "_ids", "-ids", "_hash")
            ):
                values = child if isinstance(child, list) else [child]
                yield from (v.casefold() for v in values if isinstance(v, str))
            if isinstance(child, (dict, list)):
                yield from record_ids(child)
    elif isinstance(value, list):
        for child in value:
            yield from record_ids(child)


def owner_references(batch, review):
    selected = {
        *batch["lines"],
        *(line for sources in batch.get("rules", {}).values() for line in sources),
    }
    # Carry and follow-up scopes can refer to already reviewed lines, without
    # adding those lines to the agent's current grant.
    rows = {row["id"]: row for row in review.audit_rows}
    rows.update(review.lines)
    lines = [rows[line] for line in selected if line in rows]
    entry_ids = set().union(*(line_entry_ids(line) for line in lines))
    actual = [review.entries_by_id.get(identity, {}) for identity in entry_ids]
    references = [entry.get("references") for entry in actual]
    history = [line for line in rows.values() if line_entry_ids(line) & entry_ids]
    for line in history:
        if line.get("kind") == "correction":
            references.extend(
                (line.get(key) or {}).get("references") for key in ("before", "after")
            )
        for change in line.get("entries", []):
            if change.get("id") not in entry_ids:
                continue
            references.append(change.get("entry", {}).get("references"))
            references.extend(
                change.get("changed_fields", {}).get("references", {}).values()
            )
    statements = review.documents.get(review.ledger / "data/card-statements.json", [])
    references.extend(
        member
        for statement in statements
        for member in statement.get("members", [])
        if member.get("entry-id") in entry_ids
    )
    words = {
        match[0].casefold()
        for key in ("reference", "order-id")
        for value in identifiers(references, key, many=True)
        for match in re.finditer(ID_PROSE, value, re.IGNORECASE)
    }
    if not words:
        return words
    excluded = set(record_ids([*rows.values(), *review.documents.values()]))
    excluded.update(identity.casefold() for identity in review.entries_by_id)
    excluded.update(identity.casefold() for identity in batch.get("rules", {}))
    return words - excluded


def issue_sources(issue, rows):
    return [
        issue["line_id"],
        *(
            row["line_id"]
            for row in rows
            if row.get("verdict") == "covered"
            and row.get("review_issue_id") == issue["id"]
        ),
    ]


def issue_references(issue, review):
    return owner_references(
        dict(lines=issue_sources(issue, review.audit_rows), rules={}), review
    )
