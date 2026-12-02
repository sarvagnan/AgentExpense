"""Build and verify an isolated Format 3 migration candidate from a Format 2 ledger."""

from contextlib import closing, contextmanager
from datetime import date
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
from time import perf_counter
from uuid import uuid4

from audit import records, stamp
from check_store import _check, check_card_statements
from compare_outputs import dashboard_outputs, normalize
from format3_documents import (
    ACCOUNTS,
    BUILTIN,
    FUEL,
    PRICES,
    PRICE_OPTIONS,
    RULES,
    STATEMENTS,
    TRASH,
    encode,
    file_identity,
    import_documents,
    import_evidence,
    project_documents,
)
from format3_history import checkpoint, import_audit, import_origins, import_revisions
from generate_ledger import forecast_templates, period, render
from ledger_manifest import (
    SQLITE_APPLICATION_ID as APPLICATION_ID,
    SQLITE_SCHEMA_VERSION as SCHEMA_VERSION,
    module_settings,
    price_source,
)
from second_check import COMMAND, JOURNAL, TIMEOUT, find_hledger
from store import (
    APPLICATION_ROOT,
    entries,
    load_parsed,
    read_json,
    settings_paths,
    store_paths,
)


SCHEMA = APPLICATION_ROOT / "core/agentexpense-store/src/sqlite/schema_v3.sql"
HLEDGER_REPORTS = (
    ("print",),
    ("bal", "--flat"),
    ("bal", "--flat", "-B"),
    ("reg",),
)


class CandidateError(ValueError):
    """A stage name is safe to print even when an underlying tool names private data."""


@contextmanager
def stage(name, timings):
    start = perf_counter()
    try:
        yield
    except Exception as error:
        raise CandidateError(name) from error
    timings[name] = perf_counter() - start


def inventory(root):
    parents = (
        "data",
        "data/expenses",
        "data/additions",
        "data/prices",
        "data/statements",
        "extensions",
        "Bills",
        "data/trash-files",
    )
    if any((root / path).is_symlink() for path in parents):
        raise ValueError("Unsafe source directory")
    paths = set(settings_paths(root)) | set(store_paths(root))
    paths.update(
        root / path
        for path in (FUEL, PRICES, PRICE_OPTIONS)
        if (root / path).exists() or (root / path).is_symlink()
    )
    paths.update((root / "data/additions").glob("*.jsonl"))
    paths.update((root / "data/statements").glob("*.json"))
    for folder in ("Bills", "data/trash-files"):
        base = root / folder
        if not base.exists() and not base.is_symlink():
            continue
        if not base.is_dir() or base.is_symlink():
            raise ValueError("Unsafe evidence directory")
        for path in base.rglob("*"):
            if path.is_symlink() or not path.is_dir():
                paths.add(path)
    result = {}
    for path in sorted(paths):
        if path.is_symlink():
            raise ValueError("Unsafe source file")
        if not path.is_file():
            raise ValueError("Expected a regular source file")
        stat = path.stat()
        result[path.relative_to(root).as_posix()] = (
            stat.st_dev,
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
        )
    return result


def copy_path(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


def create_candidate(path, snapshot, source, files, documents, manifest, head, events):
    path.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA synchronous=FULL")
        if db.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
            raise ValueError("Could not enable SQLite WAL")
        db.executescript(SCHEMA.read_text(encoding="utf-8"))
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("PRAGMA defer_foreign_keys=ON")
            revisions = import_revisions(db, source, head, manifest, events)
            incarnation = str(uuid4())
            db.execute(
                "INSERT INTO changes(number,incarnation,time,actor,kind,message,checkpoint) "
                "VALUES (1,?,?,'application','baseline','Import Format 2 candidate',?)",
                (incarnation, stamp(), head),
            )
            db.execute(
                "INSERT INTO ledger_state VALUES (1,?,?,3,?,1)",
                (manifest["id"], incarnation, SCHEMA_VERSION),
            )
            db.execute(
                "INSERT INTO change_items(change_number,position,object_kind,before,after) VALUES (1,0,?,?,?)",
                (
                    "ledger",
                    encode({"format": 2, "checkpoint": head}),
                    encode({"format": 3}),
                ),
            )
            import_documents(db, snapshot, documents, manifest, files, APPLICATION_ROOT)
            audit_paths = [p for p in files if p.startswith("data/additions/")]
            added = import_audit(db, snapshot, audit_paths, events, encode)
            import_origins(db, source, revisions, added, events)
            import_evidence(db, snapshot, files, documents, events)
            if head:
                from format3_review import materialize

                materialize(db, source, path.parent, head, events)
        if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() != (0, 0, 0):
            raise ValueError("Could not seal the candidate")
    return len(revisions)


def check_database(db):
    if (
        db.execute("PRAGMA application_id").fetchone() != (APPLICATION_ID,)
        or db.execute("PRAGMA user_version").fetchone() != (SCHEMA_VERSION,)
        or db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
        or db.execute("PRAGMA foreign_key_check").fetchone() is not None
    ):
        raise ValueError("SQLite candidate integrity or version check failed")


def table_export(db):
    """Rows and tables are ordered by primary key and name. BLOBs use tagged hexadecimal."""

    def value(column, data):
        if isinstance(data, bytes):
            return {"hex": data.hex()}
        if data is not None and column in ("body", "before", "after", "result"):
            return json.loads(data)
        return data

    result = {"format": 3, "schema_version": SCHEMA_VERSION, "tables": {}}
    for (name,) in db.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*' "
        "AND name != 'backup_pins' ORDER BY name"
    ):
        table = '"' + name.replace('"', '""') + '"'
        pk = sorted(
            (row[5], row[0] + 1)
            for row in db.execute(f"PRAGMA table_xinfo({table})")
            if row[5]
        )
        order = ",".join(str(column) for _, column in pk)
        cursor = db.execute(f"SELECT * FROM {table} ORDER BY {order}")
        names = [column[0] for column in cursor.description]
        result["tables"][name] = [
            {
                column: value(column, data)
                for column, data in zip(names, row, strict=True)
            }
            for row in cursor
        ]
    return result


def counts_and_links(
    db, snapshot, documents, manifest, events, evidence_count, revisions, head
):
    actual = entries({snapshot / path: value for path, value in documents.items()})
    expected = {
        "accounts": len(documents[ACCOUNTS]["accounts"]),
        "entries": len(actual),
        "entry_postings": sum(len(row["postings"]) for row in actual),
        "rules": len(documents[RULES]),
        "rule_postings": sum(len(row["postings"]) for row in documents[RULES]),
        "rule_bills": sum(row["bill"] is not None for row in documents[RULES]),
        "statements": len(documents[STATEMENTS]),
        "card_statement_rows": sum(
            row["rows"] for row in documents[STATEMENTS] if row["kind"] == "card"
        ),
        "balance_statement_rows": sum(
            row["rows"] for row in documents[STATEMENTS] if row["kind"] == "bank"
        ),
        "trash": len(documents.get(TRASH, ())),
        "extensions": len(manifest["extensions"]),
        "audit_events": len(events),
        "evidence_files": evidence_count,
        "legacy_revisions": revisions,
        "changes": 1,
    }
    for table, count in expected.items():
        if db.execute(f"SELECT count(*) FROM {table}").fetchone() != (count,):
            raise ValueError("Indexed row count differs")
    cards = {
        (row["account"], row["end"]): row["id"]
        for row in documents[STATEMENTS]
        if row["kind"] == "card"
    }
    card_members = []
    for row in actual:
        if row["statement"] and (end := row["statement"]["end"]):
            card_members.extend(
                (cards[(p["account"], end)], row["id"])
                for p in row["postings"]
                if (p["account"], end) in cards
            )
    indexed = db.execute(
        "SELECT statement_id,entry_id FROM card_statement_rows ORDER BY statement_id,position"
    ).fetchall()
    if sorted(card_members, key=lambda row: row[0]) != indexed:
        raise ValueError("Indexed card membership differs")
    if db.execute(
        "SELECT uuid,changes.checkpoint FROM ledger_state JOIN changes ON number=change_number"
    ).fetchone() != (manifest["id"], head):
        raise ValueError("Candidate checkpoint differs")
    if (
        db.execute("""
        SELECT 1 FROM object_ids o LEFT JOIN entry_origins e ON o.id=e.entry_id
        WHERE o.kind IN ('entry','trash') AND e.entry_id IS NULL LIMIT 1
    """).fetchone()
        is not None
    ):
        raise ValueError("Missing entry origin")
    expected["entry_origins"] = db.execute(
        "SELECT count(*) FROM entry_origins"
    ).fetchone()[0]
    expected["operation_receipts"] = db.execute(
        "SELECT count(*) FROM operation_receipts"
    ).fetchone()[0]
    expected["unrecorded_revisions"] = db.execute(
        "SELECT count(*) FROM unrecorded_revisions"
    ).fetchone()[0]
    expected["evidence_citations"] = db.execute(
        "SELECT count(*) FROM evidence_citations"
    ).fetchone()[0]
    return expected


def export_candidate(db, snapshot, destination, files):
    expected = {
        path for path in files if not path.startswith(("Bills/", "data/trash-files/"))
    }
    projected = set()
    for path, data in project_documents(db):
        if (
            path not in expected
            or path in projected
            or data != (snapshot / path).read_bytes()
        ):
            raise ValueError("Format 2 projection bytes differ")
        projected.add(path)
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    if projected != expected:
        raise ValueError("Format 2 projection file set differs")
    for path, digest, size in db.execute(
        "SELECT path,sha256,byte_size FROM evidence_files ORDER BY path"
    ):
        copy_path(snapshot / path, destination / path)
        if file_identity(destination / path) != (digest, size):
            raise ValueError("Exported evidence digest differs")
    builtin = db.execute(
        "SELECT raw FROM extension_documents WHERE path=?", (BUILTIN,)
    ).fetchone()
    if builtin and builtin[0] != (APPLICATION_ROOT / BUILTIN[1:]).read_bytes():
        raise ValueError("Built-in extension definition bytes differ")
    return len(projected)


def rust_verify(root, loaded, manifest, expected_membership):
    from agentexpense_core import load_snapshot, save_documents

    load_snapshot(root)
    documents = loaded[0]
    raw = {
        path.relative_to(root).as_posix(): value for path, value in documents.items()
    }
    native = save_documents(root, APPLICATION_ROOT, raw, manifest.get("startDate"))
    result = native.membership(None)
    if result.get("result") != expected_membership:
        raise ValueError("Rust and Format 2 statement validation disagree")

    prices = None
    if module_settings(manifest)["investments"] is not False:
        path = root / PRICES
        prices = path.read_text(encoding="utf-8") if path.is_file() else None
        if (
            native.price_coverage(prices or "", bool(price_source(manifest)))
            is not None
        ):
            raise ValueError("Rust price coverage failed")

    def forecast(index):
        return (
            (period(template["schedule"]), template["postings"])
            for template in forecast_templates(raw[RULES][index])
        )

    history, error = native.strict(
        None, list(raw[ACCOUNTS]["accounts"]), prices, forecast
    )
    if history is None or error is not None:
        raise ValueError("Rust strict journal validation failed")

    def evidence(_documents, root, path):
        paths, error = native.evidence(root, path.relative_to(root).as_posix())
        if error is not None:
            raise ValueError("Rust evidence validation failed")
        return paths

    _check(
        root,
        loaded=loaded,
        emit=lambda *_: None,
        evidence_checker=evidence,
        membership_checker=lambda *_: result["result"],
        price_checker=lambda *_: None,
        strict_checker=lambda *_: None,
    )


def reports(hledger, root):
    return tuple(
        subprocess.check_output(
            [hledger, "--no-conf", "-f", JOURNAL, *args],
            cwd=root,
            stderr=subprocess.PIPE,
            timeout=TIMEOUT,
        )
        for args in HLEDGER_REPORTS
    )


def rehearse(source, workspace):
    """The caller supplies an empty private directory outside the source ledger."""
    source, workspace = source.resolve(), workspace.resolve()
    snapshot, destination = (workspace / name for name in ("source", "projection"))
    db_path = workspace / "ledger.sqlite3"
    timings = {}
    with stage("source snapshot and old renderer", timings):
        if workspace.is_relative_to(source):
            raise ValueError("Candidate must be outside the source")
        if any(workspace.iterdir()):
            raise ValueError("Candidate workspace must be empty")
        hledger = find_hledger()
        if not hledger:
            raise ValueError("hledger is required")
        hledger = str(Path(hledger).resolve())
        head, files = checkpoint(source), inventory(source)
        for path in files:
            copy_path(source / path, snapshot / path)
        loaded = load_parsed(snapshot)
        manifest = read_json(snapshot / "ledger.json")
        documents = {
            p.relative_to(snapshot).as_posix(): v for p, v in loaded[0].items()
        }
        events = records(snapshot)
        membership = check_card_statements(loaded[0], snapshot)
        _check(
            snapshot,
            loaded=loaded,
            emit=lambda *_: None,
            membership_checker=lambda *_: membership,
        )
        old_journal = render(loaded[0], snapshot).encode()
        (snapshot / JOURNAL).write_bytes(old_journal)
    with stage("SQLite import and history", timings):
        revisions = create_candidate(
            db_path, snapshot, source, files, documents, manifest, head, events
        )
    with stage("SQLite integrity, links and byte projection", timings):
        with closing(
            sqlite3.connect(db_path.as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN")
            check_database(db)
            projected = export_candidate(db, snapshot, destination, files)
            from format3_review import export_objects

            export_objects(db, workspace, destination)
            evidence_count = len(files) - projected
            counts = counts_and_links(
                db,
                snapshot,
                documents,
                manifest,
                events,
                evidence_count,
                revisions,
                head,
            )
            with (workspace / "tables.json").open("w", encoding="utf-8") as output:
                json.dump(
                    table_export(db),
                    output,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                )
                output.write("\n")
    with stage("Rust verification and whole journal", timings):
        candidate = load_parsed(destination)
        rust_verify(destination, candidate, manifest, membership)
        new_journal = render(candidate[0], destination).encode()
        if old_journal != new_journal:
            raise ValueError("Whole journal bytes differ")
        (destination / JOURNAL).write_bytes(new_journal)
    with stage("hledger strict check and report bytes", timings):
        subprocess.run(
            [hledger, "--no-conf", "-f", JOURNAL, *COMMAND],
            cwd=destination,
            capture_output=True,
            check=True,
            timeout=TIMEOUT,
        )
        if reports(hledger, snapshot) != reports(hledger, destination):
            raise ValueError("hledger report bytes differ")
    with stage("dashboard projection", timings):
        environment = {
            "DASHBOARD_TODAY": os.environ.get("DASHBOARD_TODAY")
            or date.today().isoformat()
        }
        old = dashboard_outputs(
            snapshot, workspace / "old-dashboard", environment=environment
        )
        new = dashboard_outputs(
            destination, workspace / "new-dashboard", environment=environment
        )
        if not old or normalize(old, ()) != normalize(new, ()):
            raise ValueError("Dashboard projection differs")
        counts["dashboard_documents"] = len(old)
    with stage("source stability", timings):
        if checkpoint(source) != head or inventory(source) != files:
            raise ValueError("Source changed during rehearsal")
    return projected, counts, db_path.stat().st_size, timings


def dry_run(source, *, private_rehearsal=False):
    with tempfile.TemporaryDirectory(prefix="agentexpense-format3-") as folder:
        projected, counts, size, timings = rehearse(source, Path(folder))
    print(
        f"PASS · {projected} Format 2 documents, whole journal and 4 hledger reports byte-identical"
    )
    print("PASS · Dashboard JSON matches with a fixed date, ignoring meta.generatedAt")
    print(
        "PASS · SQLite integrity, membership, evidence, history, Rust verification and hledger strict check"
    )
    print(
        " · ".join(
            f"{value} {name.replace('_', ' ')}" for name, value in counts.items()
        )
    )
    if private_rehearsal:
        print(
            f"{size} database bytes · "
            + " · ".join(f"{name} {seconds:.3f} s" for name, seconds in timings.items())
        )
