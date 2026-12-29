"""Bring stored entries in line with one extension's definition and ledger.json, in one save.

    make extension-update NAME=<extension> by=user|agent

Run it after listing a new extension in ledger.json, after changing an
extension's fields, or after removing an extension from ledger.json:

- a listed extension that entries don't have yet is added to every entry as null;
- an added field is null in every entry;
- a removed or renamed field is refused while any entry holds a value in it (the
  count says how many); with no values it goes;
- an extension removed from ledger.json is refused while any entry holds its
  values; with none it is removed from every entry.

The groups follow ledger.json's order. Trash entries change the
same way. docs/EXTENSIONS.md.

The listing and the definition change in the copy `make hand-edit` opens. This updates
the entries in that copy under the ledger lock and saves both as one change with a
reviewable message; on failure its unchanged writes are restored.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ledger_manifest import read_manifest
from ledger_writer import LedgerWriter
from store import ROOT, dump, read_json, store_paths, validate, is_expense_year
from setup_writes import documents_at, plan_setup
import store_models as m

FUEL_LOG = "data/fuel-log.json"  # The fuel screens read it (docs/EXTENSIONS.md).


def plan(root: Path, name: str, *, actor=None):
    """The changed documents, a summary and the save's message; raises ValueError when values would be lost."""
    if not re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", name or ""):
        raise ValueError("NAME must be an extension name, such as NAME=work.")

    manifest = read_manifest(root)
    listed = list(manifest["extensions"])
    definitions = {
        item.name: item.definition
        for item in m.ledger_extensions(root, manifest["extensions"])
    }
    fields = list(definitions[name].fields) if name in definitions else []
    documents = {path: read_json(path) for path in store_paths(root)}
    planned = plan_setup(
        root,
        "extension",
        documents,
        actor=actor or "user",
        name=name,
        listed=listed,
        fields=fields if name in definitions else None,
    )
    summary = planned["receipt"]["result"]
    summary.update(added=set(summary["added"]), removed=set(summary["removed"]))
    return documents_at(root, planned), summary, planned["message"]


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


def update(root: Path, name: str, actor) -> dict:
    """Update the entries in the open hand edit and save it as one change."""
    root = root.resolve()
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
            documents, summary, description = plan(tree, name, actor=actor)
            validate(documents, tree)
            for path, document in documents.items():
                if is_expense_year(path) or path.name == "trash.json":
                    write(path, dump, path, document, tree)
            fuel = tree / FUEL_LOG
            if name == "fuel" and summary["listed"] and not fuel.exists():
                write(fuel, fuel.write_text, '{"entries": []}\n')
            change = hand_commit.commit(root, session, description, actor)
        except BaseException:
            # Once saved, the folder keeps the committed bytes that identify its receipt.
            if revision(root) == session.revision:
                for path, data in written.items():
                    if path.exists() and path.read_bytes() == data:
                        if before[path] is None:
                            path.unlink()
                        else:
                            path.write_bytes(before[path])
            raise
    return {**summary, "commit": change}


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
