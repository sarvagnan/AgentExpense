"""An empty format 2 ledger from templates/ledger/, for tests and tools that still save JSON files.

`make new-ledger` creates ledgers in SQLite. This goes when format 2 saves do."""

from datetime import date
import json
from pathlib import Path
import shutil
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ledger_manifest import CURRENT_FORMAT
from project_paths import APPLICATION_ROOT


def write_format2(target: Path, name: str, currency: str, today: date):
    shutil.copytree(APPLICATION_ROOT / "templates/ledger", target)

    def fill(relative, **fields):
        path = target / relative
        value = json.loads(path.read_text()) | fields
        path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")

    fill(
        "ledger.json",
        format=CURRENT_FORMAT,
        id=str(uuid.uuid4()),
        name=name,
        defaultCurrency=currency,
        auditStart={"after": None},
    )
    fill("data/accounts.json", commodities=[currency])
    (target / "data/expenses").mkdir()
    (target / f"data/expenses/{today.year}.json").write_text("[]\n")
