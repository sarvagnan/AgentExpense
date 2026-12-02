"""Validate and append one actual expense entry with a fresh permanent id."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from store import ROOT, _unique_object, dump, load, new_id, validate
from strict_check import StrictCheckError, check as strict_check
from write_commands import store_versions
from write_format2 import WriteInputs, plan_format2


def add_entry(entry: dict, *, root: Path = ROOT, dry_run: bool = False) -> str:
    if not isinstance(entry, dict) or entry.get("id") is not None:
        raise ValueError('Supply one format 2 entry with "id": null')
    if "schedule" in entry:
        raise ValueError("This helper adds actual entries, not forecast rules")
    inputs = WriteInputs(lambda: store_versions(root))
    documents = load(root)
    used = {
        e["id"]
        for items in documents.values()
        if isinstance(items, list)
        for e in items
    }
    entry = {**entry, "id": new_id(used)}
    day = entry.get("date")
    if not isinstance(day, str):
        raise ValueError("Entry needs a date")
    path = root / "data/expenses" / f"{day[:4]}.json"
    relative = str(path.relative_to(root) if path.is_relative_to(root) else path)

    def stage(plan):
        items = documents.setdefault(path, [])
        identity = plan["receipt"]["result"]["entry_id"]
        index, candidate = next(
            (i, row)
            for i, row in enumerate(plan["documents"][relative])
            if row["id"] == identity
        )
        items.insert(index, candidate)
        return _check_and_stage(candidate, root, documents, path, dry_run, inputs)

    planned = plan_format2(
        "add_edit",
        {"stage_add": dict(path=relative, entry=entry)},
        lambda: dict(
            versions=inputs.expected, documents={relative: documents.get(path, [])}
        ),
        lambda: dict(
            time="",
            actor="user",
            operation_id=entry["id"],
            audit_id="",
            new_ids={"entry": [entry["id"]]},
        ),
        lambda _: inputs.read(),
    )
    if planned:
        return planned(stage)
    items = documents.setdefault(path, [])
    index = next(
        (i for i, existing in enumerate(items) if existing["date"] > day), len(items)
    )
    items.insert(index, entry)
    return _check_and_stage(entry, root, documents, path, dry_run, inputs)


def _check_and_stage(entry, root, documents, path, dry_run, inputs):
    check_entry(entry, root, documents)
    inputs.check()
    if not dry_run:
        dump(path, documents[path])
    return entry["id"]


def check_entry(entry, root, documents, *, planned_evidence=()):
    """Check a proposed store and the new entry without staging either."""
    validate(documents, root)
    declared = set(documents[root / "data/accounts.json"]["accounts"])
    for posting in entry["postings"]:
        if posting["account"] not in declared:
            raise ValueError(f"Undeclared account: {posting['account']}")
    for source in entry["evidence"]:
        if source.startswith("Bills/") and (
            ".." in Path(source).parts
            or source not in planned_evidence
            and not (root / source).is_file()
        ):
            raise ValueError(f"Missing or invalid evidence path: {source}")
    # Check the complete proposed store so balance assertions retain their history.
    try:
        strict_check(documents, root)
    except StrictCheckError as error:
        from confirmed_balances import raise_failure

        if error.refusal:
            raise_failure(
                documents,
                root,
                candidate=entry,
                detail=str(error),
                problems=error.problems,
            )
        raise ValueError(
            "Proposed entry fails the strict ledger check: " + str(error)
        ) from None


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "file", nargs="?", type=Path, help="Entry JSON file; omit or use - for stdin"
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--root", type=Path, default=ROOT, help="Ledger repository root"
    )
    args = parser.parse_args(argv)
    try:
        text = (
            sys.stdin.read()
            if args.file is None or str(args.file) == "-"
            else args.file.read_text(encoding="utf-8")
        )
        entry = json.loads(text, object_pairs_hook=_unique_object)
        from ledger_manifest import read_manifest
        from ledger_lock import ledger_lock

        read_manifest(args.root)
        if args.dry_run:
            print(add_entry(entry, root=args.root, dry_run=True))
        else:
            with ledger_lock(args.root):
                print(add_entry(entry, root=args.root))
    except (ValueError, KeyError, TypeError, OSError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
