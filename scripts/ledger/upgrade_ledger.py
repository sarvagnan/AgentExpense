"""Bring a ledger's SQLite database to this release's schema (migrations/README.md).

Each step in `migrations/` is plain SQL that takes the previous schema to the next. The steps
run on a private copy, whose rows then move into a new database made from this release's
schema file, so constraints and generated columns are checked afresh. The live file is
replaced only when all of that passed."""

import argparse
from contextlib import closing
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile

from format3_snapshot import check_database, quiesced, smoke
from format3_store import (
    Compatibility,
    export_lock,
    generations,
    require_idle_exports,
    sync,
)
from ledger_manifest import (
    ACTIVATION,
    SQLITE_APPLICATION_ID,
    SQLITE_DATABASE,
    SQLITE_SCHEMA_VERSION,
    activated,
    other_schema,
    require_sqlite,
)
from project_paths import APPLICATION_ROOT, ledger_root

SCHEMA = APPLICATION_ROOT / "core/agentexpense-store/src/sqlite/schema.sql"
STEPS = APPLICATION_ROOT / "migrations"


def schema_version(root):
    path = root / SQLITE_DATABASE
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA application_id").fetchone() != (SQLITE_APPLICATION_ID,):
            raise ValueError("Expected a ledger database")
        return db.execute("PRAGMA user_version").fetchone()[0]


def pending_steps(version, folder):
    """The SQL files from `version` to this release's schema, in order."""
    found = {}
    for path in sorted(folder.glob("*.sql")):
        if not (name := re.fullmatch(r"(\d{4})_\w+\.sql", path.name)):
            raise ValueError(f"{path.name}: name steps NNNN_what_changes.sql")
        if int(name[1]) in found:
            raise ValueError(f"Two steps lead to database schema {int(name[1])}")
        found[int(name[1])] = path
    needed = range(version + 1, SQLITE_SCHEMA_VERSION + 1)
    if missing := [target for target in needed if target not in found]:
        raise ValueError(f"This release has no step to database schema {missing[0]}")
    return [found[target] for target in needed]


def objects(db, kind):
    return dict(
        db.execute(
            "SELECT name,sql FROM sqlite_schema WHERE type=? AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\'",
            (kind,),
        )
    )


def columns(db, table):
    return [
        row[1]
        for row in db.execute(f'PRAGMA table_xinfo("{table}")')
        if not row[6]  # Generated columns are computed again.
    ]


def drop_triggers(db):
    """History is immutable while the app runs; a schema change moves its rows."""
    triggers = objects(db, "trigger")
    for name in triggers:
        db.execute(f'DROP TRIGGER "{name}"')
    return triggers


def rebuild(source, target, schema, version):
    """Move every row of the database `source` into a new database made from `schema`."""
    target.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(target, autocommit=True)) as db:
        db.executescript(schema)
        triggers = drop_triggers(db)
        db.execute("ATTACH ? AS old", (str(source),))
        db.execute("BEGIN IMMEDIATE")
        tables = objects(db, "table")
        with closing(sqlite3.connect(source)) as old:
            moved = {table: columns(old, table) for table in objects(old, "table")}
        for table, names in moved.items():
            lost = set(names) - set(columns(db, table)) if table in tables else {"*"}
            if lost:
                raise ValueError(
                    f"The new schema has no place for {table}.{min(lost)}; a step must remove or rename it"
                )
            into = ",".join(f'"{name}"' for name in names)
            values = ",".join(
                str(version)
                if (table, name) == ("ledger_state", "schema_version")
                else f'"{name}"'
                for name in names
            )
            db.execute(
                f'INSERT INTO main."{table}"({into}) SELECT {values} FROM old."{table}" ORDER BY rowid'
            )
        for sql in triggers.values():
            db.execute(sql)
        db.execute("COMMIT")
        db.execute("DETACH old")
        if db.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
            raise ValueError("Could not open the new database in WAL mode")


def change_schema(root, steps):
    from agentexpense_core import SqliteCandidate

    live = root / SQLITE_DATABASE
    with (
        export_lock(root),
        tempfile.TemporaryDirectory(prefix=".schema-", dir=root / ACTIVATION) as work,
    ):
        exports = root / ACTIVATION / "exports"
        require_idle_exports(exports)
        copy, built = Path(work) / "steps.sqlite3", Path(work) / SQLITE_DATABASE
        with closing(sqlite3.connect(live)) as db:
            if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise ValueError("The database is in use; stop the dashboard server")
            with closing(sqlite3.connect(copy)) as private:
                db.backup(private)
        with closing(sqlite3.connect(copy, autocommit=True)) as db:
            db.execute("PRAGMA journal_mode=DELETE")
            drop_triggers(db)
            for step in steps:
                db.executescript(step.read_text(encoding="utf-8"))
        rebuild(copy, built, SCHEMA.read_text(encoding="utf-8"), SQLITE_SCHEMA_VERSION)
        with closing(sqlite3.connect(built)) as db:
            check_database(db)
        store = SqliteCandidate(built, root, APPLICATION_ROOT, Compatibility())
        store.validate()
        del store  # The last connection folds its log into the file.
        sync(built)
        for suffix in ("-wal", "-shm"):
            (root / (SQLITE_DATABASE + suffix)).unlink(missing_ok=True)
        built.replace(live)
        sync(root)
        # An export is named by its revision, which a schema change keeps.
        if exports.is_dir():
            for generation in list(generations(exports)):
                shutil.rmtree(generation)


def upgrade(root, folder=STEPS):
    """Returns the schema the database had before."""
    root = root.resolve()
    if not activated(root):
        require_sqlite(root)
    version = schema_version(root)
    if version > SQLITE_SCHEMA_VERSION:
        raise ValueError(other_schema(version))
    if steps := pending_steps(version, folder):
        with quiesced(root):
            change_schema(root, steps)
    smoke(root)
    return version


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=ledger_root())
    try:
        before = upgrade(parser.parse_args().root)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"FAIL · {exc}\n")
    print(
        f"PASS · The ledger's database is current (schema {SQLITE_SCHEMA_VERSION}"
        + (f", from {before})" if before != SQLITE_SCHEMA_VERSION else ")")
    )


if __name__ == "__main__":
    main()
