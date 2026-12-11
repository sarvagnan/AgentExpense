"""Ledger time limits and cached, read-only first-appearance history."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from functools import lru_cache

_SCRIPTS_DIR = str(Path(__file__).resolve().parents[1])
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

# A week to act and recover; one day keeps unfinished work available overnight.
DEFAULTS = dict(delete_days=7, trash_days=7, saved_hours=24)
_COMMIT_PREFIX = "__COMMIT__"


def limits(manifest):
    return {**DEFAULTS, **manifest.get("retention", {})}


def _stat_tuple(path):
    try:
        s = os.stat(path)
    except OSError:
        return None
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def _repo_state_signature(root):
    """Cheap stat signature of jj/git state; None when layout cannot be stat-guarded."""
    op_heads = root / ".jj/repo/op_heads/heads"
    try:
        heads = tuple(sorted(os.listdir(op_heads)))
    except OSError:
        return None
    if not heads:
        return None
    checkout = _stat_tuple(root / ".jj/working_copy/checkout")
    if checkout is None:
        return None
    return (
        heads,
        checkout,
        _stat_tuple(root / ".git/HEAD"),
        _stat_tuple(root / ".git/refs/heads/main"),
        _stat_tuple(root / ".git/packed-refs"),
    )


def _read_blobs_batch(root, oids):
    """Fetch multiple git blob objects in one ``git cat-file --batch`` invocation."""
    if not oids:
        return {}
    payload = ("\n".join(oids) + "\n").encode("ascii")
    raw = subprocess.check_output(
        ["git", "-C", str(root), "cat-file", "--batch"],
        input=payload,
    )
    blobs = {}
    pos = 0
    total = len(raw)
    while pos < total:
        nl = raw.index(b"\n", pos)
        header = raw[pos:nl].decode("ascii")
        parts = header.split(" ")
        if len(parts) < 3 or parts[1] == "missing":
            raise ValueError(f"Missing git object in batch read: {header}")
        oid, obj_type, size = parts[0], parts[1], int(parts[2])
        start = nl + 1
        end = start + size
        if obj_type == "blob":
            blobs[oid] = raw[start:end]
        pos = end + 1
    return blobs


class AdditionTimes:
    """Loaded at startup/maintenance, never by an entry request.

    The first committed snapshot is setup/import, so its IDs stay protected.
    Other entries use audit timestamps before commit-time fallbacks.
    """

    def __init__(self, root):
        self.root = Path(root)
        self.head = None
        self._repo_sig = None
        self._lock = threading.RLock()
        self.times = {}
        self.initial = set()
        self.first_commits = {}
        self.commit_count = 0
        self.refresh()

    def refresh(self):
        with self._lock:
            root = self.root
            # A fixture nested inside the application is not its own ledger repository.
            from ledger_manifest import activated

            if activated(root):
                return  # Format 3 readers take addition times from the store's entry origins.
            if not (root / ".jj").is_dir():
                return
            sig_before = _repo_state_signature(root)
            if (
                sig_before is not None
                and self.head is not None
                and sig_before == self._repo_sig
            ):
                return
            head = subprocess.check_output(
                [
                    "jj",
                    "--ignore-working-copy",
                    "-R",
                    str(root),
                    "log",
                    "-r",
                    "@-",
                    "--no-graph",
                    "-T",
                    "commit_id",
                ],
                text=True,
                stderr=subprocess.PIPE,
            ).strip()
            if head == self.head:
                if sig_before is not None and _repo_state_signature(root) == sig_before:
                    self._repo_sig = sig_before
                return
            rev_args = [head]
            if self.head:
                ancestor = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(root),
                        "merge-base",
                        "--is-ancestor",
                        self.head,
                        head,
                    ],
                    capture_output=True,
                )
                if ancestor.returncode == 0:
                    rev_args.append("^" + self.head)
                else:
                    self.times.clear()
                    self.initial.clear()
                    self.first_commits.clear()
                    self.commit_count = 0
            commit_lines = subprocess.check_output(
                [
                    "git",
                    "-C",
                    str(root),
                    "log",
                    "--reverse",
                    "--format=%H %cI %P",
                    *rev_args,
                ],
                text=True,
            ).splitlines()
            if not commit_lines:
                self.head = head
                if sig_before is not None and _repo_state_signature(root) == sig_before:
                    self._repo_sig = sig_before
                else:
                    self._repo_sig = None
                return
            raw_log = subprocess.check_output(
                [
                    "git",
                    "-C",
                    str(root),
                    "-c",
                    "core.quotePath=false",
                    "log",
                    "--reverse",
                    "--root",
                    "-m",
                    "--no-renames",
                    "--no-abbrev",
                    "--raw",
                    f"--format={_COMMIT_PREFIX}%H",
                    *rev_args,
                    "--",
                    "data/expenses",
                ],
                text=True,
            )
            # Map each commit that touched data/expenses/*.json to its added/modified blob OIDs.
            blobs_by_commit = {}
            unique_oids = []
            seen_oids = set()
            current_blobs = None
            for line in raw_log.splitlines():
                if line.startswith(_COMMIT_PREFIX):
                    commit = line[len(_COMMIT_PREFIX) :]
                    current_blobs = blobs_by_commit.setdefault(commit, [])
                elif line.startswith(":") and current_blobs is not None:
                    meta, _, path = line.partition("\t")
                    if not (
                        path.startswith("data/expenses/") and path.endswith(".json")
                    ):
                        continue
                    fields = meta.split(" ")
                    if len(fields) < 5:
                        continue
                    new_mode, new_oid, status = fields[1], fields[3], fields[4]
                    if status.startswith("D") or new_mode == "000000":
                        continue
                    if new_oid not in seen_oids:
                        seen_oids.add(new_oid)
                        unique_oids.append(new_oid)
                    current_blobs.append(new_oid)

            blobs = _read_blobs_batch(root, unique_oids)
            blob_ids = {
                oid: [entry["id"] for entry in json.loads(body)]
                for oid, body in blobs.items()
            }
            known = set(self.times) | self.initial
            # History is visited only once per process/head, before eligibility uses it.
            for line in commit_lines:
                parts = line.split(" ", 2)
                commit = parts[0]
                stamp = parts[1]
                is_root = len(parts) < 3 or not parts[2].strip()
                rank = self.commit_count
                self.commit_count += 1
                oids = blobs_by_commit.get(commit)
                if not oids:
                    continue
                utc_stamp = None
                for oid in oids:
                    for identity in blob_ids[oid]:
                        if identity in known:
                            continue
                        known.add(identity)
                        self.first_commits[identity] = rank
                        if is_root:
                            self.initial.add(identity)
                        else:
                            if utc_stamp is None:
                                utc_stamp = (
                                    datetime.fromisoformat(stamp)
                                    .astimezone(timezone.utc)
                                    .isoformat()
                                )
                            self.times[identity] = utc_stamp
            self.head = head
            if sig_before is not None and _repo_state_signature(root) == sig_before:
                self._repo_sig = sig_before
            else:
                self._repo_sig = None

    def get(self, identity, lines):
        if identity in self.initial:
            return None
        added = next(
            (
                r["time"]
                for r in lines
                if r["kind"] == "draft"
                and r.get("outcome") == "added"
                and r.get("entry_id") == identity
            ),
            None,
        )
        return added or self.times.get(identity)


@lru_cache(maxsize=32)
def history_for(root):
    return AdditionTimes(root)
