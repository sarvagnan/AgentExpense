"""Guard source-checkout data. Fixture applications remain disposable."""

from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
from unittest.mock import patch

DATABASE = "ledger/ledger.sqlite3"


def forbid_application_store(application):
    """A test cannot open the checked writer on the application ledger."""
    from agentexpense_core import SqliteCandidate

    protected = (application / DATABASE).resolve()

    def connect(path, *args, **kwargs):
        if Path(path).resolve() == protected:
            raise AssertionError(f"Test tried to open protected {DATABASE}")
        return SqliteCandidate(path, *args, **kwargs)

    return patch("agentexpense_core.SqliteCandidate", new=connect)


def database_snapshot(path):
    stat = path.stat()
    identity = (stat.st_dev, stat.st_ino)
    revision = None
    uri = path.absolute().as_uri() + "?mode=ro"
    wal = path.with_name(path.name + "-wal")
    if not wal.exists() or not wal.stat().st_size:
        # Without this, even a read-only connection creates the WAL files.
        uri += "&immutable=1"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as db:
            # Pin the revision and bytes to one SQLite snapshot, even with pending WAL pages.
            db.execute("BEGIN")
            content = db.serialize()
            if db.execute("PRAGMA application_id").fetchone()[0] == 0x41455833:
                revision = db.execute(
                    """SELECT state.uuid, state.incarnation, state.change_number
                       FROM ledger_state AS state JOIN changes AS change
                       ON change.number = state.change_number
                       AND change.incarnation = state.incarnation"""
                ).fetchone()
    except sqlite3.DatabaseError:
        content = path.read_bytes()
    return identity, hashlib.sha256(content).hexdigest(), revision


def snapshot(application):
    result = {}

    def visit(path):
        if path.is_symlink():
            result[str(path.relative_to(application))] = "link:" + str(path.readlink())
        elif path.is_dir():
            for child in sorted(path.iterdir()):
                visit(child)
        elif path.is_file():
            result[str(path.relative_to(application))] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()

    for folder in (
        "review-dashboard/app/data",
        "review-dashboard/public/data",
        "review-dashboard/dist",
        "ledger/data/expenses",
    ):
        visit(application / folder)
    path = application / DATABASE
    if path.is_symlink():
        visit(path)
    elif path.is_file():
        try:
            result[DATABASE] = database_snapshot(path)
        except FileNotFoundError:
            pass  # A concurrent removal is compared as a missing file.
    return result


def assert_unchanged(before, application):
    after = snapshot(application)
    prior, current = before.get(DATABASE), after.get(DATABASE)
    if isinstance(prior, tuple) and isinstance(current, tuple):
        old_file, _, old_revision = prior
        new_file, _, new_revision = current
        # A running server can commit to the same database while these tests run.
        if (
            old_file == new_file
            and old_revision
            and new_revision
            and old_revision[:2] == new_revision[:2]
            and old_revision[2] < new_revision[2]
        ):
            after[DATABASE] = prior
    changed = sorted(
        name
        for name in before.keys() | after.keys()
        if before.get(name) != after.get(name)
    )
    if changed:
        raise AssertionError(
            "Test changed protected application/ledger files:\n" + "\n".join(changed)
        )
