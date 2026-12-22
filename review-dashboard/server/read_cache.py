"""Single-flight snapshots of ledger reads, scoped to one app and endpoint."""

from collections import OrderedDict
from hashlib import sha256
import json
import os
from pathlib import Path
from threading import Lock

import audit_changes
import ledger_lock
from route_timing import cache_lookup
from store import file_signature, load, read_json, require_jj_history, store_signature

TYPING_PATHS = ("data/forecast.json", "data/accounts.json", "ledger.json")
_REAL_IDENTITY = audit_changes.identity
_main_commit_lock = Lock()
_main_commit_cache = OrderedDict()


def _main_repo_signature(root):
    jj_dir = root / ".jj"
    op_heads = jj_dir / "repo/op_heads/heads"
    if jj_dir.is_symlink() or not op_heads.is_dir():
        return None
    try:
        heads = tuple(sorted(os.listdir(op_heads)))
    except OSError:
        return None
    if not heads:
        return None
    git_refs = []
    for rel in (".git/refs/heads/main", ".git/packed-refs", ".git/HEAD"):
        path = root / rel
        try:
            s = path.stat()
            git_refs.append((s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns))
        except OSError:
            git_refs.append(None)
    return heads, tuple(git_refs)


def main_commit(root):
    """Resolve the ledger's main commit hash with a stat-guarded cache."""
    if audit_changes.identity is not _REAL_IDENTITY:
        return audit_changes.identity(root, "main")["commit"]
    require_jj_history(root)
    key = Path(root).resolve()
    sig = _main_repo_signature(key)
    if sig is not None:
        with _main_commit_lock:
            cached = _main_commit_cache.get(key)
            if cached is not None and cached[0] == sig:
                _main_commit_cache.move_to_end(key)
                return cached[1]
    commit = audit_changes.identity(root, "main")["commit"]
    if sig is not None and _main_repo_signature(key) == sig:
        with _main_commit_lock:
            _main_commit_cache[key] = (sig, commit)
            _main_commit_cache.move_to_end(key)
            while len(_main_commit_cache) > 16:
                _main_commit_cache.popitem(last=False)
    return commit


def typing_stamp(root, documents=None):
    """Changes with the rules, accounts or settings a suggestion used, and with nothing else."""
    if documents is None:
        _, documents, *_ = committed_inputs(root, paths=TYPING_PATHS)
    used = [documents[root / path] for path in TYPING_PATHS]
    return sha256(json.dumps(used, sort_keys=True).encode()).hexdigest()


def audit_signature(root):
    return file_signature(sorted((root / "data/additions").glob("*.jsonl")))


def ledger_signature(root):
    return store_signature(root), audit_signature(root)


def revision_signature(root):
    from format3_store import revision

    return revision(root)


def committed_inputs(root, paths=None, audit=False, entry_origins=False, cutover=False):
    """One committed revision: its key, documents, audit lines, unrecorded lines and entry origins.
    An export or a review's frozen copy has files and no database, and no origins here."""
    from agentexpense_core import format3_committed_read
    from audit import decode_record, records
    from ledger_manifest import SQLITE_DATABASE, activated

    if not activated(root):
        documents = {}
        if paths is None or paths:
            documents = {
                **load(root),
                root / "ledger.json": read_json(root / "ledger.json"),
            }
        if paths:
            documents = {root / path: documents[root / path] for path in paths}
        return None, documents, records(root) if audit else [], [], []
    revision, documents, lines, unrecorded, origins = format3_committed_read(
        root / SQLITE_DATABASE, paths, audit, entry_origins, cutover
    )
    return (
        revision,
        {root / path: body for path, body in documents.items()},
        [decode_record(line) for line in lines],
        unrecorded,
        origins,
    )


def live_then_committed(root, read_live, read_committed):
    before = revision_signature(root)
    live = read_live()
    committed = read_committed()
    if before != committed[0]:
        return read_live(), read_committed()
    return live, committed


class ReadCache:
    def __init__(self, root):
        self.root = root
        self.signature = revision_signature
        self.latest = None
        self.rebuild = Lock()

    def hit(self, key, usable):
        latest = self.latest
        try:
            if (
                latest is not None
                and latest[0] == key
                and latest[1] == self.signature(self.root)
                and usable(latest[2])
            ):
                return latest
        except FileNotFoundError:
            # A writer may remove a file between glob and stat. Wait for it below.
            pass
        return None

    def get(
        self, build, *, key=None, usable=lambda value: True, blocking=True, locked=False
    ):
        return self.snapshot(
            build, key=key, usable=usable, blocking=blocking, locked=locked
        )[2]

    def committed(self, build, *, key=None, usable=lambda _: True, **inputs):
        def pin():
            captured = committed_inputs(self.root, **inputs)
            return captured[0], captured

        return self.snapshot(
            lambda value: build(*value), key=key, usable=usable, pin=pin
        )[2]

    def snapshot(
        self,
        build,
        *,
        key=None,
        usable=lambda value: True,
        blocking=True,
        pin=None,
        locked=False,
    ):
        if latest := self.hit(key, usable):
            cache_lookup(True)
            return latest
        if locked:
            # A cold request may already be waiting for its exclusive lock in
            # rebuild. The caller's shared lease pins these inputs independently.
            cache_lookup(False)
            if pin is None:
                stamp, result = self.signature(self.root), build()
            else:
                stamp, inputs = pin()
                result = build(inputs)
            latest = key, stamp, result
            self.latest = latest
            return latest
        try:
            if not blocking and not self.rebuild.acquire(blocking=False):
                raise BlockingIOError("A ledger read is already rebuilding")
            if blocking:
                remaining = ledger_lock.remaining_wait()
                if not self.rebuild.acquire(
                    timeout=-1 if remaining is None else remaining
                ):
                    raise ledger_lock.LedgerLockTimeout
        except (BlockingIOError, ledger_lock.LedgerLockTimeout):
            cache_lookup(False)
            raise
        try:
            if latest := self.hit(key, usable):
                cache_lookup(True)
                return latest
            cache_lookup(False)
            if pin is None:
                with ledger_lock.ledger_lock(self.root, blocking=blocking):
                    stamp = self.signature(self.root)
                    result = build()
                    self.latest = key, stamp, result
            else:
                # The caller captures the inputs and their stamp together so
                # expensive projection work can run after releasing the lease.
                stamp, inputs = pin()
                result = build(inputs)
                self.latest = key, stamp, result
            return key, stamp, result
        finally:
            self.rebuild.release()
