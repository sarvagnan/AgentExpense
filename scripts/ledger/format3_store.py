"""Shared host callbacks and selection of the activated SQLite adapter."""

from contextlib import ExitStack, contextmanager
from functools import lru_cache
import fcntl
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import shutil

from ledger_manifest import ACTIVATION, SQLITE_DATABASE, read_manifest, sqlite_identity
from ledger_lock import acquire_flock, LedgerLockTimeout
from ledger_writer import evidence_progress
from project_paths import APPLICATION_ROOT


GENERATION = re.compile(r"[0-9a-f-]{36}-[0-9]{20}")
PROJECTION_COMPLETE_MARKER = ".projection-complete"
NO_EVIDENCE_MARKER = ".no-evidence"


def _projection_complete(generation: Path) -> bool:
    """True only when a published projection directory has a valid completion marker."""
    if not generation.is_dir() or generation.is_symlink():
        return False
    marker = generation / PROJECTION_COMPLETE_MARKER
    table_file = generation / "ledger-format3.json"
    journal_file = generation / "expense_ledger.ledger"
    try:
        for required in (marker, table_file, journal_file):
            if (
                required.is_symlink()
                or not required.is_file()
                or required.stat().st_size == 0
            ):
                return False
        meta = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(meta, dict) or meta.get("format") != 3:
        return False
    mode = meta.get("mode")
    if mode not in ("full", "no-evidence"):
        return False
    if (mode == "no-evidence") != (generation / NO_EVIDENCE_MARKER).is_file():
        return False
    file_count = meta.get("file_count")
    if (
        not isinstance(file_count, int)
        or isinstance(file_count, bool)
        or file_count <= 0
    ):
        return False
    expected_table = meta.get("ledger_format3_sha256")
    expected_journal = meta.get("journal_sha256")
    if not isinstance(expected_table, str) or not isinstance(expected_journal, str):
        return False
    try:
        if Compatibility.file_sha256(table_file) != expected_table:
            return False
        if Compatibility.file_sha256(journal_file) != expected_journal:
            return False
    except OSError:
        return False
    return True


class Compatibility:
    write_progress = staticmethod(evidence_progress)

    @staticmethod
    def forecast(rule):
        from generate_ledger import forecast_templates, period

        return [
            (period(t["schedule"]), t["postings"]) for t in forecast_templates(rule)
        ]

    @staticmethod
    def audit_line(row):
        from audit import line_bytes, validate_event

        validate_event(audit_validator(), row)
        return line_bytes(row)

    @staticmethod
    def file_sha256(path):
        with path.open("rb") as stream:
            return file_digest(stream, "sha256").hexdigest()

    @staticmethod
    def render(projection):
        from generate_ledger import render
        from store import load_parsed

        return render(load_parsed(projection, readonly=True)[0], projection).encode()


@lru_cache(maxsize=1)
def audit_validator():
    from audit import Draft202012Validator, FORMATS, SCHEMA
    from store import read_json

    return Draft202012Validator(read_json(SCHEMA), format_checker=FORMATS)


def connect(root, *, maintenance=False, callbacks=None):
    root = Path(root)
    preparing = (
        maintenance
        and (root / ACTIVATION / "pending").is_file()
        and read_manifest(root, check_format=False)["format"] == 2
    )
    if not preparing and sqlite_identity(root, maintenance=maintenance) is None:
        raise ValueError("Expected an activated SQLite ledger")
    try:
        from agentexpense_core import SqliteCandidate
    except ImportError as exc:
        raise ValueError("Format 3 needs the native store. Run make core.") from exc
    return SqliteCandidate(
        root / SQLITE_DATABASE, root, APPLICATION_ROOT, callbacks or Compatibility()
    )


def revision(root, *, maintenance=False):
    if state := sqlite_identity(root, maintenance=maintenance):
        return f"{state[1]}-{state[2]:020}"


@contextmanager
def export_lock(root):
    with (root / ACTIVATION / "export.lock").open("a+b") as lease:
        acquire_flock(lease.fileno(), fcntl.LOCK_EX)
        yield


def generations(output):
    return (
        path
        for path in output.iterdir()
        if GENERATION.fullmatch(path.name) and path.is_dir() and not path.is_symlink()
    )


@contextmanager
def generation_lock(path, operation):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        acquire_flock(
            fd, operation & ~fcntl.LOCK_NB, blocking=not operation & fcntl.LOCK_NB
        )
        yield
    finally:
        os.close(fd)


def require_idle_exports(output):
    """Call under the publisher lock so no new readers can pin a generation."""
    if output.is_dir():
        for generation in generations(output):
            try:
                with generation_lock(generation, fcntl.LOCK_EX | fcntl.LOCK_NB):
                    pass
            except BlockingIOError:
                raise ValueError(
                    "An export is in use. Retry after its reader finishes."
                ) from None


def prune_exports(output, current):
    for old in generations(output):
        if old.name == current:
            continue
        try:
            with generation_lock(old, fcntl.LOCK_EX | fcntl.LOCK_NB):
                shutil.rmtree(old)
        except BlockingIOError:
            continue


@contextmanager
def pinned_export(root, requested=None, *, maintenance=False):
    """Keep the immutable projection available until its reader is finished."""
    root = Path(root)
    output = root / ACTIVATION / "exports"
    # Fail before opening the publication lock on an inactive or fenced ledger.
    if not revision(root, maintenance=maintenance):
        raise ValueError("Expected an activated SQLite ledger")
    if requested is not None and not GENERATION.fullmatch(requested):
        raise ValueError("invalid_revision")
    with ExitStack() as reader:
        with export_lock(root):
            current = revision(root, maintenance=maintenance)
            if not current:
                raise ValueError("Expected an activated SQLite ledger")
            generation = output / (requested or current)
            if not _projection_complete(generation):
                if requested is not None and requested != current:
                    raise ValueError("revision_unavailable")
                generation = Path(
                    connect(root, maintenance=maintenance).publish(output)
                )
                if requested is not None and generation.name != requested:
                    raise ValueError("revision_unavailable")
                current = generation.name
            reader.enter_context(generation_lock(generation, fcntl.LOCK_SH))
            if (output / current).is_dir():
                prune_exports(output, current)
        try:
            yield generation
        finally:
            reader.close()
            try:
                with export_lock(root):
                    if not (output.parent / "pending").exists():
                        current = revision(root)
                        if (
                            current
                            and current != generation.name
                            and (output / current).is_dir()
                        ):
                            prune_exports(output, current)
            except (FileNotFoundError, LedgerLockTimeout):
                pass  # Switch-back removed the tree, or a later publisher can prune it.
