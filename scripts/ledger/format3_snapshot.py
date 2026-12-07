"""Publish verified offline SQLite copies and restore their financial state."""

import argparse
from contextlib import closing, contextmanager
import fcntl
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from format3_activation import atomic_write, quiesced, smoke, sync, sync_tree
from format3_candidate import CandidateError, check_database
from format3_store import Compatibility, connect
from ledger_lock import ledger_lock
from ledger_manifest import (
    ACTIVATION,
    REVIEW_OBJECTS,
    SQLITE_DATABASE,
    app_version,
    module_settings,
    read_manifest,
    sqlite_identity,
)

MANIFEST = "snapshot-manifest.json"
INPUTS = ("AGENTS.md", "readers", "checks", ACTIVATION + "/recovery")
EVIDENCE = ("Bills", "data/trash-files", REVIEW_OBJECTS)
DASHBOARD_CHECKPOINT = "dashboard-checkpoint.json"
SNAPSHOT_NAME = re.compile(r"[0-9a-f-]{36}-[0-9]{20}-[0-9a-f]{16}")
# The sync folder's record of the revision its snapshot holds ("last mirrored change").
MIRRORED = "mirrored.json"


def inventory(root):
    files = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise CandidateError("Snapshot inputs must not contain symbolic links")
        if path.is_file() and path != root / MANIFEST:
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


def publish_snapshot(root, destination, *, release=False):
    root, destination = root.resolve(), destination.resolve()
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    with staging(destination) as work:
        generation = Path(connect(root).backup(work))
        for name in INPUTS:
            source, target = root / name, generation / name
            if source.is_dir():
                shutil.copytree(source, target, symlinks=True)
            elif source.is_file():
                shutil.copy2(source, target, follow_symlinks=False)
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
        state = database_state(generation / SQLITE_DATABASE)
        body = (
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
        import hashlib

        final = destination / (
            generation.name + "-" + hashlib.sha256(body).hexdigest()[:16]
        )
        if final.exists():
            verify_snapshot(final)
            return final
        (generation / MANIFEST).write_bytes(body)
        sync_tree(generation)
        try:
            generation.rename(final)
        except OSError:
            if not final.is_dir():
                raise
            verify_snapshot(final)
        sync(destination)
    return final


def prune_snapshots(destination, keep, current):
    """Keep `current` and the newest `keep - 1` other snapshots of the same ledger in `destination`."""
    ledger = json.loads((current / MANIFEST).read_bytes())["state"][0]
    older = []
    for path in destination.iterdir():
        manifest = path / MANIFEST
        if (
            path != current
            and SNAPSHOT_NAME.fullmatch(path.name)
            and not path.is_symlink()
            and manifest.is_file()
            and json.loads(manifest.read_bytes())["state"][0] == ledger
        ):
            older.append((path.stat().st_mtime_ns, path))
    for _, path in sorted(older, reverse=True)[max(keep - 1, 0) :]:
        shutil.rmtree(path)


def mirror(root, folder):
    """One checked snapshot in a sync folder, with the revision it holds; older ones go.

    Raises BlockingIOError while a writer or another mirror holds the ledger: the backup's
    pins would make that writer's planned save stale."""
    folder = Path(folder).absolute()
    try:  # Only the last part: a folder on an unmounted volume is refused, not created.
        folder.mkdir(mode=0o700, exist_ok=True)
    except FileNotFoundError:
        raise CandidateError(
            f"{folder.parent} is missing; is its volume mounted?"
        ) from None
    with ledger_lock(root, blocking=False):
        snapshot = publish_snapshot(root, folder)
        _, incarnation, number = json.loads((snapshot / MANIFEST).read_bytes())["state"]
        revision = f"{incarnation}-{number:020}"
        record = dict(
            revision=revision,
            snapshot=snapshot.name,
            mirrored_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        atomic_write(folder / MIRRORED, (json.dumps(record) + "\n").encode())
        prune_snapshots(folder, 1, snapshot)
        return revision


def verify_snapshot(snapshot):
    expected = json.loads((snapshot / MANIFEST).read_bytes())
    if expected["format"] != 3 or expected["files"] != inventory(snapshot):
        raise CandidateError("Snapshot manifest or file hashes differ")
    state = database_state(snapshot / SQLITE_DATABASE)
    if (
        expected["state"] != state
        or read_manifest(snapshot, check_format=False)["id"] != state[0]
    ):
        raise CandidateError("Snapshot identity differs")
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
                raise CandidateError("Snapshot review evidence differs")
    return state


def install_snapshot(snapshot, root, *, replacing=False):
    state = verify_snapshot(snapshot)
    private = root / ACTIVATION
    pending = private / "pending"
    if replacing:
        if pending.exists() and pending.read_text() != "restore\n":
            raise CandidateError("Resolve the pending activation before restoring")
        if not pending.exists() and not sqlite_identity(root):
            raise CandidateError("The update checkpoint requires a format 3 ledger")
        if read_manifest(root, check_format=False).get("id") != state[0]:
            raise CandidateError("The checkpoint belongs to another ledger")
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
                raise CandidateError(
                    "Could not reopen the restored database in WAL mode"
                )
        sync(db_path)
        for name in EVIDENCE:
            target = root / name
            source = snapshot / name
            if target.is_symlink() or target.parent.is_symlink():
                raise CandidateError("Unsafe evidence destination")
            if target.exists():
                shutil.rmtree(target)
                sync(target.parent)
            if source.is_dir():
                prepared = stage / name
                shutil.copytree(source, prepared)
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
        with ledger_lock(args.root):
            snapshot = publish_snapshot(args.root, args.destination)
            if args.keep:
                prune_snapshots(snapshot.parent, args.keep, snapshot)
            print(snapshot)
    elif args.action == "publish-update":
        with quiesced(args.root):
            fence = args.root / ACTIVATION / "update"
            if fence.exists():
                raise CandidateError("Finish the previous format 3 update first")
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
                ):
                    continue
                if source.is_dir():
                    shutil.copytree(
                        source,
                        root / name,
                        ignore=shutil.ignore_patterns("trash-files")
                        if name == "data"
                        else None,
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
