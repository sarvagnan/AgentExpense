"""Format 2 adapter for staged statement preparation."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ledger"))
from write_format2 import plan_format2


def file_version(path):
    try:
        info = path.stat()
        return repr(
            (
                path.resolve(),
                info.st_ino,
                info.st_size,
                info.st_mtime_ns,
                info.st_ctime_ns,
            )
        )
    except FileNotFoundError:
        return "missing"


def plan_batch(command, expected, current):
    return plan_format2(
        "statements",
        command,
        lambda: dict(versions=expected, documents={}),
        lambda: dict(time="", actor="user", operation_id="", audit_id=""),
        current,
    )
