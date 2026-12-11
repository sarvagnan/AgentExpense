"""Hand changes on format 3 (docs/SAVES.md): `make hand-edit` opens an editable copy of the store
in drafts/hand/<id>/ with base.json, and `make commit` checks it and saves its diff as one plan
through the store's checked `replay_plan` path, pinned to the base revision (any save in between
refuses) and keyed by sha256(base revision + diff), with format 2's `change` audit line."""

import argparse
from datetime import date
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import secrets
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from project_paths import ledger_root

HAND, BASE = "drafts/hand", "base.json"
# Bookkeeping and generated files in the copy are never part of a hand change.
IGNORED = {
    BASE,
    "ledger-format3.json",
    "expense_ledger.ledger",
    ".projection-complete",
    ".no-evidence",
}
NEXT = 'then run make commit m="…" by=user|agent'


def digests(tree):
    """sha256 of every file a hand change can carry, by tree-relative path."""
    result = {}
    for path in tree.rglob("*"):
        rel = path.relative_to(tree)
        if rel.parts[0] == ".format3" or rel.as_posix() in IGNORED:
            continue
        if path.name in (".DS_Store", "expense_ledger.ledger.tmp"):
            continue
        if path.is_symlink():
            raise ValueError(f"{rel} is a link; replace it with a copy of the file")
        if path.is_file():
            with path.open("rb") as stream:
                result[rel.as_posix()] = file_digest(stream, "sha256").hexdigest()
    return result


def changed(old, new):
    keys = sorted(old.keys() | new.keys())
    return {path: new.get(path) for path in keys if old.get(path) != new.get(path)}


def find(root, required=False):
    """The open hand edit's folder (None, or a refusal when `required`)."""
    found = sorted(
        path
        for path in (root / HAND).glob("*")
        if not path.name.startswith(".") and (path / BASE).is_file()
    )
    if len(found) > 1:
        names = ", ".join(map(str, found))
        raise ValueError(f"More than one hand edit is open ({names}); keep one.")
    if required and not found:
        raise ValueError(
            "No hand edit is open. Run make hand-edit, edit the files in the folder "
            f"it names, {NEXT}."
        )
    return found[0] if found else None


def write_base(tree, session, files):
    versions = session.store.snapshot([])[0]
    base = dict(revision=session.revision, versions=versions, files=files)
    temporary = tree / (BASE + ".tmp")
    temporary.write_text(json.dumps(base, indent=2, sort_keys=True) + "\n")
    temporary.replace(tree / BASE)


def copy(source, target):
    """Copy bytes, never a link: exports link evidence to the live Bills/."""
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    shutil.copyfile(source, target)


def open_edit(root, session):
    if tree := find(root):
        print(
            f"A hand edit is already open in {tree}. Edit the files there and {NEXT}, "
            "or drop it with make hand-edit ARGS=--discard."
        )
        return
    export, hand = session.export(), root / HAND
    hand.mkdir(parents=True, exist_ok=True)
    for leftover in [*hand.glob(".*.partial"), *hand.glob(".*.done")]:
        shutil.rmtree(leftover)
    name = f"{date.today().isoformat()}-{secrets.token_hex(3)}"
    partial = hand / f".{name}.partial"
    for path in sorted(export.rglob("*")):
        rel = path.relative_to(export)
        if path.is_file() and rel.parts[0] not in (
            ".format3",
            "ledger-format3.json",
            ".projection-complete",
            ".no-evidence",
        ):
            copy(path, partial / rel)
    write_base(partial, session, digests(partial))
    partial.rename(hand / name)
    print(
        f"Opened a hand edit of {session.revision} in {hand / name}. Edit the ledger files "
        f"there (data/, Bills/, extensions/, ledger.json), {NEXT}."
    )


def rebase(root, session):
    """Carry the folder's changes over to the current revision; refuse where both sides changed."""
    tree = find(root, required=True)
    base = json.loads((tree / BASE).read_text())
    if base["revision"] == session.revision:
        print(f"The hand edit in {tree} is already based on {session.revision}.")
        return
    export = session.export()
    current = digests(export)
    mine = changed(base["files"], digests(tree))
    theirs = changed(base["files"], current)
    if both := [path for path in mine if path in theirs and mine[path] != theirs[path]]:
        raise ValueError(
            f"Both the hand edit and a later save changed {', '.join(both)}; nothing was "
            f"changed in {tree}. Redo those edits in a new hand edit "
            "(make hand-edit ARGS=--discard, then make hand-edit)."
        )
    # Files first and base.json last: a stop in between leaves a folder that rebases again.
    for path in theirs.keys() - mine.keys():
        if theirs[path] is None:
            (tree / path).unlink(missing_ok=True)
        else:
            copy(export / path, tree / path)
    write_base(tree, session, current)
    print(
        f"Moved the hand edit in {tree} onto {session.revision}, keeping your changes to "
        f"{', '.join(mine) or 'nothing'}. Check it, {NEXT}."
    )


def plan_changes(root, tree, diff, base_files):
    """Documents, text files, evidence operations and format 2's audit path rows for a diff."""
    from format3_replay import role
    from store import read_json

    documents, texts, evidence, rows, stray = {}, {}, [], [], []
    added, removed = {}, {}
    for path, digest in diff.items():
        old, kind = base_files.get(path), role(path)
        if kind == "audit":
            raise ValueError(
                f"A hand commit must not touch the audit log. Undo your edits to {path} "
                f"in {tree} (the app writes the audit log); then retry."
            )
        if kind == "evidence" and old and digest:
            raise ValueError(
                f"Filed evidence is never changed in place: {path}. Put the new file "
                "under a new name, or keep the old one."
            )
        if kind in ("document", "text") and digest is None:
            raise ValueError(f"Format 3 cannot remove {path} by hand; restore it.")
        if path.startswith("data/statements/") and old:
            raise ValueError(
                f"{path} is a filed reconciliation and never changes; restore it."
            )
        if kind == "evidence":
            (added if digest else removed)[path] = digest or old
            continue
        if kind == "document":
            documents[path] = read_json(tree / path)
        elif kind == "text":
            texts[path] = (tree / path).read_bytes().decode("utf-8")
        else:
            stray.append(path)
            continue
        rows.append(dict(path=path, status="added" if old is None else "modified"))
    sources = {}
    for path in sorted(removed):
        sources.setdefault(removed[path], []).append(path)
    for path in sorted(added):
        if sources.get(added[path]):  # The same bytes at a new path: a move.
            source = sources[added[path]].pop(0)
            evidence.append(dict(action="move", source=source, target=path))
            rows.append(dict(path=path, status="renamed", source=source))
        else:
            upload = (tree / path).relative_to(root).as_posix()
            evidence.append(dict(action="copy", upload=upload, target=path))
            rows.append(dict(path=path, status="added"))
    for path in (path for paths in sources.values() for path in paths):
        evidence.append(dict(action="remove", path=path))
        rows.append(dict(path=path, status="removed"))
    if stray:
        raise ValueError(
            f"Not part of the ledger store: {', '.join(stray)}. Move them out of {tree} "
            "(it is removed after the commit); then retry."
        )
    return documents, texts, evidence, sorted(rows, key=lambda row: row["path"])


def audit_row(session, documents, rows, message, actor):
    """The `change` event a format 2 hand commit writes, or None for uncovered changes."""
    from audit import event
    from audit_changes import _document_versions, covered, touches
    from audit_changes import entry_changes, rule_changes

    if not any(touches(row, covered) for row in rows):
        return None
    if actor not in ("user", "agent"):
        raise ValueError('Use make commit m="what changed" by=user or by=agent.')
    before = session.documents(*documents)
    entries, rules, _ = _document_versions(
        (
            path,
            json.dumps(before[path]).encode() if path in before else None,
            json.dumps(documents[path]).encode(),
        )
        for path in sorted(documents)
    )
    return event(
        "change",
        actor=actor,
        message=message,
        change_id="",  # The store records its own change number instead.
        commit=None,
        entries=entry_changes(entries),
        rules=rule_changes(rules),
        paths=rows,
    )


def check(tree):
    """`make verify-data`'s checks on the edited copy: the journal, the JSON checks and hledger."""
    from check_store import check as check_store
    from generate_ledger import render
    from second_check import find_hledger, verify
    from store import entries, load

    documents = load(tree)
    journal = render(documents, tree)
    (tree / "expense_ledger.ledger").write_text(journal, encoding="utf-8")
    rules = documents[tree / "data/forecast.json"]
    print(
        f"Generated {len(entries(documents))} entries and {len(rules)} forecast rules"
    )
    check_store(tree)
    if verify(tree, find_hledger()):
        raise ValueError("hledger second check failed")


def stale(session, tree, base):
    saved = ", ".join(changed(base["files"], digests(session.export())))
    return ValueError(
        f"The ledger changed after this hand edit opened (saved since: {saved or 'audit only'}); "
        f"nothing was committed and {tree} was kept. Carry the edit over with "
        f"make hand-edit ARGS=--rebase, check it, {NEXT} again."
    )


def commit(root, session, message, actor):
    from agentexpense_core import WriteConflict
    from audit import stamp

    if not isinstance(message, str) or not message.strip():
        raise ValueError(
            'usage: make commit m="what changed, and on what evidence" by=user|agent'
        )
    if actor is not None and actor not in ("user", "agent"):
        raise ValueError('Use make commit m="what changed" by=user or by=agent.')
    tree = find(root, required=True)
    base = json.loads((tree / BASE).read_text())
    files = digests(tree)
    diff = changed(base["files"], files)
    documents, texts, evidence, rows = plan_changes(root, tree, diff, base["files"])
    if not rows:
        print(f"Nothing to commit: the hand edit in {tree} changes no ledger data.")
        return None
    key = sha256(json.dumps([base["revision"], diff]).encode()).hexdigest()
    operation = key[:32]
    # A receipt for this key: it committed and only the clean-up stopped.
    if saved := session.prior(operation, key):
        return finish(
            tree,
            files,
            saved,
            "This hand edit was already committed (with its first message)",
        )
    # The folder is checked as a whole, so the whole revision is pinned: any save in between refuses.
    pinned = {"ledger": base["versions"]["ledger"]}
    if session.versions("ledger") != pinned:
        raise stale(session, tree, base)
    row = audit_row(session, documents, rows, message, actor)
    try:
        check(tree)
    except (ValueError, OSError) as exc:
        raise ValueError(f"{exc}\nNothing was committed; {tree} was kept.") from exc
    plan = dict(
        versions=pinned,
        documents=documents,
        text_files=texts,
        audit=[row] if row else [],
        message=message,
        evidence=evidence,
        receipt=dict(operation_id=operation, request_hash=key, result={}),
        actor=actor or "user",
        time=row["time"] if row else stamp(),
    )
    if late := changed(files, digests(tree)):  # Saved in the editor during the checks.
        raise ValueError(
            f"{', '.join(late)} changed in {tree} during the commit; nothing was "
            "committed. Run make commit again."
        )
    try:
        session.store.replay_plan(json.dumps(plan, ensure_ascii=False))
    except Exception as exc:
        if saved := session.prior(operation, key):  # A receipt means it committed.
            return finish(tree, files, saved, "Committed the hand edit")
        if isinstance(exc, WriteConflict):
            raise stale(session, tree, base) from exc
        raise ValueError(
            f"The store refused the hand edit: {exc}. Nothing was committed; {tree} was kept."
        ) from exc
    return finish(tree, files, session.prior(operation, key), "Committed the hand edit")


def finish(tree, files, saved, verb):
    """Remove the committed folder, unless a file in it changed after the diff was taken."""
    change = saved["commit_id"]
    # Renamed before the last check: a stop while deleting never leaves an open hand edit that
    # committed, and an editor save after the check lands at the old path, not in the deleted copy.
    done = tree.with_name(f".{tree.name}.done")
    tree.rename(done)
    if late := changed(files, digests(done)):
        kept = tree if not tree.exists() else tree.with_name(f"{tree.name}.kept")
        done.rename(kept)
        (kept / BASE).rename(
            kept / f"{BASE}.committed"
        )  # Not an open hand edit any more.
        print(
            f"{verb} as change {change}, with the earlier version of {', '.join(late)}; "
            f"your later changes are still in {kept}. Open a new hand edit to carry them over."
        )
        return change
    remove(done)
    print(f"{verb} as change {change}; removed {tree}.")
    return change


def remove(tree):
    shutil.rmtree(tree)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("edit", "commit"))
    choice = parser.add_mutually_exclusive_group()
    choice.add_argument("--rebase", action="store_true")
    choice.add_argument("--discard", action="store_true")
    parser.add_argument("--root", type=Path, default=None)
    args = parser.parse_args(argv)
    root = (args.root or ledger_root()).resolve()
    from ledger_writer import LedgerWriter

    writer = LedgerWriter(root)
    if not writer.format3:
        raise ValueError(
            "make hand-edit is for format 3 ledgers; on format 2 edit the ledger files "
            "and run make commit."
        )
    with writer.session() as session:
        if args.action == "commit":
            message = os.getenv("EXPENSES_COMMIT_MESSAGE", "")
            commit(root, session, message, os.getenv("EXPENSES_COMMIT_ACTOR") or None)
        elif args.discard:
            tree = find(root)
            if tree:
                shutil.rmtree(tree)
            print(
                f"Discarded the hand edit in {tree}."
                if tree
                else "No hand edit is open."
            )
        elif args.rebase:
            rebase(root, session)
        else:
            open_edit(root, session)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))
