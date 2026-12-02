"""Single-flight snapshots of ledger reads, scoped to one app and endpoint."""

from threading import Lock

import ledger_lock
from route_timing import cache_lookup
from store import activated, file_signature, store_signature


def audit_signature(root):
    return file_signature(sorted((root / "data/additions").glob("*.jsonl")))


def ledger_signature(root):
    return store_signature(root), audit_signature(root)


def history_signature(root):
    return ledger_signature(root), file_signature(
        sorted((root / ".jj/repo/op_heads/heads").glob("*"))
    )


def revision_signature(root):
    from format3_store import revision

    return revision(root)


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

    def get(self, build, *, key=None, usable=lambda value: True, blocking=True):
        return self.snapshot(build, key=key, usable=usable, blocking=blocking)[2]

    def snapshot(self, build, *, key=None, usable=lambda value: True, blocking=True):
        if latest := self.hit(key, usable):
            cache_lookup(True)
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
            with ledger_lock.ledger_lock(self.root, blocking=blocking):
                stamp = self.signature(self.root)
                result = build()
                latest = self.latest = key, stamp, result
                return latest
        finally:
            self.rebuild.release()
