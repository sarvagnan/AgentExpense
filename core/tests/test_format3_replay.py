"""Replay a fictional ledger's history through the SQLite writer (scripts/ledger/format3_replay.py)."""

from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from unittest.mock import patch

from test_store_parity import APPLICATION, FIXTURES, rust_module

sys.path.append(str(APPLICATION / "review-dashboard/server/tests"))

from format3_store import role
from sqlite_ledger import ledger_files
from support import Fixture, ready

# Words the history uses that the replay must never print.
PRIVATE = (
    "Bills",
    "Cafe",
    "Receipt",
    "Juniper",
    "Groceries",
    "Assets",
    "Expenses",
    "Liabilities",
    "100.00",
    "10.00",
    "2026-",
    "2027-",
    "Persona",
    "Fictional",
    "groceries",
    "Willow",
    "DEMOFUND",
    ".png",
    ".pdf",
)
ACCOUNT, CATEGORY = "Liabilities:Credit Cards:Juniper S4", "Expenses:Juniper Supplies"


def tree_state(root):
    """Every name, mode and byte under the source, its repositories included."""
    state = {}
    for folder, directories, files in os.walk(root):
        directories.sort()
        for name in [*directories, *files]:
            path = Path(folder) / name
            info = path.lstat()
            data = (
                path.read_bytes() if path.is_file() and not path.is_symlink() else b""
            )
            state[path.relative_to(root).as_posix()] = (
                info.st_mode,
                sha256(data).hexdigest(),
            )
    return state


class HistoryReplay(Fixture):
    @classmethod
    def setUpClass(cls):
        cls.core = rust_module()
        if not hasattr(cls.core.SqliteCandidate, "replay_plan"):
            if os.environ.get("AGENTEXPENSE_REQUIRE_CORE") == "1":
                raise AssertionError(
                    "The installed wheel predates replay_plan. Run make core."
                )
            raise unittest.SkipTest(
                "The installed wheel predates replay_plan. Run make core."
            )

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, EXPENSES_HLEDGER_CHECK="background"))
        shutil.rmtree(self.ledger)
        shutil.copytree(FIXTURES / "asha", self.ledger)
        self.history = self.base / "history"
        self.history.mkdir()
        self.git("init", "--quiet")
        self.runs = 0
        for name in (
            "statements.refresh",
            "retention_service.refresh",
            "corrections.refresh",
            "rules_service.refresh",
        ):
            self.enterContext(patch(name, side_effect=lambda _, result: result))

    def git(self, *args):
        identity = [
            "-c",
            "user.name=Offline Test",
            "-c",
            "user.email=test@example.invalid",
        ]
        subprocess.run(
            ["git", *identity, *args], cwd=self.history, check=True, capture_output=True
        )

    # The history: the app's own saves on a SQLite ledger, each exported and committed

    def commit(self, message):
        self.git("add", "--all")
        self.git("commit", "--quiet", "-m", message)

    def archive(self):
        """Commit the ledger's files as they are after its newest save."""
        for path in ledger_files(self.history):
            (self.history / path).unlink()
        for path, data in ledger_files(self.view).items():
            if role(path) is not None:
                (self.history / path).parent.mkdir(parents=True, exist_ok=True)
                (self.history / path).write_bytes(data)
        self.commit(self.last_change())

    def entry(self, identity):
        from store import entries

        return next(row for row in entries(self.load()) if row["id"] == identity)

    def build_history(self):
        from account_metadata import complete
        from corrections import apply as correct, wire_entry
        from drafts import Drafts
        from replacements import entry_hash
        from retention_service import Retention
        from support import operate  # sends the rule version the owner sees
        from statement_fixtures import statement_pdf
        from statements import Statements
        from store import dump, read_json
        from test_early_card_rows import card_text

        self.activate_format3()
        self.archive()
        answer = ready(new=False)
        answer["entry"]["description"] = "Fictional groceries — cash"
        answer["entry"]["postings"][0]["account"] = "Expenses:Groceries"
        self.set_answers(answer)
        with self.client() as client:
            draft = self.create(client, "groceries")
            self.save(client, draft)
            identity = self.wait(client, draft, "added")["result"]["entry_id"]
        self.archive()
        filed = self.entry(identity)["evidence"][0]

        entry = self.entry(identity)
        proposal = wire_entry(self.reader, entry)
        proposal["entry"]["date"] = "2026-10-30"
        correct(
            self.settings,
            identity,
            secrets.token_hex(16),
            dict(
                version=entry_hash(entry),
                proposal=proposal,
                sources=entry["evidence"],
                approved_accounts=[],
                reason="Fictional date fix",
            ),
        )
        self.archive()
        self.assertNotEqual(self.entry(identity)["evidence"][0], filed)

        service = Retention(
            self.settings, Drafts(self.ledger), lambda: datetime.now(timezone.utc)
        )
        removed = service.operate(
            secrets.token_hex(16),
            dict(
                action="delete",
                entry_id=identity,
                version=entry_hash(self.entry(identity)),
            ),
        )
        self.archive()
        self.assertTrue((self.history / "data/trash-files").is_dir())
        service.operate(
            secrets.token_hex(16), dict(action="restore", item_id=removed["item_id"])
        )
        self.archive()

        def declare(tree):
            accounts = read_json(tree / "data/accounts.json")
            accounts["accounts"].update(
                {
                    ACCOUNT: complete(
                        ACCOUNT,
                        dict(
                            kind="card",
                            currency="INR",
                            label="Juniper S4",
                            statement=dict(
                                reader="example-card-pdf", identifier="5678"
                            ),
                        ),
                    ),
                    CATEGORY: {"category": None},
                }
            )
            dump(tree / "data/accounts.json", accounts)

        self.hand_edit(declare, "Declare a fictional card for statements")
        self.archive()

        sessions = Statements(self.settings)
        text = card_text(
            "2027-01-01",
            "2027-01-28",
            [("2027-01-02", "S4-1", "Juniper Supply", "10.00", "Debit")],
        )
        session = sessions.create(statement_pdf(text), "Juniper.pdf")
        session["assigned_account"] = ACCOUNT
        sessions.put(session)
        sessions.read(session)
        session = sessions.get(session["id"])
        self.assertEqual(session["state"], "found", session.get("error"))
        for item in session["plan"]["items"]:
            if item["needs_user"]:
                sessions.decide(
                    session["id"],
                    item["row"]["serial"],
                    dict(action="account", account=CATEGORY),
                )
        sessions.queue_apply(session["id"])
        sessions.work(Event())
        self.assertEqual(sessions.get(session["id"])["state"], "applied")
        self.archive()

        def price(tree):
            prices = tree / "data/prices/mutual-funds.prices"
            prices.write_text(
                prices.read_text() + 'P 2026-11-27 "DEMOFUND" 105.0000 INR\n'
            )

        self.hand_edit(price, "Update fictional fund prices")
        self.archive()

        operate(
            self.settings,
            secrets.token_hex(16),
            dict(action="paused", rule_id="f000000000000001"),
        )
        self.archive()

        (self.history / "readers").mkdir()
        (self.history / "readers/NOTES.txt").write_text("Fictional reader notes\n")
        self.commit("Note for fictional readers")

    # Running the tool

    def replay(self, *args):
        import format3_replay

        self.runs += 1
        output = io.StringIO()
        with redirect_stdout(output):
            code = format3_replay.main(
                [
                    "--source",
                    str(self.history),
                    "--workspace",
                    str(self.base / f"replay-{self.runs}"),
                    *args,
                ]
            )
        text = output.getvalue()
        for word in PRIVATE:
            self.assertNotIn(word, text)
        return code, text.splitlines()

    def mismatches(self, lines):
        return [line for line in lines if line.startswith("mismatch")]

    def test_every_saved_change_replays_and_mutations_are_caught_without_content(self):
        import format3_replay

        self.build_history()
        before = tree_state(self.history)

        code, lines = self.replay()
        self.assertEqual(code, 0, lines)
        self.assertEqual(
            lines[0], "PASS · 8 commits replayed · 1 skipped · 0 mismatches"
        )
        for kind in ("Add 1", "Edit 1", "Delete 1", "Restore 1"):
            self.assertIn(kind, lines[1])
        self.assertEqual(lines[2], "skipped: readers 1")
        self.assertIn("Rules 1", lines[1])
        self.assertRegex(lines[3], r"^apply: median \d+\.\d ms · max \d+\.\d ms$")
        # The evidence went through the writer: the upload and the statement PDF were copied,
        # and Edit, Delete and Restore each moved the receipt.
        with closing(sqlite3.connect(self.base / "replay-1/ledger.sqlite3")) as db:
            moves = db.execute(
                "SELECT sum(old_path IS NULL), sum(old_path IS NOT NULL AND new_path IS NOT NULL) "
                "FROM evidence_operations WHERE state='finished'"
            ).fetchone()
        self.assertEqual(moves, (2, 3))

        code, lines = self.replay("--limit", "3")
        self.assertEqual(
            (code, lines[0]),
            (0, "PASS · 3 commits replayed · 0 skipped · 0 mismatches"),
        )

        publish = format3_replay.Replay.publish

        def corrupt(replay, index):
            generation = publish(replay, index)
            if index == 3:
                target = generation / "data/accounts.json"
                target.write_bytes(target.read_bytes() + b" ")
            return generation

        def lose(replay, index):
            generation = publish(replay, index)
            if index == 2:
                next(
                    path for path in (generation / "Bills").rglob("*") if path.is_file()
                ).unlink()
            return generation

        for mutation, expected in (
            (corrupt, "mismatch · commit 3 · store document · accounts"),
            (lose, "mismatch · commit 2 · evidence · bills"),
        ):
            with (
                self.subTest(mutation=mutation.__name__),
                patch.object(format3_replay.Replay, "publish", mutation),
            ):
                code, lines = self.replay()
                self.assertEqual(code, 1, lines)
                self.assertEqual(self.mismatches(lines), [expected])
                self.assertTrue(lines[0].startswith("FAIL · "))
        with patch.object(format3_replay.Replay, "publish", corrupt):
            code, lines = self.replay("--keep-going")
        self.assertEqual(code, 1, lines)
        self.assertEqual(
            lines[0], "FAIL · 8 commits replayed · 1 skipped · 1 mismatches"
        )
        self.assertEqual(
            self.mismatches(lines), ["mismatch · commit 3 · store document · accounts"]
        )

        audit = self.history / "data/additions/2026.jsonl"
        audit.write_bytes(
            audit.read_bytes().replace(b'{"version":1', b'{"version": 1', 1)
        )
        self.commit("Fictional audit edit")
        after = tree_state(self.history)
        code, lines = self.replay()
        self.assertEqual(code, 1, lines)
        self.assertEqual(
            self.mismatches(lines), ["mismatch · commit 10 · audit · audit-log"]
        )
        self.assertEqual(tree_state(self.history), after)
        self.assertNotEqual(before, after)

    def test_raw_plans_stay_out_of_the_server(self):
        server = APPLICATION / "review-dashboard/server"
        users = [
            path.name
            for path in server.rglob("*.py")
            if not {".venv", "tests"} & set(path.relative_to(server).parts)
            and b"replay_plan" in path.read_bytes()
        ]
        self.assertEqual(users, [])

    def test_workspace_must_be_new_and_under_tmp(self):
        self.base.joinpath("taken").mkdir()
        for workspace in (
            self.base / "taken",
            Path.home() / "agentexpense-replay-never",
        ):
            code, lines = self.replay_at(workspace)
            self.assertEqual(code, 2)
            self.assertTrue(lines[0].startswith("FAIL · The workspace must"))
        self.assertFalse((Path.home() / "agentexpense-replay-never").exists())

    def replay_at(self, workspace):
        import format3_replay

        output = io.StringIO()
        with redirect_stdout(output):
            code = format3_replay.main(
                ["--source", str(self.history), "--workspace", str(workspace)]
            )
        return code, output.getvalue().splitlines()


LEGACY_ACCOUNTS = [
    "Assets:Cash",
    "Assets:Willow Reserve",
    "Equity:Opening Balances",
    "Expenses:Groceries",
    "Expenses:Cafe",
]


def legacy_entry(
    identity, day, description, amount, account="Expenses:Groceries", **fields
):
    """A fictional entry in format 0's shape (format 1 entries)."""
    return dict(
        id=identity,
        date=day,
        status="confirmed",
        description=description,
        postings=[
            dict(account=account, amount=amount, commodity="INR"),
            dict(account="Assets:Cash", amount="-" + amount, commodity="INR"),
        ],
        **fields,
    )


class LegacyHistoryReplay(unittest.TestCase):
    """A converted ledger's history: format 0, the app's own upgrade to format 2, then hand commits."""

    @classmethod
    def setUpClass(cls):
        cls.core = rust_module()
        if not hasattr(cls.core.SqliteCandidate, "replay_plan"):
            if os.environ.get("AGENTEXPENSE_REQUIRE_CORE") == "1":
                raise AssertionError(
                    "The installed wheel predates replay_plan. Run make core."
                )
            raise unittest.SkipTest(
                "The installed wheel predates replay_plan. Run make core."
            )

    def setUp(self):
        if not shutil.which("jj"):
            if os.environ.get("AGENTEXPENSE_REQUIRE_TOOLS") == "1":
                self.fail("Missing required tool: jj")
            self.skipTest("Needs jj")
        self.base = Path(
            self.enterContext(
                tempfile.TemporaryDirectory(dir="/tmp", prefix="expense-replay-legacy-")
            )
        )
        self.ledger = self.base / "ledger"
        self.ledger.mkdir()
        config = self.base / "jj.toml"
        config.write_text('[user]\nname="Offline Test"\nemail="test@example.invalid"\n')
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "JJ_CONFIG": str(config),
                    "EXPENSES_HLEDGER_CHECK": "background",
                    "EXPENSES_TEST_TMP": str(self.base),
                    "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_CONFIG_NOSYSTEM": "1",
                },
            )
        )
        self.runs = 0
        self.commits = {}

    def jj_commit(self, message):
        for args in (
            ("commit", "-m", message),
            ("bookmark", "set", "main", "-r", "@-"),
        ):
            subprocess.run(
                ["jj", *args], cwd=self.ledger, check=True, capture_output=True
            )
        self.commits[message] = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=self.ledger,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def build_history(self):
        from argparse import Namespace
        import format1
        from commit import commit
        from store import dump, read_json
        from upgrade_ledger import upgrade

        year = self.ledger / "data/expenses/2026.json"
        year.parent.mkdir(parents=True)
        (self.ledger / "data/accounts.json").write_text(
            json.dumps(dict(commodities=["INR"], accounts=LEGACY_ACCOUNTS))
        )
        format1.dump(self.ledger / "data/forecast.json", [])
        format1.dump(self.ledger / "data/card-statements.json", [])
        rows = [
            legacy_entry(
                "0000000000000001", "2026-01-02", "Fictional groceries", "100.00"
            )
        ]
        format1.dump(year, rows)
        (self.ledger / ".gitignore").write_text(
            "/drafts/\n/.lock\n/expense_ledger.ledger\n"
        )
        subprocess.run(
            ["jj", "git", "init", "--colocate", str(self.ledger)],
            cwd=self.base,
            check=True,
            capture_output=True,
        )
        self.jj_commit("Start a fictional ledger")

        rows.append(
            legacy_entry(
                "0000000000000002", "2026-01-05", "Fictional groceries", "10.00"
            )
        )
        format1.dump(year, rows)
        self.jj_commit("Add fictional groceries")

        receipt = self.ledger / "Bills/2026/0000000000000003.png"
        receipt.parent.mkdir(parents=True)
        receipt.write_bytes(b"Fictional receipt image\n")
        rows.append(
            legacy_entry(
                "0000000000000003",
                "2026-01-07",
                "Fictional cafe",
                "10.00",
                "Expenses:Cafe",
                sources=["Bills/2026/0000000000000003.png"],
            )
        )
        format1.dump(year, rows)
        self.jj_commit("File a fictional receipt")

        rows[1]["description"] = "Fictional groceries — market"
        format1.dump(year, rows)
        self.jj_commit("Edit fictional groceries")

        year.write_text(year.read_text()[:40])
        self.jj_commit("Work in progress")

        rows[1]["postings"][0]["amount"], rows[1]["postings"][1]["amount"] = (
            "12.00",
            "-12.00",
        )
        rows.append(
            legacy_entry(
                "0000000000000004",
                "2026-01-09",
                "Fictional reserve",
                "100.00",
                "Assets:Willow Reserve",
            )
        )
        format1.dump(year, rows)
        self.jj_commit("Correct fictional groceries")

        (self.ledger / "readers").mkdir()
        (self.ledger / "readers/NOTES.txt").write_text("Fictional reader notes\n")
        self.jj_commit("Notes for fictional readers")

        # The app's own upgrade: a format 1 commit, then the first format 2 commit.
        overrides = self.base / "overrides.json"
        overrides.write_text(json.dumps({"Assets:Willow Reserve": {"kind": "bank"}}))
        with redirect_stdout(io.StringIO()):
            upgrade(
                self.ledger,
                Namespace(
                    dry_run=False,
                    name="Fictional ledger",
                    default_currency=None,
                    locale=None,
                    start_date=None,
                    review_storage_key=None,
                    accounts=overrides,
                ),
            )
        self.assertEqual(read_json(self.ledger / "ledger.json")["format"], 2)

        documents = read_json(year)
        documents.append(
            {**documents[0], "id": "0000000000000005", "date": "2026-02-01"}
        )
        dump(year, documents)
        commit(
            self.ledger,
            "Add a fictional second visit",
            actor="user",
            emit=lambda *_: None,
        )
        documents[-1]["description"] = "Fictional groceries — second visit"
        dump(year, documents)
        commit(
            self.ledger,
            "Edit the fictional second visit",
            actor="user",
            emit=lambda *_: None,
        )

    def replay(self, *args):
        import format3_replay

        self.runs += 1
        output = io.StringIO()
        with redirect_stdout(output):
            code = format3_replay.main(
                [
                    "--source",
                    str(self.ledger),
                    "--workspace",
                    str(self.base / f"replay-{self.runs}"),
                    *args,
                ]
            )
        text = output.getvalue()
        for word in (*PRIVATE, "Willow", "Work", "Notes", "Start"):
            self.assertNotIn(word, text)
        return code, text.splitlines()

    def test_legacy_snapshots_migrate_and_replay_deterministically_without_content(
        self,
    ):
        import format3_replay

        self.build_history()
        before = tree_state(self.ledger)

        code, lines = self.replay()
        self.assertEqual(
            (code, lines[:3]),
            (
                0,
                [
                    "PASS · 2 commits replayed · 0 skipped · 0 mismatches",
                    "replayed: Add 1 · Edit 1",
                    "skipped: none",
                ],
            ),
            lines,
        )

        code, lines = self.replay("--legacy")
        self.assertEqual(code, 0, lines)
        self.assertEqual(
            lines[:5],
            [
                "PASS · 3 commits replayed · 0 skipped · 5 legacy replayed · 2 legacy skipped · 0 mismatches",
                "replayed: Add 1 · Edit 1 · Upgrade 1",
                "skipped: none",
                "legacy replayed: Add 1 · Correct 1 · Edit 1 · File 1 · Upgrade 1",
                "legacy skipped: legacy-unmigratable 1 · readers 1",
            ],
        )
        self.assertRegex(lines[5], r"^apply: median \d+\.\d ms · max \d+\.\d ms$")
        # The receipt went through the writer as a copy, like an upload.
        with closing(
            sqlite3.connect(self.base / f"replay-{self.runs}/ledger.sqlite3")
        ) as db:
            copies = db.execute(
                "SELECT count(*) FROM evidence_operations WHERE state='finished' "
                "AND old_path IS NULL"
            ).fetchone()[0]
        self.assertEqual(copies, 1)

        # Two runs print the same (apart from the timings), and migrate every snapshot alike.
        again = self.replay("--legacy")
        self.assertEqual(
            [line for line in again[1] if not line.startswith("apply:")],
            [line for line in lines if not line.startswith("apply:")],
        )
        trees = [
            self.legacy_tree(self.commits["Notes for fictional readers"])
            for _ in range(2)
        ]
        self.assertIsNotNone(trees[0])
        self.assertEqual(trees[0], trees[1])
        self.assertIsNone(self.legacy_tree(self.commits["Work in progress"]))

        # A wrong byte in one migrated snapshot is one mismatch, at that commit, even when going on.
        tree = format3_replay.Legacy.tree
        edited = self.commits["Edit fictional groceries"]

        def mutated(legacy, commit):
            result = tree(legacy, commit)
            if commit == edited:
                path = "data/expenses/2026.json"
                result = {
                    **result,
                    path: legacy.history.keep(legacy.history.blob(result[path]) + b" "),
                }
            return result

        with patch.object(format3_replay.Legacy, "tree", mutated):
            code, lines = self.replay("--legacy", "--keep-going")
        self.assertEqual(code, 1, lines)
        self.assertEqual(
            [line for line in lines if line.startswith("mismatch")],
            ["mismatch · commit 3 · store document · expenses"],
        )
        self.assertEqual(tree_state(self.ledger), before)

        code, lines = self.replay("--legacy", "--from", "HEAD")
        self.assertEqual(
            (code, lines),
            (2, ["FAIL · --legacy starts at the first commit and cannot take --from"]),
        )

    def legacy_tree(self, commit):
        import format3_replay

        history = format3_replay.History(self.ledger)
        try:
            head = history.git("rev-parse", "HEAD").decode().strip()
            first = next(
                c
                for c, _, _ in history.commits(head)
                if history.manifest_format(c) == 2
            )
            workspace = self.base / f"migrate-{secrets.token_hex(4)}"
            workspace.mkdir()
            return format3_replay.Legacy(history, workspace, first).tree(commit)
        finally:
            history.close()


if __name__ == "__main__":
    unittest.main()
