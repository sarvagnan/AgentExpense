"""Run one write on a copy of a fictional SQLite ledger and observe what it saved."""

from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone
from itertools import count
import json
import os
from pathlib import Path
import shutil
from unittest.mock import patch

from settings import APPLICATION
from store import read_json
from support import Fixture
import sqlite_ledger  # On the path that `support` sets up.

NOW = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
OPERATION = "a" * 32
FIRST_ID = 0x1000  # Past the IDs of every fictional ledger's own audit lines.
CLIENT = dict(client_time=NOW.isoformat(), client_zone="UTC")


def files(root):
    """The committed ledger's files, by path."""
    from format3_store import pinned_export

    with pinned_export(root) as view:
        return {
            path.relative_to(view).as_posix(): path.read_bytes()
            for name in ("ledger.json", "data", "Bills", "expense_ledger.ledger")
            for path in (
                (view / name).rglob("*") if (view / name).is_dir() else [view / name]
            )
            if path.is_file()
        }


def audit_rows(root):
    from audit import records
    from format3_store import pinned_export

    with pinned_export(root) as view:
        return records(view)


def documents(root):
    """The committed documents, keyed by their paths under `root`."""
    from format3_store import connect

    _, values = connect(root).snapshot()
    return {root / path: value for path, value in values.items()}


def changes(root):
    from format3_store import pinned_export

    with pinned_export(root) as view:
        tables = json.loads((view / "ledger-format3.json").read_bytes())["tables"]
    return [
        dict(
            id=f"{row['incarnation']}-{row['number']:020}",
            message=row["message"],
        )
        for row in tables["changes"]
    ]


class WriteCase(Fixture):
    def use_persona(self):
        """Start from the selected fictional ledger, or Asha's, still as readable files."""
        name = Path(os.environ.get("LEDGER_DIR", "asha")).name
        source = APPLICATION / "fixtures/ledgers" / name
        if not source.is_dir():
            source = source.with_name("asha")
        self.ledger = self.base / "persona-ledger"
        shutil.copytree(
            source,
            self.ledger,
            ignore=shutil.ignore_patterns(".*", "drafts", "expense_ledger.ledger"),
        )
        self._settings = replace(self._settings, ledger=self.ledger)
        self.currency = read_json(self.ledger / "ledger.json")["defaultCurrency"]

    def activate_format3(self):
        """Build the ledger as if it was saved at NOW, whatever its audit lines say."""
        if self.format3_files is not None:
            return

        original = sqlite_ledger.plan

        def plan(*args):
            change = original(*args)
            return change and {**change, "time": NOW.isoformat()}

        with patch.object(sqlite_ledger, "plan", plan):
            super().activate_format3()

    def files(self):
        """The original ledger's files, which no write changes."""
        self.activate_format3()
        return files(self.ledger)

    def write(self, run, *, refusals=None, recover=None, first_id=FIRST_ID):
        """Call `run(settings)` on a copy of the ledger, with fixed IDs and times. Returns the
        copy's files, its new audit bytes and change messages, and the result or refusal.
        A commit in the result is given as its position among the new changes, -1 for none.
        `refusals` maps the messages expected of a refused write to their codes; True leaves
        the refusal to the caller. Without it, a refused write fails the test."""
        settings = self.settings
        self.copies = getattr(self, "copies", 0) + 1
        root = self.base / f"written-{self.copies}"
        private = {str(self.ledger / "data"), str(self.ledger / "extensions")}

        def ignore(folder, names):
            # The fixture's readable files, which the store has replaced.
            if folder in private:
                return [name for name in names if name != "trash-files"]
            return []

        shutil.copytree(self.ledger, root, symlinks=True, ignore=ignore)
        settings = replace(settings, ledger=root)
        before = changes(root)
        request_ids = defaultdict(lambda: count(first_id))
        result = fault = None
        with (
            patch(
                "secrets.token_hex",
                side_effect=lambda n: f"{next(request_ids[n]):0{n * 2}x}",
            ),
            patch("audit.stamp", return_value=NOW.isoformat()),
            patch(
                "transactions._refresh",
                side_effect=lambda _, result: {**result, "data_stale": False},
            ),
        ):
            try:
                result = run(settings)
            except (ValueError, RuntimeError) as error:
                if refusals is None:
                    raise
                fault = (
                    getattr(error, "code", type(error).__name__),
                    str(error),
                    getattr(error, "details", None),
                )
            if recover:
                recover(settings)
        if refusals is not None:
            assert fault is not None, "The write was not refused"
            if refusals is not True:
                self.assertIn((fault[1], fault[0]), list(refusals.items()))
        saved = changes(root)
        new = saved[len(before) :]
        if isinstance(result, dict) and "commit_id" in result:
            ids = [change["id"] for change in saved]
            self.assertIn(result["commit_id"], ids)
            position = max(ids.index(result["commit_id"]) - len(before), -1)
            result = {**result, "commit_id": position}
        persisted = files(root)
        return dict(
            files=persisted,
            audit={
                path: data
                for path, data in persisted.items()
                if path.startswith("data/additions/")
            },
            messages=[change["message"] for change in new],
            result=result,
            refusal=fault,
        )
