"""Writes on a SQLite ledger that stop halfway, and writes the store itself refuses."""

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from test_store_parity import APPLICATION, FIXTURES, rust_module

sys.path.append(str(APPLICATION / "review-dashboard/server/tests"))

import format3_store
from format3_store import connect, pinned_export
from settings import Settings
from sqlite_ledger import build
from statements import Statements
from store import dump
from support import Fixture, entry, posting
import test_readers

NOW = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)
MANIFEST = "ledger.json"
STATEMENT_POINTS = (
    "evidence_intent",
    "evidence_staged",
    "evidence_installed",
    "rows",
    "audit",
    "receipt",
    "committed",
)


class Compatibility(format3_store.Compatibility):
    """The app's callbacks, in a process that dies at one point of the write."""

    def __init__(self, fault=None):
        self.stop = fault

    def fault(self, point):
        if point == self.stop:
            os._exit(91)


def request_for(snapshot, sequence=1):
    """A complete request to rename the ledger that `snapshot` was read from."""
    versions, documents = snapshot
    return (
        dict(
            family="setup",
            command=dict(action="change_name", name=f"Fictional ledger {sequence}"),
        ),
        dict(
            versions={"ledger": versions["ledger"]},
            documents={MANIFEST: documents[MANIFEST]},
            setup=dict(change_id="", canonical_manifest=True),
        ),
        dict(
            time=NOW.isoformat(),
            actor="user",
            operation_id=f"{sequence:032x}",
            audit_id=f"{sequence + 100:032x}",
        ),
    )


def tables(root):
    """The committed store's tables."""
    with pinned_export(root) as view:
        return json.loads((view / "ledger-format3.json").read_bytes())["tables"]


def settings_for(root):
    return Settings(
        ledger=root,
        dashboard_data=root.with_name(root.name + "-views"),
        state_dir=root.with_name(root.name + "-state"),
        ledger_check=False,
    )


def apply_request(store, command, snapshot, context):
    plan, refusal = rust_module().plan_write(command, snapshot, context)
    if refusal:
        raise ValueError(refusal["message"])
    key = plan.inspect()["receipt"]["request_hash"]
    if not key:
        key = hashlib.sha256(
            json.dumps(
                command, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()
        ).hexdigest()
    result, _ = plan.apply_format3(store, key)
    result.pop("commit_id", None)
    return result


def die(case, script, mode, point, *paths):
    """Run the operation in a new process, which must die at `point`."""
    child = subprocess.run(
        [sys.executable, script, mode, point, *map(str, paths)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    case.assertEqual(child.returncode, 91, child.stderr)


class InterruptedWrite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core = rust_module()

    def test_process_death_rolls_back_or_returns_receipt(self):
        with TemporaryDirectory(prefix="agentexpense-format3-crash-") as tmp:
            for point in ("rows", "audit", "receipt", "committed"):
                with self.subTest(point=point):
                    root = Path(tmp).resolve() / point
                    shutil.copytree(FIXTURES / "empty", root)
                    build(root)
                    store = connect(root)
                    before = store.snapshot()
                    request = request_for(before)
                    payload = root.with_suffix(".json")
                    payload.write_text(json.dumps(request))
                    die(self, __file__, "rename", point, root, payload)
                    after = store.snapshot()
                    if point == "committed":
                        self.assertNotEqual(after[0]["ledger"], before[0]["ledger"])
                    else:
                        self.assertEqual(after, before)
                    expected = {"name": "Fictional ledger 1"}
                    self.assertEqual(apply_request(store, *request), expected)
                    self.assertEqual(apply_request(store, *request), expected)
                    other = deepcopy(request)
                    other[0]["command"]["name"] = "Other Ledger"
                    with self.assertRaisesRegex(ValueError, "different request"):
                        apply_request(store, *other)
                    with self.assertRaises(self.core.WriteConflict):
                        apply_request(store, *request_for(before, 2))
                    store.validate()
                    versions, documents = store.snapshot()
                    self.assertEqual(documents[MANIFEST]["name"], expected["name"])
                    self.assertEqual(versions["entries"], before[0]["entries"])
                    saved = tables(root)
                    self.assertEqual(len(saved["changes"]), 3)
                    self.assertEqual(len(saved["operation_receipts"]), 2)


class StatementWrites(Fixture):
    setup_bank = test_readers.BankApply.setup_bank
    read_bank = test_readers.BankApply.read_bank
    queue_bank = test_readers.BankApply.queue_bank
    apply_bank = test_readers.BankApply.apply_bank

    @classmethod
    def setUpClass(cls):
        cls.core = rust_module()

    def queued(self):
        """A read and decided bank statement, ready to apply. Returns its session's ID."""
        sessions = self.setup_bank()
        session = self.read_bank(sessions)
        self.queue_bank(sessions, session)
        return session["id"]

    def copy(self, name):
        """The ledger without the readable files it was built from."""
        root = self.base / name
        shutil.copytree(
            self.ledger,
            root,
            ignore=lambda folder, names: (
                {"data", "extensions"} & set(names)
                if Path(folder) == self.ledger
                else ()
            ),
        )
        return root

    def work(self, root, identity):
        """Apply the queued statement as the app's worker does."""
        sessions = Statements(settings_for(root))
        sessions.work(Event())
        session = sessions.get(identity)
        self.assertEqual(session["state"], "applied", session.get("error"))
        return session["result"]

    def test_process_death_leaves_no_half_applied_statement(self):
        identity = self.queued()
        before = connect(self.ledger).snapshot()
        earlier = tables(self.ledger)
        for point in STATEMENT_POINTS:
            with self.subTest(point=point):
                root = self.copy(point)
                die(self, __file__, "statement", point, root)
                store = connect(root)
                store.recover_evidence()
                filed = root / "Bills/2026-01-28/Example.csv"
                if point == "committed":
                    self.assertNotEqual(store.snapshot(), before)
                else:
                    self.assertEqual(store.snapshot(), before)
                    self.assertFalse(filed.exists())
                result = self.work(root, identity)
                self.assertEqual((result["added"], result["skipped"]), (2, 0))
                self.assertEqual(filed.read_bytes(), test_readers.CSV)
                store.validate()
                saved = tables(root)
                for table in ("changes", "operation_receipts", "audit_events"):
                    self.assertEqual(len(saved[table]), len(earlier[table]) + 1, table)
                self.assertEqual(
                    [row["filed_audit_id"] for row in saved["statements"]],
                    [row["id"] for row in saved["audit_events"]],
                )

    def test_the_store_refuses_a_stale_or_colliding_statement(self):
        earlier = "data/statements/earlier-reconciliation.json"
        (self.ledger / earlier).parent.mkdir()
        (self.ledger / earlier).write_text('{\n  "rows": []\n}\n')
        identity = self.queued()
        captured, planner = [], self.core.plan_write
        source, root = self.copy("captured"), self.copy("refused")

        def capture(*request):
            captured.append(deepcopy(request))
            return planner(*request)

        with patch.object(self.core, "plan_write", capture):
            result = self.work(source, identity)
        (request,) = captured
        command, snapshot, context = request
        target = root / result["source"]
        store = connect(root)
        before = store.snapshot()

        with self.assertRaises(self.core.WriteConflict):
            apply_request(
                store, command, {**snapshot, "versions": {"ledger": "stale"}}, context
            )
        statement = {**snapshot["statements"], "reconciliation": earlier}
        with self.assertRaisesRegex(
            ValueError, "This reconciliation file already exists"
        ):
            apply_request(
                store, command, {**snapshot, "statements": statement}, context
            )
        self.assertFalse(target.exists())

        target.parent.mkdir(exist_ok=True)
        target.write_bytes(b"Fictional collision")
        with self.assertRaisesRegex(ValueError, "Evidence destination already exists"):
            apply_request(store, *request)
        self.assertEqual(target.read_bytes(), b"Fictional collision")
        self.assertEqual(store.snapshot(), before)
        target.unlink()

        saved = apply_request(store, *request)
        self.assertEqual({key: result[key] for key in saved}, saved)
        self.assertEqual(target.read_bytes(), test_readers.CSV)
        statement = {**snapshot["statements"], "decisions": {}}
        with self.assertRaisesRegex(ValueError, "different request"):
            apply_request(
                store, command, {**snapshot, "statements": statement}, context
            )

    def test_overlapping_rows_keep_the_order_of_their_review_candidates(self):
        """Two entries fit both rows of a later statement. The entry of the rows' own day
        comes first, although its ID sorts last."""
        options = deepcopy(test_readers.OPTIONS)
        for column in ("reference", "balance"):
            options["columns"].pop(column)
        sessions = self.setup_bank(options=options)
        later, same_day = "b" * 16, "c" * 16
        path = self.ledger / "data/expenses/2026.json"
        payments = [
            entry(
                identity,
                day,
                "Fictional print order",
                [
                    posting("Expenses:Food", "8.00"),
                    posting(test_readers.BANK, "-8.00"),
                ],
            )
            for identity, day in ((same_day, "2026-01-02"), (later, "2026-01-03"))
        ]
        dump(path, [*self.load()[path], *payments])
        self.checkpoint("Fictional bank payments")
        rows = (
            b"Date,Description,Amount\n"
            b"2026-01-02,Fictional print order,-8.00\n"
            b"2026-01-02,Fictional print order,-8.00\n"
        )
        first = self.read_bank(sessions, rows)
        # No reference or balance distinguishes these two rows. Establish
        # membership explicitly before checking the next period's overlap.
        for item, identity in zip(
            first["plan"]["items"], (later, same_day), strict=True
        ):
            self.assertTrue(item["needs_user"])
            self.assertIsNone(item["entry_id"])
            sessions.decide(
                first["id"],
                item["row"]["serial"],
                dict(action="match", entry_id=identity),
            )
        applied = self.apply_bank(sessions, sessions.get(first["id"]))
        self.assertEqual(applied["result"]["added"], 0)
        path = self.ledger / "data/accounts.json"
        declarations = self.stored("data/accounts.json")
        statement = declarations["accounts"][test_readers.BANK]["statement"]
        statement["options"]["period"]["end"] = "2026-02-28"
        dump(path, declarations)
        self.checkpoint("Next fictional bank period")
        self.apply_bank(sessions, self.read_bank(sessions, rows, "Overlap.csv"))
        (saved,) = [
            row
            for row in self.stored("data/card-statements.json")
            if row["end"] == "2026-02-28"
        ]
        self.assertEqual(
            [(row["entry-id"], row["review-candidates"]) for row in saved["members"]],
            [(None, [same_day, later])] * 2,
        )


if __name__ == "__main__":
    mode, point, folder, *payload = sys.argv[1:]
    root = Path(folder)
    if mode == "rename":
        apply_request(
            connect(root, callbacks=Compatibility(point)),
            *json.loads(Path(payload[0]).read_text()),
        )
    else:
        with patch.object(
            format3_store.Compatibility,
            "fault",
            Compatibility(point).fault,
            create=True,
        ):
            Statements(settings_for(root)).work(Event())
