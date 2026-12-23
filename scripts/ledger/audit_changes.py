"""What a change to the ledger documents did, for its audit line."""

from __future__ import annotations

import json


def covered(path):
    return (
        path.startswith("Bills/")
        or path.startswith("data/")
        and not path.startswith(("data/additions/", "data/prices/"))
    )


def touches(row, predicate):
    return predicate(row["path"]) or predicate(row.get("source", ""))


def item_changes(before, after, actions):
    result = []
    for key in sorted(before.keys() | after.keys()):
        if key not in before:
            result.append(dict(id=key, action=actions[0], entry=after[key]))
        elif key not in after:
            result.append(dict(id=key, action=actions[2], entry=before[key]))
        elif before[key] != after[key]:
            fields = {
                field: dict(before=before[key].get(field), after=after[key].get(field))
                for field in sorted(before[key].keys() | after[key].keys())
                if before[key].get(field) != after[key].get(field)
                or (field in before[key]) != (field in after[key])
            }
            result.append(dict(id=key, action=actions[1], changed_fields=fields))
    return result


def entry_changes(items):
    return item_changes(
        items["before"], items["after"], ("added", "changed", "removed")
    )


def rule_changes(items):
    return item_changes(items["before"], items["after"], ("made", "edited", "removed"))


def _document_versions(images):
    changed, before, after = [], {}, {}
    for rel, old, new in images:
        if old == new:
            continue
        changed.append(dict(path=rel, status="added" if old is None else "modified"))
        before[rel] = json.loads(old) if old is not None else []
        after[rel] = json.loads(new)
    groups = []
    for predicate in (
        lambda p: p.startswith("data/expenses/"),
        lambda p: p == "data/forecast.json",
    ):

        def by_id(documents):
            return {
                item["id"]: item
                for name, items in documents.items()
                if predicate(name)
                for item in items
            }

        groups.append(dict(before=by_id(before), after=by_id(after)))
    return groups[0], groups[1], changed
