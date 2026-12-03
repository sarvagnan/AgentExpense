"""Single-flight snapshots of ledger reads, scoped to one app and endpoint."""

from hashlib import sha256
from threading import Lock

import ledger_lock
from route_timing import cache_lookup
from store import activated, file_signature, store_signature

TYPING_PATHS = ("data/forecast.json", "data/accounts.json", "ledger.json")


def typing_signature(root):
    return file_signature(root / path for path in TYPING_PATHS)


def typing_stamp(root, signature=None):
    if signature is None:
        signature = (
            revision_signature(root) if activated(root) else typing_signature(root)
        )
    return (
        signature
        if isinstance(signature, str)
        else sha256(repr(signature).encode()).hexdigest()
    )


def audit_signature(root):
    return file_signature(sorted((root / "data/additions").glob("*.jsonl")))


def ledger_signature(root):
    return store_signature(root), audit_signature(root)


def revision_signature(root):
    from format3_store import revision

    return revision(root)


def committed_inputs(root, paths=None, audit=False, entry_origins=False, cutover=False):
    from agentexpense_core import format3_committed_read
    from audit import decode_record
    from ledger_manifest import SQLITE_DATABASE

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
    def __init__(self, root, *, signature=store_signature):
        self.root = root
        # Format 3 root files are frozen at activation: the store revision is the signature.
        self.signature = revision_signature if activated(root) else signature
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
