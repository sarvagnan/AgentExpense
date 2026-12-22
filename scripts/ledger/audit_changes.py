"""Read a ledger's own jj diffs without snapshotting; build hand-change audit lines."""

from __future__ import annotations

from contextvars import ContextVar
import json
import os
import select
import time
from pathlib import Path
import re
import subprocess

from store import _unique_object


class HistoryUnavailable(ValueError):
    pass


read_deadline = ContextVar("audit_read_deadline", default=float("inf"))


def require_repository(root):
    root = Path(root).resolve()
    if not (root / ".jj").is_dir() or (root / ".jj").is_symlink():
        raise HistoryUnavailable(
            f"No own jj repository at {root}; initialize the ledger separately (an enclosing repository is never used)."
        )


def read_jj(root, *args, limit=None):
    from store import require_jj_history

    require_jj_history(root)
    require_repository(root)
    try:
        command = [
            "jj",
            "--ignore-working-copy",
            "--no-pager",
            "--color=never",
            "-R",
            str(root),
            *args,
        ]
        if limit is not None or read_deadline.get() != float("inf"):
            return bounded_read(
                command, root, limit if limit is not None else 16 * 1024**2
            ).decode()
        return subprocess.check_output(
            command, cwd=root, text=True, stderr=subprocess.PIPE
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise HistoryUnavailable(
            "Could not read the ledger jj history: "
            + (getattr(exc, "stderr", None) or str(exc)).strip()
        ) from exc


def bounded_read(command, root, limit):
    deadline = min(time.monotonic() + 12, read_deadline.get())
    with subprocess.Popen(
        command, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as process:
        output = bytearray()
        try:
            while (
                len(output) <= limit
                and select.select(
                    [process.stdout], [], [], max(0, deadline - time.monotonic())
                )[0]
            ):
                block = os.read(
                    process.stdout.fileno(), min(65536, limit + 1 - len(output))
                )
                if not block:
                    if process.wait(timeout=max(0, deadline - time.monotonic())) == 0:
                        return bytes(output)
                    raise HistoryUnavailable("history_unavailable")
                output.extend(block)
            raise HistoryUnavailable("history_limit")
        except subprocess.TimeoutExpired:
            raise HistoryUnavailable("history_limit") from None
        finally:
            if process.poll() is None:
                process.kill()


IDENTITY = (
    'json({"commit" => commit_id, "change_id" => change_id, "message" => description, '
    '"parents" => parents.map(|p| p.commit_id())}) ++ "\\n"'
)
PATHS = 'json({"path" => path, "status" => status, "source" => source.path()}) ++ "\\n"'


def identities(root, revision):
    return [
        json.loads(line)
        for line in read_jj(
            root, "log", "-r", revision, "--no-graph", "-T", IDENTITY
        ).splitlines()
    ]


def identity(root, revision):
    rows = identities(root, revision)
    if len(rows) != 1:
        raise ValueError("Select exactly one commit.")
    return rows[0]


def paths(root, revision, *filesets):
    rows = [
        json.loads(line)
        for line in read_jj(
            root, "diff", "-r", revision, "-T", PATHS, *filesets
        ).splitlines()
    ]
    return [
        {
            key: value
            for key, value in row.items()
            if key != "source" or row["status"] in ("renamed", "copied")
        }
        for row in rows
    ]


def audit_path(path):
    return path.startswith("data/additions/")


def covered(path):
    return (
        path.startswith("Bills/")
        or path.startswith("data/")
        and not path.startswith(("data/additions/", "data/prices/"))
    )


def touches(row, predicate):
    return predicate(row["path"]) or predicate(row.get("source", ""))


def file_text(root, revision, path):
    return read_jj(root, "file", "show", "-r", revision, path)


def snapshots(root, revision, names):
    result = {}
    for name in sorted(names):
        items = json.loads(
            file_text(root, revision, name), object_pairs_hook=_unique_object
        )
        if not isinstance(items, list):
            raise ValueError(f"Expected a list in {name}")
        for item in items:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("id"), str)
                or item["id"] in result
            ):
                raise ValueError(f"Invalid or duplicate snapshot ID in {name}")
            result[item["id"]] = item
    return result


def _normal_paths(rows):
    rows = [json.loads(row) if isinstance(row, str) else row for row in rows]
    return [
        {
            k: v
            for k, v in row.items()
            if k != "source" or row["status"] in ("renamed", "copied")
        }
        for row in rows
    ]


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


def change_fields(root, revision, actor, *, message=None, recorded=False, note=None):
    fields, groups = change_inputs(
        root, revision, actor, message=message, recorded=recorded, note=note
    )
    return changed_items(fields, groups)


def changed_items(fields, groups):
    fields = fields.copy()
    paths = fields.pop("paths")
    note = fields.pop("note", None)
    return dict(
        fields,
        entries=entry_changes(groups[0]),
        rules=rule_changes(groups[1]),
        paths=paths,
        **({"note": note} if note is not None else {}),
    )


def change_inputs(root, revision, actor, *, message, recorded, note):
    if actor not in ("user", "agent"):
        raise ValueError('Use make commit m="what changed" by=user or by=agent.')
    info = identity(root, revision)
    if len(info["parents"]) != 1 or info["parents"][0] == "0" * 40:
        raise ValueError(
            "Merges, the root commit and the ledger baseline are not recorded."
        )
    changed = paths(root, info["commit"])
    if not any(touches(row, covered) for row in changed):
        raise ValueError("The commit changes no covered ledger data.")
    if any(touches(row, audit_path) for row in changed):
        raise ValueError(
            "The commit touches the audit log; it already carries its own line or is not a hand change."
        )
    fields = dict(
        actor=actor,
        message=info["message"].rstrip("\n") if message is None else message,
        change_id=info["change_id"],
        commit=info["commit"] if recorded else None,
        paths=[row for row in changed if not touches(row, audit_path)],
        **({"note": note} if note is not None else {}),
    )
    return fields, history_versions(root, info, changed)


def history_versions(root, info, changed):
    groups = []
    for predicate in (
        lambda p: bool(re.fullmatch(r"data/expenses/[^/]+\.json", p)),
        lambda p: p == "data/forecast.json",
    ):
        old, new = set(), set()
        for row in changed:
            source = row.get("source", row["path"])
            if row["status"] not in ("added", "copied") and predicate(source):
                old.add(source)
            if row["status"] != "removed" and predicate(row["path"]):
                new.add(row["path"])
        groups.append(
            dict(
                before=snapshots(root, info["parents"][0], old),
                after=snapshots(root, info["commit"], new),
            )
        )
    return groups


def entry_changes(items):
    return item_changes(
        items["before"], items["after"], ("added", "changed", "removed")
    )


def rule_changes(items):
    return item_changes(items["before"], items["after"], ("made", "edited", "removed"))


# One process reads committed path metadata and audit additions; no expense blobs.
HISTORY = (
    'commit_id ++ " " ++ change_id ++ " " ++ json({"commit" => commit_id, '
    '"change_id" => change_id, "message" => description, '
    '"parents" => parents.map(|p| p.commit_id()), '
    '"paths" => self.diff().files().map(|f| json({"path" => f.path(), "status" => f.status(), '
    '"source" => f.source().path()})), '
    '"audit_patch" => stringify(self.diff("glob:data/additions/**").git(0))}) ++ "\\n"'
)


def batched_history(root, revision="main"):
    rows = []
    for raw in read_jj(
        root, "log", "-r", "::" + revision, "--no-graph", "-T", HISTORY
    ).splitlines():
        prefix = re.match(r"^([0-9a-f]{40}) ([k-z]{32}) (.*)$", raw)
        if not prefix:
            if rows and rows[-1].get("reason"):
                rows[-1]["reason"] += " " + raw
                continue
            raise HistoryUnavailable(
                "Cannot identify a historical commit in jj output; preserve the history and inspect main"
            )
        commit, change, payload = prefix.groups()
        try:
            info = json.loads(payload)
            info["paths"] = _normal_paths(info["paths"])
        except (ValueError, TypeError, KeyError) as exc:
            info = dict(
                commit=commit,
                change_id=change,
                message="",
                reason="Cannot describe historical commit: " + str(exc),
            )
        rows.append(info)
    return list(reversed(rows))


def _ancestors(history, revision):
    parents = {info["commit"]: info.get("parents", []) for info in history}
    found, waiting = set(), [revision]
    while waiting:
        key = waiting.pop()
        if key not in found:
            found.add(key)
            waiting.extend(parents.get(key, []))
    return found


def _audit_additions(patch):
    return [
        json.loads(line[1:], object_pairs_hook=_unique_object)
        for line in patch.splitlines()
        if line.startswith("+") and not line.startswith("+++ ")
    ]


def unrecorded(root, lines, *, snapshot=None, revision="main"):
    from ledger_manifest import read_manifest

    start = read_manifest(snapshot or root).get("auditStart")
    if start is None:
        raise HistoryUnavailable(
            "No auditStart in ledger.json; run make upgrade-ledger to start checking hand changes."
        )
    history = (
        batched_history(root, revision) if revision != "main" else batched_history(root)
    )
    after = start["after"]
    if after is not None and after not in {row["commit"] for row in history}:
        raise HistoryUnavailable(
            "auditStart.after is not on main; inspect the boundary and ledger history."
        )
    excluded = _ancestors(history, after) if after else set()
    changes = {line["change_id"] for line in lines if line["kind"] == "change"}
    result = []
    for info in history:
        if info["commit"] in excluded:
            continue
        if info.get("reason"):
            result.append(info)
            continue
        if len(info["parents"]) != 1 or info["parents"][0] == "0" * 40:
            continue
        try:
            if (
                any(touches(row, covered) for row in info["paths"])
                and info["change_id"] not in changes
                and not _audit_additions(info["audit_patch"])
            ):
                result.append(info)
        except (ValueError, KeyError, TypeError) as exc:
            result.append(
                {
                    **info,
                    "reason": "Cannot read historical audit additions: " + str(exc),
                }
            )
    return result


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
