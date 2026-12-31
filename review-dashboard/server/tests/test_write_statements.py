"""Statement apply and its refusals on a SQLite ledger."""

from copy import deepcopy
import json
from pathlib import Path
import threading
from unittest.mock import patch

from support import meta, posting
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
KNOWN = "af" * 8
OPENED = "ae" * 8
EQUITY = "Equity:Opening Balances"
START = "2027-01-01"
END = "2027-01-28"
CSV = b"Date,Description,Amount,Balance,Reference\n2027-01-02,Juniper Supply,-10.00,90.00,W3-1\n"
CARD_TEXT = card_text(
    START, END, [("2027-01-02", "W3-1", "Juniper Supply", "10.00", "Debit")]
)
WRONG_TOTAL = CARD_TEXT.replace("Purchases: 10.00", "Purchases: 11.00")
STALE = "The ledger changed. Open this statement again to rebuild its checklist."

PERSONA_SENSITIVE = True


class StatementApply(WriteCase):
    def case(self, family):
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

    def seed_entry(self, day, description, postings):
        entry = empty_entry(
            self.ledger, id=KNOWN, date=day, description=description, postings=postings
        )
        dump(self.ledger / "data/expenses/2027.json", [entry])

    def read(self, settings, *, text=CARD_TEXT, csv_rows=CSV, end=END):
        sessions = Statements(settings)
        session = (
            sessions.create(csv_rows, "Juniper.csv")
            if self.account == BANK
            else sessions.create(statement_pdf(text), f"Juniper-{end}.pdf")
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
            with sessions.locked() as writer:
                StatementTransaction(
                    settings, sessions, session, writer
                ).apply_statement()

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

    def test_one_charge_can_pay_for_orders_saved_together(self):
        for family in ("card", "bank", "debt"):
            with self.subTest(family=family):
                self.case(family)
                opening = "100.00" if family == "bank" else "0.00"
                entries = [
                    (OPENED, START, [(self.account, opening), (EQUITY, "-" + opening)]),
                    (
                        KNOWN,
                        "2027-01-02",
                        [(EXPENSE, "10.00")]
                        + [(self.account, amount) for amount in ("-4.00", "-6.00")],
                    ),
                ]
                dump(
                    self.ledger / "data/expenses/2027.json",
                    [
                        empty_entry(
                            self.ledger,
                            id=identity,
                            date=day,
                            description="Juniper Supply",
                            postings=[
                                posting(account, amount, self.currency)
                                for account, amount in postings
                            ],
                        )
                        for identity, day, postings in entries
                    ],
                )
                applied = self.write(self.apply)
                self.assertEqual(applied["result"]["added"], 0)
                self.assertIn(KNOWN, applied["result"]["entry_ids"])
                (saved,) = [
                    entry
                    for entry in json.loads(applied["files"]["data/expenses/2027.json"])
                    if entry["id"] == KNOWN
                ]
                self.assertEqual(
                    [p["amount"] for p in saved["postings"]],
                    ["10.00", "-4.00", "-6.00"],
                )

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

    def upload(self):
        """The file `read` uploads, and its name."""
        if self.account == BANK:
            return CSV, "Juniper.csv"
        return statement_pdf(CARD_TEXT), f"Juniper-{END}.pdf"

    def apply_twice(self, settings):
        """Apply, with another reading of the statement open; then upload it once more."""
        sessions, other = self.read(settings)
        result = self.apply(settings)
        self.assertEqual(sessions.get(other["id"])["state"], "already_filed")
        _, again = self.read(settings)
        self.assertEqual(again["state"], "already_filed", again.get("error"))
        return result

    def bills(self, observed):
        return {
            path: data
            for path, data in observed["files"].items()
            if path.startswith(f"Bills/{END}/")
        }

    def test_a_statement_filed_by_hand_is_used_and_never_copied_or_applied_twice(self):
        for family in ("card", "bank"):
            with self.subTest(family=family):
                self.case(family)
                data, name = self.upload()
                # A different file has the statement's name; the owner filed it under another.
                named, filed = f"Bills/{END}/{name}", f"Bills/{END}/By hand.pdf"
                for path, body in ((named, b"Another file"), (filed, data)):
                    (self.ledger / path).parent.mkdir(parents=True, exist_ok=True)
                    (self.ledger / path).write_bytes(body)
                entry = empty_entry(
                    self.ledger,
                    id=KNOWN,
                    date=START,
                    description="Juniper papers",
                    postings=[
                        posting(EXPENSE, "1.00", self.currency),
                        posting("Equity:Opening Balances", "-1.00", self.currency),
                    ],
                )
                entry["evidence"] = [named, filed]
                dump(self.ledger / "data/expenses/2027.json", [entry])
                applied = self.write(self.apply_twice)
                self.assertEqual(applied["result"]["source"], filed)
                self.assertEqual(
                    self.bills(applied), {named: b"Another file", filed: data}
                )
                self.assertEqual(len(applied["messages"]), 1)

    def test_another_file_with_the_statement_name_leaves_it_a_free_name(self):
        for family in ("card", "bank"):
            with self.subTest(family=family):
                self.case(family)
                _, name = self.upload()
                named = f"Bills/{END}/{name}"
                stem, suffix = name.rsplit(".", 1)
                (self.ledger / named).parent.mkdir(parents=True)
                (self.ledger / named).write_bytes(b"Another file")
                self.seed_entry(
                    START,
                    "Juniper papers",
                    [
                        posting(EXPENSE, "1.00", self.currency),
                        posting("Equity:Opening Balances", "-1.00", self.currency),
                    ],
                )
                path = self.ledger / "data/expenses/2027.json"
                rows = json.loads(path.read_text())
                rows[0]["evidence"] = [named]
                dump(path, rows)
                applied = self.write(self.apply_twice)
                self.assertEqual(
                    applied["result"]["source"], f"Bills/{END}/{stem}-2.{suffix}"
                )
                self.assertEqual(self.bills(applied)[named], b"Another file")
                self.assertEqual(len(self.bills(applied)), 2)

    def test_a_file_put_in_bills_while_the_owner_decides_does_not_stop_apply(self):
        """No entry cites the file, so only the ledger folder has it."""
        for family in ("card", "bank"):
            for same in (True, False):
                with self.subTest(family=family, same=same):
                    self.case(family)
                    data, name = self.upload()
                    stem, suffix = name.rsplit(".", 1)
                    body = data if same else b"Another file"
                    queue = Statements.queue_apply

                    def put(
                        sessions, *args, name=name, body=body, queue=queue, **kwargs
                    ):
                        path = sessions.settings.ledger / "Bills" / END / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(body)
                        return queue(sessions, *args, **kwargs)

                    with patch.object(Statements, "queue_apply", put):
                        applied = self.write(self.apply)
                    expected = name if same else f"{stem}-2.{suffix}"
                    self.assertEqual(
                        applied["result"]["source"], f"Bills/{END}/{expected}"
                    )
                    folder = self.base / f"written-{self.copies}/Bills/{END}"
                    self.assertEqual((folder / name).read_bytes(), body)
                    self.assertEqual(
                        sorted(path.name for path in folder.iterdir()),
                        sorted({name, expected}),
                    )
                    self.assertEqual(
                        list(self.bills(applied)), [f"Bills/{END}/{expected}"]
                    )

    def test_an_identical_file_a_statement_cannot_name_is_left_alone(self):
        for family, others in (
            ("card", ["By hand.PDF"]),
            ("bank", ["export.csv~", "Acct. 1234 export"]),
        ):
            for other in others:
                with self.subTest(other=other):
                    self.case(family)
                    data, name = self.upload()
                    path = self.ledger / f"Bills/{END}/{other}"
                    path.parent.mkdir(parents=True)
                    path.write_bytes(data)
                    applied = self.write(self.apply)
                    self.assertEqual(applied["result"]["source"], f"Bills/{END}/{name}")

    def test_a_pdf_statement_with_a_capital_extension_is_filed(self):
        self.case("card")
        _, name = self.upload()
        create = Statements.create

        def capital(sessions, data, name):
            return create(sessions, data, name.removesuffix(".pdf") + ".PDF")

        with patch.object(Statements, "create", capital):
            applied = self.write(self.apply)
        self.assertEqual(applied["result"]["source"], f"Bills/{END}/{name}")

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

                def run(settings, family=family):
                    with (
                        patch(
                            "agent.run",
                            side_effect=AssertionError("Wrong totals need no agent"),
                        ) as agent,
                        patch("statements.plan") as match,
                    ):
                        _, session = self.read(
                            settings, text=WRONG_TOTAL, csv_rows=csv_rows
                        )
                        if family == "card":
                            self.assertEqual(session["state"], "couldnt_read")
                            self.assertTrue(
                                session["error"].startswith(
                                    "The printed totals don’t add up, so nothing was saved. "
                                ),
                                session["error"],
                            )
                        agent.assert_not_called()
                        match.assert_not_called()
                    raise ValueError(session["error"])

                observed = self.write(run, refusals=True)
                error = observed["refusal"][1]
                self.assertIn(expected, error.lower())
                self.assertEqual(observed["files"], self.files())
