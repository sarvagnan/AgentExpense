import os

"""Versioned readers on wholly fictional sources; never run an agent/model."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from decimal import Decimal
import threading
import unittest
from unittest.mock import patch

from persona_guard import persona_sensitive
from support import APPLICATION, Fixture, build, meta, entry as store_entry, posting
from statement_readers import Registry, check_statement
from statements import Statements
from store import load, dump, entries
from audit import records
from format3_store import pinned_export
from check_store import check_card_statements


OPTIONS = dict(
    columns=dict(
        date="Date",
        description="Description",
        amount="Amount",
        balance="Balance",
        reference="Reference",
    ),
    period=dict(start="2026-01-01", end="2026-01-28"),
)
BANK = "Assets:Deposits:Main"
META = meta(
    kind="bank",
    currency="INR",
    label="Example Current",
    statement=dict(reader="generic-csv", options=OPTIONS),
)
CSV = b"Date,Description,Amount,Balance,Reference\n2026-01-02,Fable Shop,-10.00,90.00,REF-001\n2026-01-03,Fable refund,2.00,92.00,REF-002\n"


class ReaderContract(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp"), prefix="expense-readers-"
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.csv = self.root / "example.csv"
        self.csv.write_bytes(CSV)

    def test_builtin_registry_and_recognition_are_contained(self):
        registry = Registry(self.root)
        self.assertEqual(
            set(registry.readers), {"example-card-pdf", "generic-csv", "generic-sheet"}
        )
        self.assertEqual(
            registry.get("example-card-pdf").module.recognise(
                self.root / "missing.pdf"
            )["confidence"],
            0,
        )
        reader = registry.get("generic-csv")
        self.assertGreater(reader.recognise(self.csv)["confidence"], 0)
        with patch.object(
            reader.module, "recognise", side_effect=RuntimeError("unreadable")
        ):
            self.assertEqual(reader.recognise(self.csv)["confidence"], 0)
        with patch.object(
            reader.module,
            "recognise",
            return_value=dict(confidence=float("nan"), reasons=[]),
        ):
            self.assertEqual(reader.recognise(self.csv)["confidence"], 0)

    def test_personal_reader_discovery_version_mismatch_and_duplicate_refusal(self):
        folder = self.root / "readers"
        folder.mkdir()
        code = "INTERFACE=1\nID='personal-export'\nNAME='Personal export'\nKINDS=('bank',)\nEXTENSIONS=('.txt',)\nCHECKS=()\ndef recognise(file): return dict(confidence=1,reasons=['Personal layout'])\ndef read(file,account,password=None): return {}\n"
        path = folder / "personal.py"
        path.write_text(code)
        self.assertTrue(Registry(self.root).get("personal-export").personal)
        path.write_text(code.replace("INTERFACE=1", "INTERFACE=2"))
        with self.assertRaisesRegex(ValueError, "interface"):
            Registry(self.root)
        path.write_text(code.replace("ID='personal-export'", "ID='generic-csv'"))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            Registry(self.root)

    def test_csv_decimal_mapping_citation_and_running_checks(self):
        statement = Registry().get("generic-csv").read(self.csv, META)
        tested = check_statement(
            statement, account=META, opening=dict(date="2026-01-01", balance="100.00")
        )
        self.assertTrue(all(t["ok"] for t in tested))
        self.assertEqual(statement["rows"][0]["citation"], dict(sheet="CSV", row=2))
        self.assertEqual(statement["rows"][0]["reference"], "REF-001")
        self.assertEqual(statement["closingBalance"], "92.00")
        statement["rows"][1]["balance"] = "92.01"
        with self.assertRaisesRegex(ValueError, "Running balance"):
            check_statement(
                statement,
                account=META,
                opening=dict(date="2026-01-01", balance="100.00"),
            )

    def test_first_statement_names_blank_running_balance(self):
        self.csv.write_bytes(CSV.replace(b",90.00,", b",,"))
        statement = Registry().get("generic-csv").read(self.csv, META)
        with self.assertRaisesRegex(ValueError, "Running balance is missing at row-2"):
            check_statement(statement, account=META)

    def test_csv_encoding_separators_headers_skip_and_debit_positive(self):
        text = "Invented export\nWhen;Payee;Value;Balance\n02/01/2026;Fable Café;1.234,50;8.765,50\nFooter;ignored;;\n"
        self.csv.write_bytes(text.encode("cp1252"))
        meta = deepcopy(META)
        meta["statement"]["options"] = dict(
            columns=dict(
                date="When", description="Payee", amount="Value", balance="Balance"
            ),
            delimiter=";",
            encoding="cp1252",
            header_row=2,
            skip_rows=[4],
            date_format="%d/%m/%Y",
            decimal_separator=",",
            thousands_separator=".",
            sign="debit-positive",
        )
        statement = Registry().get("generic-csv").read(self.csv, meta)
        check_statement(
            statement, account=meta, opening=dict(date="2026-01-02", balance="10000.00")
        )
        self.assertEqual(statement["rows"][0]["description"], "Fable Café")
        self.assertEqual(statement["rows"][0]["amount"], "1234.50")
        self.assertEqual(statement["rows"][0]["direction"], "Debit")
        self.assertEqual(statement["rows"][0]["citation"]["row"], 3)

    def test_debit_credit_columns_and_printed_summary(self):
        self.csv.write_text(
            "Date,Payee,Debit,Credit\n2026-01-02,Fable Shop,10.00,\n2026-01-03,Fable refund,,2.00\n"
        )
        meta = deepcopy(META)
        meta["statement"]["options"] = dict(
            columns=dict(date=1, description=2, debit=3, credit=4),
            summary=dict(
                openingBalance="100.00",
                closingBalance="92.00",
                debits="10.00",
                credits="2.00",
            ),
        )
        statement = Registry().get("generic-csv").read(self.csv, meta)
        self.assertEqual(statement["declaredChecks"], ["printed_totals"])
        self.assertTrue(check_statement(statement, account=meta))
        statement["debits"] = "11.00"
        with self.assertRaisesRegex(ValueError, "Printed debits"):
            check_statement(statement, account=meta)

    def test_csv_no_summary_continuity_with_previous_and_no_balance(self):
        meta = deepcopy(META)
        meta["statement"]["options"]["columns"].pop("balance")
        statement = Registry().get("generic-csv").read(self.csv, meta)
        tested = check_statement(
            statement, account=meta, previous=dict(end="2025-12-31", balance="100.00")
        )
        self.assertEqual(statement["openingBalance"], "100.00")
        self.assertEqual(statement["closingBalance"], "92.00")
        self.assertIn("Continuity", tested[0]["text"])
        statement["openingBalance"] = "101.00"
        statement["closingBalance"] = "93.00"
        with self.assertRaisesRegex(ValueError, "Continuity"):
            check_statement(
                statement,
                account=meta,
                previous=dict(end="2025-12-31", balance="100.00"),
            )

    def test_malformed_input_is_rejected_without_silent_skips(self):
        reader = Registry().get("generic-csv")
        for before, after in [
            (b"2026-01-02", b"2026-02-30"),
            (b"-10.00", b"NaN"),
            (b"-10.00", b"1,00.00"),
            (b"Fable Shop", b""),
            (b"Date,Description", b"Date,Date"),
            (b"90.00", b"Infinity"),
        ]:
            self.csv.write_bytes(CSV.replace(before, after))
            with self.subTest(after=after), self.assertRaises((ValueError, KeyError)):
                reader.read(self.csv, META)
        self.csv.write_bytes(CSV)
        for options in [
            dict(columns={}),
            dict(header_row=0),
            dict(sign="guess"),
            dict(decimal_separator=".", thousands_separator="."),
        ]:
            meta = deepcopy(META)
            meta["statement"]["options"].update(options)
            with self.assertRaises(ValueError):
                reader.read(self.csv, meta)

    def test_currency_and_every_source_citation_are_mandatory_checks(self):
        statement = Registry().get("generic-csv").read(self.csv, META)
        statement["currency"] = "USD"
        with self.assertRaisesRegex(ValueError, "currency"):
            check_statement(statement, account=META)
        statement["currency"] = None
        statement["rows"][0].pop("citation")
        with self.assertRaisesRegex(ValueError, "citation"):
            check_statement(statement, account=META)

    def test_every_persona_and_spreadsheet_format(self):
        for persona in ("asha", "jordan", "sam", "empty"):
            folder = APPLICATION / "fixtures/statements" / persona
            meta = json.loads((folder / "account.json").read_text())["metadata"]
            expected = None
            for extension, reader in (
                ("csv", "generic-csv"),
                ("xlsx", "generic-sheet"),
                ("xls", "generic-sheet"),
            ):
                with self.subTest(persona=persona, extension=extension):
                    statement = (
                        Registry()
                        .get(reader)
                        .read(folder / ("bank." + extension), meta)
                    )
                    check_statement(statement, account=meta)
                    rows = [
                        {
                            k: r[k]
                            for k in (
                                "date",
                                "description",
                                "amount",
                                "direction",
                                "balance",
                                "reference",
                            )
                        }
                        for r in statement["rows"]
                    ]
                    if expected is None:
                        expected = rows
                    else:
                        self.assertEqual(expected, rows)
            card = (
                Registry()
                .get("example-card-pdf")
                .read(folder / "card.pdf", dict(kind="card", currency=meta["currency"]))
            )
            self.assertTrue(
                check_statement(card, account=dict(currency=meta["currency"]))
            )

    def test_workbook_sheet_selection_summary_cells_dates_and_formula_rejection(self):
        import openpyxl
        from datetime import datetime

        book = openpyxl.Workbook()
        book.active.title = "Notes"
        sheet = book.create_sheet("Rows")
        sheet.append(["Opening", "100.00", "Closing", "90.00"])
        sheet.append(["Date", "Payee", "Amount", "Balance"])
        sheet.append([datetime(2026, 1, 2), "Fable Shop", -10, 90])
        path = self.root / "example.xlsx"
        book.save(path)
        meta = deepcopy(META)
        meta["statement"]["options"] = dict(
            sheet="Rows",
            header_row=2,
            columns=dict(date=1, description=2, amount=3, balance=4),
        )
        statement = Registry().get("generic-sheet").read(path, meta)
        check_statement(statement, account=meta)
        self.assertEqual(statement["rows"][0]["citation"], dict(sheet="Rows", row=3))
        meta["statement"]["options"].update(
            decimal_separator=",", thousands_separator="."
        )
        self.assertEqual(
            Registry().get("generic-sheet").read(path, meta)["rows"], statement["rows"]
        )
        meta["statement"]["options"]["sheet"] = 1
        self.assertEqual(
            Registry().get("generic-sheet").read(path, meta)["rows"], statement["rows"]
        )
        sheet.cell(3, 3, "=1-11")
        book.save(path)
        with self.assertRaisesRegex(ValueError, "Formula"):
            Registry().get("generic-sheet").read(path, meta)


class BankApply(Fixture):
    def setup_bank(self, *, start=None, options=None):
        declarations = self.load()[self.ledger / "data/accounts.json"]
        meta = deepcopy(META)
        if options is not None:
            meta["statement"]["options"] = options
        declarations["accounts"].update({BANK: meta, "Equity:Opening Balances": {}})
        dump(self.ledger / "data/accounts.json", declarations)
        dump(
            self.ledger / "data/expenses/2026.json",
            [
                store_entry(
                    "a" * 16,
                    start or "2026-01-01",
                    "Opening balance",
                    [
                        posting(
                            BANK,
                            "100.00",
                            **{"assert": dict(amount="100.00", commodity="INR")},
                        ),
                        posting("Equity:Opening Balances", "-100.00"),
                    ],
                )
            ],
        )
        if start:
            manifest = self.stored("ledger.json")
            manifest["startDate"] = start
            dump(self.ledger / "ledger.json", manifest)
        self.checkpoint("Fictional bank baseline")
        return Statements(self.settings)

    def read_bank(self, sessions, data=CSV, name="Example.csv"):
        session = sessions.create(data, name)
        with patch("agent.run") as run:
            sessions.read(session)
            run.assert_not_called()
        session = sessions.get(session["id"])
        self.assertEqual(session["state"], "found", session.get("error"))
        return session

    def queue_bank(self, sessions, session):
        for item in session["plan"]["items"]:
            if item["needs_user"] and not item["decision"]:
                sessions.decide(
                    session["id"], item["row"]["serial"], dict(action="pending")
                )
        sessions.queue_apply(session["id"])

    def apply_bank(self, sessions, session):
        self.queue_bank(sessions, session)
        sessions.work(threading.Event())
        applied = sessions.get(session["id"])
        self.assertEqual(applied["state"], "applied", applied.get("error"))
        self.assertTrue(self.ledger_clean())
        return applied

    def test_format3_bank_apply_validates_publishes_and_replays(self):
        self.setup_bank()
        with self.client(worker=False) as client:
            sessions = client.app.state.statements
            session = self.read_bank(sessions)
            self.queue_bank(sessions, session)
            identity = session["id"]
            before, audit = self.head(), records(self.view)
            with patch(
                "statement_commands.validate",
                side_effect=ValueError("Injected validation refusal"),
            ):
                sessions.work(threading.Event())
            self.assertEqual(
                sessions.get(identity)["error"], "Injected validation refusal"
            )
            self.assertEqual((self.head(), records(self.view)), (before, audit))
            sessions.queue_apply(identity)
            refresh = client.app.state.data_refresh
            with patch.object(refresh, "request", wraps=refresh.request) as request:
                sessions.work(threading.Event())
                saved = sessions.get(identity)
                self.assertEqual(saved["state"], "applied", saved.get("error"))
                revision = saved["result"]["commit_id"]
                self.assertEqual(revision, self.head())
                request.assert_called_once_with(revision)
                audit = records(self.view)
                # A stop after the receipt and before the session update replays the same key.
                saved.update(state="applying", apply_started=True, result=None)
                sessions.put(saved, force=True)
                request.reset_mock()
                sessions.work(threading.Event())
                replayed = sessions.get(identity)
                self.assertEqual(replayed["state"], "applied", replayed.get("error"))
                self.assertEqual(replayed["result"]["commit_id"], revision)
                self.assertEqual((self.head(), records(self.view)), (revision, audit))
                request.assert_called_once_with(revision)

    def test_a_bank_checklist_is_rebuilt_after_a_later_save_and_keeps_start_date(self):
        sessions = self.setup_bank(start="2026-01-02")
        data = b"Date,Description,Amount,Balance,Reference\n2026-01-01,Old Fable purchase,-5.00,100.00,OLD-001\n2026-01-02,Fable Shop,-10.00,90.00,REF-001\n"
        session = self.read_bank(sessions, data)
        rules = [item["rule"] for item in session["plan"]["items"]]
        self.assertIn("pre_start", rules)
        year = self.ledger / "data/expenses/2026.json"
        rows = self.load()[year]
        rows[0]["notes"] = ["A fictional note"]
        dump(year, rows)
        self.checkpoint("Change the fictional ledger under the checklist")
        fresh = sessions.replan_pending(session)
        self.assertNotIn("replan_kept", fresh)
        self.assertEqual(fresh["replanned"]["reset"], 0)
        self.assertEqual([item["rule"] for item in fresh["plan"]["items"]], rules)

    def test_bank_apply_summary_membership_assertion_evidence_audit_commit(self):
        sessions = self.setup_bank()
        session = self.read_bank(sessions)
        applied = self.apply_bank(sessions, session)
        docs = self.load()
        summary = docs[self.ledger / "data/card-statements.json"][0]
        self.assertEqual(summary["opening-balance"], "100.00")
        self.assertEqual(summary["closing-balance"], "92.00")
        self.assertEqual(len(summary["members"]), 2)
        self.assertEqual(applied["result"]["added"], 2)
        self.assertEqual(len(self.check_statements()["statements"]), 1)
        self.assertEqual(records(self.view)[0]["kind"], "statement")
        self.assertIn(
            "Reconcile Example Current statement",
            self.last_change(),
        )
        with self.client(worker=False) as client:
            filed = client.get(
                "/api/statements/filed/2026-01-28", params={"account": BANK}
            )
            self.assertEqual(filed.status_code, 200, filed.text)
            payload = filed.json()
            self.assertEqual(payload["summary"], summary)
            self.assertEqual(len(payload["rows"]), 2)
            self.assertTrue(all(row["entry_id"] for row in payload["rows"]))

    def test_overlapping_reference_and_balance_skips_without_double_entries(self):
        sessions = self.setup_bank()
        first = self.apply_bank(sessions, self.read_bank(sessions))
        pending_ids = {
            e["id"]
            for e in entries(self.load())
            if e["id"] in first["result"]["entry_ids"] and e["status"] == "pending"
        }
        self.assertEqual(len(pending_ids), 2)
        options = self.load()[self.ledger / "data/accounts.json"]
        options["accounts"][BANK]["statement"]["options"]["period"]["end"] = (
            "2026-02-28"
        )
        dump(self.ledger / "data/accounts.json", options)
        self.checkpoint("Next fictional period")
        second = self.read_bank(
            sessions,
            CSV + b"2026-02-02,Lantern Printworks,-5.00,87.00,REF-003\n",
            "Overlap.csv",
        )
        self.assertEqual(
            [i["rule"] for i in second["plan"]["items"]],
            ["already_in_ledger", "already_in_ledger", "needs_you"],
        )
        applied = self.apply_bank(sessions, second)
        self.assertEqual(applied["result"]["added"], 1)
        self.assertEqual(applied["result"]["skipped"], 2)
        documents = self.load()
        self.assertTrue(
            all(
                e["status"] == "pending"
                for e in entries(documents)
                if e["id"] in pending_ids
            )
        )
        self.assertEqual(
            {i["id"]: i["reason"] for i in applied["result"]["pending_matches"]},
            dict.fromkeys(pending_ids, "A category still needs to be chosen."),
        )
        self.check_statements()

    def test_bank_tie_requires_choices_and_overlap_reuses_those_members(
        self,
    ):
        sessions = self.setup_bank()
        path = self.ledger / "data/expenses/2026.json"
        rows = self.load()[path]
        pending_ids = {"b" * 16, "c" * 16}
        rows.extend(
            store_entry(
                entry_id,
                "2026-01-02",
                "Fictional print order",
                [posting("Expenses:Food", "8.00"), posting(BANK, "-8.00")],
                status="pending",
            )
            for entry_id in sorted(pending_ids)
        )
        dump(path, rows)
        self.checkpoint("Fictional tied bank entries")
        csv_data = (
            b"Date,Description,Amount,Balance,Reference\n"
            b"2026-01-02,Fictional print order,-8.00,92.00,REF-001\n"
            b"2026-01-02,Fictional print order,-8.00,84.00,REF-002\n"
        )
        first = self.read_bank(sessions, csv_data)
        # Dates and amount cannot assign a reference to either payment.
        with self.assertRaisesRegex(ValueError, "Decide every row"):
            sessions.queue_apply(first["id"])
        chosen = {}
        for item, identity in zip(
            first["plan"]["items"], sorted(pending_ids, reverse=True), strict=True
        ):
            self.assertTrue(item["tiebreak"] and item["needs_user"])
            self.assertIsNone(item["entry_id"])
            self.assertEqual({c["entryId"] for c in item["candidates"]}, pending_ids)
            chosen[item["row"]["reference"]] = identity
            sessions.decide(
                first["id"],
                item["row"]["serial"],
                dict(action="match", entry_id=identity),
            )
        applied = self.apply_bank(sessions, sessions.get(first["id"]))
        self.assertEqual({e["id"] for e in applied["result"]["confirmed"]}, pending_ids)
        self.assertEqual(applied["result"]["added"], 0)
        declarations_path = self.ledger / "data/accounts.json"
        declarations = self.load()[declarations_path]
        declarations["accounts"][BANK]["statement"]["options"]["period"]["end"] = (
            "2026-02-28"
        )
        dump(declarations_path, declarations)
        self.checkpoint("Next fictional bank period")
        second = self.read_bank(
            sessions,
            csv_data + b"2026-02-02,Fictional booklet,-5.00,79.00,REF-003\n",
            "Overlap.csv",
        )
        self.assertEqual(
            [i["rule"] for i in second["plan"]["items"]],
            ["already_in_ledger", "already_in_ledger", "needs_you"],
        )
        self.assertEqual(
            {i["row"]["reference"]: i["entry_id"] for i in second["plan"]["items"][:2]},
            chosen,
        )
        applied = self.apply_bank(sessions, second)
        self.assertNotIn("confirmed", applied["result"])
        self.assertEqual(applied["result"]["added"], 1)
        self.assertEqual(applied["result"]["skipped"], 2)
        self.check_statements()

    def test_bank_confirmation_reports_the_entry_date_for_its_explorer_link(self):
        options = deepcopy(OPTIONS)
        options["period"]["end"] = "2026-02-28"
        sessions = self.setup_bank(options=options)
        path = self.ledger / "data/expenses/2026.json"
        rows = self.load()[path]
        row = store_entry(
            "b" * 16,
            "2026-01-31",
            "Fictional booklet",
            [posting("Expenses:Food", "8.00"), posting(BANK, "-8.00")],
            status="pending",
        )
        dump(path, [*rows, row])
        self.checkpoint("Fictional entry near a month boundary")
        session = self.read_bank(
            sessions,
            b"Date,Description,Amount,Balance,Reference\n"
            b"2026-02-01,Fictional booklet,-8.00,92.00,REF-001\n",
        )
        applied = self.apply_bank(sessions, session)
        (confirmed,) = applied["result"]["confirmed"]
        self.assertEqual((confirmed["id"], confirmed["date"]), (row["id"], row["date"]))

    def test_ambiguous_overlap_stays_in_review_without_a_second_movement(self):
        from review import snapshot, apply

        options = deepcopy(OPTIONS)
        options["columns"].pop("reference")
        options["columns"].pop("balance")
        sessions = self.setup_bank(options=options)
        self.apply_bank(sessions, self.read_bank(sessions))
        declarations = self.load()[self.ledger / "data/accounts.json"]
        declarations["accounts"][BANK]["statement"]["options"]["period"]["end"] = (
            "2026-02-28"
        )
        dump(self.ledger / "data/accounts.json", declarations)
        self.checkpoint("Next period")
        session = self.read_bank(
            sessions,
            CSV + b"2026-02-02,Lantern Printworks,-5.00,87.00,REF-003\n",
            "Ambiguous.csv",
        )
        self.assertEqual(
            session["plan"]["items"][0]["duplicate_reason"], "overlapping-statements"
        )
        before = len(entries(self.load()))
        self.apply_bank(sessions, session)
        self.assertEqual(
            len(entries(self.load())), before + 2
        )  # One new row and closing assertion.
        state = snapshot(self.view)
        overlaps = [i for i in state["items"] if i["kind"] == "overlap"]
        self.assertEqual(len(overlaps), 2)
        self.assertTrue(all(i["important"] for i in overlaps))
        item = overlaps[0]
        entry = item["entries"][0]
        apply(
            self.settings,
            dict(
                request_id="b" * 32,
                action="acknowledge",
                entry_id=entry["id"],
                versions={entry["id"]: entry["version"]},
                statement_id=item["statement_id"],
                row_serial=item["row_serial"],
            ),
        )
        self.assertEqual(
            len([i for i in snapshot(self.view)["items"] if i["kind"] == "overlap"]),
            1,
        )

    def test_start_date_skips_covered_rows_and_continues_at_opening(self):
        sessions = self.setup_bank(start="2026-01-02")
        data = b"Date,Description,Amount,Balance,Reference\n2026-01-01,Old Fable purchase,-5.00,100.00,OLD-001\n2026-01-02,Fable Shop,-10.00,90.00,REF-001\n2026-01-03,Fable refund,2.00,92.00,REF-002\n"
        session = self.read_bank(sessions, data)
        self.assertEqual(session["plan"]["items"][0]["rule"], "pre_start")
        applied = self.apply_bank(sessions, session)
        self.assertEqual(applied["result"]["added"], 2)
        self.assertFalse(any(e["date"] < "2026-01-02" for e in entries(self.load())))
        self.check_statements()

    def test_bad_running_balance_and_continuity_never_reach_matching_or_agents(self):
        sessions = self.setup_bank()
        for value in (
            CSV.replace(b"90.00", b"91.00"),
            CSV.replace(b"90.00", b"80.00").replace(b"92.00", b"82.00"),
        ):
            session = sessions.create(value, "Broken.csv")
            with patch("statements.plan") as plan, patch("agent.run") as run:
                with self.assertRaises(ValueError):
                    sessions.read(session)
                plan.assert_not_called()
                run.assert_not_called()

    def test_a_first_statement_says_which_entry_makes_its_opening_differ(self):
        sessions = self.setup_bank()
        opening = self.load()[self.ledger / "data/expenses/2026.json"][0]
        opening["date"] = "2025-12-01"
        declarations = self.load()[self.ledger / "data/accounts.json"]
        declarations["accounts"]["Income:Fable interest"] = {}
        dump(self.ledger / "data/accounts.json", declarations)

        def record(day, amount):
            row = store_entry(
                "b" * 16,
                day,
                "Fable interest",
                [
                    posting(BANK, amount),
                    posting("Income:Fable interest", str(-Decimal(amount))),
                ],
            )
            rows = sorted([opening, row], key=lambda e: e["date"])
            for year in ("2025", "2026"):
                dump(
                    self.ledger / f"data/expenses/{year}.json",
                    [e for e in rows if e["date"].startswith(year)],
                )
            self.checkpoint("Fictional boundary payment")

        def read(data, session=None):
            session = session or sessions.create(data, "Example.csv")
            sessions.work(threading.Event())
            return sessions.get(session["id"])

        counted_before = CSV.replace(b"90.00", b"95.00").replace(b"92.00", b"97.00")
        # The bank counts the interest in the opening; the ledger has it on the first day.
        record("2026-01-01", "5.00")
        session = read(counted_before)
        self.assertEqual(
            (session["state"], session["failure_reason"]),
            ("couldnt_read", "opening_differs"),
        )
        self.assertEqual(
            session["opening_gap"],
            dict(
                statement="105.00",
                ledger="100.00",
                difference="5.00",
                currency="INR",
                start="2026-01-01",
                entry=dict(
                    id="b" * 16,
                    date="2026-01-01",
                    description="Fable interest",
                    amount="5.00",
                    move_to="2025-12-31",
                ),
            ),
        )
        # The date it names settles it.
        record("2025-12-31", "5.00")
        self.assertEqual(read(counted_before)["state"], "found")
        # The ledger has a payment a day before the bank prints it.
        record("2025-12-31", "-10.00")
        gap = read(CSV)["opening_gap"]
        self.assertEqual(
            (gap["difference"], gap["entry"]["move_to"]), ("10.00", "2026-01-01")
        )
        # No entry is named when none makes up the whole difference.
        gap = read(counted_before)["opening_gap"]
        self.assertEqual((gap["difference"], gap["entry"]), ("15.00", None))

    def test_two_configured_accounts_require_selection_and_currency_mismatch_blocks(
        self,
    ):
        sessions = self.setup_bank()
        declarations = self.load()[self.ledger / "data/accounts.json"]
        declarations["accounts"]["Assets:Deposits:Other"] = deepcopy(META)
        dump(self.ledger / "data/accounts.json", declarations)
        self.checkpoint("Configure a second fictional account")
        session = sessions.create(CSV, "Example.csv")
        sessions.read(session)
        self.assertEqual(sessions.get(session["id"])["state"], "account_needed")
        session = sessions.assign(session["id"], BANK)
        sessions.read(session)
        self.assertEqual(sessions.get(session["id"])["statement"]["account"], BANK)
        declarations["accounts"].pop("Assets:Deposits:Other")
        declarations["accounts"][BANK]["statement"]["options"]["currency"] = "USD"
        dump(self.ledger / "data/accounts.json", declarations)
        self.checkpoint("Configure a fictional currency mismatch")
        blocked = sessions.create(CSV, "Mismatch.csv")
        sessions.read(blocked)
        self.assertEqual(sessions.get(blocked["id"])["state"], "currency_mismatch")

    def test_apply_failure_rolls_back_summary_entries_assertion_and_evidence(self):
        sessions = self.setup_bank()
        session = self.read_bank(sessions)
        for item in session["plan"]["items"]:
            sessions.decide(
                session["id"], item["row"]["serial"], dict(action="pending")
            )
        before = self.bytes()
        sessions.queue_apply(session["id"])
        with self.failing_save(ValueError("Fictional verification failure")):
            sessions.work(threading.Event())
        self.assertEqual(sessions.get(session["id"])["state"], "failed")
        self.assertEqual(before, self.bytes())
        self.assertFalse(list((self.ledger / "Bills").glob("**/*.csv")))
        self.assertTrue(self.ledger_clean())

    def test_card_pdf_pre_start_rows_are_covered_and_later_rows_apply(self):
        from statement_fixtures import statement_pdf

        sessions = self.setup_bank(start="2026-01-02")
        declarations = self.load()[self.ledger / "data/accounts.json"]
        declarations["accounts"][BANK] = meta(
            kind="card",
            currency="INR",
            label="Example Card",
            statement=dict(reader="example-card-pdf", identifier="5678"),
        )
        dump(self.ledger / "data/accounts.json", declarations)
        opening = self.load()[self.ledger / "data/expenses/2026.json"]
        opening[0]["postings"][0].update(
            amount="-110.00", **{"assert": dict(amount="-110.00", commodity="INR")}
        )
        opening[0]["postings"][1]["amount"] = "110.00"
        dump(self.ledger / "data/expenses/2026.json", opening)
        self.checkpoint("Fictional card start date")
        text = """Example Card Statement
Statement period: 2026-01-01 to 2026-01-28
Card last four digits: 5678
Previous balance: 100.00
Purchases: 20.00
Cash advances: 0.00
Credits: 0.00
Total due: 120.00
Minimum due: 12.00
Due date: 2026-02-15
Date | Serial | Description | Amount | Direction | Foreign amount | Currency
2026-01-01 | CLIP-001 | Old Fable Shop | 10.00 | Debit | |
2026-01-03 | CLIP-002 | Lantern Printworks | 10.00 | Debit | |
"""
        session = self.read_bank(sessions, statement_pdf(text), "Clipped.pdf")
        self.assertEqual(session["statement"]["kind"], "bank")
        self.assertEqual(session["plan"]["items"][0]["rule"], "pre_start")
        applied = self.apply_bank(sessions, session)
        self.assertEqual(applied["result"]["added"], 1)
        summary = self.load()[self.ledger / "data/card-statements.json"][0]
        self.assertEqual(summary["closing-balance"], "-120.00")
        self.assertFalse(any(e["date"] < "2026-01-02" for e in entries(self.load())))
        self.check_statements()

    def test_payment_dated_after_the_statement_names_the_entry_to_change(self):
        sessions = self.setup_bank(
            options={**OPTIONS, "period": dict(start="2026-01-01", end="2026-01-03")}
        )
        path = self.ledger / "data/expenses/2026.json"
        late = store_entry(
            "b" * 16,
            "2026-01-04",
            "Fable refund",
            [posting(BANK, "2.00"), posting("Expenses:Food", "-2.00")],
        )
        dump(path, [*self.load()[path], late])
        self.checkpoint("Fictional refund dated a day late")
        session = self.read_bank(sessions)
        refund = session["plan"]["items"][1]
        self.assertEqual((refund["rule"], refund["entry_id"]), ("exact", late["id"]))
        self.queue_bank(sessions, session)
        sessions.work(threading.Event())
        failed = sessions.get(session["id"])
        self.assertEqual(
            (failed["state"], failed["error"]),
            (
                "failed",
                "Fable refund is dated 2026-01-04, after this statement ends on 2026-01-03. "
                "The statement dates it 2026-01-03. Change its date in Edit entry, then try again.",
            ),
        )
        dump(path, [*self.load()[path][:-1], {**late, "date": "2026-01-03"}])
        self.checkpoint("Fictional refund date corrected")
        applied = self.apply_bank(sessions, self.read_bank(sessions))
        self.assertEqual(applied["result"]["changed"], 1)
        self.check_statements()

    def test_generic_card_export_uses_signed_balance_continuity(self):
        sessions = self.setup_bank()
        declarations = self.load()[self.ledger / "data/accounts.json"]
        declarations["accounts"][BANK]["kind"] = "card"
        dump(self.ledger / "data/accounts.json", declarations)
        opening = self.load()[self.ledger / "data/expenses/2026.json"]
        opening[0]["postings"][0].update(
            amount="-100.00", **{"assert": dict(amount="-100.00", commodity="INR")}
        )
        opening[0]["postings"][1]["amount"] = "100.00"
        dump(self.ledger / "data/expenses/2026.json", opening)
        self.checkpoint("Fictional generic card baseline")
        data = CSV.replace(b"90.00", b"-110.00").replace(b"92.00", b"-108.00")
        session = self.read_bank(sessions, data)
        applied = self.apply_bank(sessions, session)
        self.assertEqual(session["statement"]["openingBalance"], "-100.00")
        self.assertEqual(session["statement"]["closingBalance"], "-108.00")
        self.check_statements()

    def test_bank_foreign_estimate_with_one_clear_match_converts_and_preserves_original(
        self,
    ):
        sessions = self.setup_bank()
        documents = self.load()
        documents[self.ledger / "data/accounts.json"]["accounts"][BANK]["statement"][
            "options"
        ]["columns"].update(foreign_amount="Foreign", foreign_currency="Currency")
        documents[self.ledger / "data/expenses/2026.json"].append(
            store_entry(
                "b" * 16,
                "2026-01-02",
                "Fable Shop",
                [
                    posting(
                        "Expenses:Food",
                        "2.00",
                        "USD",
                        cost=dict(amount="9.00", commodity="INR", per="total"),
                    ),
                    posting(BANK, "-9.00"),
                ],
                **{"original-amount": dict(amount="2.00", commodity="USD")},
            )
        )
        for path, value in documents.items():
            dump(path, value)
        self.checkpoint("Fictional bank currency estimate")
        data = b"Date,Description,Amount,Balance,Reference,Foreign,Currency\n2026-01-02,Fable Shop,-10.00,90.00,REF-001,2.00,USD\n2026-01-03,Fable refund,2.00,92.00,REF-002,,\n"
        session = self.read_bank(sessions, data)
        first = session["plan"]["items"][0]
        # One entry with the same foreign amount on the same day: converted without asking, as a recorded choice.
        self.assertEqual(
            (first["rule"], first["needs_user"], first["decision"]),
            ("foreign_currency", False, dict(action="conversion", entry_id="b" * 16)),
        )
        applied = self.apply_bank(sessions, sessions.get(session["id"]))
        self.assertEqual(applied["result"]["converted"], 1)
        entry = next(e for e in entries(self.load()) if e["id"] == "b" * 16)
        self.assertEqual(entry["postings"][0]["amount"], "2.00")
        self.assertEqual(entry["postings"][0]["cost"]["amount"], "10.00")
        self.assertEqual(entry["postings"][1]["amount"], "-10.00")
        self.assertIn("replaces 9.00", entry["notes"][-1])

    def test_printed_identifier_detects_account_and_mismatches_are_refused(self):
        sessions = self.setup_bank()
        declarations = self.load()[self.ledger / "data/accounts.json"]
        first = declarations["accounts"][BANK]
        first["statement"]["identifier"] = "ID-ONE"
        first["statement"]["options"]["columns"]["identifier"] = "Account"
        second = deepcopy(first)
        second["statement"]["identifier"] = "ID-TWO"
        declarations["accounts"]["Assets:Deposits:Other"] = second
        dump(self.ledger / "data/accounts.json", declarations)
        data = b"Date,Description,Amount,Balance,Reference,Account\n2026-01-02,Fable Shop,-10.00,90.00,REF-001,ID-ONE\n"
        session = self.read_bank(sessions, data)
        self.assertEqual(session["statement"]["account"], BANK)
        source = self.base / "wrong.csv"
        source.write_bytes(data.replace(b"ID-ONE", b"ID-OTHER"))
        with self.assertRaisesRegex(ValueError, "identifier"):
            Registry().get("generic-csv").read(source, first)

    def test_generic_mismatch_reassigns_to_new_currency_account_and_keeps_mapping(self):
        sessions = self.setup_bank()
        documents = self.load()
        declarations = documents[self.ledger / "data/accounts.json"]
        declarations["accounts"][BANK]["statement"]["options"]["currency"] = "USD"
        other = "Assets:Deposits:Currency Account"
        declarations["accounts"][other] = meta(
            kind="bank", currency="USD", label="Currency Account"
        )
        dump(self.ledger / "data/accounts.json", declarations)
        self.checkpoint("Fictional currency account")
        session = sessions.create(CSV, "Currency.csv")
        sessions.read(session)
        self.assertEqual(sessions.get(session["id"])["state"], "currency_mismatch")
        assigned = sessions.assign(session["id"], other)
        sessions.read(assigned)
        found = sessions.get(session["id"])
        self.assertEqual(found["state"], "found")
        self.assertEqual(found["statement"]["account"], other)
        self.apply_bank(sessions, found)
        actual = self.load()[self.ledger / "data/accounts.json"]["accounts"][other]
        self.assertEqual(actual["statement"]["reader"], "generic-csv")
        again = sessions.create(CSV, "Again.csv")
        sessions.read(again)
        self.assertEqual(sessions.get(again["id"])["state"], "already_filed")

    def test_completed_tabular_uploads_are_removed_and_records_expire(self):
        from datetime import datetime, timedelta, timezone

        sessions = self.setup_bank()
        session = self.read_bank(sessions)
        applied = self.apply_bank(sessions, session)
        self.assertFalse(list(sessions.folder(session["id"]).glob("*.csv")))
        duplicate = sessions.create(CSV, "Duplicate.csv")
        sessions.read(duplicate)
        self.assertEqual(sessions.get(duplicate["id"])["state"], "already_filed")
        self.assertFalse(list(sessions.folder(duplicate["id"]).glob("*.csv")))
        for item in (applied, sessions.get(duplicate["id"])):
            path = sessions.folder(item["id"]) / "session.json"
            value = json.loads(path.read_text())
            value["updated_at"] = (
                datetime.now(timezone.utc) - timedelta(hours=25)
            ).isoformat()
            path.write_text(json.dumps(value))
        sessions.purge()
        self.assertEqual(sessions.all(), [])

    def test_new_opening_and_postings_keep_three_decimal_places(self):
        sessions = self.setup_bank()
        dump(self.ledger / "data/expenses/2026.json", [])
        self.checkpoint("Fictional unused precision account")
        data = b"Date,Description,Amount,Balance,Reference\n2026-01-02,Fable Shop,-0.005,50.000,REF-001\n"
        found = self.read_bank(sessions, data)
        self.assertEqual(found["statement"]["openingBalance"], "50.005")
        self.assertEqual(found["opening"]["postings"][0]["amount"], "50.005")
        self.apply_bank(sessions, found)
        docs = self.load()
        row = next(
            e
            for e in entries(docs)
            if (e["references"] or {}).get("reference") == "REF-001"
        )
        self.assertEqual(row["postings"][1]["amount"], "-0.005")
        self.check_statements()

    @persona_sensitive
    def test_every_persona_pdf_applies_with_preserved_existing_entries(self):
        from dataclasses import replace
        import shutil

        for persona in ("asha", "jordan", "sam", "empty"):
            with self.subTest(persona=persona):
                root = self.base / ("card-" + persona)
                shutil.copytree(
                    APPLICATION / "fixtures/ledgers" / persona,
                    root,
                    ignore=shutil.ignore_patterns(
                        ".git", ".jj", "drafts", ".lock", "expense_ledger.ledger"
                    ),
                )
                (root / ".gitignore").write_text(
                    "/drafts/\n/.lock\n/expense_ledger.ledger\n"
                )
                before = {e["id"]: deepcopy(e["postings"]) for e in entries(load(root))}
                build(root)
                sessions = Statements(replace(self.settings, ledger=root))
                source = APPLICATION / "fixtures/statements" / persona / "card.pdf"
                session = sessions.create(source.read_bytes(), "Fictional-Card.pdf")
                with patch("agent.run") as run:
                    sessions.read(session)
                    run.assert_not_called()
                found = sessions.get(session["id"])
                self.assertEqual(found["state"], "found")
                for item in found["plan"]["items"]:
                    if not item["needs_user"]:
                        continue
                    if item.get("conversion"):
                        sessions.decide(
                            found["id"],
                            item["row"]["serial"],
                            dict(action="conversion"),
                        )
                        continue
                    latest = sessions.get(found["id"])
                    used = {
                        i["entry_id"] for i in latest["plan"]["items"] if i["entry_id"]
                    } | {
                        i["decision"].get("entry_id")
                        for i in latest["plan"]["items"]
                        if i["decision"]
                    }
                    exact = [
                        c
                        for c in item["candidates"]
                        if c["entryId"] not in used
                        and c["date"] == item["row"]["date"]
                        and c["description"] == item["row"]["description"]
                    ]
                    sessions.decide(
                        found["id"],
                        item["row"]["serial"],
                        dict(action="match", entry_id=exact[0]["entryId"])
                        if exact
                        else dict(action="pending"),
                    )
                sessions.queue_apply(found["id"])
                sessions.work(threading.Event())
                applied = sessions.get(found["id"])
                self.assertEqual(applied["state"], "applied", applied.get("error"))
                with pinned_export(root) as saved:
                    documents = load(saved)
                    after = {e["id"]: e["postings"] for e in entries(documents)}
                    self.assertTrue(
                        all(
                            after[identity] == postings
                            for identity, postings in before.items()
                        )
                    )
                    check_card_statements(documents, saved)

    def test_unconfigured_personal_pdf_reader_cannot_displace_builtin_or_new_opening(
        self,
    ):
        from statement_fixtures import statement_pdf

        sessions = self.setup_bank()
        declarations = self.load()[self.ledger / "data/accounts.json"]
        declarations["accounts"][BANK] = meta(
            kind="card",
            currency="INR",
            statement=dict(reader="example-card-pdf", identifier="5678"),
        )
        dump(self.ledger / "data/accounts.json", declarations)
        dump(self.ledger / "data/expenses/2026.json", [])
        folder = self.ledger / "readers"
        folder.mkdir()
        (folder / "unused.py").write_text(
            "INTERFACE=1\nID='unused-pdf'\nNAME='Unused'\nKINDS=('card',)\nEXTENSIONS=('.pdf',)\nCHECKS=('printed_totals',)\ndef recognise(file): return dict(confidence=1,reasons=['Fixture'])\ndef read(file,account,password=None): raise AssertionError('Unconfigured reader must not run')\n"
        )
        self.checkpoint("Fictional unused reader")
        session = self.read_bank(sessions, statement_pdf(), "Example.pdf")
        self.assertEqual(session["statement"]["reader"], "example-card-pdf")
        self.assertIsNotNone(session["opening"])

    def test_configured_personal_card_reader_checks_and_applies_in_process(self):
        from statement_fixtures import statement_pdf

        sessions = self.setup_bank()
        declarations = self.load()[self.ledger / "data/accounts.json"]
        declarations["accounts"][BANK] = meta(
            kind="card",
            currency="INR",
            statement=dict(reader="personal-card", identifier="5678"),
        )
        dump(self.ledger / "data/accounts.json", declarations)
        dump(self.ledger / "data/expenses/2026.json", [])
        folder = self.ledger / "readers"
        folder.mkdir()
        (folder / "personal.py").write_text(
            "from statement_readers import Registry\nINTERFACE=1\nID='personal-card'\nNAME='Personal card export'\nKINDS=('card',)\nEXTENSIONS=('.pdf',)\nCHECKS=('printed_totals',)\ndef recognise(file): return dict(confidence=1,reasons=['Fixture layout'])\ndef read(file,account,password=None): return Registry().get('example-card-pdf').read(file,account)\n"
        )
        self.checkpoint("Fictional configured personal reader")
        session = self.read_bank(sessions, statement_pdf(), "Personal.pdf")
        self.assertTrue(session["statement"]["readerPersonal"])
        self.assertEqual(session["statement"]["reader"], "personal-card")
        self.assertEqual(session["statement"]["kind"], "bank")
        self.apply_bank(sessions, session)
        self.check_statements()
