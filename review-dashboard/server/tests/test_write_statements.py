"""Statement apply and its refusals on a SQLite ledger, and the batch tools for statement files."""

from copy import deepcopy
import json
from pathlib import Path
import threading
from unittest.mock import patch

from support import ledger_files, meta, posting, rule
from extract_statements import export
from organize_statement_pdfs import organize
from reconcile_statement import reconciliation_path
from statement_fixtures import statement_pdf
from statements import StatementTransaction, Statements
from store import dump, empty_entry, load
from test_early_card_rows import PERSONAL_READER, card_text
from test_readers import OPTIONS
from write_case import WriteCase

CARD = "Liabilities:W3:Juniper"
BANK = "Assets:W3:Juniper"
EXPENSE = "Expenses:W3:Juniper"
BILL = "Bills/2027-01-01/Juniper.txt"
RULE = "b3" * 8
KNOWN = "af" * 8
START = "2027-01-01"
END = "2027-01-28"
CSV = b"Date,Description,Amount,Balance,Reference\n2027-01-02,Juniper Supply,-10.00,90.00,W3-1\n"
CARD_TEXT = card_text(
    START, END, [("2027-01-02", "W3-1", "Juniper Supply", "10.00", "Debit")]
)
WRONG_TOTAL = CARD_TEXT.replace("Purchases: 10.00", "Purchases: 11.00")
STALE = "The ledger changed. Upload this statement again to rebuild the checklist."

PERSONA_SENSITIVE = True


class StatementApply(WriteCase):
    def case(self, family, *, bill=False):
        """A new copy of the fictional ledger with one account that has statements:
        a card, a bank account, or a card read by a personal reader ("debt")."""
        self.cases = getattr(self, "cases", 0) + 1
        self.base = Path(self.temporary.name) / f"{family}-{self.cases}"
        self.base.mkdir()
        self.format3_files = None
        self.use_persona()
        self.account = BANK if family == "bank" else CARD
        if family == "bank":
            statement = dict(
                reader="generic-csv",
                options={**OPTIONS, "period": dict(start=START, end=END)},
            )
        else:
            reader = "personal-card" if family == "debt" else "example-card-pdf"
            statement = dict(reader=reader, identifier="5678")
        if family == "debt":
            (self.ledger / "readers").mkdir(exist_ok=True)
            (self.ledger / "readers/personal.py").write_text(PERSONAL_READER)
        documents = load(self.ledger)
        path = self.ledger / "data/accounts.json"
        documents[path]["accounts"].update(
            {
                self.account: meta(
                    kind="bank" if family == "bank" else "card",
                    currency=self.currency,
                    label="Juniper",
                    statement=statement,
                ),
                EXPENSE: dict(category=None),
            }
        )
        documents[path]["accounts"].setdefault("Equity:Opening Balances", {})
        dump(path, documents[path])
        if bill:
            (self.ledger / BILL).parent.mkdir(parents=True, exist_ok=True)
            (self.ledger / BILL).write_text("Fictional bill evidence\n")
            path = self.ledger / "data/forecast.json"
            documents[path].append(
                rule(
                    RULE,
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
                        "evidence": [BILL],
                    },
                )
            )
            dump(path, documents[path])

    def seed_entry(self, day, description, postings):
        entry = empty_entry(
            self.ledger, id=KNOWN, date=day, description=description, postings=postings
        )
        dump(self.ledger / "data/expenses/2027.json", [entry])

    def read(self, settings, *, text=CARD_TEXT, csv_rows=CSV):
        sessions = Statements(settings)
        session = (
            sessions.create(csv_rows, "Juniper.csv")
            if self.account == BANK
            else sessions.create(statement_pdf(text), f"Juniper-{END}.pdf")
        )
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

    def apply(self, settings):
        sessions, session = self.read(settings)
        identity = session["id"]
        self.assertEqual(session["state"], "found", session.get("error"))
        self.decide(sessions, session)
        sessions.queue_apply(identity)
        sessions.work(threading.Event())
        saved = sessions.get(identity)
        self.assertEqual(saved["state"], "applied", saved.get("error"))
        return saved["result"]

    def assert_apply_refused(self, message, change, *, code=None, decide=True):
        """Apply refuses a checklist that `change` altered after it was read, and saves nothing."""

        def run(settings):
            sessions, session = self.read(settings)
            self.assertIn(session["state"], ("found", "review"), session.get("error"))
            if decide:
                session = self.decide(sessions, session)
            change(session, session["plan"]["items"][0])
            with sessions.locked() as (lock, writer):
                StatementTransaction(
                    settings, sessions, session, writer
                ).apply_statement(lock)

        observed = self.write(run, refusals={message: code or "ValueError"})
        self.assertEqual(observed["messages"], [])
        self.assertEqual(observed["files"], self.files())

    def test_card_bank_and_personal_reader_statements_apply(self):
        for family in ("card", "bank", "debt"):
            with self.subTest(family=family):
                self.case(family)
                applied = self.write(self.apply)
                result = applied["result"]
                self.assertEqual(result["added"], 1)
                documents = {
                    path: json.loads(data)
                    for path, data in applied["files"].items()
                    if path.endswith(".json")
                }
                saved = {row["id"]: row for row in documents["data/expenses/2027.json"]}
                self.assertEqual(set(result["entry_ids"]), set(saved))
                self.assertEqual(
                    [
                        (
                            row["date"],
                            row["description"],
                            [(p["account"], p["amount"]) for p in row["postings"]],
                        )
                        for row in saved.values()
                        if row["description"] == "Juniper Supply"
                    ],
                    [
                        (
                            "2027-01-02",
                            "Juniper Supply",
                            [(EXPENSE, "10.00"), (self.account, "-10.00")],
                        )
                    ],
                )
                (summary,) = [
                    row
                    for row in documents["data/card-statements.json"]
                    if row["account"] == self.account
                ]
                self.assertEqual(
                    (summary["start"], summary["end"], summary["source"]),
                    (START, END, result["source"]),
                )
                self.assertTrue(applied["files"][result["source"]])
                (message,) = applied["messages"]
                self.assertTrue(message.startswith("Reconcile Juniper statement"))

    def test_bank_and_card_consume_the_same_saved_bill(self):
        for family in ("card", "bank"):
            with self.subTest(family=family):
                self.case(family, bill=True)
                applied = self.write(self.apply)
                self.assertIn(
                    b'"rule_action":"bill-paid"', b"".join(applied["audit"].values())
                )
                (paid,) = [
                    row
                    for row in json.loads(applied["files"]["data/forecast.json"])
                    if row["id"] == RULE
                ]
                self.assertIsNone(paid["bill"])
                self.assertEqual(paid["date"], "2027-02-02")

    def test_card_apply_refusals_save_nothing(self):
        self.case("card")
        self.seed_entry(
            START,
            "Juniper opening",
            [
                posting(CARD, "0.00", self.currency),
                posting("Equity:Opening Balances", "0.00", self.currency),
            ],
        )
        (self.ledger / "Bills" / END).mkdir(parents=True)
        (self.ledger / "Bills" / END / "Filed.pdf").write_bytes(b"Previous copy")

        def assigned(session, item):
            item.update(rule="exact", needs_user=False, decision=None, entry_id=KNOWN)
            session["plan"]["items"].append(deepcopy(item))

        for kind, message, code, change in (
            (
                "stale",
                STALE,
                "StaleChecklist",
                lambda s, _: s.update(fingerprint="outdated"),
            ),
            (
                "assigned",
                "An entry was assigned more than once",
                "statement_assigned",
                assigned,
            ),
            (
                "unapproved",
                "New row has no approved postings",
                "statement_postings",
                lambda _, item: item.update(
                    needs_user=False, decision=None, postings=None
                ),
            ),
            (
                "filed",
                "A PDF with this name is already filed. Check the existing evidence first.",
                None,
                lambda s, _: s.update(original_name="Filed.pdf"),
            ),
            (
                "unsafe",
                "Evidence directory escapes Bills",
                None,
                lambda s, _: s.update(original_name="../../outside.pdf"),
            ),
            (
                "membership",
                "2027-01-28: summary total-due 11.00 != 10.00",
                None,
                lambda s, _: s["statement"].update(totalDue="11.00"),
            ),
        ):
            with self.subTest(kind=kind):
                self.assert_apply_refused(message, change, code=code)
        with self.subTest(kind="undecided"):
            self.assert_apply_refused(
                "There are undecided statement rows", lambda *_: None, decide=False
            )

    def test_card_apply_refuses_an_existing_reconciliation(self):
        self.case("card")
        path = reconciliation_path(self.ledger, END, CARD, {"label": "Juniper"})
        path.parent.mkdir(exist_ok=True)
        path.write_text("{}\n")
        self.assert_apply_refused(
            "This reconciliation file already exists", lambda *_: None
        )

    def test_bank_apply_refusals_save_nothing(self):
        self.case("bank")
        self.seed_entry(
            "2027-01-02",
            "Juniper Supply",
            [
                posting(EXPENSE, "11.00", self.currency),
                posting(BANK, "-11.00", self.currency),
            ],
        )
        for kind, message, code, change in (
            (
                "pre-start",
                "This statement is entirely covered by opening balances. No entries should be applied.",
                None,
                lambda _, item: item.update(rule="pre_start"),
            ),
            (
                "overlap",
                "An overlapping row needs an existing member",
                "statement_overlap",
                lambda _, item: item.update(
                    rule="overlap", decision=dict(action="pending"), candidates=[]
                ),
            ),
            (
                "unapproved",
                "New row has no approved account",
                "statement_account",
                lambda _, item: item.update(
                    needs_user=False, decision=None, postings=None
                ),
            ),
            (
                "amount",
                "Matched account amount changed since review",
                "statement_amount",
                lambda _, item: item.update(
                    needs_user=False, decision=dict(action="match", entry_id=KNOWN)
                ),
            ),
            (
                "balance",
                "Statement opening − debits + credits differs from closing balance",
                None,
                lambda s, _: s["statement"].update(closingBalance="91.00"),
            ),
        ):
            with self.subTest(kind=kind):
                self.assert_apply_refused(message, change, code=code)

    def test_wrong_totals_stop_at_reading_without_an_agent(self):
        csv_rows = CSV + b"2027-01-03,Juniper Freight,-10.00,91.00,W3-2\n"
        for family, expected in (
            ("card", "printed totals"),
            ("bank", "running balance"),
            ("debt", "purchases"),
        ):
            with self.subTest(family=family):
                self.case(family)

                def run(settings):
                    with patch(
                        "agent.run",
                        side_effect=AssertionError("Wrong totals need no agent"),
                    ):
                        _, session = self.read(
                            settings, text=WRONG_TOTAL, csv_rows=csv_rows
                        )
                    raise ValueError(session["error"])

                observed = self.write(run, refusals=True)
                error = observed["refusal"][1]
                self.assertIn(expected, error.lower())
                self.assertEqual(observed["files"], self.files())


class StatementBatch(WriteCase):
    """The batch tools prepare readable files, before any of them reaches the store."""

    def setUp(self):
        super().setUp()
        self.use_persona()
        self.folder = self.ledger / "data/statements"
        self.folder.mkdir(exist_ok=True)
        self.output = self.folder / "extracted.json"

    def file_pdf(self, path):
        path = self.ledger / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(statement_pdf())

    def list_statements(self, *statements, transactions=()):
        rows = [dict(sourceFile=path, periodEnd=end) for path, end in statements]
        self.output.write_text(
            json.dumps(
                dict(statements=rows, transactions=list(transactions), errors=[])
            )
        )

    def test_export_and_organize(self):
        (self.folder / "Juniper.txt").write_text(CARD_TEXT)
        self.file_pdf("Juniper.pdf")
        self.assertEqual(
            export(self.folder, self.output),
            dict(statementCount=1, transactionCount=1, errorCount=0),
        )
        filed = f"Bills/{END}/Juniper.pdf"
        self.assertEqual(
            organize(self.ledger),
            dict(moved=[{"from": "Juniper.pdf", "to": filed}], statement_count=1),
        )
        self.assertFalse((self.ledger / "Juniper.pdf").exists())
        self.assertEqual((self.ledger / filed).read_bytes(), statement_pdf())
        exported = json.loads(self.output.read_text())
        (statement,), (row,) = exported["statements"], exported["transactions"]
        self.assertEqual(
            (statement["sourceFile"], statement["periodEnd"], row["sourceFile"]),
            (filed, END, filed),
        )
        self.assertEqual(
            (row["date"], row["serialNumber"], row["amount"], row["direction"]),
            ("2027-01-02", "W3-1", "10.00", "Debit"),
        )

    def assert_refused(self, error, message, tool, *arguments):
        before = ledger_files(self.ledger)
        with self.assertRaisesRegex(error, message):
            tool(*arguments)
        self.assertEqual(ledger_files(self.ledger), before)

    def test_export_refusals_write_nothing(self):
        (self.folder / "Juniper.txt").write_text(CARD_TEXT)
        self.assert_refused(
            FileNotFoundError,
            "absent",
            export,
            self.folder,
            self.folder / "absent/extracted.json",
        )
        (self.folder / "Juniper.txt").write_text(WRONG_TOTAL)
        self.list_statements(("Juniper.pdf", END))
        self.assert_refused(
            ValueError, "Juniper.txt: .*11.00", export, self.folder, self.output
        )

    def test_organize_refusals_move_nothing(self):
        filed = f"Bills/{END}/Juniper.pdf"
        self.list_statements(("Juniper.pdf", END))
        self.assert_refused(
            FileNotFoundError,
            "Statement PDF not found: .*Juniper.pdf",
            organize,
            self.ledger,
        )
        self.file_pdf(filed)
        self.file_pdf("Juniper.pdf")
        self.assert_refused(
            FileExistsError,
            f"Refusing to overwrite existing statement PDF: .*{filed}",
            organize,
            self.ledger,
        )
        (self.ledger / "Juniper.pdf").unlink()
        self.list_statements((filed, END), ("Juniper.pdf", "2027-01-31"))
        self.assert_refused(
            ValueError,
            "Duplicate statement filename maps to multiple dates: Juniper.pdf",
            organize,
            self.ledger,
        )
        self.list_statements((filed, END), transactions=[dict(sourceFile="Other.pdf")])
        self.assert_refused(
            ValueError,
            "Transaction references an unknown statement PDF: Other.pdf",
            organize,
            self.ledger,
        )

    def test_organize_undoes_its_moves_when_it_cannot_write_the_list(self):
        self.list_statements(("Juniper.pdf", END))
        self.file_pdf("Juniper.pdf")
        with patch(
            "organize_statement_pdfs.write_text",
            side_effect=RuntimeError("Injected failure to write the list"),
        ):
            self.assert_refused(
                RuntimeError,
                "Injected failure to write the list",
                organize,
                self.ledger,
            )
        self.assertFalse((self.ledger / "Bills" / END).exists())
