"""Rehearse a fictional Format 3 import without writing source files or source history."""

from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_ledger import Fixture, entry, posting, rule
from format3_candidate import CandidateError, project_documents, rehearse, table_export
from format3_history import GIT_ROOT
from second_check import find_hledger
from store import APPLICATION_ROOT, dump, read_json


TIME = "2026-01-31T12:00:00+00:00"
ROOT, MIDDLE, HEAD = (key * 40 for key in "abc")
CHANGE = dict(
    zip((GIT_ROOT, ROOT, MIDDLE, HEAD), (key * 32 for key in "zklm"), strict=True)
)
OPENING, PAYMENT, CLOSING, BANK, TRASHED, RETIRED, BILL = (
    key * 16 for key in "1234567"
)
OPERATION = "f" * 32


def audit(identity, kind, **data):
    return {"version": 1, "id": f"{identity:032x}", "kind": kind, "time": TIME, **data}


def added(identity, entry_id):
    return audit(
        identity,
        "draft",
        entry_id=entry_id,
        draft_id=f"{identity:032x}",
        outcome="added",
        text="Fictional entry",
        saved_at=TIME,
        pieces=None,
        files=[],
        questions=[],
        runs=[],
        proposal=None,
        doubts=[],
        check_errors=[],
        error=None,
    )


class CandidateTests(Fixture):
    def dependencies(self):
        try:
            import agentexpense_core
        except ImportError:
            if os.environ.get("AGENTEXPENSE_REQUIRE_CORE") == "1":
                raise
            self.skipTest("Format 3 rehearsal needs make core")
        self.assertTrue(hasattr(agentexpense_core, "save_documents"))
        if not find_hledger():
            self.skipTest("Format 3 rehearsal needs hledger")

    def prepare(self):
        account = "Assets:Bank:Savings Account"
        source = "Bills/example.csv"
        (self.root / "Bills").mkdir()
        (self.root / source).write_bytes(b"Fictional statement evidence\n")
        rows = [
            entry(
                OPENING,
                "2026-01-01",
                description="Opening",
                postings=[
                    posting(account, "100.00"),
                    posting("Equity:Opening Balances", "-100.00"),
                    posting("Expenses:Test", "-0.00"),
                ],
            ),
            entry(
                PAYMENT,
                "2026-01-02",
                evidence=[source],
                notes=["A note", "", "Another paragraph"],
                references={
                    "reference": "FABLE-ONE",
                    "order-id": ["ORDER-B", "ORDER-A"],
                },
                postings=[
                    posting("Expenses:Test", "10.000"),
                    posting(account, "-10.000"),
                ],
            ),
            entry(
                CLOSING,
                "2026-01-29",
                description="Closing",
                evidence=[source],
                postings=[
                    posting(
                        account,
                        "0.00",
                        **{"assert": {"amount": "90.00", "commodity": "INR"}},
                    )
                ],
            ),
        ]
        dump(self.year, rows)
        member = dict(
            date="2026-01-02",
            serial="2",
            description="Purchase",
            amount="10.00",
            direction="Debit",
            citation=dict(sheet="Statement", row=2),
            reference="FABLE-ONE",
            balance="90.00",
            disposition="recorded",
            **{"entry-id": PAYMENT, "review-candidates": []},
        )
        summary = dict(
            kind="bank",
            id=BANK,
            account=account,
            start="2026-01-01",
            end="2026-01-29",
            source=source,
            reader="generic-csv",
            rows=1,
            members=[member],
            **{
                "source-balance-style": None,
                "opening-balance": "100.00",
                "closing-balance": "90.00",
                "debits": "10.00",
                "credits": "0.00",
                "assertion-id": CLOSING,
            },
        )
        dump(self.root / "data/card-statements.json", [summary])

        original = "Bills/discarded.txt"
        stored = f"data/trash-files/{OPERATION}/discarded.txt"
        (self.root / stored).parent.mkdir(parents=True)
        (self.root / stored).write_bytes(b"Fictional Trash evidence\x00")
        historical = entry(
            TRASHED, evidence=[original, source, "Fictional early receipt note"]
        )
        item = {
            "id": OPERATION,
            "entry": historical,
            "removed-at": TIME,
            "added-at": TIME,
            "reason": "Duplicate",
            "index": 2,
            "files": [{"original": original, "stored": stored}],
            "kept": [{"path": source, "citations": 2}],
            "rule-changes": [],
            "duplicate-links": {},
        }
        dump(self.root / "data/trash.json", [item])
        bill = rule(
            BILL,
            "2026-02-01",
            bill={
                "amount": "10.000",
                "received": "2026-01-31",
                "pay-by": None,
                "occurrence": "2026-02-01",
                "evidence": [source],
            },
            origin={
                "kind": "owner",
                "words": None,
                "entry-ids": [TRASHED],
                "came-back": False,
            },
        )
        bill["amount"] = "varies"
        dump(self.root / "data/forecast.json", [bill])

        manifest_path = self.root / "ledger.json"
        dump(manifest_path, {**read_json(manifest_path), "auditStart": {"after": ROOT}})
        log = self.root / "data/additions/2026.jsonl"
        log.parent.mkdir()
        audit_rows = [
            added(1, OPENING),
            added(2, PAYMENT),
            audit(
                3,
                "retention",
                retention_action="deleted",
                operation_id=OPERATION,
                request_hash="8" * 64,
                selected=[TRASHED],
                details={},
                result={"outcome": "deleted"},
                client_time=TIME,
                client_zone="UTC",
            ),
            audit(
                4,
                "change",
                actor="user",
                message="Fictional change",
                change_id=CHANGE[HEAD],
                commit="9" * 40,
                entries=[],
                rules=[],
                paths=[],
            ),
        ]
        log.write_bytes("\r\n".join(json.dumps(row) for row in audit_rows).encode())
        # The operation's original commit reference moved. Git history is read in reverse log order.
        trees = {
            ROOT: {"data/expenses/2026.json": [rows[0], entry(RETIRED)]},
            MIDDLE: {"data/expenses/2026.json": [*rows[:2], historical]},
            HEAD: {
                "data/expenses/2026.json": rows,
                "data/card-statements.json": [summary],
                "data/trash.json": [item],
            },
        }
        return trees, log, stored

    def history_commands(self, trees):
        parents = {GIT_ROOT: [], ROOT: [GIT_ROOT], MIDDLE: [ROOT], HEAD: [MIDDLE]}
        rows = {
            key: dict(
                commit=key,
                change_id=CHANGE[key],
                parents=ancestors,
                message="Fictional revision",
            )
            for key, ancestors in parents.items()
        }
        git_log = (
            "\0".join(
                "\0".join(
                    (
                        key,
                        self.stamp(key),
                        "" if key == ROOT else parents[key][0],
                        "Fictional revision",
                    )
                )
                for key in (ROOT, MIDDLE, HEAD)
            )
            + "\0"
        )
        blobs = {}

        def git(root, command, *args, **_):
            if command == "rev-parse":
                return str(root)
            if command in ("diff", "ls-files"):
                return ""
            if command == "log":
                return git_log
            if command == "ls-tree":
                result = []
                for path, content in trees[args[2]].items():
                    raw = json.dumps(content)
                    blob = sha256(raw.encode()).hexdigest()
                    blobs[blob] = raw
                    result.append(f"100644 blob {blob}\t{path}\0")
                return "".join(result)
            if command == "cat-file":
                return blobs[args[1]]
            self.fail("Unexpected history command")

        def jj(_root, revision):
            if revision in ("@-", "bookmarks(exact:main)"):
                return [rows[HEAD]]
            self.assertEqual(revision, f"::{HEAD}")
            return list(reversed(rows.values()))

        return git, jj

    def stamp(self, revision):
        return f"2026-01-{21 + list(CHANGE).index(revision)}T12:00:00+00:00"

    def test_history_trash_order_statement_links_and_exact_bytes(self):
        self.dependencies()
        trees, log, stored = self.prepare()
        (self.root / ".jj").mkdir()
        before = self.snapshot()
        git, jj = self.history_commands(trees)
        with (
            TemporaryDirectory() as folder,
            patch("format3_history.git", git),
            patch("format3_history.identities", jj),
            patch("format3_history.unrecorded", return_value=[{"commit": MIDDLE}]),
        ):
            scratch = Path(folder)
            _, counts, _, _ = rehearse(self.root, scratch)
            self.assertEqual(counts["legacy_revisions"], 4)
            self.assertEqual(counts["unrecorded_revisions"], 1)
            self.assertEqual(counts["balance_statement_rows"], 1)
            self.assertEqual(counts["operation_receipts"], 1)
            exported = scratch / "projection"
            self.assertEqual(
                (exported / log.relative_to(self.root)).read_bytes(), log.read_bytes()
            )
            self.assertEqual(
                (exported / stored).read_bytes(), (self.root / stored).read_bytes()
            )
            with closing(sqlite3.connect(scratch / "ledger.sqlite3")) as db:
                self.assertEqual(
                    db.execute(
                        "SELECT filing.filed_revision, row.entry_id FROM statements filing "
                        "JOIN balance_statement_rows row ON filing.id=row.statement_id"
                    ).fetchone(),
                    (HEAD, PAYMENT),
                )
                self.assertEqual(
                    db.execute(
                        "SELECT operation_id,removal_revision,removal_audit_id FROM trash"
                    ).fetchone(),
                    (OPERATION, HEAD, f"{3:032x}"),
                )
                self.assertEqual(
                    db.execute(
                        "SELECT id,kind FROM object_ids WHERE id=?", (RETIRED,)
                    ).fetchone(),
                    (RETIRED, "retired"),
                )
                origins = {
                    key: (protected, revision, moment)
                    for key, protected, revision, moment in db.execute(
                        "SELECT entry_id,first_root,first_revision,addition_time FROM entry_origins"
                    )
                }
                self.assertEqual(origins[OPENING], (1, ROOT, None))
                self.assertEqual(origins[PAYMENT], (0, MIDDLE, TIME))
                self.assertEqual(origins[TRASHED], (0, MIDDLE, self.stamp(MIDDLE)))
                self.assertEqual(origins[RETIRED], (1, ROOT, None))
                self.assertEqual(
                    db.execute(
                        "SELECT r.position FROM entry_origins o JOIN legacy_revisions r "
                        "ON r.commit_id=o.first_revision WHERE o.entry_id=?",
                        (PAYMENT,),
                    ).fetchone(),
                    (1,),
                )
                self.assertEqual(
                    db.execute(
                        "SELECT recorded_commit_id,resolved_revision FROM audit_events WHERE kind='change'"
                    ).fetchone(),
                    ("9" * 40, HEAD),
                )
                self.assertEqual(
                    db.execute(
                        "SELECT amount,typeof(amount) FROM entry_postings WHERE entry_id=? AND position=2",
                        (OPENING,),
                    ).fetchone(),
                    ("-0.00", "text"),
                )
                self.assertEqual(
                    db.execute(
                        "SELECT sha256 FROM evidence_files WHERE path=?", (stored,)
                    ).fetchone(),
                    (sha256((self.root / stored).read_bytes()).hexdigest(),),
                )
                self.assertEqual(
                    db.execute(
                        "SELECT f.path FROM evidence_citations c JOIN evidence_files f ON c.file_id=f.id "
                        "WHERE c.trash_role='entry' ORDER BY c.position"
                    ).fetchall(),
                    [(stored,), ("Bills/example.csv",)],
                )
                self.assertEqual(
                    table_export(db), json.loads((scratch / "tables.json").read_bytes())
                )
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("DELETE FROM audit_events")
        self.assertEqual(before, self.snapshot())

    def run_cli(self, *args):
        return subprocess.run(
            [
                sys.executable,
                str(APPLICATION_ROOT / "scripts/ledger/upgrade_ledger.py"),
                "--root",
                str(self.root),
                *args,
            ],
            capture_output=True,
            text=True,
        )

    def test_rollback_without_pending_activation_is_refused(self):
        self.dependencies()
        before = self.snapshot()
        result = self.run_cli("--to", "3", "--rollback")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No interrupted activation to recover", result.stderr)
        self.assertEqual(before, self.snapshot())

    def test_invalid_source_failure_is_redacted_and_read_only(self):
        declarations = self.root / "data/accounts.json"
        declarations.write_text('{"PrivateMarker": "Fictional private test value"}\n')
        before = self.snapshot()
        result = self.run_cli("--dry-run", "--to", "3", "--rehearsal")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "FAIL · source snapshot and old renderer\n")
        self.assertEqual(before, self.snapshot())

    def test_byte_disagreement_stops_before_publication(self):
        self.dependencies()
        before = self.snapshot()

        def changed_projection(db):
            for path, content in project_documents(db):
                yield path, content + b" " if path == "data/accounts.json" else content

        with (
            TemporaryDirectory() as folder,
            patch("format3_candidate.project_documents", changed_projection),
        ):
            workspace = Path(folder)
            with self.assertRaisesRegex(
                CandidateError, "SQLite integrity, links and byte projection"
            ):
                rehearse(self.root, workspace)
            self.assertFalse((workspace / "projection/expense_ledger.ledger").exists())
        self.assertEqual(before, self.snapshot())
