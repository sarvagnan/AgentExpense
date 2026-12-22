"""Bring stored entries in line with one extension's definition and ledger.json: one verified commit.

    make extension-update NAME=<extension> by=user|agent

Run it after listing a new extension in ledger.json, after changing an
extension's fields, or after removing an extension from ledger.json:

- a listed extension that entries don't have yet is added to every entry as null;
- an added field is null in every entry;
- a removed or renamed field is refused while any entry holds a value in it (the
  count says how many); with no values it goes;
- an extension removed from ledger.json is refused while any entry holds its
  values; with none it is removed from every entry.

The groups follow ledger.json's order. Everything runs under the ledger lock and
ends in one verified commit with a reviewable message; on failure its unchanged
writes are restored. Trash entries change the same way. docs/EXTENSIONS.md.

On format 3 the listing and the definition change in the copy `make hand-edit` opens.
This updates the entries in that copy and saves both as one change.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ledger_lock import ledger_lock
from ledger_manifest import read_manifest
from ledger_writer import LedgerWriter
from store import ROOT, dump, read_json, settings_paths, store_paths, validate
from setup_writes import documents_at, file_versions, plan_setup
from write_commands import store_versions
from write_format2 import WriteInputs, planner
import store_models as m

FUEL_LOG = "data/fuel-log.json"  # The fuel screens read it (docs/EXTENSIONS.md).


def plan(root: Path, name: str, *, actor=None, include_message=False):
    """The changed documents and a summary; raises ValueError when values would be lost."""
    if not re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", name or ""):
        raise ValueError("NAME must be an extension name, such as NAME=work.")

    def versions():
        return file_versions([*settings_paths(root), m.built_in_extension(name)])

    expected = versions() if planner() else None
    manifest = read_manifest(root)
    listed = list(manifest["extensions"])
    definitions = {
        item.name: item.definition
        for item in m.ledger_extensions(root, manifest["extensions"])
    }
    fields = list(definitions[name].fields) if name in definitions else []
    documents = {path: read_json(path) for path in store_paths(root)}
    if expected is not None:
        native = plan_setup(
            root,
            "extension",
            documents,
            versions=versions,
            expected=expected,
            name=name,
            listed=listed,
            fields=fields if name in definitions else None,
            actor=actor or "user",
        )
        if native:

            def read(plan):
                summary = plan["receipt"]["result"]
                summary.update(
                    added=set(summary["added"]), removed=set(summary["removed"])
                )
                result = documents_at(root, plan), summary
                return (*result, plan["message"]) if include_message else result

            return native(read)
    summary = dict(listed=name in definitions, added=set(), removed=set(), changed=0)
    held = {}
    for path, document in documents.items():
        if path.parent.name == "expenses":
            items = document
        elif path.name == "trash.json":
            items = [item["entry"] for item in document]
        else:
            continue
        for entry in items:
            groups = (
                entry.get("extensions")
                if isinstance(entry.get("extensions"), dict)
                else {}
            )
            before = repr(groups)
            group = groups.get(name)
            if name in definitions:
                if group is None:
                    if name not in groups:
                        summary["added"].add("(the extension)")
                    groups[name] = None
                else:
                    for key in group.keys() - set(fields):
                        summary["removed"].add(key)
                        if group[key] is not None:
                            held[key] = held.get(key, 0) + 1
                    for key in set(fields) - group.keys():
                        summary["added"].add(key)
                    values = {key: group.get(key) for key in fields}
                    groups[name] = (
                        values
                        if any(value is not None for value in values.values())
                        else None
                    )
            elif name in groups:
                if group is not None and any(
                    value is not None for value in group.values()
                ):
                    held["(the extension)"] = held.get("(the extension)", 0) + 1
                groups.pop(name)
                summary["removed"].add("(the extension)")
            ordered = {key: groups[key] for key in listed if key in groups}
            ordered.update(
                {key: value for key, value in groups.items() if key not in ordered}
            )
            entry["extensions"] = ordered
            if repr(ordered) != before:
                summary["changed"] += 1
    if held:
        what = "; ".join(
            f"{count} entries hold values in {key}"
            for key, count in sorted(held.items())
        )
        raise ValueError(
            f"Not changed: {what}. Clear those values (Edit entry) or keep the field, then run this again."
        )
    return (
        (documents, summary, message(name, summary, actor or "user"))
        if include_message
        else (documents, summary)
    )


def message(name: str, summary: dict, actor="user") -> str:
    listing = lambda values: ", ".join(sorted(values)) or "none"
    return "\n".join(
        [
            f"Update extension {name} via make extension-update",
            "",
            f"Listed: {'yes' if summary['listed'] else 'no (removed from ledger.json)'}",
            f"Fields added: {listing(summary['added'] - {'(the extension)'})}",
            f"Fields removed: {listing(summary['removed'] - {'(the extension)'})}",
            f"Entries changed: {summary['changed']}",
            f"Added-by: {actor} (extension update)",
        ]
    )


def _without_blank(entry: dict, name: str) -> dict:
    """The entry without what an update adds or removes: this extension's empty group or fields."""
    groups = dict(entry.get("extensions") or {})
    group = {k: v for k, v in (groups.pop(name, None) or {}).items() if v is not None}
    return entry | {"extensions": groups | ({name: group} if group else {})}


def _only_blanks_differ(before: Path, after: Path, name: str) -> bool:
    """Whether two versions of an entry document differ only where an update writes."""

    def rows(path):
        trash = path.name == "trash.json"
        return [
            row | {"entry": _without_blank(row["entry"], name)}
            if trash
            else _without_blank(row, name)
            for row in read_json(path)
        ]

    return before.exists() and after.exists() and rows(before) == rows(after)


def update_hand_edit(root: Path, name: str, actor) -> dict:
    """Format 3: update the entries in the open hand edit and save it as one change."""
    from audit_changes import covered
    import hand_commit
    from ledger_writer import revision

    if actor not in ("user", "agent"):
        raise ValueError("Use make extension-update NAME=… by=user or by=agent.")
    with LedgerWriter(root).session() as session:
        tree = hand_commit.find(root)
        if tree is None:
            raise ValueError(
                "No hand edit is open. Run make hand-edit, list, change or remove the "
                "extension in the ledger.json and extensions/ of the folder it names, "
                "then run this again."
            )
        base = json.loads((tree / hand_commit.BASE).read_text())
        if base["revision"] != session.revision:
            # Already committed with only the clean-up left, or refused as stale.
            change = hand_commit.commit(root, session, f"Update {name}", actor)
            return dict(changed=None, commit=change)
        export = session.export()
        diff = hand_commit.changed(base["files"], hand_commit.digests(tree))
        entries, other = [], []
        for path in diff:
            if path.startswith("data/expenses/") or path == "data/trash.json":
                own = _only_blanks_differ(export / path, tree / path, name)
                (entries if own else other).append(path)
            elif covered(path) and path != FUEL_LOG:
                other.append(path)
        if other:
            raise ValueError(
                f"The hand edit in {tree} also changes {', '.join(other)}; nothing was "
                "committed. extension-update only commits its own changes: undo those, "
                "or commit them first in a hand edit of their own."
            )
        before, written = {}, {}

        def write(path, action, *args):
            before.setdefault(path, path.read_bytes() if path.exists() else None)
            action(*args)
            written[path] = path.read_bytes()

        try:
            # A stopped run may have left its entries here: plan from the saved ones.
            for path in entries:
                write(tree / path, hand_commit.copy, export / path, tree / path)
            manifest = tree / "ledger.json"
            write(manifest, dump, manifest, read_json(manifest), tree)
            documents, summary, description = plan(
                tree, name, actor=actor, include_message=True
            )
            validate(documents, tree)
            for path, document in documents.items():
                if path.parent.name == "expenses" or path.name == "trash.json":
                    write(path, dump, path, document, tree)
            fuel = tree / FUEL_LOG
            if name == "fuel" and summary["listed"] and not fuel.exists():
                write(fuel, fuel.write_text, '{"entries": []}\n')
            change = hand_commit.commit(root, session, description, actor)
        except BaseException:
            # Once saved, the folder keeps the committed bytes that identify its receipt.
            if revision(root, True) == session.revision:
                for path, data in written.items():
                    if path.exists() and path.read_bytes() == data:
                        if before[path] is None:
                            path.unlink()
                        else:
                            path.write_bytes(before[path])
            raise
    return {**summary, "commit": change}


def update(root: Path, name: str, *, commit: bool = True, actor=None) -> dict:
    root = root.resolve()
    if LedgerWriter(root).format3:
        return update_hand_edit(root, name, actor)
    with ledger_lock(root) as fd:
        written = {}
        if commit:
            from commit import jj
            from audit_changes import (
                paths as diff_paths,
                touches,
                covered,
                audit_path,
                audit_restore_hint,
            )

            if actor is not None and actor not in ("user", "agent"):
                raise ValueError(
                    "Use make extension-update NAME=… by=user or by=agent."
                )
            jj(root, "status")
            if any(
                touches(row, covered) or touches(row, audit_path)
                for row in diff_paths(root, "@")
            ):
                raise ValueError(
                    "Finish covered ledger changes before extension-update; it only commits its own changes."
                    + audit_restore_hint(root)
                )
        inputs = WriteInputs(lambda: store_versions(root))
        before = {
            path: path.read_bytes()
            for path in store_paths(root)
            if path.parent.name == "expenses" or path.name == "trash.json"
        }
        documents, summary, description = plan(
            root, name, actor=actor, include_message=True
        )
        if not summary["changed"]:
            # No entry changes, but ledger.json or the definition may have (listing on an empty
            # ledger, a field added while every group is null, only `ask` changed): commit those.
            from commit import jj

            if not commit or not jj(root, "diff", "--summary"):
                return {**summary, "commit": None}
        paths = [
            path
            for path in documents
            if path.parent.name == "expenses" or path.name == "trash.json"
        ]
        if commit:
            if summary["changed"] and actor not in ("user", "agent"):
                raise ValueError(
                    "Use make extension-update NAME=… by=user or by=agent."
                )
        changed = [
            str(path.relative_to(root))
            for path in set(before) | set(paths)
            if path not in before
            or not path.exists()
            or path.read_bytes() != before[path]
        ]
        if changed:
            raise ValueError(
                ", ".join(sorted(changed))
                + " changed while planning extension update; nothing was committed; files were kept"
            )
        try:
            validate(documents, root)
            inputs.check()
            for path in paths:
                dump(path, documents[path], root)
                written[path] = path.read_bytes()
            commit_id = None
            if commit:
                from commit import commit as verified_commit

                commit_id = verified_commit(root, description, actor=actor, lock_fd=fd)
        except BaseException:
            for path, data in written.items():
                if path.exists() and path.read_bytes() == data:
                    path.write_bytes(before[path])
            raise
    return {**summary, "commit": commit_id}


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("name", help="the extension name")
    parser.add_argument(
        "--root", type=Path, default=ROOT, help="Ledger repository root"
    )
    args = parser.parse_args(argv)
    try:
        result = update(
            args.root, args.name, actor=os.getenv("EXPENSES_COMMIT_ACTOR") or None
        )
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    if result["commit"] is None:
        print(
            f"Extension {args.name}: every entry already matches and nothing else changed; nothing to commit."
        )
    elif result["changed"] is not None:
        print(
            f"Extension {args.name}: {result['changed']} entries updated; committed {result['commit']}."
        )


if __name__ == "__main__":
    main()
