"""The small test ledger as a real SQLite ledger, with the owner's hand edits."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

from test_ledger import Fixture

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "fixtures"))
import audit
import hand_commit
import sqlite_ledger
from format3_store import pinned_export, revision
from store import read_json


class SqliteCase(Fixture):
    """Tests write the files at `self.root`, then `build` makes them a SQLite ledger."""

    def build(self):
        sqlite_ledger.build(self.root)

    def revision(self):
        return revision(self.root)

    def saved(self, path):
        with pinned_export(self.root) as export:
            return read_json(export / path)

    def audit(self):
        with pinned_export(self.root) as export:
            return audit.records(export)

    def messages(self):
        """Every change's message, oldest first."""
        with pinned_export(self.root) as export:
            tables = json.loads((export / "ledger-format3.json").read_bytes())["tables"]
        return [row["message"] for row in tables["changes"]]

    def hand_edit(self):
        """The folder `make hand-edit` opens."""
        with redirect_stdout(io.StringIO()):
            hand_commit.main(["edit", "--root", str(self.root)])
        return hand_commit.find(self.root)

    def commit(self, message, actor=None):
        """`make commit` for the open hand edit."""
        said = {"EXPENSES_COMMIT_MESSAGE": message}
        if actor:
            said["EXPENSES_COMMIT_ACTOR"] = actor
        with patch.dict(os.environ, said), redirect_stdout(io.StringIO()):
            if not actor:
                os.environ.pop("EXPENSES_COMMIT_ACTOR", None)
            hand_commit.main(["commit", "--root", str(self.root)])
