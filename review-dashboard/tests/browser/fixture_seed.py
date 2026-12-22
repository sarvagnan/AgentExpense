"""Audited, rollback-safe seeding for the disposable browser host only."""

import hashlib
import json
from pathlib import Path
import secrets
from shutil import rmtree

from audit import event, stamp
from audit_changes import _document_versions, entry_changes, rule_changes
from data_refresh import get
from ledger_writer import LedgerWriter, revision


def save_fixture(settings, get_changes, result, description, *, files=None, events=()):
    """Save the declared documents, evidence and audit rows as one raw plan, applied by the store's
    checked writer (`replay_plan`) under the session lock."""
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
