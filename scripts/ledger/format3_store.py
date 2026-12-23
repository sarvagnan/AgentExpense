"""Shared host callbacks, file writes and the connection to a ledger's SQLite store."""

from collections import OrderedDict
from contextlib import ExitStack, contextmanager, suppress
from functools import lru_cache
import fcntl
from hashlib import file_digest
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import threading

from ledger_manifest import ACTIVATION, SQLITE_DATABASE, sqlite_identity
from ledger_lock import acquire_flock, LedgerLockTimeout
from ledger_writer import evidence_progress
from project_paths import APPLICATION_ROOT


GENERATION = re.compile(r"[0-9a-f-]{36}-[0-9]{20}")
PROJECTION_COMPLETE_MARKER = ".projection-complete"
NO_EVIDENCE_MARKER = ".no-evidence"


def sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_tree(path):
    for current, _, files in os.walk(path, topdown=False):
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


_VERIFIED_PROJECTIONS_LOCK = threading.Lock()
_VERIFIED_PROJECTIONS: OrderedDict[
    Path,
    tuple[
        tuple[int, int, int, int, int],
        tuple[int, int, int, int, int],
        tuple[int, int, int, int, int],
        tuple[tuple[str, int], ...],
        bool,
    ],
] = OrderedDict()
_VERIFIED_PROJECTIONS_MAX = 64


def _lstat_sig(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _safe_projection_rel(rel: str) -> bool:
    if not isinstance(rel, str) or not rel or rel.startswith("/") or "\\" in rel:
        return False
    parts = rel.split("/")
    return not any(part in ("", ".", "..") for part in parts)


def _scan_projection_tree(
    generation: Path,
) -> (
    tuple[
        tuple[tuple[str, int], ...],
        tuple[int, int, int, int, int] | None,
        tuple[int, int, int, int, int] | None,
        bool,
    ]
    | None
):
    """Walk generation without following symlinks, returning exact (rel, size) inventory."""
    entries: list[tuple[str, int]] = []
    table_sig: tuple[int, int, int, int, int] | None = None
    journal_sig: tuple[int, int, int, int, int] | None = None
    has_no_evidence = False
    stack: list[tuple[Path, str]] = [(generation, "")]
    try:
        while stack:
            folder, prefix = stack.pop()
            with os.scandir(folder) as it:
                for child in it:
                    info = child.stat(follow_symlinks=False)
                    mode = info.st_mode
                    if stat.S_ISLNK(mode):
                        return None
                    rel = f"{prefix}/{child.name}" if prefix else child.name
                    if stat.S_ISDIR(mode):
                        stack.append((Path(child.path), rel))
                    elif stat.S_ISREG(mode):
                        if rel == PROJECTION_COMPLETE_MARKER:
                            continue
                        if rel == NO_EVIDENCE_MARKER:
                            has_no_evidence = True
                            continue
                        entries.append((rel, info.st_size))
                        if rel == "ledger-format3.json":
                            table_sig = _lstat_sig(info)
                        elif rel == "expense_ledger.ledger":
                            journal_sig = _lstat_sig(info)
                    else:
                        return None
    except OSError:
        return None
    entries.sort(key=lambda pair: pair[0])
    return tuple(entries), table_sig, journal_sig, has_no_evidence


def _projection_complete(generation: Path, *, use_cache: bool = False) -> bool:
    """True only when a published projection directory matches its full completion manifest."""
    try:
        gen_info = generation.lstat()
    except OSError:
        return False
    if not stat.S_ISDIR(gen_info.st_mode):
        return False
    marker = generation / PROJECTION_COMPLETE_MARKER
    try:
        marker_info = marker.lstat()
    except OSError:
        return False
    if not stat.S_ISREG(marker_info.st_mode) or marker_info.st_size == 0:
        return False
    marker_sig = _lstat_sig(marker_info)
    gen_resolved = generation.resolve()
    scanned = _scan_projection_tree(generation)
    if scanned is None:
        with _VERIFIED_PROJECTIONS_LOCK:
            _VERIFIED_PROJECTIONS.pop(gen_resolved, None)
        return False
    actual_inventory, table_sig, journal_sig, has_no_evidence = scanned
    if (
        table_sig is None
        or journal_sig is None
        or table_sig[2] == 0
        or journal_sig[2] == 0
    ):
        with _VERIFIED_PROJECTIONS_LOCK:
            _VERIFIED_PROJECTIONS.pop(gen_resolved, None)
        return False
    if use_cache:
        with _VERIFIED_PROJECTIONS_LOCK:
            cached = _VERIFIED_PROJECTIONS.get(gen_resolved)
            if (
                cached is not None
                and cached[0] == marker_sig
                and cached[1] == table_sig
                and cached[2] == journal_sig
                and cached[3] == actual_inventory
                and cached[4] == has_no_evidence
            ):
                _VERIFIED_PROJECTIONS.move_to_end(gen_resolved)
                return True
            if cached is not None:
                _VERIFIED_PROJECTIONS.pop(gen_resolved, None)
    table_file = generation / "ledger-format3.json"
    journal_file = generation / "expense_ledger.ledger"
    try:
        meta = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(meta, dict) or meta.get("format") != 3:
        return False
    mode = meta.get("mode")
    if mode not in ("full", "no-evidence"):
        return False
    if (mode == "no-evidence") != has_no_evidence:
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
    expected_list: list[tuple[str, int]] = []
    sum_bytes = 0
    has_manifest = has_table = has_journal = False
    for entry in files:
        if not isinstance(entry, list) or len(entry) != 2:
            return False
        rel, expected_size = entry
        if (
            not _safe_projection_rel(rel)
            or not isinstance(expected_size, int)
            or isinstance(expected_size, bool)
            or expected_size < 0
        ):
            return False
        sum_bytes += expected_size
        if rel == "ledger.json":
            has_manifest = True
        elif rel == "ledger-format3.json":
            has_table = True
        elif rel == "expense_ledger.ledger":
            has_journal = True
        expected_list.append((rel, expected_size))
    if sum_bytes != total_bytes or not (has_manifest and has_table and has_journal):
        return False
    expected_list.sort(key=lambda pair: pair[0])
    expected_inventory = tuple(expected_list)
    if actual_inventory != expected_inventory:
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
        _VERIFIED_PROJECTIONS[gen_resolved] = (
            marker_sig,
            table_sig,
            journal_sig,
            expected_inventory,
            has_no_evidence,
        )
        _VERIFIED_PROJECTIONS.move_to_end(gen_resolved)
        while len(_VERIFIED_PROJECTIONS) > _VERIFIED_PROJECTIONS_MAX:
            _VERIFIED_PROJECTIONS.popitem(last=False)
    return True


EVIDENCE = ("Bills/", "data/trash-files/")
ACCOUNTS, SETTINGS = "data/accounts.json", "data/recurring-settings.json"
STORE = {
    "ledger.json",
    ACCOUNTS,
    "data/forecast.json",
    "data/card-statements.json",
    SETTINGS,
    "data/trash.json",
}
FUEL, PRICES, PRICE_OPTIONS = (
    "data/fuel-log.json",
    "data/prices/mutual-funds.prices",
    "data/prices/fund-sources.json",
)


def role(path):
    """What the store holds at a ledger-relative path, or None."""
    name = PurePosixPath(path)
    if path.startswith(EVIDENCE):
        return "evidence"
    if (
        len(name.parts) == 3
        and path.startswith("data/additions/")
        and path.endswith(".jsonl")
    ):
        return "audit"
    if path in STORE or (
        len(name.parts) == 3
        and path.startswith("data/expenses/")
        and path.endswith(".json")
    ):
        return "document"
    if (
        len(name.parts) == 3
        and path.startswith("data/statements/")
        and path.endswith(".json")
    ):
        return "document"
    if path in (FUEL, PRICES, PRICE_OPTIONS) or (
        len(name.parts) == 2
        and path.startswith("extensions/")
        and path.endswith(".json")
    ):
        return "text"
    return None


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

        return render(load_parsed(projection)[0], projection).encode()


@lru_cache(maxsize=1)
def audit_validator():
    from audit import Draft202012Validator, FORMATS, SCHEMA
    from store import read_json

    return Draft202012Validator(read_json(SCHEMA), format_checker=FORMATS)


def connect(root, *, maintenance=False, callbacks=None):
    root = Path(root)
    if sqlite_identity(root, maintenance=maintenance) is None:
        raise ValueError("Expected a SQLite ledger")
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


class RevisionMoved(ValueError):
    """A save replaced the requested revision before it was opened; read it again."""


def at_latest(read):
    """Repeat a read of the current revision when a save lands as it opens."""
    for _ in range(4):
        with suppress(RevisionMoved):
            return read()
    return read()


@contextmanager
def pinned_export(root, requested=None, *, maintenance=False):
    """Keep the immutable projection available until its reader is finished."""
    root = Path(root)
    output = root / ACTIVATION / "exports"
    # Fail before opening the publication lock on an inactive or fenced ledger.
    if not revision(root, maintenance=maintenance):
        raise ValueError("Expected a SQLite ledger")
    if requested is not None and not GENERATION.fullmatch(requested):
        raise ValueError("invalid_revision")
    with ExitStack() as reader:
        with export_lock(root):
            current = revision(root, maintenance=maintenance)
            if not current:
                raise ValueError("Expected a SQLite ledger")
            generation = output / (requested or current)
            if not _projection_complete(generation, use_cache=True):
                if requested is not None and requested != current:
                    raise RevisionMoved("revision_unavailable")
                generation = Path(
                    connect(root, maintenance=maintenance).publish(output)
                )
                if requested is not None and generation.name != requested:
                    raise RevisionMoved("revision_unavailable")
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
                pass  # A later publisher can prune it.
