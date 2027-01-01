"""The dashboard JSON that the application's builder makes from a folder of store files."""

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS / "ledger")]
from build_dashboard_data import build_data
from dashboard_data import ledger_today


def dashboard_data(root):
    """`{file name: value}` without the build time; a failure raises the builder's message."""
    with TemporaryDirectory(
        prefix="expense-dashboard-", dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp")
    ) as output:
        build_data(root, Path(output), ledger_today(root))
        result = {
            path.name: json.loads(path.read_text())
            for path in (Path(output) / "app/data").glob("*.json")
            if not path.name.startswith(".")
        }
    for value in result.values():
        if "meta" in value:
            value["meta"].pop("generatedAt", None)
    return result
