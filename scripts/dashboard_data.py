"""Shared dashboard output location, its day and private source-ledger provenance."""

from datetime import date, datetime
from functools import cache
import json
import logging
import os
import secrets
import stat
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from project_paths import APPLICATION_ROOT

LOG = logging.getLogger(__name__)


def dashboard_data_root(application=APPLICATION_ROOT):
    configured = os.environ.get("DASHBOARD_DATA_DIR")
    return (
        Path(configured).expanduser().resolve()
        if configured
        else application / "review-dashboard"
    )


def local_today():
    """The server's own date, or DASHBOARD_TODAY in tests."""
    pinned = os.environ.get("DASHBOARD_TODAY")
    return (date.fromisoformat(pinned) if pinned else date.today()).isoformat()


@cache
def home_zone(name):
    try:
        return ZoneInfo(name)
    except (ValueError, OSError, ZoneInfoNotFoundError):
        LOG.warning("Unknown home time zone %s; using the server's", name)


def home_time(manifest, at=None):
    """`at` (default now) on the ledger's home clock; the server's clock when none is set."""
    at = at or datetime.now().astimezone()
    name = manifest.get("timeZone")
    zone = home_zone(name) if name else None
    return at.astimezone(zone) if zone else at


def ledger_today(root):
    """The day dashboard data is built for: DASHBOARD_TODAY in tests, else the home date."""
    from ledger_manifest import current_manifest

    if os.environ.get("DASHBOARD_TODAY"):
        return local_today()
    return home_time(current_manifest(root)).date().isoformat()


def public_data(output):
    return output / "public/data"


def remove_retired_pending_data(output):
    """Remove private data published by older dashboard builds."""
    for name in (
        "app/data/pending-transactions.json",
        "public/data/pending-transactions.json.gz",
        "public/data/pending-transactions.json.br",
    ):
        (output / name).unlink(missing_ok=True)


def check_source(output, ledger):
    """Refuse an unapproved source; return False when explicit replacement is needed."""
    stamp = output / "app/data/.source-ledger.json"
    if not stamp.exists():
        return True
    try:
        value = json.loads(stamp.read_text())
    except json.JSONDecodeError:
        value = None
    matches = (
        isinstance(value, dict)
        and value.get("format") == 1
        and value.get("ledger") == str(ledger.resolve())
    )
    if not matches and os.environ.get("DASHBOARD_DATA_REPLACE") != "1":
        raise ValueError(
            "DASHBOARD_DATA_DIR belongs to a different ledger; choose another output folder or set DASHBOARD_DATA_REPLACE=1 to replace it."
        )
    return matches


def write_source(output, ledger):
    """Publish the complete provenance document without truncating a reader's file."""
    stamp = output / "app/data/.source-ledger.json"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    temporary = stamp.with_name(f".source-ledger.{secrets.token_hex(8)}.tmp")
    try:
        stated = dict(format=1, ledger=str(ledger.resolve()))
        temporary.write_text(
            json.dumps(stated, ensure_ascii=False, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        if stamp.exists():
            temporary.chmod(stat.S_IMODE(stamp.stat().st_mode))
        temporary.replace(stamp)
    finally:
        temporary.unlink(missing_ok=True)
