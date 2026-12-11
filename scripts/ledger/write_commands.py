"""Project ledger dependency tokens and settings facts to the write planner."""

from collections import OrderedDict
import json
import os
from pathlib import Path
import stat
import subprocess
import threading
import types

from setup_writes import file_versions
from store import read_json, require_jj_history, store_paths
from store_models import RESERVED_NAMES, built_in_extension
from write_format2 import WriteInputs, log, plan_format2

_REAL_CHECK_OUTPUT = subprocess.check_output
_WC_CACHE_LOCK = threading.Lock()
_WC_CACHE: OrderedDict[Path, tuple[tuple, dict]] = OrderedDict()
_WC_CACHE_MAX = 16
_WC_SKIP_TOP = frozenset(
    {
        ".jj",
        ".git",
        "drafts",
        "expense_ledger.ledger",
        "expense_ledger.ledger.tmp",
        ".lock",
    }
)


def _is_real_jj(run) -> bool:
    if subprocess.check_output is not _REAL_CHECK_OUTPUT:
        return False
    return (
        type(run) is types.FunctionType
        and run.__name__ == "jj"
        and run.__module__ in ("commit", "transactions")
    )


def _working_copy_stamp(root: Path) -> tuple:
    from incremental_check import fingerprint

    extras = []
    for rel in (
        ".jj/working_copy/checkout",
        ".jj/working_copy/tree_state",
        ".git/HEAD",
    ):
        try:
            info = (root / rel).lstat()
            extras.append(
                (
                    rel,
                    info.st_dev,
                    info.st_ino,
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                )
            )
        except OSError:
            extras.append((rel, None))

    def scan_extra_dir(folder, prefix):
        with os.scandir(folder) as it:
            for child in it:
                name = prefix + "/" + child.name
                info = child.stat(follow_symlinks=False)
                extras.append(
                    (
                        name,
                        info.st_dev,
                        info.st_ino,
                        info.st_size,
                        info.st_mtime_ns,
                        info.st_ctime_ns,
                    )
                )
                if stat.S_ISDIR(info.st_mode):
                    scan_extra_dir(child.path, name)

    with os.scandir(root) as it:
        for child in it:
            name = child.name
            if name in _WC_SKIP_TOP or name in (
                "ledger.json",
                "data",
                "extensions",
                "Bills",
            ):
                continue
            info = child.stat(follow_symlinks=False)
            extras.append(
                (
                    name,
                    info.st_dev,
                    info.st_ino,
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                )
            )
            if stat.S_ISDIR(info.st_mode):
                scan_extra_dir(child.path, name)
    extras.sort()
    return (fingerprint(root), tuple(extras))


def store_versions(root):
    manifest = root / "ledger.json"
    manifest_version = file_versions([manifest])
    extensions = read_json(manifest).get("extensions") or {}
    definitions = [root / "extensions" / f"{name}.json" for name in extensions]
    definitions.extend(
        built_in_extension(name) for name in extensions if name in RESERVED_NAMES
    )
    targets = [path.resolve() for path in definitions if path.is_symlink()]
    catalog = Path(__file__).resolve().parents[2] / "schema/currencies.json"
    return manifest_version | file_versions(
        [*store_paths(root), *definitions, *targets, catalog]
    )


def working_copy(root, run=None):
    if run is None:
        from commit import jj as run
    root = Path(root)
    cacheable = _is_real_jj(run)
    key = None
    stamp = None
    if cacheable:
        require_jj_history(root)
        key = root.resolve()
        try:
            stamp = _working_copy_stamp(key)
        except OSError:
            stamp = None
        if stamp is not None:
            with _WC_CACHE_LOCK:
                hit = _WC_CACHE.get(key)
                if hit is not None and hit[0] == stamp:
                    _WC_CACHE.move_to_end(key)
                    cached = hit[1]
                    return {
                        **cached,
                        "bookmarks": list(cached["bookmarks"]),
                        "parents": list(cached["parents"]),
                    }
    template = (
        'json({"working" => current_working_copy, "bookmarks" => local_bookmarks.map(|b| b.name()), '
        '"commit" => commit_id, "change_id" => change_id, "parents" => parents.map(|p| p.commit_id()), '
        '"empty" => empty}) ++ "\\n"'
    )
    rows = [
        json.loads(line)
        for line in run(
            root, "log", "-r", "(@ | @- | present(main))", "--no-graph", "-T", template
        ).splitlines()
    ]
    (working,) = (row for row in rows if row["working"])
    bookmarks = [row["commit"] for row in rows if "main" in row["bookmarks"]]
    result = {**working, "main": bookmarks[0] if len(bookmarks) == 1 else None}
    if cacheable and key is not None and stamp is not None:
        try:
            after_stamp = _working_copy_stamp(key)
        except OSError:
            after_stamp = None
        if after_stamp == stamp:
            stored = {
                **result,
                "bookmarks": list(working["bookmarks"]),
                "parents": list(working["parents"]),
            }
            with _WC_CACHE_LOCK:
                _WC_CACHE[key] = (stamp, stored)
                _WC_CACHE.move_to_end(key)
                while len(_WC_CACHE) > _WC_CACHE_MAX:
                    _WC_CACHE.popitem(last=False)
    return result


def versions(root, revision=None):
    revision = revision or working_copy(root)
    return {
        "working_copy": revision["commit"],
        "main": revision["main"] or "",
        **store_versions(root),
    }


def pin_ledger(root, revision=None):
    return WriteInputs(lambda: versions(root), expected=versions(root, revision))


def plan_settings(root, family, command, context, facts, *, inputs: WriteInputs):
    def snapshot():
        manifest = read_json(root / "ledger.json")
        return dict(
            versions=inputs.expected,
            documents={"ledger.json": manifest},
            **{family: facts(manifest)},
        )

    return plan_format2(family, command, snapshot, context, lambda _: inputs.read())
