"""Explicit, recoverable activation of a verified Format 3 database."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile

from format3_candidate import CandidateError, inventory, rehearse
from format3_history import checkpoint
from format3_store import (
    Compatibility,
    connect,
    export_lock,
    pinned_export,
    require_idle_exports,
)
from ledger_lock import ledger_lock
from ledger_manifest import (
    ACTIVATION,
    REVIEW_OBJECTS,
    SQLITE_DATABASE,
    read_manifest,
    sqlite_identity,
)
from second_check import JOURNAL, find_hledger, run_hledger


RUNTIME = {"drafts", ".lock"}
IGNORE = (
    b"/.format3/",
    b"/ledger.sqlite3*",
    b"/.ledger.json.format3-tmp",
    b"/.gitignore.format3-tmp",
    b"/drafts/.activate-format3-*/",
    b"/drafts/discard-format3-*/",
    b"/drafts/.format3-switched-back/",
)
SWITCH_BACK = "switch-back-"
DISCARDED = "drafts/.format3-switched-back"


def sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_tree(path):
    for current, dirs, files in os.walk(path, topdown=False):
        for name in files:
            file = Path(current) / name
            if not file.is_symlink():
                sync(file)
        sync(Path(current))


def atomic_write(path, data):
    temporary = path.with_name("." + path.name + ".format3-tmp")
    temporary.unlink(missing_ok=True)
    with temporary.open("xb") as stream:
        if path.exists():
            os.fchmod(stream.fileno(), stat.S_IMODE(path.stat().st_mode))
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    sync(path.parent)


@contextmanager
def quiesced(root):
    """Exclude the FIFO worker and legacy terminal writers for the switch."""
    drafts = root / "drafts"
    if drafts.is_symlink():
        raise CandidateError("Unsafe drafts directory")
    drafts.mkdir(exist_ok=True)
    with (drafts / ".worker.lock").open("a+b") as lease:
        try:
            fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CandidateError(
                "Stop the dashboard server before changing the ledger format"
            ) from None
        with ledger_lock(root, blocking=False):
            yield


def check_pending_work(root):
    drafts = root / "drafts"
    if any(
        path.name in ("transaction.json", "audit-transaction.json", "applying.json")
        for path in drafts.rglob("*.json")
    ):
        raise CandidateError(
            "Recover unfinished format 2 transactions before activation"
        )


def install_ignores(root):
    path = root / ".gitignore"
    if path.is_symlink():
        raise CandidateError("Unsafe ledger ignore file")
    original = path.read_bytes() if path.exists() else b""
    if tuple(original.splitlines()[-len(IGNORE) :]) != IGNORE:
        separator = b"\n" if original and not original.endswith(b"\n") else b""
        atomic_write(path, original + separator + b"\n".join(IGNORE) + b"\n")


def freeze_recovery(root, stage):
    """Share matching historical objects privately, without linking live evidence."""
    objects = stage / Path(REVIEW_OBJECTS).name
    sizes = (
        {path.stat().st_size for path in objects.iterdir()}
        if objects.is_dir()
        else set()
    )
    shared = set()

    def copy(source, target):
        source, target = Path(source), Path(target)
        relative = source.relative_to(root).as_posix()
        if (
            relative.startswith(("Bills/", "data/trash-files/"))
            and source.stat().st_size in sizes
        ):
            digest = Compatibility.file_sha256(source)
            obj = objects / digest
            if obj.is_file():
                if digest not in shared:
                    shutil.copy2(source, target)
                    if any(
                        Compatibility.file_sha256(path) != digest
                        for path in (obj, target)
                    ):
                        raise CandidateError(
                            "Recovery evidence differs from the historical object"
                        )
                    obj.unlink()
                    os.link(target, obj)
                    shared.add(digest)
                    return
                original, stored = source.stat(), obj.stat()
                if (original.st_mode, original.st_mtime_ns) == (
                    stored.st_mode,
                    stored.st_mtime_ns,
                ):
                    os.link(obj, target)
                    return
        shutil.copy2(source, target)

    def ignore(path, names):
        return set(names) & RUNTIME if Path(path) == root else set()

    shutil.copytree(
        root, stage / "recovery", symlinks=True, ignore=ignore, copy_function=copy
    )


def restore_pre_switch(root, fault=lambda _step: None):
    """Restore the files activation could have changed."""
    private = root / ACTIVATION
    recovery = private / "recovery"
    marker = (recovery / "ledger.json").read_bytes()
    if (root / "ledger.json").read_bytes() != marker:
        atomic_write(root / "ledger.json", marker)
    original = recovery / ".gitignore"
    live = root / ".gitignore"
    if original.is_file() and not original.is_symlink():
        atomic_write(live, original.read_bytes())
    elif not original.exists() and not original.is_symlink():
        live.unlink(missing_ok=True)
    fault("rollback_marker")
    for suffix in ("-wal", "-shm", ""):
        (root / (SQLITE_DATABASE + suffix)).unlink(missing_ok=True)
    for name in (".ledger.json.format3-tmp", ".gitignore.format3-tmp"):
        (root / name).unlink(missing_ok=True)
    sync(root)
    fault("rollback_database")
    with tempfile.TemporaryDirectory(
        prefix="discard-format3-", dir=root / "drafts"
    ) as folder:
        private.rename(Path(folder) / ACTIVATION)
        sync(root)


def move_tree(source, target, *, exclude=(), fault, point):
    for path in sorted(source.iterdir()):
        if path.name in exclude:
            continue
        path.rename(target / path.name)
        sync(source)
        sync(target)
        fault(point)


def remove_discard(discard):
    if discard.is_symlink() or (discard.exists() and not discard.is_dir()):
        raise CandidateError("Unsafe format switch-back discard path")
    if discard.is_dir():
        shutil.rmtree(discard)
        sync(discard.parent)


def switch_back(root, *, fault=lambda _step: None):
    """Restore the activation checkpoint after fencing and draining format 3 writes."""
    root = root.resolve()
    private = root / ACTIVATION
    pending = private / "pending"
    discard = root / DISCARDED
    with quiesced(root):
        if any(path.is_symlink() for path in (private, pending, discard)):
            raise CandidateError("Unsafe format switch-back directory")
        if (
            not private.exists()
            and not sqlite_identity(root)
            and read_manifest(root)["format"] == 2
        ):
            remove_discard(discard)
            print("PASS · Ledger already uses format 2")
            return
        recovery = private / "recovery"
        if not recovery.is_dir() or recovery.is_symlink():
            raise CandidateError("No frozen format 2 recovery copy at this ledger")
        with export_lock(root):
            _switch_back(root, private, pending, discard, fault)
        remove_discard(discard)
        fault("switch_back_complete")
    print("PASS · Format 2 activation checkpoint restored")


def _switch_back(root, private, pending, discard, fault):
    phase = pending.read_text().strip() if pending.exists() else SWITCH_BACK + "check"
    if phase == SWITCH_BACK + "check":
        if (private / "update").exists():
            raise CandidateError(
                "Finish the format 3 release update before switching back"
            )
        identity = read_manifest(private / "recovery")["id"]
        atomic_write(pending, (phase + "\n").encode())
        fault("switch_back_fenced")
        try:
            # The publication lock prevents new readers while checking old leases.
            require_idle_exports(private / "exports")
            store = connect(root, maintenance=True)
            if not hasattr(store, "check_switch_back"):
                raise CandidateError(
                    "Switch-back needs the current native store. Run make core."
                )
            store.check_switch_back(identity)
        except (ValueError, OSError):
            pending.unlink()
            sync(private)
            raise
        atomic_write(pending, b"switch-back-remove\n")
        phase = SWITCH_BACK + "remove"
        fault("switch_back_checked")
    if phase == SWITCH_BACK + "remove":
        previous = private / "replaced"
        if previous.is_symlink():
            raise CandidateError("Unsafe format switch-back staging directory")
        previous.mkdir(exist_ok=True)
        sync(private)
        move_tree(
            root,
            previous,
            exclude=RUNTIME | {ACTIVATION},
            fault=fault,
            point="switch_back_moving_live",
        )
        atomic_write(pending, b"switch-back-install\n")
        phase = SWITCH_BACK + "install"
        fault("switch_back_removed")
    if phase != SWITCH_BACK + "install":
        raise CandidateError(
            "Resolve the interrupted activation or snapshot restore first"
        )
    move_tree(private / "recovery", root, fault=fault, point="switch_back_restoring")
    fault("switch_back_restored")
    private.rename(discard)
    sync(discard.parent)
    sync(root)
    fault("switch_back_published")


def smoke(root):
    sqlite_identity(root, maintenance=True)
    try:
        store = connect(root, maintenance=True)
        store.validate()
        with pinned_export(root, maintenance=True) as generation:
            hledger = find_hledger()
            if not hledger or not run_hledger(hledger, generation / JOURNAL)[0]:
                raise CandidateError("Post-switch hledger check failed")
    except CandidateError:
        raise
    except (ValueError, OSError) as exc:
        raise CandidateError("Format 3 store and export verification failed") from exc
    return generation


def activate(root, *, resume=False, rollback=False, fault=lambda _step: None):
    root = root.resolve()
    private = root / ACTIVATION
    pending = private / "pending"
    if (resume or rollback) and not pending.is_file():
        raise CandidateError("No interrupted activation to recover")
    with quiesced(root):
        if private.is_symlink():
            raise CandidateError("Unsafe SQLite activation directory")
        if pending.is_file():
            operation = pending.read_text()
            if operation.startswith(SWITCH_BACK):
                raise CandidateError(
                    "Resume the switch-back with --to 2 --from-recovery"
                )
            if operation != "activation\n":
                raise CandidateError("Resume the interrupted SQLite snapshot restore")
            if not (resume or rollback):
                raise CandidateError(
                    "Incomplete activation. Use --to 3 --resume or --to 3 --rollback."
                )
            restore_pre_switch(root, fault)
            if rollback:
                print("PASS · Format 2 activation checkpoint restored")
                return
        elif resume or rollback:
            raise CandidateError("No interrupted activation to recover")
        if sqlite_identity(root):
            install_ignores(root)
            smoke(root)
            print("PASS · Ledger already uses format 3")
            return
        if private.exists():
            raise CandidateError("SQLite activation directory already exists")
        if (root / ".git").is_file():
            raise CandidateError(
                "Activate from a standalone ledger repository with local history"
            )
        read_manifest(root)
        remove_discard(root / DISCARDED)
        if (root / ".gitignore").is_symlink():
            raise CandidateError("Unsafe ledger ignore file")
        check_pending_work(root)
        before, files = checkpoint(root), inventory(root)
        with (
            tempfile.TemporaryDirectory(prefix="agentexpense-format3-") as folder,
            tempfile.TemporaryDirectory(
                prefix=".activate-format3-", dir=root / "drafts"
            ) as prepared,
        ):
            work, stage = Path(folder), Path(prepared) / ACTIVATION
            projected, counts, _, _ = rehearse(root, work)
            stage.mkdir(mode=0o700)
            if (work / REVIEW_OBJECTS).is_dir():
                shutil.copytree(
                    work / REVIEW_OBJECTS, stage / Path(REVIEW_OBJECTS).name
                )
            freeze_recovery(root, stage)
            shutil.copyfile(work / SQLITE_DATABASE, stage / SQLITE_DATABASE)
            (stage / SQLITE_DATABASE).chmod(0o600)
            (stage / "pending").write_text("activation\n")
            sync_tree(stage)
            if checkpoint(root) != before or inventory(root) != files:
                raise CandidateError("Ledger changed during activation preparation")
            stage.rename(private)
            try:
                sync(root)
                fault("prepared")
                install_ignores(root)
                fault("ignores")
                (private / SQLITE_DATABASE).rename(root / SQLITE_DATABASE)
                sync(root)
                sync(private)
                fault("database")
                store = connect(root, maintenance=True)
                generation = Path(store.publish(private / "exports"))
                if (generation / JOURNAL).read_bytes() != (
                    work / "projection" / JOURNAL
                ).read_bytes():
                    raise CandidateError(
                        "Published journal differs from the verified candidate"
                    )
                del store
                fault("exports")
                marker = dict(
                    format=3, id=read_manifest(root, check_format=False)["id"]
                )
                atomic_write(root / "ledger.json", (json.dumps(marker) + "\n").encode())
                fault("marker")
                smoke(root)
                fault("smoke")
                pending.unlink()
                sync(private)
            except BaseException as error:
                restore_pre_switch(root)
                if isinstance(error, ValueError) and not isinstance(
                    error, CandidateError
                ):
                    raise CandidateError(
                        "Format 3 verification failed and the checkpoint was restored"
                    ) from error
                raise
            fault("complete")
    print(
        f"PASS · Format 3 activated with {projected} byte-identical documents and {counts['entries']} entries"
    )
