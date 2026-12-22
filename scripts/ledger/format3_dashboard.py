"""Build the dashboard for a format 3 ledger (`make build-dashboard`).

The server builds dashboard data from the store. The static views still read format 2 files, so
this runs the same target on a leased export, with its data in a temporary folder."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from format3_store import pinned_export
from project_paths import APPLICATION_ROOT, ledger_root

# The nested make must not take the live ledger from this run's own command line.
MAKE_VARIABLES = ("MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES", "MAKELEVEL")


def main():
    environment = {
        key: value for key, value in os.environ.items() if key not in MAKE_VARIABLES
    }
    with (
        pinned_export(ledger_root().resolve()) as export,
        tempfile.TemporaryDirectory(prefix="agentexpense-views-") as data,
    ):
        environment.update(LEDGER_DIR=str(export), DASHBOARD_DATA_DIR=data)
        return subprocess.run(
            ["make", "--no-print-directory", "build-dashboard"],
            cwd=APPLICATION_ROOT,
            env=environment,
        ).returncode


if __name__ == "__main__":
    sys.exit(main())
