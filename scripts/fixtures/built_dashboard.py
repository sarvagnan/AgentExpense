"""The dashboard JSON that the application's builders make from a folder of store files."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

APPLICATION = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(APPLICATION / "scripts"))
from node_toolchain import node_environment


def dashboard_data(root):
    """`{file name: value}` without the build time; a failure raises the builder's message."""
    with TemporaryDirectory(
        prefix="expense-dashboard-", dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp")
    ) as output:
        run = subprocess.run(
            ["node", str(APPLICATION / "review-dashboard/scripts/build-data.mjs")],
            env={
                **node_environment(),
                "LEDGER_DIR": str(root),
                "DASHBOARD_DATA_DIR": output,
            },
            capture_output=True,
            text=True,
        )
        if run.returncode:
            raise ValueError(run.stderr)
        result = {
            path.name: json.loads(path.read_text())
            for path in (Path(output) / "app/data").glob("*.json")
            if not path.name.startswith(".")
        }
    for value in result.values():
        if "meta" in value:
            value["meta"].pop("generatedAt", None)
    return result
