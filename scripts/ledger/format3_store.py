"""Shared host callbacks and selection of the activated SQLite adapter."""

from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from functools import lru_cache
import fcntl
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import shutil
import stat
import threading

from ledger_manifest import ACTIVATION, SQLITE_DATABASE, read_manifest, sqlite_identity
from ledger_lock import acquire_flock, LedgerLockTimeout
from ledger_writer import evidence_progress
from project_paths import APPLICATION_ROOT


GENERATION = re.compile(r"[0-9a-f-]{36}-[0-9]{20}")
PROJECTION_COMPLETE_MARKER = ".projection-complete"
NO_EVIDENCE_MARKER = ".no-evidence"
_VERIFIED_PROJECTIONS_LOCK = threading.Lock()
_VERIFIED_PROJECTIONS: OrderedDict[Path, tuple[int, int, int, int, int]] = OrderedDict()
_VERIFIED_PROJECTIONS_MAX = 64


def _safe_projection_file(generation_resolved: Path, rel: str) -> Path | None:
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
        return None
    parts = rel.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    candidate = generation_resolved.joinpath(*parts)
    return candidate


def _projection_complete(generation: Path, *, use_cache: bool = False) -> bool:
    """True only when a published projection directory matches its full completion manifest."""
    if not generation.is_dir() or generation.is_symlink():
        return False
    marker = generation / PROJECTION_COMPLETE_MARKER
    try:
        marker_info = marker.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(marker_info.st_mode) or marker_info.st_size == 0:
        return False
    marker_sig = (
        marker_info.st_dev,
        marker_info.st_ino,
        marker_info.st_size,
        marker_info.st_mtime_ns,
        marker_info.st_ctime_ns,
    )
    gen_resolved = generation.resolve()
    if use_cache:
        with _VERIFIED_PROJECTIONS_LOCK:
            if _VERIFIED_PROJECTIONS.get(gen_resolved) == marker_sig:
                _VERIFIED_PROJECTIONS.move_to_end(gen_resolved)
                return True
    table_file = generation / "ledger-format3.json"
    journal_file = generation / "expense_ledger.ledger"
    try:
        for required in (table_file, journal_file):
            info = required.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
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
    total_bytes = meta.get("total_bytes")
    files = meta.get("files")
    if (
        not isinstance(file_count, int)
        or isinstance(file_count, bool)
        or file_count <= 0
        or not isinstance(total_bytes, int)
        or isinstance(total_bytes, bool)
        or total_bytes < 0
        or not isinstance(files, list)
        or len(files) != file_count
    ):
        return False
    sum_bytes = 0
    has_manifest = has_table = has_journal = False
    for entry in files:
        if not isinstance(entry, list) or len(entry) != 2:
            return False
        rel, expected_size = entry
        if (
            not isinstance(expected_size, int)
            or isinstance(expected_size, bool)
            or expected_size < 0
        ):
            return False
        target = _safe_projection_file(gen_resolved, rel)
        if target is None:
            return False
        try:
            info = target.lstat()
        except OSError:
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_size != expected_size:
            return False
        sum_bytes += expected_size
        if rel == "ledger.json":
            has_manifest = True
        elif rel == "ledger-format3.json":
            has_table = True
        elif rel == "expense_ledger.ledger":
            has_journal = True
    if sum_bytes != total_bytes or not (has_manifest and has_table and has_journal):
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
    with _VERIFIED_PROJECTIONS_LOCK:
        _VERIFIED_PROJECTIONS[gen_resolved] = marker_sig
        _VERIFIED_PROJECTIONS.move_to_end(gen_resolved)
        while len(_VERIFIED_PROJECTIONS) > _VERIFIED_PROJECTIONS_MAX:
            _VERIFIED_PROJECTIONS.popitem(last=False)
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
            if not _projection_complete(generation, use_cache=True):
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
