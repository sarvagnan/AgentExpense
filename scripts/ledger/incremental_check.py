"""Validated commit baseline and incremental strict checks, under the ledger lock.

The baseline changes only after a successful commit. Model validation, identity and
reference checks, canonical bytes, audit, evidence and statement checks still use
their shared implementations. Strict posting checks reuse unchanged entries;
balance assertions reuse the identical prefix of each account/currency's history.
Any refusal is rerun through the full checker to retain its exact reason/priority.
"""

from __future__ import annotations

from collections import OrderedDict, defaultdict
from decimal import Decimal, localcontext
import hashlib
from pathlib import Path
import os
import stat
import threading
import time

from store import entries, file_signature, settings_paths, store_paths
from ledger_manifest import read_manifest
import strict_check

# Bounded per-root cache of Bills/ directory -> (dir_stat, child_entries).
# Directory mtime/ctime changes whenever any child file or subdir is added,
# deleted, renamed, or atomically replaced, so unchanged dirs under Bills/
# skip os.scandir() open/getdents/close while still lstat-ing every cached
# child directly so in-place receipt edits are detected. Bills/Reviews/ is
# always walked in full because review evidence digests are verified on content.
_BILLS_CACHE_LOCK = threading.Lock()
_BILLS_CACHE: OrderedDict[
    Path, dict[str, tuple[tuple, tuple[tuple[str, str, bool], ...], int]]
] = OrderedDict()
_BILLS_CACHE_MAX = 16
# A directory changed this close to its scan may change again within the same
# timestamp tick (coarse clocks, or 1-2 s on some filesystems) without its stat
# changing, so its cached listing is not trusted (as git treats racy entries).
_BILLS_RACY_NS = 2_000_000_000


def _bills_cache_for(
    root: Path,
) -> dict[str, tuple[tuple, tuple[tuple[str, str, bool], ...], int]]:
    key = root.resolve()
    with _BILLS_CACHE_LOCK:
        cache = _BILLS_CACHE.get(key)
        if cache is None:
            cache = {}
            _BILLS_CACHE[key] = cache
            while len(_BILLS_CACHE) > _BILLS_CACHE_MAX:
                _BILLS_CACHE.popitem(last=False)
        else:
            _BILLS_CACHE.move_to_end(key)
        return cache


def _iter_entries(documents):
    for path, rows in documents.items():
        if path.parent.name == "expenses":
            yield from rows


def fingerprint(root):
    """Every input to verification, including external atomic replacements/deletions.

    ctime detects a writer restoring an old mtime. Directory listings detect new
    files. No financial content, repository snapshot or lock mutation is involved.
    Callers hold the ledger lock; cooperating writers cannot interleave the scan.
    """
    root = Path(root)
    result = []
    append = result.append
    isdir = stat.S_ISDIR

    def add(relative, info):
        append(
            (
                relative,
                info.st_dev,
                info.st_ino,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )
        )

    def walk_full(folder, relative):
        # DirEntry supplies the same lstat metadata without allocating/sorting a
        # Path for every evidence file, then statting the whole tree again.
        with os.scandir(folder) as children:
            for child in children:
                name = relative + "/" + child.name
                info = child.stat(follow_symlinks=False)
                add(name, info)
                if isdir(info.st_mode):
                    walk_full(child.path, name)

    bills_cache = _bills_cache_for(root)

    def walk_bills_subdir(folder, relative, dir_stat):
        if relative == "Bills/Reviews":
            walk_full(folder, relative)
            return
        with _BILLS_CACHE_LOCK:
            cached = bills_cache.get(relative)
        if (
            cached is not None
            and cached[0] == dir_stat
            and max(dir_stat[3], dir_stat[4]) < cached[2] - _BILLS_RACY_NS
        ):
            # Directory listing inside `folder` has not changed; lstat every
            # cached child directly so in-place edits to receipt files are
            # still detected without re-running os.scandir().
            before_len = len(result)
            for child_path, child_rel, child_is_dir in cached[1]:
                try:
                    child_info = os.lstat(child_path)
                except OSError:
                    del result[before_len:]
                    break
                actual_is_dir = isdir(child_info.st_mode)
                if actual_is_dir != child_is_dir:
                    del result[before_len:]
                    break
                add(child_rel, child_info)
                if actual_is_dir:
                    sub_stat = (
                        child_info.st_dev,
                        child_info.st_ino,
                        child_info.st_size,
                        child_info.st_mtime_ns,
                        child_info.st_ctime_ns,
                    )
                    walk_bills_subdir(child_path, child_rel, sub_stat)
            else:
                return
        children_entries = []
        scanned_at = time.time_ns()
        with os.scandir(folder) as children:
            for child in children:
                name = relative + "/" + child.name
                info = child.stat(follow_symlinks=False)
                add(name, info)
                child_is_dir = isdir(info.st_mode)
                children_entries.append((child.path, name, child_is_dir))
                if child_is_dir:
                    sub_stat = (
                        info.st_dev,
                        info.st_ino,
                        info.st_size,
                        info.st_mtime_ns,
                        info.st_ctime_ns,
                    )
                    walk_bills_subdir(child.path, name, sub_stat)
        with _BILLS_CACHE_LOCK:
            bills_cache[relative] = (dir_stat, tuple(children_entries), scanned_at)

    def walk_bills(folder):
        with os.scandir(folder) as children:
            for child in children:
                name = "Bills/" + child.name
                info = child.stat(follow_symlinks=False)
                add(name, info)
                if isdir(info.st_mode):
                    sub_stat = (
                        info.st_dev,
                        info.st_ino,
                        info.st_size,
                        info.st_mtime_ns,
                        info.st_ctime_ns,
                    )
                    walk_bills_subdir(child.path, name, sub_stat)

    for relative in (
        "ledger.json",
        "data",
        "extensions",
        "Bills",
        ".jj/repo/op_heads/heads",
        ".git/refs/heads/main",
        ".git/packed-refs",
    ):
        path = root / relative
        try:
            info = path.lstat()
            add(relative, info)
            if relative == "Bills" and path.is_dir():
                walk_bills(path)
            elif (
                relative in ("data", "extensions", ".jj/repo/op_heads/heads")
                and path.is_dir()
            ):
                walk_full(path, relative)
        except FileNotFoundError:
            append((relative, None))
    result.sort()
    return tuple(result)


def histories(documents):
    result = defaultdict(list)
    for entry in entries(documents):
        entry_id = entry["id"]
        entry_date = entry["date"]
        for number, posting in enumerate(entry["postings"]):
            account = posting["account"]
            commodity = posting["commodity"]
            assertion = posting["assert"]
            key = (account, commodity)
            result[key].append(
                (
                    entry_id,
                    number,
                    entry_date,
                    posting["amount"],
                    assertion["amount"]
                    if assertion and assertion["commodity"] == commodity
                    else None,
                )
            )
            if assertion and assertion["commodity"] != commodity:
                result[(account, assertion["commodity"])].append(
                    (entry_id, number, entry_date, "0", assertion["amount"])
                )
    return dict(result)


def running(rows, prefix=(), previous=()):
    count = 0
    while count < min(len(rows), len(prefix)) and rows[count] == prefix[count]:
        count += 1
    totals = list(previous[:count])
    total = totals[-1] if totals else Decimal(0)
    with localcontext() as context:
        context.prec = 200
        for row in rows[count:]:
            total += Decimal(row[3])
            if row[4] is not None and total != Decimal(row[4]):
                raise ValueError("incremental balance assertion failed")
            totals.append(total)
    return totals


def _optional_file_sig(paths):
    out = []
    for path in paths:
        try:
            info = path.stat()
            out.append(
                (path, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            )
        except OSError:
            out.append((path, None))
    return tuple(out)


def _journal_fingerprint(root: Path, *, previous=None):
    """Fingerprint of a non-empty regular expense_ledger.ledger: stat tuple + sha256."""
    path = Path(root) / "expense_ledger.ledger"
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
        return None
    stat_sig = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    prev_sig = getattr(previous, "journal_sig", None)
    if prev_sig is not None and prev_sig[:4] == stat_sig:
        return prev_sig
    try:
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError:
        return None
    return (*stat_sig, digest)


class LedgerIndex:
    def __init__(
        self,
        documents,
        root,
        *,
        previous=None,
        native=None,
        journal_verified=False,
    ):
        self.native = native
        self.root = root
        self.documents = documents
        self.manifest = read_manifest(root)
        self.start_date = self.manifest.get("startDate")
        try:
            self.store_files_sig = file_signature(store_paths(root))
        except OSError:
            self.store_files_sig = None
        self.extra_files_sig = _optional_file_sig(
            [
                root / "data/prices/mutual-funds.prices",
                root / "data/fuel-log.json",
                *(p for p in settings_paths(root) if p.name != "ledger.json"),
            ]
        )
        # Only trust expense_ledger.ledger's fingerprint when established by a verified
        # render (or carried forward from a previously verified baseline with identical stat).
        self.journal_sig = (
            _journal_fingerprint(root, previous=previous) if journal_verified else None
        )
        self.ids = {
            row["id"]: row
            for values in documents.values()
            if isinstance(values, list)
            for row in values
        }
        self.membership = defaultdict(set)
        for statement in documents[root / "data/card-statements.json"]:
            for member in statement.get("members", []):
                if member["entry-id"]:
                    self.membership[member["entry-id"]].add(statement["id"])
        for row in _iter_entries(documents):
            if row["statement"] and row["statement"]["end"]:
                self.membership[row["id"]].add(row["statement"]["end"])
        self.histories = self.balances = None
        self.checked_entries = 0
        self.checked_postings = 0
        if self.native is None:
            self._prepare_histories(previous)

    def _prepare_histories(self, previous=None):
        if self.histories is not None:
            return
        previous = previous if previous and previous.histories is not None else None
        current = histories(self.documents)
        balances = {}
        for key, rows in current.items():
            old = previous.histories.get(key, ()) if previous else ()
            prior = previous.balances.get(key, ()) if previous else ()
            balances[key] = prior if rows == old else running(rows, old, prior)
        self.histories, self.balances = current, balances

    def check_membership(self, documents, root):
        from check_store import check_card_statements

        if (
            read_manifest(root).get("startDate") != self.start_date
            or documents[root / "data/accounts.json"]
            != self.documents[root / "data/accounts.json"]
        ):
            return check_card_statements(documents, root)
        changed = [
            row for row in _iter_entries(documents) if row != self.ids.get(row["id"])
        ]
        changed += [
            self.ids[row["id"]] for row in list(changed) if row["id"] in self.ids
        ]
        present = {row["id"] for row in _iter_entries(documents)}
        changed += [
            row for row in _iter_entries(self.documents) if row["id"] not in present
        ]
        metadata = documents[root / "data/accounts.json"]["accounts"]
        accounts = {
            p["account"]
            for row in changed
            for p in row["postings"]
            if metadata.get(p["account"], {}).get("kind") in ("bank", "card")
        }
        if any(
            (row["statement"] or {}).get("end")
            and not any(
                metadata.get(p["account"], {}).get("kind") == "card"
                for p in row["postings"]
            )
            for row in changed
        ):
            return check_card_statements(documents, root)
        old_statements = {
            s["id"]: s for s in self.documents[root / "data/card-statements.json"]
        }
        for statement in documents[root / "data/card-statements.json"]:
            old = old_statements.pop(statement["id"], None)
            if statement != old:
                accounts.add(statement["account"])
                if old:
                    accounts.add(old["account"])
        accounts.update(s["account"] for s in old_statements.values())
        # Serial uniqueness spans accounts; this global index check cannot be
        # narrowed to only the accounts receiving new statement members.
        serials = set()
        for row in _iter_entries(documents):
            row_statement = row["statement"]
            if row_statement is not None:
                serial = row_statement.get("serial")
                if serial is not None:
                    if serial in serials:
                        return check_card_statements(documents, root)
                    serials.add(serial)
        if not accounts:
            return dict(statements=[], unbilled=[])
        subset = {
            path: [
                row
                for row in rows
                if any(p["account"] in accounts for p in row["postings"])
            ]
            if path.parent.name == "expenses"
            else rows
            for path, rows in documents.items()
        }
        subset[root / "data/card-statements.json"] = [
            s
            for s in documents[root / "data/card-statements.json"]
            if s["account"] in accounts
        ]
        try:
            return check_card_statements(subset, root)
        except ValueError:
            # A transfer can pull another account's statement row into this
            # projection. Fall back conservatively to the complete membership
            # checker when the projection lacks that account's context.
            return check_card_statements(documents, root)

    def check(self, documents, root):
        declarations = documents[root / "data/accounts.json"]
        if declarations != self.documents[root / "data/accounts.json"]:
            return strict_check.check(documents, root)
        accounts = set(declarations["accounts"])
        declared = strict_check._declared(declarations["commodities"])
        try:
            self.checked_entries = 0
            for row in strict_check.journal_order(documents):
                if row == self.ids.get(row["id"]):
                    continue
                self.checked_entries += 1
                for posting in row["postings"]:
                    found = strict_check.posting_problem(posting, accounts, declared)
                    if found:
                        raise ValueError(found[1])
            if (
                documents[root / "data/forecast.json"]
                != self.documents[root / "data/forecast.json"]
            ):
                strict_check.check_forecast(
                    documents[root / "data/forecast.json"], accounts, declared
                )
            strict_check.check_prices(root, declared)
            self._prepare_histories()
            current = histories(documents)
            self.checked_postings = 0
            for key, rows in current.items():
                old = self.histories.get(key, ())
                if rows != old:
                    count = 0
                    while (
                        count < min(len(rows), len(old)) and rows[count] == old[count]
                    ):
                        count += 1
                    self.checked_postings += len(rows) - count
                    running(rows, old, self.balances.get(key, ()))
            # A removed history cannot leave an assertion behind: assertions in
            # other commodities have their own indexed zero-amount row above.
        except (ValueError, KeyError, TypeError):
            # Preserve the full checker's first error and structured refusal.
            # If the full checker passes, this is an implementation disagreement:
            # refuse the save, keep the old baseline, and require a restart/full check.
            strict_check.check(documents, root)
            raise RuntimeError(
                "Incremental and full ledger checks disagree; save refused"
            ) from None
