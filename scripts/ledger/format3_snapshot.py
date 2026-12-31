"""Publish verified offline SQLite copies and restore their financial state."""

import argparse
from contextlib import closing, contextmanager, nullcontext
import fcntl
from datetime import datetime, timezone
from functools import partial
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from format3_store import (
    Compatibility,
    atomic_write,
    connect,
    flush_drive,
    pinned_export,
    sync,
    sync_tree,
)
from ledger_lock import ledger_lock
from ledger_manifest import (
    ACTIVATION,
    REVIEW_OBJECTS,
    SQLITE_APPLICATION_ID,
    SQLITE_DATABASE,
    SQLITE_SCHEMA_VERSION,
    activated,
    app_version,
    module_settings,
    read_manifest,
    require_sqlite,
    sqlite_identity,
)
from second_check import JOURNAL, find_hledger, run_hledger

MANIFEST = "snapshot-manifest.json"
# Finder adds this wherever a Mac shows a folder; snapshots and restore leave it out.
FINDER = ".DS_Store"
INPUTS = ("AGENTS.md", "readers", "checks")
RECOVERY = ACTIVATION + "/recovery"  # An older ledger's JSON files; backups only.
EVIDENCE = ("Bills", "data/trash-files", REVIEW_OBJECTS)
DASHBOARD_CHECKPOINT = "dashboard-checkpoint.json"
SNAPSHOT_NAME = re.compile(r"[0-9a-f-]{36}-[0-9]{20}-[0-9a-f]{16}")
# The sync folder's record of the revision its snapshot holds ("last mirrored change").
MIRRORED = "mirrored.json"
# The sync folder's snapshot, updated in place so unchanged files keep their path and mtime.
MIRROR = "snapshot"


class SnapshotError(ValueError):
    """Safe to print: it never names private data."""


@contextmanager
def quiesced(root):
    """Exclude the server's FIFO worker and terminal writers while files are replaced."""
    drafts = root / "drafts"
    if drafts.is_symlink():
        raise SnapshotError("Unsafe drafts directory")
    drafts.mkdir(exist_ok=True)
    with (drafts / ".worker.lock").open("a+b") as lease:
        try:
            fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SnapshotError("Stop the dashboard server first") from None
        with ledger_lock(root, blocking=False):
            yield


def smoke(root):
    """Check the store, an export of it and, when hledger is installed, its view of that export."""
    sqlite_identity(root, maintenance=True)
    try:
        store = connect(root, maintenance=True)
        store.validate()
        with pinned_export(root, maintenance=True) as generation:
            hledger = find_hledger()
            if hledger and not run_hledger(hledger, generation / JOURNAL)[0]:
                raise SnapshotError("The hledger check of the store failed")
    except SnapshotError:
        raise
    except (ValueError, OSError) as exc:
        raise SnapshotError("The store and export verification failed") from exc
    return generation


def check_database(db):
    if (
        db.execute("PRAGMA application_id").fetchone() != (SQLITE_APPLICATION_ID,)
        or db.execute("PRAGMA user_version").fetchone() != (SQLITE_SCHEMA_VERSION,)
        or db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
        or db.execute("PRAGMA foreign_key_check").fetchone() is not None
    ):
        raise SnapshotError("The database's integrity or version check failed")


def inventory(root):
    files = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise SnapshotError("Snapshot inputs must not contain symbolic links")
        if path.is_file() and path != root / MANIFEST and path.name != FINDER:
            files[path.relative_to(root).as_posix()] = dict(
                size=path.stat().st_size, sha256=Compatibility.file_sha256(path)
            )
    return files


def database_state(path):
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as db:
        check_database(db)
        return list(
            db.execute(
                "SELECT uuid,incarnation,change_number FROM ledger_state"
            ).fetchone()
        )


@contextmanager
def staging(destination):
    prefix = ".agentexpense-snapshot-"
    with (destination / (prefix + "lock")).open("a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        for abandoned in destination.glob(prefix + "????????"):
            if abandoned.is_dir() and not abandoned.is_symlink():
                shutil.rmtree(abandoned)
        with tempfile.TemporaryDirectory(prefix=prefix, dir=destination) as work:
            yield Path(work)


def stage_snapshot(root, work, *, release=False, recovery=True):
    """A generation in `work`, a private copy: `manifest_body` can hash it after the lock."""
    generation = Path(connect(root).backup(work))
    for name in INPUTS + ((RECOVERY,) if recovery else ()):
        source, target = root / name, generation / name
        if source.is_dir():
            shutil.copytree(source, target, symlinks=True)
        elif source.is_file():
            shutil.copy2(source, target, follow_symlinks=False)
    # Preserve a withdrawal of consent on fresh restores. Never include other
    # drafts, operator credentials or the host's selected agent profiles.
    disabled = Path("drafts/history-disabled")
    if (root / disabled).exists():
        (generation / disabled).parent.mkdir(exist_ok=True)
        (generation / disabled).write_text("disabled\n")
    configuration = read_manifest(generation, check_format=False)
    reference = module_settings(configuration)["history"]["oldLedger"]
    older = (
        (root / reference).resolve()
        if reference
        and not Path(reference).is_absolute()
        and not reference.startswith("~")
        else None
    )
    if older and older.is_relative_to(root) and older.is_file():
        target = generation / older.relative_to(root)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(older, target)
    if release and (record := root / "drafts/data-refresh.json").is_file():
        shutil.copyfile(record, generation / DASHBOARD_CHECKPOINT)
    return generation


def manifest_body(generation):
    """The checked state and every file's hash, as the manifest's bytes (not yet written)."""
    state = database_state(generation / SQLITE_DATABASE)
    return (
        json.dumps(
            dict(
                format=3,
                state=state,
                application_version=app_version(),
                files=inventory(generation),
            ),
            sort_keys=True,
        ).encode()
        + b"\n"
    )


def publish_snapshot(root, destination, *, release=False, lock=nullcontext, keep=None):
    """`lock` covers only the staging, so saves go on while the copy is hashed and synced.
    `keep` prunes the others before another publisher can use this destination."""
    root, destination = root.resolve(), destination.resolve()
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    with staging(destination) as work:
        with lock():
            generation = stage_snapshot(root, work, release=release)
        body = manifest_body(generation)
        final = destination / (
            generation.name + "-" + hashlib.sha256(body).hexdigest()[:16]
        )
        if final.exists():
            verify_snapshot(final)
        else:
            (generation / MANIFEST).write_bytes(body)
            sync_tree(generation)
            flush_drive(generation)
            try:
                generation.rename(final)
            except OSError:
                if not final.is_dir():
                    raise
                verify_snapshot(final)
            sync(destination)
        if keep:
            prune_snapshots(destination, keep, final)
    return final


def prune_snapshots(destination, keep, current):
    """Keep `current` and the newest `keep - 1` other snapshots of the same ledger in `destination`.

    `current` is published already, so an older one that cannot be read or removed stays
    and is only reported."""
    ledger, incarnation, _ = json.loads((current / MANIFEST).read_bytes())["state"]
    older = []
    for path in destination.iterdir():
        manifest = path / MANIFEST
        if (
            path == current
            or not SNAPSHOT_NAME.fullmatch(path.name)
            or path.is_symlink()
            or not manifest.is_file()
        ):
            continue
        try:
            owner, origin, number = json.loads(manifest.read_bytes())["state"]
            if owner != ledger:
                continue
            # Change numbers compare within one incarnation; a restore starts another.
            same = origin == incarnation
            older.append((same, number if same else path.stat().st_mtime_ns, path))
        except (OSError, ValueError, KeyError, TypeError):
            print(f"Kept {path.name}: its manifest cannot be read.", file=sys.stderr)
    for *_, path in sorted(older, reverse=True)[max(keep - 1, 0) :]:
        try:
            shutil.rmtree(path)
        except OSError as exc:
            print(f"Kept {path.name}: {exc.strerror}.", file=sys.stderr)


def mirror(root, folder):
    """Bring `folder/snapshot` to the current revision in place and record it in `mirrored.json`.

    It holds a checked snapshot without the recovery copy. Unchanged files keep their path and
    mtime, so a sync tool sends the database and what changed. The ledger lock covers only the
    staging; hashing and comparing come after it, and the changed files are known before the
    claims go, so only removals, renames and directory fsyncs run while it has no manifest and
    no `mirrored.json`. A second mirror of the same folder waits on its staging lock.

    Raises BlockingIOError while a writer holds the ledger: the backup's pins would make that
    writer's planned save stale."""
    folder = Path(folder).absolute()
    try:  # Only the last part: a folder on an unmounted volume is refused, not created.
        folder.mkdir(mode=0o700, exist_ok=True)
    except FileNotFoundError:
        raise SnapshotError(
            f"{folder.parent} is missing; is its volume mounted?"
        ) from None
    with staging(folder) as work:
        with ledger_lock(root, blocking=False):
            generation = stage_snapshot(root.resolve(), work, recovery=False)
        body = manifest_body(generation)
        manifest = json.loads(body)
        _, incarnation, number = manifest["state"]
        revision = f"{incarnation}-{number:020}"
        snapshot = folder / MIRROR
        snapshot.mkdir(mode=0o700, exist_ok=True)
        files = manifest["files"]
        changed = [
            relative
            for relative, expected in files.items()
            if not (
                (target := snapshot / relative).is_file()
                and not target.is_symlink()
                and target.stat().st_size == expected["size"]
                and Compatibility.file_sha256(target) == expected["sha256"]
            )
        ]
        for relative in changed:
            sync(generation / relative)
        flush_drive(generation)
        for claim in (folder / MIRRORED, snapshot / MANIFEST):
            claim.unlink(missing_ok=True)
        sync(snapshot)
        sync(folder)
        for path in sorted(snapshot.rglob("*"), reverse=True):  # Children first.
            relative = path.relative_to(snapshot).as_posix()
            if path.is_dir() and not path.is_symlink():
                if not any(path.iterdir()):
                    path.rmdir()
            elif relative not in files:
                path.unlink()
        for relative in changed:
            target = snapshot / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            (generation / relative).replace(target)
        for directory in (snapshot, *snapshot.rglob("*")):
            if directory.is_dir() and not directory.is_symlink():
                sync(directory)
        atomic_write(snapshot / MANIFEST, body)
        record = dict(
            revision=revision,
            snapshot=MIRROR,
            mirrored_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        atomic_write(folder / MIRRORED, (json.dumps(record) + "\n").encode())
        prune_snapshots(folder, 1, snapshot)  # Per-revision folders from 0.3.0.
        return revision


def verify_snapshot(snapshot):
    if not (snapshot / MANIFEST).is_file():
        raise SnapshotError(
            f"{snapshot} has no {MANIFEST}: it is incomplete or still being written"
        )
    expected = json.loads((snapshot / MANIFEST).read_bytes())
    if expected["format"] != 3 or expected["files"] != inventory(snapshot):
        raise SnapshotError("Snapshot manifest or file hashes differ")
    state = database_state(snapshot / SQLITE_DATABASE)
    if (
        expected["state"] != state
        or read_manifest(snapshot, check_format=False)["id"] != state[0]
    ):
        raise SnapshotError("Snapshot identity differs")
    with closing(
        sqlite3.connect(
            (snapshot / SQLITE_DATABASE).resolve().as_uri() + "?mode=ro&immutable=1",
            uri=True,
        )
    ) as db:
        for digest, size in db.execute("SELECT sha256,byte_size FROM review_objects"):
            if expected["files"].get(f"{REVIEW_OBJECTS}/{digest}") != dict(
                size=size, sha256=digest
            ):
                raise SnapshotError("Snapshot review evidence differs")
    return state


def install_snapshot(snapshot, root, *, replacing=False):
    state = verify_snapshot(snapshot)
    private = root / ACTIVATION
    pending = private / "pending"
    if replacing:
        if pending.exists() and pending.read_text() != "restore\n":
            raise SnapshotError("Finish the pending restore first")
        # A newer release may already have changed the live database's schema.
        if not pending.exists() and not activated(root):
            raise SnapshotError("The update checkpoint requires a SQLite ledger")
        if read_manifest(root, check_format=False).get("id") != state[0]:
            raise SnapshotError("The checkpoint belongs to another ledger")
    private.mkdir(mode=0o700, exist_ok=True)
    atomic_write(pending, b"restore\n")
    sync(root)
    with tempfile.TemporaryDirectory(prefix=".restore-", dir=private) as folder:
        stage = Path(folder)
        db_path = stage / SQLITE_DATABASE
        shutil.copyfile(snapshot / SQLITE_DATABASE, db_path)
        db_path.chmod(0o600)
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("UPDATE ledger_state SET incarnation=?", (str(uuid4()),))
            db.execute("DELETE FROM backup_pins")
            db.execute(
                "DELETE FROM evidence_operations WHERE state IN ('intent','switched')"
            )
        with closing(sqlite3.connect(db_path)) as db:
            if db.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
                raise SnapshotError(
                    "Could not reopen the restored database in WAL mode"
                )
        sync(db_path)
        for name in EVIDENCE:
            target = root / name
            source = snapshot / name
            if target.is_symlink() or target.parent.is_symlink():
                raise SnapshotError("Unsafe evidence destination")
            if target.exists():
                shutil.rmtree(target)
                sync(target.parent)
            if source.is_dir():
                prepared = stage / name
                shutil.copytree(source, prepared, ignore=shutil.ignore_patterns(FINDER))
                sync_tree(prepared)
                target.parent.mkdir(exist_ok=True, parents=True)
                prepared.rename(target)
                sync(target.parent)
        for suffix in ("-wal", "-shm"):
            (root / (SQLITE_DATABASE + suffix)).unlink(missing_ok=True)
        db_path.replace(root / SQLITE_DATABASE)
        atomic_write(
            root / "ledger.json",
            (json.dumps(dict(format=3, id=state[0])) + "\n").encode(),
        )
        if replacing and (record := snapshot / DASHBOARD_CHECKPOINT).is_file():
            atomic_write(root / "drafts/data-refresh.json", record.read_bytes())
        smoke(root)
    pending.unlink()
    sync(private)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=("publish", "publish-update", "restore", "restore-update", "verify"),
    )
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--destination", type=Path)
    parser.add_argument(
        "--keep",
        type=int,
        help="publish: then keep only this many newest snapshots of the ledger in the destination",
    )
    args = parser.parse_args()
    if args.keep is not None and (args.action != "publish" or args.keep < 1):
        parser.error("--keep takes a positive count and only goes with publish")
    if args.action == "verify":
        print(smoke(args.root))
    elif args.destination is None:
        parser.error("This operation requires --destination")
    elif args.action == "publish":
        try:
            require_sqlite(args.root)
        except ValueError as exc:
            sys.exit(str(exc))
        lock = partial(ledger_lock, args.root)
        print(publish_snapshot(args.root, args.destination, lock=lock, keep=args.keep))
    elif args.action == "publish-update":
        with quiesced(args.root):
            fence = args.root / ACTIVATION / "update"
            if fence.exists():
                raise SnapshotError("Finish the previous update first")
            atomic_write(fence, b"Creating the release checkpoint\n")
            try:
                connect(args.root).drain_writer()
                snapshot = publish_snapshot(args.root, args.destination, release=True)
                atomic_write(
                    fence,
                    (str(snapshot.relative_to(args.root.resolve())) + "\n").encode(),
                )
            except BaseException:
                fence.unlink()
                sync(fence.parent)
                raise
            print(snapshot)
    elif args.action == "restore-update":
        with quiesced(args.destination):
            install_snapshot(args.root, args.destination, replacing=True)
    else:
        final = args.destination.resolve()
        if final.exists():
            parser.error("Restore requires a new destination")
        verify_snapshot(args.root)
        with tempfile.TemporaryDirectory(
            prefix=".restore-format3-", dir=final.parent
        ) as work:
            root = Path(work) / "ledger"
            root.mkdir(mode=0o700)
            for source in args.root.iterdir():
                name = source.name
                if name in (
                    "Bills",
                    "ledger.json",
                    SQLITE_DATABASE,
                    MANIFEST,
                    "ledger-format3.json",
                    "expense_ledger.ledger",
                    DASHBOARD_CHECKPOINT,
                    FINDER,
                ):
                    continue
                if source.is_dir():
                    shutil.copytree(
                        source,
                        root / name,
                        ignore=shutil.ignore_patterns(
                            FINDER, *(("trash-files",) if name == "data" else ())
                        ),
                    )
                elif source.is_file():
                    shutil.copy2(source, root / name)
            with quiesced(root):
                install_snapshot(args.root, root)
            sync_tree(root)
            root.rename(final)
            sync(final.parent)


if __name__ == "__main__":
    main()
