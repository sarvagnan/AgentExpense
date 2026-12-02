"""Compare the normal statement writers on synthetic format 2 ledgers."""

from copy import deepcopy
from dataclasses import replace
from itertools import count, product
import json
import os
from pathlib import Path
import shutil
import threading
import unittest
from unittest.mock import patch

from support import APPLICATION, meta, rule
from extract_statements import export
from ledger_lock import ledger_lock
from organize_statement_pdfs import organize
from reconcile_statement import reconciliation_path
from statement_fixtures import statement_pdf
from statements import StatementTransaction, Statements
from store import dump, empty_entry, load, posting
from test_early_card_rows import PERSONAL_READER, card_text
from test_readers import OPTIONS
from transactions import jj
from write_parity import NOW, WriteParity, files

CARD = "Liabilities:W3:Juniper"
BANK = "Assets:W3:Juniper"
EXPENSE = "Expenses:W3:Juniper"
SOURCE = "Bills/2027-01-01/Juniper.txt"
END = "2027-01-28"
CSV = b"Date,Description,Amount,Balance,Reference\n2027-01-02,Juniper Supply,-10.00,90.00,W3-1\n"
PERSONAS = ("asha", "empty", "jordan", "sam")

PERSONA_SENSITIVE = True


class StatementParity(WriteParity):
    def case(self, family, persona="empty", *, bill=False):
        self.base = (
            Path(self.temporary.name)
            / f"{persona}-{family}-{len(list(Path(self.temporary.name).iterdir()))}"
        )
        self.base.mkdir()
        self.ledger = self.base / "ledger"
        shutil.copytree(
            APPLICATION / "fixtures/ledgers" / persona,
            self.ledger,
            ignore=shutil.ignore_patterns(
                ".git", ".jj", "drafts", ".lock", "expense_ledger.ledger"
            ),
        )
        (self.ledger / ".gitignore").write_text(
            "/drafts/\n/.lock\n/expense_ledger.ledger\n"
        )
        self.settings = replace(self.settings, ledger=self.ledger)
        self.jj("git", "init", "--colocate", str(self.ledger), at=self.base)
        self.currency = json.loads((self.ledger / "ledger.json").read_text())[
            "defaultCurrency"
        ]
        self.account = BANK if family == "bank" else CARD
        docs = load(self.ledger)
        declarations = docs[self.ledger / "data/accounts.json"]
        options = {**OPTIONS, "period": dict(start="2027-01-01", end=END)}
        kind = "bank" if family == "bank" else "card"
        reader = (
            "generic-csv"
            if kind == "bank"
            else "personal-card"
            if family == "debt"
            else "example-card-pdf"
        )
        if family == "debt":
            (self.ledger / "readers").mkdir(exist_ok=True)
            (self.ledger / "readers/personal.py").write_text(PERSONAL_READER)
        config = (
            dict(reader=reader, options=options)
            if kind == "bank"
            else dict(reader=reader, identifier="5678")
        )
        declarations["accounts"].update(
            {
                self.account: meta(
                    kind=kind, currency=self.currency, label="Juniper", statement=config
                ),
                EXPENSE: dict(category=None),
            }
        )
        dump(self.ledger / "data/accounts.json", declarations)
        if bill:
            (self.ledger / SOURCE).parent.mkdir(parents=True, exist_ok=True)
            (self.ledger / SOURCE).write_text("Fictional bill evidence\n")
            path = self.ledger / "data/forecast.json"
            docs[path].append(
                rule(
                    "b3" * 8,
                    "2027-01-02",
                    "Juniper Supply",
                    [
                        posting(EXPENSE, "10.00", self.currency),
                        posting(self.account, "-10.00", self.currency),
                    ],
                    amount="varies",
                    bill={
                        "amount": "10.00",
                        "received": "2027-01-01",
                        "pay-by": None,
                        "occurrence": "2027-01-02",
                        "evidence": [SOURCE],
                    },
                )
            )
            dump(path, docs[path])
        self.checkpoint("Fictional statement parity baseline")

    def read(self, settings, *, second=False, text=None, csv_rows=CSV):
        sessions = Statements(settings)
        if self.account == BANK:
            session = sessions.create(csv_rows, "Juniper.csv")
        else:
            start, end = ("2027-01-29", "2027-02-27") if second else ("2027-01-01", END)
            text = text or card_text(
                start,
                end,
                [
                    (
                        "2027-02-01" if second else "2027-01-02",
                        "W3-2" if second else "W3-1",
                        "Juniper Supply",
                        "10.00",
                        "Debit",
                    )
                ],
                previous="10.00" if second else "0.00",
            )
            session = sessions.create(statement_pdf(text), f"Juniper-{end}.pdf")
        session["assigned_account"] = self.account
        sessions.put(session)
        sessions.read(session)
        return sessions, sessions.get(session["id"])

    def decide(self, sessions, session):
        for item in session["plan"]["items"]:
            if item["needs_user"]:
                sessions.decide(
                    session["id"],
                    item["row"]["serial"],
                    dict(action="account", account=EXPENSE),
                )
        return sessions.get(session["id"])

    def compare(self, run, **options):
        def invoke(settings):
            identities = count(1)

            def allocate(used):
                while (identity := f"{next(identities):016x}") in used:
                    pass
                used.add(identity)
                return identity

            with (
                patch("statements.now", return_value=NOW.isoformat()),
                patch("statements.RECOVERY_HOURS", 24 * 365),
                patch("statements.new_id", allocate),
                patch("bank_statements.new_id", allocate),
                patch("statement_commands.new_id", allocate),
            ):
                return run(settings)

        return self.compare_write(invoke, **options)

    def run_apply(self, settings, *, first_run=False):
        sessions, session = self.read(settings)
        identity = session["id"]
        self.assertEqual(session["state"], "found", session.get("error"))
        if first_run:
            sessions.first_run_import([identity])
        else:
            self.decide(sessions, session)
            sessions.queue_apply(identity)
        sessions.work(threading.Event())
        saved = sessions.get(identity)
        self.assertEqual(saved["state"], "applied", saved.get("error"))
        return saved["result"]

    def test_card_bank_and_debt_apply_on_each_persona(self):
        for persona in PERSONAS:
            for family in ("card", "bank", "debt"):
                with self.subTest(persona=persona, family=family):
                    self.case(family, persona)
                    applied = self.compare(self.run_apply)
                    self.assertEqual(applied["result"]["added"], 1)
                    self.assertEqual(
                        len(applied["result"]["entry_ids"]),
                        3 if family == "bank" else 2,
                    )
                    self.assertTrue(applied["files"][applied["result"]["source"]])

    def test_first_run_import_on_each_persona(self):
        for persona in PERSONAS:
            for family in ("card", "bank"):
                with self.subTest(persona=persona, family=family):
                    self.case(family, persona)
                    applied = self.compare(
                        lambda settings: self.run_apply(settings, first_run=True)
                    )
                    self.assertEqual(applied["result"]["added"], 1)
                    self.assertIn(
                        b'"by":"first run"', b"".join(applied["audit"].values())
                    )

    def test_first_run_replans_next_statement_after_apply(self):
        self.case("card")

        def run(settings):
            sessions, earlier = self.read(settings)
            _, later = self.read(settings, second=True)
            identities = [later["id"], earlier["id"]]
            queued = sessions.first_run_import(identities)
            self.assertEqual([s["id"] for s in queued], list(reversed(identities)))
            for _ in range(3):
                self.assertTrue(sessions.work(threading.Event()))
            self.assertEqual(sessions.get(earlier["id"])["state"], "applied")
            self.assertEqual(sessions.get(later["id"])["state"], "applied")
            return sessions.get(later["id"])["result"]

        self.compare(run, plans=2)

    def test_bank_and_card_consume_the_same_saved_bill(self):
        for family in ("card", "bank"):
            with self.subTest(family=family):
                self.case(family, bill=True)
                applied = self.compare(self.run_apply)
                self.assertIn(
                    b'"rule_action":"bill-paid"', b"".join(applied["audit"].values())
                )
                self.assertIsNone(
                    json.loads(applied["files"]["data/forecast.json"])[0]["bill"]
                )

    def test_apply_refusals_leave_no_statement_commit(self):
        cases = [
            (
                "stale",
                "The ledger changed. Upload this statement again to rebuild the checklist.",
                None,
                0,
            ),
            ("undecided", "There are undecided statement rows", None, 0),
            (
                "assigned",
                "An entry was assigned more than once",
                "statement_assigned",
                1,
            ),
            ("unapproved", "New row has no approved postings", "statement_postings", 1),
            (
                "filed",
                "A PDF with this name is already filed. Check the existing evidence first.",
                None,
                0,
            ),
            ("unsafe", "Evidence directory escapes Bills", None, 0),
            ("reconciliation", "This reconciliation file already exists", None, 0),
            (
                "membership",
                "The checked statement change failed; nothing was applied.",
                None,
                1,
            ),
        ]
        for persona, (kind, message, code, plans) in product(PERSONAS, cases):
            with self.subTest(persona=persona, kind=kind):
                self.case("card", persona)
                if kind == "filed":
                    target = self.ledger / "Bills" / END / f"Juniper-{END}.pdf"
                    target.parent.mkdir(parents=True)
                    target.write_bytes(b"Previous fixture copy")
                    self.checkpoint("Unrelated fictional evidence")
                if kind == "assigned":
                    path = self.ledger / "data/accounts.json"
                    declarations = load(self.ledger)[path]
                    declarations["accounts"]["Equity:Opening Balances"] = {}
                    dump(path, declarations)
                    opening = empty_entry(
                        self.ledger,
                        id="af" * 8,
                        date="2027-01-01",
                        description="Juniper opening",
                        postings=[
                            posting(CARD, "0.00", self.currency),
                            posting("Equity:Opening Balances", "0.00", self.currency),
                        ],
                    )
                    dump(self.ledger / "data/expenses/2027.json", [opening])
                    self.checkpoint("Fictional card opening")
                if kind == "reconciliation":
                    target = reconciliation_path(
                        self.ledger, END, CARD, {"label": "Juniper"}
                    )
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text("{}\n")
                    self.checkpoint("Previously written fictional reconciliation")

                def run(settings):
                    sessions, session = self.read(settings)
                    self.assertIn(
                        session["state"], ("found", "review"), session.get("error")
                    )
                    session = (
                        self.decide(sessions, session)
                        if kind != "undecided"
                        else session
                    )
                    item = session["plan"]["items"][0]
                    if kind == "stale":
                        session["fingerprint"] = "outdated"
                    if kind == "unsafe":
                        session["original_name"] = "../../outside.pdf"
                    if kind == "assigned":
                        item.update(
                            rule="exact",
                            needs_user=False,
                            decision=None,
                            entry_id="af" * 8,
                        )
                        session["plan"]["items"].append(deepcopy(item))
                    if kind == "unapproved":
                        item.update(needs_user=False, decision=None, postings=None)
                    if kind == "membership":
                        session["statement"]["totalDue"] = "11.00"
                    with ledger_lock(settings.ledger) as lock:
                        StatementTransaction(
                            settings, sessions, session
                        ).apply_statement(lock)

                result = self.compare(
                    run, plans=plans, refusals={message: code} if code else None
                )
                self.assertIn(message, result["refusal"][1])
                self.assertFalse(result["messages"])

    def test_bank_row_disposition_and_balance_refusals(self):
        cases = [
            (
                "pre-start",
                "This statement is entirely covered by opening balances. No entries should be applied.",
                None,
                0,
            ),
            (
                "overlap",
                "An overlapping row needs an existing member",
                "statement_overlap",
                1,
            ),
            ("unapproved", "New row has no approved account", "statement_account", 1),
            (
                "amount",
                "Matched account amount changed since review",
                "statement_amount",
                1,
            ),
            (
                "balance",
                "The checked statement change failed; nothing was applied.",
                None,
                1,
            ),
        ]
        for persona, (kind, message, code, plans) in product(PERSONAS, cases):
            with self.subTest(persona=persona, kind=kind):
                self.case("bank", persona)
                if kind == "amount":
                    entry = empty_entry(
                        self.ledger,
                        id="af" * 8,
                        date="2027-01-02",
                        description="Juniper Supply",
                        postings=[
                            posting(EXPENSE, "11.00", self.currency),
                            posting(BANK, "-11.00", self.currency),
                        ],
                    )
                    dump(self.ledger / "data/expenses/2027.json", [entry])
                    self.checkpoint("Fictional bank movement")

                def run(settings):
                    sessions, session = self.read(settings)
                    session = self.decide(sessions, session)
                    item = session["plan"]["items"][0]
                    if kind == "pre-start":
                        item["rule"] = "pre_start"
                    if kind == "overlap":
                        item.update(
                            rule="overlap",
                            decision=dict(action="pending"),
                            candidates=[],
                        )
                    if kind == "unapproved":
                        item.update(needs_user=False, decision=None, postings=None)
                    if kind == "amount":
                        item.update(
                            needs_user=False,
                            decision=dict(action="match", entry_id="af" * 8),
                        )
                    if kind == "balance":
                        session["statement"]["closingBalance"] = "91.00"
                    with ledger_lock(settings.ledger) as lock:
                        StatementTransaction(
                            settings, sessions, session
                        ).apply_statement(lock)

                result = self.compare(
                    run, plans=plans, refusals={message: code} if code else None
                )
                self.assertIn(message, result["refusal"][1])
                self.assertFalse(result["messages"])

    def test_reader_totals_refuse_before_apply_on_each_persona(self):
        for persona, family in product(PERSONAS, ("card", "bank", "debt")):
            with self.subTest(persona=persona, family=family):
                self.case(family, persona)
                text = card_text(
                    "2027-01-01",
                    END,
                    [("2027-01-02", "W3-1", "Juniper Supply", "10.00", "Debit")],
                )
                text = text.replace("Purchases: 10.00", "Purchases: 11.00")
                csv_rows = CSV + b"2027-01-03,Juniper Freight,-10.00,91.00,W3-2\n"

                def run(settings):
                    with patch(
                        "agent.run",
                        side_effect=AssertionError(
                            "totals refusal cannot invoke an agent"
                        ),
                    ):
                        if family == "card":
                            sessions, session = self.read(settings, text=text)
                            self.assertEqual(session["failure_reason"], "check_failed")
                            with self.assertRaisesRegex(
                                ValueError, "not ready to import"
                            ):
                                sessions.first_run_import([session["id"]])
                            return dict(error=session["error"])
                        return self.read(settings, text=text, csv_rows=csv_rows)

                result = self.compare(run, plans=0)
                error = (
                    result["result"]["error"]
                    if family == "card"
                    else result["refusal"][1]
                )
                expected = {
                    "card": "printed totals",
                    "bank": "running balance",
                    "debt": "purchases",
                }
                self.assertIn(expected[family], error.lower())
                self.assertFalse(result["messages"])

    def test_dirty_ledger_defers_first_run_apply(self):
        def run(settings):
            sessions, session = self.read(settings)
            sessions.first_run_import([session["id"]])
            (settings.ledger / "README.md").write_text("Concurrent fictional change\n")
            sessions.work(threading.Event())
            after = sessions.get(session["id"])
            return dict(state=after["state"], waiting=after["waiting"])

        for persona in PERSONAS:
            with self.subTest(persona=persona):
                self.case("card", persona)
                result = self.compare(run, plans=0, expect_clean=False)
                self.assertEqual(
                    result["result"],
                    dict(
                        state="applying",
                        waiting="Waiting for other ledger changes to finish.",
                    ),
                )
                self.assertFalse(result["messages"])

    def test_file_copy_and_commit_receipt_faults_roll_back(self):
        for family in ("card", "bank"):
            for fault in ("file-copy", "receipt"):
                with self.subTest(family=family, fault=fault):
                    self.case(family)
                    before = files(self.ledger)

                    def run(settings):
                        sessions, session = self.read(settings)
                        session = self.decide(sessions, session)
                        if fault == "file-copy":
                            copyfile = shutil.copyfile

                            def copy_then_fail(source, target, *args, **kwargs):
                                copyfile(source, target, *args, **kwargs)
                                raise RuntimeError("Injected post-copy fault")

                            injection = patch(
                                "shutil.copyfile", side_effect=copy_then_fail
                            )
                        else:
                            put = sessions.put

                            def reject_receipt(value, **options):
                                if value.get("committed_result"):
                                    raise RuntimeError("Injected result write fault")
                                return put(value, **options)

                            injection = patch.object(
                                sessions, "put", side_effect=reject_receipt
                            )
                        with injection, ledger_lock(settings.ledger) as lock:
                            StatementTransaction(
                                settings, sessions, session
                            ).apply_statement(lock)

                    result = self.compare(run)
                    self.assertIn("Injected", result["refusal"][1])
                    self.assertEqual(result["files"], before)
                    self.assertFalse(result["messages"])

    def test_first_run_post_copy_failure_rolls_back(self):
        self.case("card")
        before = files(self.ledger)
        copyfile = shutil.copyfile

        def run(settings):
            sessions, session = self.read(settings)
            identity = session["id"]
            sessions.first_run_import([identity])

            def fail_after_copy(source, target):
                copyfile(source, target)
                raise RuntimeError("Injected first-run filing failure")

            with patch("shutil.copyfile", side_effect=fail_after_copy):
                sessions.work(threading.Event())
            failed = sessions.get(identity)
            return dict(state=failed["state"], error=failed["error"])

        result = self.compare(run)
        self.assertEqual(
            result["result"],
            dict(state="failed", error="Injected first-run filing failure"),
        )
        self.assertEqual(result["files"], before)
        self.assertFalse(result["messages"])

    def test_cleanup_failure_preserves_commit_and_retries_upload_cleanup(self):
        for family in ("card", "bank"):
            with self.subTest(family=family):
                self.case(family)

                def run(settings):
                    sessions, session = self.read(settings)
                    identity = session["id"]
                    self.decide(sessions, session)
                    sessions.queue_apply(identity)
                    folder = sessions.folder(identity)
                    journal = folder / "transaction.json"
                    unlink = Path.unlink

                    def fail(path, **options):
                        if path == journal:
                            raise OSError("Injected statement journal cleanup fault")
                        return unlink(path, **options)

                    with (
                        patch.object(Path, "unlink", fail),
                        self.assertLogs("transactions", level="WARNING"),
                    ):
                        sessions.work(threading.Event())
                    self.assertTrue(journal.is_file())
                    self.assertTrue(
                        (folder / ("read" + session["file_suffix"])).is_file()
                    )
                    result = sessions.get(identity)["result"]
                    self.assertTrue((settings.ledger / result["source"]).is_file())
                    sessions.work(threading.Event())
                    self.assertFalse(journal.exists())
                    self.assertFalse(
                        (folder / ("read" + session["file_suffix"])).exists()
                    )
                    return result

                self.compare(run)

    def test_clean_revision_is_pinned_before_planning(self):
        import statement_commands

        for module, operation in (
            (self.core, "plan_write"),
            (statement_commands, "check_card_additions"),
        ):
            with (
                self.subTest(operation=operation),
                patch.dict(os.environ, EXPENSES_CORE="1"),
            ):
                self.case("card")
                original = getattr(module, operation)
                sessions, session = self.read(self.settings)
                session = self.decide(sessions, session)
                tx = StatementTransaction(self.settings, sessions, session)
                with ledger_lock(self.ledger) as lock:
                    self.assertTrue(tx.clean())
                    revision = tx.baseline

                    def concurrent_change(*args):
                        result = original(*args)
                        jj(self.ledger, "new", revision["main"])
                        return result

                    with patch.object(module, operation, side_effect=concurrent_change):
                        with self.assertRaisesRegex(ValueError, "The ledger changed"):
                            tx.apply_statement(lock)
                self.assertFalse(tx.journal.exists())
                self.assertFalse((self.ledger / "Bills" / END).exists())

    def test_export_and_organize_on_each_persona(self):
        for persona in PERSONAS:
            with self.subTest(persona=persona):
                self.case("card", persona)
                name = "Juniper.pdf"
                source = "data/statements"
                (self.ledger / source).mkdir(exist_ok=True)
                (self.ledger / source / "Juniper.txt").write_text(
                    card_text(
                        "2027-01-01",
                        END,
                        [("2027-01-02", "W3-1", "Juniper Supply", "10.00", "Debit")],
                    )
                )
                (self.ledger / name).write_bytes(statement_pdf())
                self.checkpoint("Batch preparation input")

                def run(settings):
                    folder = settings.ledger / source
                    return dict(
                        export=export(folder, folder / "extracted.json"),
                        organize=organize(settings.ledger),
                    )

                result = self.compare(run, plans=2, expect_clean=False)["result"]
                self.assertEqual(result["export"]["transactionCount"], 1)
                self.assertEqual(
                    result["organize"]["moved"],
                    [{"from": name, "to": f"Bills/{END}/{name}"}],
                )

    def test_batch_refusals_preserve_the_baseline(self):
        kinds = ("totals", "output", "duplicate", "missing", "existing", "unknown")
        for persona, kind in product(PERSONAS, kinds):
            with self.subTest(persona=persona, kind=kind):
                self.case("card", persona)
                folder = self.ledger / "data/statements"
                folder.mkdir(exist_ok=True)
                statements = [dict(sourceFile="Juniper.pdf", periodEnd=END)]
                rows = []
                if kind == "duplicate":
                    statements = [
                        dict(sourceFile=f"Bills/{END}/Juniper.pdf", periodEnd=END),
                        dict(sourceFile="Juniper.pdf", periodEnd="2027-01-31"),
                    ]
                if kind == "unknown":
                    statements = [
                        dict(sourceFile=f"Bills/{END}/Juniper.pdf", periodEnd=END)
                    ]
                    rows = [dict(sourceFile="Other.pdf")]
                if kind == "existing":
                    (self.ledger / "Juniper.pdf").write_bytes(statement_pdf())
                if kind in ("duplicate", "existing", "unknown"):
                    target = self.ledger / "Bills" / END / "Juniper.pdf"
                    target.parent.mkdir(parents=True)
                    target.write_bytes(statement_pdf())
                if kind == "totals":
                    (folder / "Juniper.txt").write_text(
                        card_text(
                            "2027-01-01",
                            END,
                            [
                                (
                                    "2027-01-02",
                                    "W3-1",
                                    "Juniper Supply",
                                    "10.00",
                                    "Debit",
                                )
                            ],
                        ).replace("Purchases: 10.00", "Purchases: 11.00")
                    )
                output = folder / "extracted.json"
                output.write_text(
                    json.dumps(
                        dict(statements=statements, transactions=rows, errors=[])
                    )
                )
                self.checkpoint("Fictional refused batch")
                before = files(self.ledger)

                def run(settings):
                    folder = settings.ledger / "data/statements"
                    try:
                        if kind == "totals":
                            return export(folder, folder / "extracted.json")
                        if kind == "output":
                            return export(folder, folder / "absent" / "extracted.json")
                        return organize(settings.ledger)
                    except (ValueError, OSError) as error:
                        # The two ledger clones have deliberately different roots.
                        return {
                            "error": str(error).replace(
                                str(settings.ledger), "<ledger>"
                            )
                        }

                result = self.compare(run, plans=0 if kind == "totals" else 1)
                self.assertIn("error", result["result"])
                self.assertEqual(result["files"], before)

    def test_terminal_publish_fault_preserves_previous_export(self):
        self.case("card")
        folder = self.ledger / "data/statements"
        folder.mkdir(exist_ok=True)
        (folder / "Juniper.txt").write_text(
            card_text(
                "2027-01-01",
                END,
                [("2027-01-02", "W3-1", "Juniper Supply", "10.00", "Debit")],
            )
        )
        (folder / "extracted.json").write_text("{}\n")
        self.checkpoint("Fictional export inputs")
        before = files(self.ledger)

        def run(settings):
            folder = settings.ledger / "data/statements"
            output = folder / "extracted.json"
            replace_file = Path.replace

            def fail(path, target):
                if target == output:
                    raise RuntimeError("Injected export publication failure")
                return replace_file(path, target)

            with patch.object(Path, "replace", fail):
                return export(folder, output)

        result = self.compare(run)
        self.assertIn("Injected export publication failure", result["refusal"][1])
        self.assertEqual(result["files"], before)

    def test_organizer_undoes_moves_when_publication_fails(self):
        self.case("card")
        folder = self.ledger / "data/statements"
        folder.mkdir(exist_ok=True)
        output = folder / "extracted.json"
        output.write_text(
            json.dumps(
                dict(
                    statements=[dict(sourceFile="Juniper.pdf", periodEnd=END)],
                    transactions=[],
                    errors=[],
                )
            )
        )
        (self.ledger / "Juniper.pdf").write_bytes(statement_pdf())
        self.checkpoint("Fictional organizer inputs")
        before = files(self.ledger)
        with (
            patch.dict(os.environ, EXPENSES_CORE="1"),
            patch(
                "organize_statement_pdfs.write_text",
                side_effect=RuntimeError("Injected organizer publication failure"),
            ),
            self.assertRaisesRegex(
                RuntimeError, "Injected organizer publication failure"
            ),
        ):
            organize(self.ledger)
        self.assertEqual(files(self.ledger), before)
        self.assertFalse((self.ledger / "Bills" / END).exists())


if __name__ == "__main__":
    unittest.main()
