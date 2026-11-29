"""Explicit, recoverable activation of a verified Format 3 database."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import shutil
import tempfile

from format3_candidate import CandidateError, inventory, rehearse
from format3_history import checkpoint
from format3_store import connect
from ledger_lock import ledger_lock
from ledger_manifest import ACTIVATION, REVIEW_OBJECTS, SQLITE_DATABASE, read_manifest, sqlite_identity
from second_check import JOURNAL, find_hledger, run_hledger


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
    temporary = path.with_name('.' + path.name + '.format3-tmp')
    temporary.unlink(missing_ok=True)
    with temporary.open('xb') as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    sync(path.parent)


@contextmanager
def quiesced(root):
    """Exclude the FIFO worker and legacy terminal writers for the switch."""
    drafts = root / 'drafts'
    if drafts.is_symlink():
        raise CandidateError('Unsafe drafts directory')
    drafts.mkdir(exist_ok=True)
    with (drafts / '.worker.lock').open('a+b') as lease:
        try:
            fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CandidateError('Stop the dashboard server before changing the ledger format') from None
        with ledger_lock(root, blocking=False):
            yield


def check_pending_work(root):
    drafts = root / 'drafts'
    if any(path.name in ('transaction.json', 'audit-transaction.json', 'applying.json')
           for path in drafts.rglob('*.json')):
        raise CandidateError('Recover unfinished format 2 transactions before activation')


def restore_pre_switch(root, fault=lambda _step: None):
    """The switch has touched only the marker, database and private outputs."""
    private = root / ACTIVATION
    recovery = private / 'recovery'
    marker = (recovery / 'ledger.json').read_bytes()
    if (root / 'ledger.json').read_bytes() != marker:
        atomic_write(root / 'ledger.json', marker)
    fault('rollback_marker')
    for suffix in ('-wal', '-shm', ''):
        (root / (SQLITE_DATABASE + suffix)).unlink(missing_ok=True)
    (root / '.ledger.json.format3-tmp').unlink(missing_ok=True)
    sync(root)
    fault('rollback_database')
    with tempfile.TemporaryDirectory(prefix='discard-format3-', dir=root / 'drafts') as folder:
        private.rename(Path(folder) / ACTIVATION)
        sync(root)


def smoke(root):
    sqlite_identity(root, maintenance=True)
    try:
        store = connect(root, maintenance=True)
        store.validate()
        generation = Path(store.publish(root / ACTIVATION / 'exports'))
    except (ValueError, OSError) as exc:
        raise CandidateError('Format 3 store and export verification failed') from exc
    hledger = find_hledger()
    if not hledger or not run_hledger(hledger, generation / JOURNAL)[0]:
        raise CandidateError('Post-switch hledger check failed')
    return generation


def activate(root, *, resume=False, rollback=False, fault=lambda _step: None):
    root = root.resolve()
    private = root / ACTIVATION
    pending = private / 'pending'
    if (resume or rollback) and not pending.is_file():
        raise CandidateError('No interrupted activation to recover')
    with quiesced(root):
        if private.is_symlink():
            raise CandidateError('Unsafe SQLite activation directory')
        if pending.is_file():
            if pending.read_text() != 'activation\n':
                raise CandidateError('Resume the interrupted SQLite snapshot restore')
            if not (resume or rollback):
                raise CandidateError('Incomplete activation. Use --to 3 --resume or --to 3 --rollback.')
            restore_pre_switch(root, fault)
            if rollback:
                print('PASS · Format 2 activation checkpoint restored')
                return
        elif resume or rollback:
            raise CandidateError('No interrupted activation to recover')
        if sqlite_identity(root):
            smoke(root)
            print('PASS · Ledger already uses format 3')
            return
        if private.exists():
            raise CandidateError('SQLite activation directory already exists')
        if (root / '.git').is_file():
            raise CandidateError('Activate from a standalone ledger repository with local history')
        read_manifest(root)
        check_pending_work(root)
        before, files = checkpoint(root), inventory(root)
        with tempfile.TemporaryDirectory(prefix='agentexpense-format3-') as folder, \
                tempfile.TemporaryDirectory(prefix='.activate-format3-', dir=root / 'drafts') as prepared:
            work, stage = Path(folder), Path(prepared) / ACTIVATION
            projected, counts, _, _ = rehearse(root, work)
            stage.mkdir(mode=0o700)
            # Keep an independent private copy, including repository history and ledger-owned files.
            def ignore(path, names):
                return set(names) & {'drafts', '.lock'} if Path(path) == root else set()
            shutil.copytree(root, stage / 'recovery', symlinks=True, ignore=ignore)
            if (work / REVIEW_OBJECTS).is_dir():
                shutil.copytree(work / REVIEW_OBJECTS, stage / Path(REVIEW_OBJECTS).name)
            shutil.copyfile(work / SQLITE_DATABASE, stage / SQLITE_DATABASE)
            (stage / SQLITE_DATABASE).chmod(0o600)
            (stage / 'pending').write_text('activation\n')
            sync_tree(stage)
            if checkpoint(root) != before or inventory(root) != files:
                raise CandidateError('Ledger changed during activation preparation')
            stage.rename(private)
            try:
                sync(root)
                fault('prepared')
                (private / SQLITE_DATABASE).rename(root / SQLITE_DATABASE)
                sync(root)
                sync(private)
                fault('database')
                store = connect(root, maintenance=True)
                generation = Path(store.publish(private / 'exports'))
                if (generation / JOURNAL).read_bytes() != (work / 'projection' / JOURNAL).read_bytes():
                    raise CandidateError('Published journal differs from the verified candidate')
                del store
                fault('exports')
                marker = dict(format=3, id=read_manifest(root, check_format=False)['id'])
                atomic_write(root / 'ledger.json', (json.dumps(marker) + '\n').encode())
                fault('marker')
                smoke(root)
                fault('smoke')
                pending.unlink()
                sync(private)
            except BaseException as error:
                restore_pre_switch(root)
                if isinstance(error, ValueError) and not isinstance(error, CandidateError):
                    raise CandidateError('Format 3 verification failed and the checkpoint was restored') from error
                raise
            fault('complete')
    print(f'PASS · Format 3 activated with {projected} byte-identical documents and {counts["entries"]} entries')
