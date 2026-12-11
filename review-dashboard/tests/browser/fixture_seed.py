"""Audited, rollback-safe seeding for the disposable browser host only."""

import base64
import os
from pathlib import Path
import secrets

from audit import append, audit_path, stamp
from audit_changes import document_change
from currency_settings import SettingsRecords
from ledger_lock import ledger_lock, LOCK_FD_ENV
from save_timing import make_commit
from store import dump
from transactions import Transaction, clean, refresh


def save_fixture_settings(
    settings, get_changes, result, description, *, files=None, events=()
):
    """Declare documents, evidence bytes and audit events before any fixture write."""
    root = settings.ledger
    assert root.resolve().is_relative_to(Path("/tmp").resolve())
    files = files or {}
    assert all(path.is_relative_to(root / "Bills") for path in files)
    records = SettingsRecords(root)
    with ledger_lock(root) as fd:
        if not clean(root):
            raise ValueError("Finish the previous fixture changes before seeding")
        documents = get_changes()
        draft = dict(id=secrets.token_hex(16))
        records.put(draft)
        transaction = Transaction(settings, records, draft)
        audit_time = stamp()
        logs = [audit_path(root, row) for row in [*events, {"time": audit_time}]]
        journal = transaction.snapshot(
            [*documents, *files, *logs, root / "expense_ledger.ledger"],
            inline_paths=(*documents, *files),
        )
        try:
            for path, value in documents.items():
                dump(path, value)
            for path, content in files.items():
                if content is None:
                    path.unlink(missing_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content)
            journal["result"] = result
            transaction.save_journal(journal)
            message = f"{description}\n\n{transaction.marker}"
            line = document_change(root, documents, journal, message, audit_time)
            line.update(actor="agent", note="Offline browser fixture")
            for path, content in files.items():
                rel = str(path.relative_to(root))
                prior = journal["files"][rel]
                old = base64.b64decode(prior["bytes"]) if prior else None
                if old != content:
                    line["paths"].append(
                        dict(
                            path=rel,
                            status="removed"
                            if content is None
                            else "added"
                            if prior is None
                            else "modified",
                        )
                    )
            for event in events:
                append(root, event)
            append(root, line)
            run = make_commit(
                settings.application,
                {
                    **os.environ,
                    "LEDGER_DIR": str(root),
                    LOCK_FD_ENV: str(fd),
                    "EXPENSES_COMMIT_MESSAGE": message,
                },
                fd,
            )
            if run.returncode:
                raise RuntimeError(
                    "Fixture seed failed verification: "
                    + (run.stdout + run.stderr)[-4000:]
                )
            result["commit_id"] = run.stdout.strip()
            draft["committed_result"] = result
            records.put(draft)
            transaction.finish_commit(run)
        except BaseException:
            transaction.rollback(journal)
            raise
    return refresh(settings, result)


def save_fixture_format3(
    settings, get_changes, result, description, *, files=None, events=()
):
    """Format 3: the same declared documents, evidence and audit rows as one raw plan, applied by the
    store's checked writer (`replay_plan`, as format3_replay does) under the session lock."""
    import hashlib
    import json
    from shutil import rmtree

    from audit import event
    from audit_changes import _document_versions, entry_changes, rule_changes
    from data_refresh import get
    from ledger_writer import LedgerWriter, revision

    root = settings.ledger
    assert root.resolve().is_relative_to(Path("/tmp").resolve())
    files = files or {}
    assert all(path.is_relative_to(root / "Bills") for path in files)
    staging = root / "drafts/fixture-seed" / secrets.token_hex(8)
    try:
        with LedgerWriter(root).session() as session:
            versions, before = session.snapshot()
            documents = {
                rel: value
                for path, value in get_changes().items()
                if before.get(rel := path.relative_to(root).as_posix()) != value
            }
            time = stamp()
            entries, rules, paths = _document_versions(
                (
                    rel,
                    json.dumps(before[rel]) if rel in before else None,
                    json.dumps(value),
                )
                for rel, value in documents.items()
            )
            evidence = []
            for index, (path, content) in enumerate(files.items()):
                rel = path.relative_to(root).as_posix()
                if content is None:
                    evidence.append(dict(action="remove", path=rel))
                    paths.append(dict(path=rel, status="removed"))
                    continue
                upload = staging / str(index)
                upload.parent.mkdir(parents=True, exist_ok=True)
                upload.write_bytes(content)
                evidence.append(
                    dict(
                        action="copy",
                        upload=upload.relative_to(root).as_posix(),
                        target=rel,
                    )
                )
                paths.append(dict(path=rel, status="added"))
            rows = list(events)
            if paths:
                rows.append(
                    event(
                        "change",
                        actor="agent",
                        message=description,
                        change_id=None,
                        commit=None,
                        entries=entry_changes(entries),
                        rules=rule_changes(rules),
                        paths=paths,
                        note="Offline browser fixture",
                    )
                    | {"time": time}
                )
            plan = dict(
                versions={"ledger": versions["ledger"]},
                documents=documents,
                text_files={},
                audit=rows,
                message=description,
                evidence=evidence,
                receipt=dict(
                    operation_id=secrets.token_hex(16),
                    request_hash=hashlib.sha256(secrets.token_bytes(16)).hexdigest(),
                    result=result,
                ),
                actor="agent",
                time=time,
            )
            session.store.replay_plan(json.dumps(plan, ensure_ascii=False))
            current = revision(root, True)
    finally:
        rmtree(staging, ignore_errors=True)
    result["commit_id"] = current
    if job := get(root):
        job.request(current)
    return result
