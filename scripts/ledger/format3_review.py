"""Bound the historical review reads while the source repository is available."""

from hashlib import sha256
import os
from pathlib import Path
import shutil

from audit_changes import HistoryUnavailable, bounded_read, read_jj
from format3_documents import file_identity
from format3_store import connect
from ledger_manifest import REVIEW_OBJECTS, sqlite_identity

HISTORY_BYTES = 16 * 1024 * 1024
SOURCE = 25 * 1024 * 1024


def diff_files(line):
    files = (
        "glob:data/** ~ glob:data/additions/** ~ glob:data/prices/** | glob:Bills/**"
    )
    if any(change["path"] == "ledger.json" for change in line.get("paths", [])):
        files += " | ledger.json"
    return files


def historical_file(root, revision, path):
    if not path.startswith("Bills/") or any(
        p in ("", ".", "..") or "\\" in p or "\0" in p for p in path.split("/")
    ):
        return "unavailable", None
    prefix = [
        "env",
        "GIT_NO_LAZY_FETCH=1",
        "git",
        "--no-optional-locks",
        "--git-dir=" + str(root / ".git"),
        "--literal-pathspecs",
    ]
    listed = bounded_read(
        [*prefix, "ls-tree", "-rz", "-l", revision, "--", path], root, HISTORY_BYTES
    )
    metadata, _, name = listed.rstrip(b"\0").partition(b"\t")
    fields = metadata.split()
    if (
        name != path.encode()
        or len(fields) != 4
        or fields[0] not in (b"100644", b"100755")
    ):
        return "unavailable", None
    if int(fields[3]) > SOURCE:
        return "oversized", None
    data = bounded_read([*prefix, "cat-file", "blob", fields[2].decode()], root, SOURCE)
    return ("available", data) if len(data) == int(fields[3]) else ("unavailable", None)


def materialize(db, root, candidate, head, events):
    by_id = {row["id"]: row for row in events}
    revisions = {
        commit for (commit,) in db.execute("SELECT commit_id FROM legacy_revisions")
    }
    refs = {
        (head, path)
        for (path,) in db.execute(
            "SELECT path FROM evidence_files WHERE path LIKE 'Bills/%'"
        )
    }
    refs.update(
        (ref["revision"], ref["path"])
        for row in events
        for ref in row.get("evidence_refs", [])
        if ref["revision"] in revisions
    )
    if (root / ".jj").is_dir():
        for identity, commit in db.execute(
            "SELECT id,resolved_revision FROM audit_events "
            "WHERE kind='change' AND resolved_revision IS NOT NULL"
        ):
            line = by_id[identity]
            for index, parent in db.execute(
                "SELECT position,parent_id FROM legacy_parents "
                "WHERE commit_id=? ORDER BY position",
                (commit,),
            ):
                try:
                    patch = read_jj(
                        root,
                        "diff",
                        "--from",
                        parent,
                        "--to",
                        commit,
                        "--git",
                        diff_files(line),
                        limit=HISTORY_BYTES,
                    )
                except (HistoryUnavailable, UnicodeError):
                    patch = None
                db.execute(
                    "INSERT INTO review_diffs VALUES (?,?,?)", (identity, index, patch)
                )
                if index == 0:
                    refs.update(change_refs(line, parent, commit))
    for revision, path in sorted(refs):
        try:
            status, data = historical_file(root, revision, path)
        except HistoryUnavailable:
            status, data = "unavailable", None
        digest = sha256(data).hexdigest() if data is not None else None
        if digest:
            inserted = db.execute(
                "INSERT OR IGNORE INTO review_objects VALUES (?,?)", (digest, len(data))
            )
            if inserted.rowcount:
                directory = candidate / REVIEW_OBJECTS
                directory.mkdir(parents=True, mode=0o700, exist_ok=True)
                with open(directory / digest, "xb", opener=private_file) as stream:
                    stream.write(data)
        db.execute(
            "INSERT INTO review_evidence VALUES (?,?,?,?)",
            (revision, path, digest, status),
        )


def change_refs(line, parent, commit):
    """The evidence files a change line's review reads, by revision."""
    for change in line["paths"]:
        path, old = change["path"], change.get("source", "")
        if path.startswith("Bills/"):
            yield (parent if change["status"] == "removed" else commit), path
        if old.startswith("Bills/"):
            yield parent, old


def capture(source, root, parent, commit, line):
    """Read a change attributed after activation from the recovery copy, as `materialize` does.

    Objects are written before the save that records them; an unrecorded object is inert."""
    try:
        patch = read_jj(
            source,
            "diff",
            "--from",
            parent,
            "--to",
            commit,
            "--git",
            diff_files(line),
            limit=HISTORY_BYTES,
        )
    except (HistoryUnavailable, UnicodeError):
        patch = None
    evidence = []
    for revision, path in sorted(set(change_refs(line, parent, commit))):
        try:
            status, data = historical_file(source, revision, path)
        except HistoryUnavailable:
            status, data = "unavailable", None
        item = dict(revision=revision, path=path, status=status)
        if data is not None:
            item.update(sha256=sha256(data).hexdigest(), size=len(data))
            directory = root / REVIEW_OBJECTS
            directory.mkdir(parents=True, mode=0o700, exist_ok=True)
            target = directory / item["sha256"]
            if not (
                target.exists() and file_identity(target) == (item["sha256"], len(data))
            ):
                staged = target.with_suffix(".partial")
                with open(staged, "wb", opener=private_file) as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(staged, target)
                folder = os.open(directory, os.O_RDONLY)
                try:
                    os.fsync(folder)
                finally:
                    os.close(folder)
        evidence.append(item)
    return dict(diffs=[patch], evidence=evidence)


def private_file(path, flags):
    return os.open(path, flags, 0o600)


def export_objects(db, source, destination):
    for digest, size in db.execute(
        "SELECT sha256,byte_size FROM review_objects ORDER BY sha256"
    ):
        relative = REVIEW_OBJECTS + "/" + digest
        target = destination / relative
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        shutil.copyfile(source / relative, target)
        target.chmod(0o600)
        if file_identity(target) != (digest, size):
            raise ValueError("Exported review evidence digest differs")


def revision_info(root, audit_id):
    return connect(root).review_revision(audit_id)


def native_revision(root, pinned, line):
    """Resolve one granted hand change, including the pre-restore parent token."""
    number = line.get("change_number")
    if (
        line["kind"] != "change"
        or not isinstance(number, int)
        or not 1 < number <= int(pinned.rsplit("-", 1)[1])
    ):
        return None
    store = connect(root)
    change = store.change(number)
    if not change or change["incarnation"] != line.get("incarnation"):
        return None
    # Several objects can share a transaction, including unrelated rows moved
    # by insertion. Limit disclosure to this audit event's named subjects.
    if not any(
        item["kind"] == "audit" and item["id"] == line["id"] and item["after"] == line
        for item in change["items"]
    ):
        return None
    subjects = {("entry", x["id"]) for x in line["entries"]} | {
        ("rule", x["id"]) for x in line["rules"]
    }
    files = {p["path"] for p in line["paths"]}
    parts = [
        item
        for item in change["items"]
        if (item["kind"], item["id"]) in subjects
        or (
            item["path"] in files
            and (
                (item["kind"] == "evidence" and item["path"].startswith("Bills/"))
                or (
                    item["kind"] == "document"
                    and item["path"]
                    in {
                        "ledger.json",
                        "data/accounts.json",
                        "data/recurring-settings.json",
                    }
                )
            )
        )
    ]
    if not parts or subjects - {(part["kind"], part["id"]) for part in parts}:
        return None
    parent = store.change(number - 1)
    if not parent:
        return None

    def token(row):
        return f"{row['incarnation']}-{row['number']:020}"

    return dict(
        commit=token(change),
        parents=[token(parent)],
        message=change["message"],
        native_changes=parts,
    )


def parent_diff(root, audit_id, position):
    return connect(root).review_diff(audit_id, position)


def source(root, revision, path):
    return connect(root).review_source(revision, path)


def revisions(root):
    return connect(root).legacy_revisions()


def unattributed(root):
    """Legacy commits with no actor that nobody has attributed since: (commit, change ID, message)."""
    return connect(root).unattributed()


def activated(root):
    return sqlite_identity(root) is not None


def main(argv=None):
    import argparse
    import json

    from project_paths import ledger_root

    parser = argparse.ArgumentParser(description="Read format 3 history.")
    parser.add_argument(
        "--root", type=lambda value: Path(value).resolve(), default=ledger_root()
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "history", help="One native change and its items."
    ).add_argument("--change", type=int, required=True)
    args = parser.parse_args(argv)
    change = connect(args.root).change(args.change)
    if change is None:
        parser.exit(1, f"No change {args.change}.\n")
    print(json.dumps(change, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
