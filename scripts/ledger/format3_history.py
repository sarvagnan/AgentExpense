"""Read the sealed Format 2 ancestry and append the imported history to a candidate."""

from collections import defaultdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile

from audit import _older_audit_view
from audit_changes import identities, unrecorded


GIT_ROOT = "0" * 40
RULES = "data/forecast.json"
STATEMENTS = "data/card-statements.json"
TRASH = "data/trash.json"
OBJECT_ID = re.compile(r"[0-9a-f]{16}")


def git(root, *args, binary=False, index=None):
    environment = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}
    if index is not None:
        environment["GIT_INDEX_FILE"] = str(index)
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-C", str(root), *args],
        stderr=subprocess.PIPE,
        text=not binary,
        env=environment,
    )


def checkpoint(root):
    """Read-only. An unversioned fixture has no checkpoint or inherited history."""
    markers = [root / name for name in (".git", ".jj")]
    if not any(path.exists() or path.is_symlink() for path in markers):
        return None
    if any(path.is_symlink() for path in markers):
        raise ValueError("Unsafe ledger repository")
    if git(root, "rev-parse", "--show-toplevel").strip() != str(root):
        raise ValueError("Expected a ledger-local repository")
    if (root / ".jj").is_dir():
        refs = [identities(root, rev) for rev in ("@-", "bookmarks(exact:main)")]
        if (
            any(len(ref) != 1 for ref in refs)
            or refs[0][0]["commit"] != refs[1][0]["commit"]
        ):
            raise ValueError("Expected the working copy parent at main")
        commit = refs[0][0]["commit"]
    else:
        commit = git(root, "rev-parse", "HEAD").strip()
    # Git diff can refresh and rewrite the index even with optional locks disabled.
    original_index = root / git(root, "rev-parse", "--git-path", "index").strip()
    with tempfile.TemporaryDirectory(prefix="agentexpense-checkpoint-index-") as folder:
        index = Path(folder) / "index"
        if original_index.is_file():
            shutil.copy2(original_index, index)
        if git(
            root,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--name-only",
            commit,
            "--",
            index=index,
        ):
            raise ValueError("Expected a clean ledger checkpoint")
    untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z").split(
        "\0"
    )
    if any(path and path != ".lock" for path in untracked):
        raise ValueError("Expected a clean ledger checkpoint")
    return commit


def revision_rows(root, head):
    if head is None:
        return []
    jj = (root / ".jj").is_dir()
    jj_rows = (
        {row["commit"]: row for row in identities(root, f"::{head}")} if jj else {}
    )
    log = git(root, "log", "--reverse", "--format=%H%x00%cI%x00%P%x00%B", "-z", head)
    fields = log.removesuffix("\0").split("\0")
    result = []
    for commit, stamp, parents, message in zip(
        fields[::4], fields[1::4], fields[2::4], fields[3::4], strict=True
    ):
        ordered_parents = parents.split()
        legacy = jj_rows.get(commit)
        if jj and (
            legacy is None
            or [key for key in legacy["parents"] if key != GIT_ROOT] != ordered_parents
        ):
            raise ValueError("Legacy ancestry disagreement")
        if legacy and not ordered_parents:
            ordered_parents = [GIT_ROOT]
        result.append(
            (
                commit,
                datetime.fromisoformat(stamp).astimezone(timezone.utc).isoformat(),
                ordered_parents,
                legacy["change_id"] if legacy else None,
                legacy["message"] if legacy else message,
            )
        )
    if jj and GIT_ROOT in jj_rows:
        root_row = jj_rows[GIT_ROOT]
        result.insert(
            0, (GIT_ROOT, "1970-01-01T00:00:00+00:00", [], root_row["change_id"], "")
        )
    return result


def historical_objects(root, revisions):
    """Follow the same reverse Git log order and committed expense trees as Delete."""
    first, statements, removals, reserved = {}, {}, {}, set()
    seen = set()
    for commit, stamp, parents, _, _ in revisions:
        if commit == GIT_ROOT:
            continue
        tree = git(
            root,
            "ls-tree",
            "-r",
            "-z",
            commit,
            "--",
            "data/expenses",
            RULES,
            STATEMENTS,
            TRASH,
        )
        for node in tree.rstrip("\0").split("\0") if tree else ():
            meta, path = node.split("\t", 1)
            if not path.endswith(".json"):
                continue
            _, kind, blob = meta.split()
            if kind != "blob":
                raise ValueError("Historical ledger document is not a blob")
            domain = path if path in (RULES, STATEMENTS, TRASH) else "entries"
            if (domain, blob) in seen:
                continue
            seen.add((domain, blob))
            rows = json.loads(git(root, "cat-file", "blob", blob))
            for row in rows:
                identity = row.get("id")
                if domain == "entries":
                    first.setdefault(
                        identity, (commit, stamp, not parents or parents == [GIT_ROOT])
                    )
                elif domain == STATEMENTS and identity:
                    statements.setdefault(identity, commit)
                elif domain == TRASH and identity:
                    removals.setdefault(identity, commit)
                reserved.add(
                    row.get("entry", {}).get("id") if domain == TRASH else identity
                )
    return first, statements, removals, reserved


def import_revisions(db, source, head, manifest, events):
    revisions = revision_rows(source, head)
    first_position = -1 if revisions and revisions[0][0] == GIT_ROOT else 0
    db.executemany(
        "INSERT INTO legacy_revisions VALUES (?,?,?,?,?,?)",
        (
            (
                commit,
                position,
                change,
                stamp,
                message,
                commit != GIT_ROOT and (not parents or parents == [GIT_ROOT]),
            )
            for position, (commit, stamp, parents, change, message) in enumerate(
                revisions, first_position
            )
        ),
    )
    db.executemany(
        "INSERT INTO legacy_parents VALUES (?,?,?)",
        (
            (commit, position, parent)
            for commit, _, parents, _, _ in revisions
            for position, parent in enumerate(parents)
        ),
    )
    if head and (source / ".jj").is_dir() and "auditStart" in manifest:
        # Rows with a reason are history diagnostics, not commits anyone can attribute.
        db.executemany(
            "INSERT INTO unrecorded_revisions VALUES (?)",
            (
                (row["commit"],)
                for row in unrecorded(source, events, revision=head)
                if not row.get("reason")
            ),
        )
    return revisions


def audit_rows(path, events):
    """Use the current audit reader's validated view and retain the exact line bytes."""
    for raw in path.read_bytes().decode("utf-8").splitlines(keepends=True):
        event = next(events)
        if _older_audit_view(json.loads(raw)) != event:
            raise ValueError("Audit bytes changed after validation")
        yield event, raw.encode("utf-8")


def import_audit(db, source, paths, events, encode):
    commits = {row[0] for row in db.execute("SELECT commit_id FROM legacy_revisions")}
    changes = defaultdict(list)
    for change, commit in db.execute(
        "SELECT change_id, commit_id FROM legacy_revisions WHERE change_id IS NOT NULL"
    ):
        changes[change].append(commit)
    added = {}
    checked = iter(events)
    for path in paths:
        year = int(PurePosixPath(path).stem)
        db.execute("INSERT INTO legacy_audit VALUES (?)", (year,))
        for position, (row, raw) in enumerate(audit_rows(source / path, checked)):
            ref = row.get("baseline", {})
            recorded_commit = row.get("commit") or ref.get("checkpoint")
            change = row.get("change_id") or ref.get("change_id")
            aliases = changes[change]
            resolved = (
                recorded_commit
                if recorded_commit in commits
                else aliases[0]
                if len(aliases) == 1
                else None
            )
            db.execute(
                "INSERT INTO audit_events(id,legacy_year,legacy_position,raw,body,change_number,resolved_revision) "
                "VALUES (?,?,?,?,?,1,?)",
                (row["id"], year, position, raw, encode(row), resolved),
            )
            subjects = {
                "entry": [row.get("entry_id"), *row.get("entry_ids", ())],
                "rule": [row.get("rule_id")],
                "hand-entry": [item["id"] for item in row.get("entries", ())],
                "hand-rule": [item["id"] for item in row.get("rules", ())],
                "selected": row.get("selected", ()),
            }
            db.executemany(
                "INSERT INTO audit_subjects VALUES (?,?,?,?)",
                (
                    (row["id"], role, index, value)
                    for role, values in subjects.items()
                    for index, value in enumerate(values)
                    if isinstance(value, str)
                ),
            )
            identity = row.get("operation_id") or row.get("request_id")
            result = row.get("result")
            owner_message = (
                row["kind"] == "review-message" and row.get("actor") == "user"
            )
            if result is None and (
                row["kind"] in ("review-action", "review-resolution") or owner_message
            ):
                result = {"audit_id": row["id"]}
            if identity is not None and result is not None:
                # Existing callers scope IDs to their command, and use the first matching row.
                db.execute(
                    "INSERT INTO operation_receipts VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING",
                    (
                        row["kind"],
                        identity,
                        row["id"],
                        row.get("request_hash"),
                        encode(result),
                    ),
                )
            if (
                row["kind"] == "draft"
                and row.get("outcome") == "added"
                and OBJECT_ID.fullmatch(row.get("entry_id") or "")
            ):
                added.setdefault(row["entry_id"], (row["time"], row["id"]))
    if next(checked, None) is not None:
        raise ValueError("Audit count changed after validation")
    return added


def import_origins(db, source, revisions, added, events):
    first, statements, removals, historic_ids = historical_objects(source, revisions)
    # Old hand changes and audit-only fixtures may know an identity absent from every live table.
    historic_ids.update(
        row[0] for row in db.execute("SELECT DISTINCT subject FROM audit_subjects")
    )
    historic_ids = {
        identity
        for identity in historic_ids
        if isinstance(identity, str) and OBJECT_ID.fullmatch(identity)
    }
    db.executemany(
        "INSERT INTO object_ids VALUES (?,'retired') ON CONFLICT DO NOTHING",
        ((identity,) for identity in sorted(historic_ids)),
    )
    jj = (source / ".jj").is_dir()
    trashed = dict(db.execute("SELECT entry_id, added_at FROM trash"))
    eligible = {
        row[0]
        for row in db.execute(
            "SELECT id FROM object_ids WHERE kind IN ('entry','trash')"
        )
    }
    eligible.update((first.keys() & historic_ids) | added.keys())
    for identity in sorted(eligible):
        revision, stamp, first_root = first.get(identity, (None, None, False))
        audit_time, audit_id = added.get(identity, (None, None))
        protected = first_root and jj
        effective = (
            None
            if protected
            else (audit_time or (stamp if jj else None) or trashed.get(identity))
        )
        db.execute(
            "INSERT INTO entry_origins VALUES (?,?,?,?,?,NULL)",
            (identity, protected, revision, effective, audit_id),
        )
    db.executemany(
        "UPDATE statements SET filed_revision=? WHERE id=?",
        ((revision, key) for key, revision in statements.items()),
    )
    db.executemany(
        "UPDATE trash SET removal_revision=? WHERE operation_id=?",
        ((revision, key) for key, revision in removals.items()),
    )
    db.executemany(
        "UPDATE trash SET removal_audit_id=? WHERE operation_id=?",
        (
            (row["id"], row["operation_id"])
            for row in events
            if row["kind"] == "retention" and row["retention_action"] == "deleted"
        ),
    )
