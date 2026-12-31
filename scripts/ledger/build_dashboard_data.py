"""Build the selected ledger's dashboard data (`make dashboard-data`, `npm run data`).

The Rust core builds the files from a folder of ledger documents. A ledger in SQLite gives
its documents as of one commit in a temporary folder. The server builds the same way after
each save (`data_refresh.py`)."""

from contextlib import contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agentexpense_core
from dashboard_data import (
    check_source,
    dashboard_data_root,
    ledger_today,
    remove_retired_pending_data,
    write_source,
)
from format3_store import connect
from ledger_manifest import activated
from project_paths import APPLICATION_ROOT, ledger_root


def build_data(ledger, output, day, application=APPLICATION_ROOT):
    """Write every data file of the ledger folder into `output`, and return a report."""
    now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    transactions, gzip, brotli = agentexpense_core.build_dashboard_data(
        ledger, output, application, day, now.replace("+00:00", "Z")
    )
    remove_retired_pending_data(output)
    return (
        f"Built dashboard data for {transactions} transactions: "
        f"{gzip / 1024:.1f} KB gzip, {brotli / 1024:.1f} KB Brotli."
    )


@contextmanager
def documents(root):
    """The folder of a ledger's documents."""
    if not activated(root):
        yield root
        return
    with tempfile.TemporaryDirectory(prefix="agentexpense-inputs-") as folder:
        connect(root).dashboard_inputs(Path(folder))
        yield Path(folder)


def main():
    if os.environ.get("npm_lifecycle_event"):
        # npm moves to the package first. Relative paths belong to the caller's folder.
        os.chdir(os.environ.get("INIT_CWD") or ".")
    root, output = ledger_root().resolve(), dashboard_data_root()
    if not check_source(output, root):
        for folder in ("app/data", "public/data"):
            shutil.rmtree(output / folder, ignore_errors=True)
    # Claim the output first: no other ledger's build may add to a part of this one.
    write_source(output, root)
    with documents(root) as folder:
        print(build_data(folder, output, ledger_today(folder)))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        sys.exit(f"Dashboard data was not built: {error}")
