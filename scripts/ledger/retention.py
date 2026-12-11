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


_BLOB_BATCH_CHUNK_SIZE = 64


def _read_exact(stream, size):
    chunks = []
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise ValueError(
                f"Unexpected EOF from git cat-file --batch ({remaining} bytes remaining)"
            )
        chunks.append(chunk)
        remaining -= len(chunk)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def _read_blobs_batch(root, oids, *, chunk_size=_BLOB_BATCH_CHUNK_SIZE):
    """Stream git blob objects from ``git cat-file --batch`` in bounded chunks.

    Yields ``(oid, blob_bytes)`` one blob at a time so callers can parse and
    discard each blob immediately without retaining all historical blobs in RAM.
    Chunks stay small enough to never fill the OS pipe buffer and deadlock.
    """
    if not oids:
        return
    if chunk_size < 1:
        raise ValueError("chunk_size must be positive")
    cmd = ["git", "-C", str(root), "cat-file", "--batch"]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None
    completed = False
    try:
        stdin = proc.stdin
        stdout = proc.stdout
        for start in range(0, len(oids), chunk_size):
            batch = oids[start : start + chunk_size]
            payload = ("\n".join(batch) + "\n").encode("ascii")
            stdin.write(payload)
            stdin.flush()
            for _ in batch:
                header_line = stdout.readline()
                if not header_line:
                    raise ValueError(
                        "Unexpected EOF reading header from git cat-file --batch"
                    )
                header = header_line.rstrip(b"\r\n").decode("ascii")
                parts = header.split(" ")
                if len(parts) < 3 or parts[1] == "missing":
                    raise ValueError(f"Missing git object in batch read: {header}")
                oid, obj_type, size = parts[0], parts[1], int(parts[2])
                body = _read_exact(stdout, size)
                trailer = stdout.read(1)
                if trailer != b"\n":
                    raise ValueError(
                        f"Expected newline after git object {oid} in batch read"
                    )
                if obj_type == "blob":
                    yield oid, body
        stdin.close()
        returncode = proc.wait()
        completed = True
        if returncode != 0:
            raise subprocess.CalledProcessError(returncode, cmd)
    finally:
        if not completed:
            try:
                proc.stdin.close()
            except OSError:
                pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        try:
            proc.stdout.close()
        except OSError:
            pass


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
            reset = False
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
                    reset = True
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
                if reset:
                    self.times.clear()
                    self.initial.clear()
                    self.first_commits.clear()
                    self.commit_count = 0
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
            # Accumulate ranks and entry additions locally so an interrupted stream
            # never publishes partial state before self.head advances.
            commit_meta = {}
            next_commit_count = 0 if reset else self.commit_count
            for line in commit_lines:
                parts = line.split(" ", 2)
                commit = parts[0]
                stamp = parts[1]
                is_root = len(parts) < 3 or not parts[2].strip()
                rank = next_commit_count
                next_commit_count += 1
                commit_meta[commit] = (rank, stamp, is_root)

            # Map each unique expense blob OID to the earliest commit that introduced it.
            unique_oids = []
            oid_first_commit = {}
            current_commit = None
            for line in raw_log.splitlines():
                if line.startswith(_COMMIT_PREFIX):
                    current_commit = line[len(_COMMIT_PREFIX) :]
                elif line.startswith(":") and current_commit is not None:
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
                    if (
                        new_oid not in oid_first_commit
                        and current_commit in commit_meta
                    ):
                        oid_first_commit[new_oid] = current_commit
                        unique_oids.append(new_oid)

            unique_oids.sort(key=lambda oid: commit_meta[oid_first_commit[oid]][0])
            known = set() if reset else (set(self.times) | self.initial)
            new_first_commits = {}
            new_initial = set()
            new_times = {}
            utc_by_commit = {}
            # History is visited only once per process/head, before eligibility uses it.
            for oid, body in _read_blobs_batch(root, unique_oids):
                commit = oid_first_commit[oid]
                rank, stamp, is_root = commit_meta[commit]
                for entry in json.loads(body):
                    identity = entry["id"]
                    if identity in known:
                        continue
                    known.add(identity)
                    new_first_commits[identity] = rank
                    if is_root:
                        new_initial.add(identity)
                    else:
                        utc_stamp = utc_by_commit.get(commit)
                        if utc_stamp is None:
                            utc_stamp = (
                                datetime.fromisoformat(stamp)
                                .astimezone(timezone.utc)
                                .isoformat()
                            )
                            utc_by_commit[commit] = utc_stamp
                        new_times[identity] = utc_stamp
            if reset:
                self.times.clear()
                self.initial.clear()
                self.first_commits.clear()
            self.first_commits.update(new_first_commits)
            self.initial.update(new_initial)
            self.times.update(new_times)
            self.commit_count = next_commit_count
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
