"""Build a SQLite ledger from readable fixture files: JSON documents, evidence and text.

Fixture ledgers stay as files people can read and edit. `build` turns a copy of one into
a real ledger in place: an empty store, then one checked save with everything in the files.
No converter and no repository takes part. For tests and tools only."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import secrets
import shutil
import sys
import uuid

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path[:0] = [
    path for path in (str(SCRIPTS), str(SCRIPTS / "ledger")) if path not in sys.path
]
from audit import _older_audit_view, line_bytes, stamp, validate_event
from format3_activation import atomic_write
from format3_store import Compatibility, audit_validator, connect, role
from ledger_lock import ledger_lock
from ledger_manifest import ACTIVATION, SQLITE_DATABASE

MANIFEST = "ledger.json"
ROWS = ("data/forecast.json", "data/card-statements.json")
OUTSIDE = (".jj", ".git", ACTIVATION, "drafts")


class Callbacks(Compatibility):
    """The app's callbacks, except that fixture audit lines may use older forms."""

    @staticmethod
    def audit_line(row):
        validate_event(audit_validator(), _older_audit_view(deepcopy(row)))
        return line_bytes(row)


def ledger_files(root):
    """The files a SQLite ledger could hold, by ledger-relative path."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
        and path.relative_to(root).parts[0] not in OUTSIDE
        and path.name not in (".lock", "expense_ledger.ledger")
        and not path.name.startswith(SQLITE_DATABASE)
    }


def plan(root, before, after, message):
    """One raw writer plan for the files changed between two `ledger_files`, or None."""
    documents, text_files, rows, evidence, added, removed = {}, {}, [], [], {}, {}
    for path in sorted(before.keys() | after.keys()):
        old, new = before.get(path), after.get(path)
        if old == new:
            continue
        match role(path):
            case "evidence" if old is not None and new is not None:
                raise AssertionError(f"Filed evidence never changes in place: {path}")
            case "evidence":
                (added if new is not None else removed)[path] = (
                    new if new is not None else old
                )
            case "audit":
                if new is None or not new.startswith(old or b""):
                    raise AssertionError(f"The audit log may only grow: {path}")
                rows.extend(
                    json.loads(line) for line in new[len(old or b"") :].splitlines()
                )
            case "text" if new is not None:
                text_files[path] = new.decode()
            case "document" if new is not None:
                documents[path] = json.loads(new)
            case None:
                pass  # Readers, checks and notes stay working files.
            case _:
                raise AssertionError(f"The store has no plan for removing {path}")
    moved = {content: path for path, content in removed.items()}
    staging = root / "drafts" / f"seed-{secrets.token_hex(8)}"
    for position, (path, content) in enumerate(sorted(added.items())):
        if source := moved.pop(content, None):
            evidence.append(dict(action="move", source=source, target=path))
            continue
        upload = staging / f"{position:04}"
        upload.parent.mkdir(parents=True, exist_ok=True)
        upload.write_bytes(content)
        evidence.append(
            dict(action="copy", upload=upload.relative_to(root).as_posix(), target=path)
        )
    evidence.extend(dict(action="remove", path=path) for path in moved.values())
    # Evidence files are live: put the root back as it was, so the writer performs these
    # copies, moves and removals itself.
    for path in added:
        (root / path).unlink()
    for path, content in removed.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(content)
    if not (documents or text_files or rows or evidence):
        return None
    return dict(
        documents=documents,
        text_files=text_files,
        audit=rows,
        message=message,
        evidence=evidence,
        receipt=dict(
            operation_id=secrets.token_hex(16),
            request_hash=sha256(message.encode()).hexdigest(),
            result={},
        ),
        actor="user",
        time=rows[0]["time"] if rows else stamp(),
    )


def save(root, before, after, message):
    """Save the files changed between two `ledger_files` as one change of the store."""
    with ledger_lock(root):
        try:
            if change := plan(root, before, after, message):
                store = connect(root, maintenance=True, callbacks=Callbacks())
                change["versions"] = {"ledger": store.snapshot()[0]["ledger"]}
                store.replay_plan(
                    json.dumps(change, ensure_ascii=False, allow_nan=False)
                )
        finally:
            for folder in (root / "drafts").glob("seed-*"):
                shutil.rmtree(folder)


def build(root, message="Fixture ledger", *, keep=False):
    """Make the readable ledger files at `root` a SQLite ledger, in place.

    Change 1 is the empty ledger and change 2 holds everything in the files. The files the
    store now holds are removed, as in a real ledger, unless `keep`."""
    from agentexpense_core import format3_create

    root = Path(root).resolve()
    if (root / SQLITE_DATABASE).exists():
        raise ValueError(f"Already a SQLite ledger: {root}")
    files = ledger_files(root)
    manifest = json.loads(files[MANIFEST])
    empty: dict = {path: [] for path in files if path.startswith("data/expenses/")}
    empty |= {path: [] for path in ROWS}
    # The plan declares the accounts, so an invalid fixture fails in the writer's checks.
    empty["data/accounts.json"] = {"commodities": [], "accounts": {}}
    empty[MANIFEST] = {
        key: manifest[key] for key in ("format", "id", "name", "defaultCurrency")
    } | {"extensions": {}}
    (root / ACTIVATION).mkdir(mode=0o700)
    format3_create(
        root / SQLITE_DATABASE, empty, str(uuid.uuid4()), stamp(), "Empty ledger"
    )
    marker = dict(format=3, id=manifest["id"])
    atomic_write(root / MANIFEST, (json.dumps(marker) + "\n").encode())
    save(root, {}, files | {MANIFEST: json.dumps(manifest).encode()}, message)
    if not keep:
        for path in files.keys() - {MANIFEST}:
            if role(path) not in ("evidence", None):
                (root / path).unlink()
    (root / "expense_ledger.ledger").unlink(missing_ok=True)


if __name__ == "__main__":
    build(sys.argv[1])
