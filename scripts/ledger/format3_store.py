"""Shared host callbacks and selection of the activated SQLite adapter."""
from functools import lru_cache
import fcntl
from hashlib import file_digest
from pathlib import Path

from ledger_manifest import ACTIVATION, SQLITE_DATABASE, read_manifest, sqlite_identity
from project_paths import APPLICATION_ROOT


class Compatibility:
    @staticmethod
    def forecast(rule):
        from generate_ledger import forecast_templates, period
        return [(period(t['schedule']), t['postings']) for t in forecast_templates(rule)]

    @staticmethod
    def audit_line(row):
        from audit import line_bytes, validate_event
        validate_event(audit_validator(), row)
        return line_bytes(row)

    @staticmethod
    def file_sha256(path):
        with path.open('rb') as stream:
            return file_digest(stream, 'sha256').hexdigest()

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
    preparing = (maintenance and (root / ACTIVATION / 'pending').is_file()
                 and read_manifest(root, check_format=False)['format'] == 2)
    if not preparing and sqlite_identity(root, maintenance=maintenance) is None:
        raise ValueError('Expected an activated SQLite ledger')
    try:
        from agentexpense_core import SqliteCandidate
    except ImportError as exc:
        raise ValueError('Format 3 needs the native store. Run make core.') from exc
    return SqliteCandidate(root / SQLITE_DATABASE, root, APPLICATION_ROOT,
                           callbacks or Compatibility())


def revision(root):
    if state := sqlite_identity(root):
        return f'{state[1]}-{state[2]:020}'


def publish(root):
    root = Path(root)
    output = root / ACTIVATION / 'exports'
    if version := revision(root):
        generation = output / version
        if generation.is_dir() and not generation.is_symlink():
            return generation
    # Dashboard, HTTP and the hledger subprocess can all need a newly
    # committed generation. Queue the copy without taking a financial lock.
    if version is None:
        raise ValueError('Expected an activated SQLite ledger')
    with (output.parent / 'export.lock').open('a+b') as lease:
        fcntl.flock(lease.fileno(), fcntl.LOCK_EX)
        return Path(connect(root).publish(output))
