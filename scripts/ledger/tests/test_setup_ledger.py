"""Setup: new ledgers, accounts and opening balances, all in fictional ledgers."""

from datetime import date
from importlib.util import find_spec
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import skipUnless

sys.path[:0] = [
    str(Path(__file__).resolve().parents[1]),
    str(Path(__file__).resolve().parents[2]),
]
from project_paths import APPLICATION_ROOT
from ledger_manifest import read_manifest, sqlite_identity
from store import dump, load, read_json
import setup_ledger
from setup_ledger import account_changes, opening_changes

sys.path.insert(0, str(APPLICATION_ROOT / "scripts/setup"))
from new_ledger import SetupError, check_target, new_documents, write_ledger

READERS = {"example-card-pdf", "generic-csv", "generic-sheet"}
HLEDGER = os.environ.get("HLEDGER_BIN") or "hledger"


class SetupFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(
            dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp"), prefix="expense-setup-"
        )
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "ledger"
        documents, _ = new_documents("Fictional Owner", "USD", None, date(2026, 11, 5))
        for path, value in documents.items():
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            dump(self.root / path, value)

    def write(self, changes):
        for path, value in changes.items():
            dump(path, value)
        load(self.root)

    def add(self, **values):
        changes, name = account_changes(self.root, readers=READERS, **values)
        self.write(changes)
        return name

    def opening(self, start, *balances):
        self.write(opening_changes(self.root, start, list(balances)))

    def entries(self):
        return read_json(self.root / "data/expenses/2026.json")


@skipUnless(find_spec("agentexpense_core"), "A new ledger needs the native store")
class NewLedgerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(
            dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp"), prefix="expense-new-"
        )
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)

    def create(self, name="ledger", currency="USD", locale=None):
        root = self.base / name
        write_ledger(
            root,
            *new_documents(" Fictional Owner ", currency, locale, date(2026, 11, 5)),
        )
        return root

    def test_cli_reports_refusals_without_a_traceback(self):
        result = subprocess.run(
            [
                sys.executable,
                str(APPLICATION_ROOT / "scripts/ledger/setup_ledger.py"),
                "--root",
                str(self.create()),
                "opening",
                "--date",
                "2026-11-05",
                "nobody=1",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("matches no declared account", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_a_new_ledger_is_an_empty_valid_store_beside_its_own_files(self):
        from format3_store import connect, pinned_export

        root = self.create()
        self.assertEqual(
            sorted(path.name for path in root.iterdir()),
            [
                ".format3",
                ".gitignore",
                "AGENTS.md",
                "README.md",
                "checks",
                "ledger.json",
                "ledger.sqlite3",
                "readers",
            ],
        )
        self.assertEqual(
            read_manifest(root, check_format=False).keys(), {"format", "id"}
        )
        connect(root).validate()
        with pinned_export(root) as export:
            manifest = read_manifest(export)
            self.assertEqual(
                (manifest["name"], manifest["defaultCurrency"]),
                ("Fictional Owner", "USD"),
            )
            self.assertNotIn("locale", manifest)
            self.assertNotIn("startDate", manifest)
            self.assertEqual(
                manifest["modules"],
                {
                    "investments": {"prices": None},
                    "history": {"oldLedger": None},
                    "weeklyReview": False,
                },
            )
            self.assertEqual(manifest["extensions"], {})
            self.assertEqual(manifest["review"], {"storageKey": None})
            self.assertEqual(
                read_json(export / "data/accounts.json"),
                {"commodities": ["USD"], "accounts": {}},
            )
            self.assertEqual(read_json(export / "data/expenses/2026.json"), [])
            load(export)

    def test_each_new_ledger_gets_its_own_id_and_optional_locale(self):
        from format3_store import pinned_export

        first, second = self.create(), self.create("other", "EUR", "en-GB")
        self.assertNotEqual(
            sqlite_identity(first)[0],
            sqlite_identity(second)[0],
        )
        with pinned_export(second) as export:
            self.assertEqual(read_manifest(export)["locale"], "en-GB")

    def test_invalid_settings_are_refused_before_writing(self):
        for name, currency, locale in (
            ("Owner", "DOLLARS", None),
            (" ", "USD", None),
            ("Owner", "USD", "not a locale!"),
        ):
            with self.subTest(name=name, currency=currency, locale=locale):
                with self.assertRaises(SetupError):
                    new_documents(name, currency, locale, date(2026, 11, 5))


class TargetTests(unittest.TestCase):
    def test_a_ledger_goes_in_a_new_folder_outside_the_application(self):
        with tempfile.TemporaryDirectory(
            dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp"), prefix="expense-target-"
        ) as folder:
            application = Path(folder) / "application"
            application.mkdir()
            (application / "VERSION").write_text("fictional")
            with self.assertRaisesRegex(SetupError, "inside the application"):
                check_target(application / "fixtures/new-ledger", application)
            self.assertEqual(
                check_target(application / "ledger", application),
                (application / "ledger").resolve(),
            )
            with self.assertRaisesRegex(SetupError, "contains the application"):
                check_target(Path(folder), application)
            used = Path(folder) / "used"
            used.mkdir()
            (used / "note.txt").write_text("fictional")
            with self.assertRaisesRegex(SetupError, "not empty"):
                check_target(used, application)


class AccountTests(SetupFixture):
    def test_balance_sheet_accounts_take_names_currency_and_metadata(self):
        self.assertEqual(
            self.add(
                kind="bank",
                label="Example Checking",
                aliases=["Checking", "checking ", "main"],
            ),
            "Assets:Bank:Example Checking",
        )
        self.add(
            kind="card",
            label="Example Card",
            aliases=["card"],
            reader="example-card-pdf",
            identifier="1234",
        )
        self.add(kind="cash", label="Cash")
        self.add(kind="wallet", label="Transit Pass")
        self.add(kind="loan", label="Study Loan")
        self.add(kind="person", label="Fictional Friend")
        self.add(kind="bank", label="Travel Account", currency="eur")
        self.add(kind="investment", label="Index Units", currency="DEMOUNITS")
        self.add(account="Expenses:Groceries")
        accounts = read_json(self.root / "data/accounts.json")
        self.assertEqual(
            list(accounts["accounts"]),
            [
                "Assets:Bank:Example Checking",
                "Liabilities:Credit Cards:Example Card",
                "Assets:Cash",
                "Assets:Wallets:Transit Pass",
                "Liabilities:Loans:Study Loan",
                "Assets:People:Fictional Friend",
                "Assets:Bank:Travel Account",
                "Assets:Investments:Index Units",
                "Expenses:Groceries",
            ],
        )
        self.assertEqual(
            accounts["accounts"]["Assets:Bank:Example Checking"],
            {
                "kind": "bank",
                "currency": "USD",
                "label": "Example Checking",
                "aliases": ["checking", "main"],
                "statement": None,
            },
        )
        self.assertEqual(
            accounts["accounts"]["Liabilities:Credit Cards:Example Card"]["statement"],
            {"reader": "example-card-pdf", "identifier": "1234", "options": None},
        )
        self.assertEqual(accounts["accounts"]["Expenses:Groceries"], {"category": None})
        self.assertEqual(accounts["commodities"], ["USD", "EUR", "DEMOUNITS"])
        load(self.root)

    def test_refusals_leave_the_ledger_unchanged(self):
        self.add(kind="bank", label="Example Checking")
        before = (self.root / "data/accounts.json").read_bytes()
        refusals = [
            (dict(kind="bank", label="Example Checking"), "already declared"),
            (
                dict(kind="bank", label="Other", reader="unknown-reader"),
                "Unknown statement reader",
            ),
            (dict(kind="card", label="Other", identifier="1234"), "needs --reader"),
            (dict(kind="cash", label="Other", reader="generic-csv"), "bank and card"),
            (dict(kind="bank", label="Other", currency="NOPE"), "ISO 4217"),
            (dict(kind="bank", label="Example Checking:Sub"), "nest"),
            (dict(kind="savings", label="Other"), "--kind must be"),
            (dict(kind="bank", label=" "), "--label"),
            (dict(account="Assets:Unlabelled"), "need --kind"),
            (dict(account="Groceries"), "Account names look like"),
            (dict(kind="bank", label="Other\u00a0Bank"), "Account names look like"),
            (dict(kind="bank", label="Other\u2009Bank"), "Account names look like"),
            (
                dict(kind="bank", label="Other", account="Expenses:Other"),
                "start with Assets",
            ),
        ]
        for values, message in refusals:
            with (
                self.subTest(values=values),
                self.assertRaisesRegex(ValueError, message),
            ):
                self.add(**values)
        self.assertEqual((self.root / "data/accounts.json").read_bytes(), before)


class CommodityDirectiveTests(SetupFixture):
    def test_unit_names_hledger_reads_only_quoted_are_declared_quoted(self):
        from store import commodities
        from strict_check import check

        self.add(kind="investment", label="Index Units", currency="DEMO2")
        self.add(kind="investment", label="Plain Units", currency="DEMOUNITS")
        accounts = read_json(self.root / "data/accounts.json")
        self.assertEqual(accounts["commodities"], ["USD", '"DEMO2"', "DEMOUNITS"])
        self.assertEqual(commodities(accounts), {"USD", "DEMO2", "DEMOUNITS"})
        documents = load(self.root)
        check(documents, self.root)
        hledger = os.environ.get("HLEDGER_BIN") or shutil.which("hledger")
        if hledger:
            from generate_ledger import render

            run = subprocess.run(
                [hledger, "-f", "-", "check", "-s"],
                input=render(documents, self.root),
                text=True,
                capture_output=True,
            )
            self.assertEqual(run.returncode, 0, run.stderr)


class OpeningTests(SetupFixture):
    def test_points_opening_balance_whole(self):
        name = self.add(kind="points", label="Fern Rewards", currency="FERNPTS")
        self.assertEqual(name, "Assets:Points:Fern Rewards")
        with self.assertRaisesRegex(ValueError, "0 decimal places"):
            self.opening("2026-11-05", "Fern Rewards=4.50")
        self.opening("2026-11-05", "Fern Rewards=500")
        held, equity = self.entries()[0]["postings"]
        self.assertEqual(held["assert"], {"amount": "500.00", "commodity": "FERNPTS"})
        self.assertEqual(
            (equity["account"], equity["amount"], equity["commodity"]),
            ("Equity:Opening Balances", "-500.00", "FERNPTS"),
        )

    def setUp(self):
        super().setUp()
        self.add(kind="bank", label="Example Checking", aliases=["checking"])
        self.add(kind="card", label="Example Card", aliases=["card"])
        self.add(kind="person", label="Fictional Friend")
        self.add(kind="bank", label="Yen Account", currency="JPY")

    def test_openings_are_assertions_on_the_start_date(self):
        self.opening(
            "2026-11-05",
            "checking=2,400",
            "Example Card=312.40",
            "Fictional Friend=-25.5",
            "Yen Account=1000",
        )
        entries = self.entries()
        self.assertEqual([e["description"] for e in entries], ["Opening balance"] * 4)
        self.assertEqual({e["date"] for e in entries}, {"2026-11-05"})
        held = {e["postings"][0]["account"]: e["postings"][0] for e in entries}
        self.assertEqual(held["Assets:Bank:Example Checking"]["amount"], "2400.00")
        # A card's amount owed is a liability: typed as owed, held as negative.
        self.assertEqual(
            held["Liabilities:Credit Cards:Example Card"]["amount"], "-312.40"
        )
        self.assertEqual(
            held["Liabilities:Credit Cards:Example Card"]["assert"],
            {"amount": "-312.40", "commodity": "USD"},
        )
        self.assertEqual(held["Assets:People:Fictional Friend"]["amount"], "-25.50")
        self.assertEqual(
            held["Assets:Bank:Yen Account"]["assert"],
            {"amount": "1000.00", "commodity": "JPY"},
        )
        for entry in entries:
            self.assertEqual(entry["postings"][1]["account"], "Equity:Opening Balances")
            self.assertEqual(
                entry["postings"][1]["commodity"], entry["postings"][0]["commodity"]
            )
        self.assertEqual(len({e["id"] for e in entries}), 4)
        self.assertEqual(read_manifest(self.root)["startDate"], "2026-11-05")
        self.assertIn(
            "Equity:Opening Balances",
            read_json(self.root / "data/accounts.json")["accounts"],
        )
        subprocess.run(
            [
                sys.executable,
                str(APPLICATION_ROOT / "scripts/ledger/generate_ledger.py"),
                "--root",
                str(self.root),
            ],
            check=True,
            capture_output=True,
        )
        journal = self.root / "expense_ledger.ledger"
        subprocess.run(
            [HLEDGER, "-f", str(journal), "check", "-s", "ordereddates"],
            check=True,
            capture_output=True,
        )
        report = subprocess.run(
            [HLEDGER, "-f", str(journal), "bal", "Liabilities", "-N", "--flat"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        self.assertIn("-312.40 USD", report)

    def test_refusals_leave_every_file_unchanged(self):
        self.opening("2026-11-05", "checking=100")
        snapshot = {p: p.read_bytes() for p in self.root.rglob("*.json")}
        refusals = [
            (("2026-11-06", "card=1"), "already starts on 2026-11-05"),
            (("2026-11-05", "checking=5"), "already has an opening balance"),
            (("2026-11-05", "card=1", "card=2"), "already has an opening balance"),
            (("2026-11-05", "Yen Account=1.5"), "at most 0 decimal places"),
            (("2026-11-05", "Example Card=lots"), "not an amount"),
            (("2026-11-05", "nobody=1"), "matches no declared account"),
            (("2026-11-05", "card"), "ACCOUNT=AMOUNT"),
        ]
        for arguments, message in refusals:
            with (
                self.subTest(arguments=arguments),
                self.assertRaisesRegex(ValueError, message),
            ):
                self.opening(*arguments)
        self.assertEqual(
            {p: p.read_bytes() for p in self.root.rglob("*.json")}, snapshot
        )

    def test_cli_names_ledger_dir_when_the_ledger_is_missing(self):
        with self.assertRaisesRegex(SystemExit, "Set LEDGER_DIR"):
            setup_ledger.main(["--root", str(self.root / "missing"), "account"])


class PrivateChecksTests(unittest.TestCase):
    def test_timeout_preserves_stdout_and_stderr_as_text(self):
        from io import StringIO
        from subprocess import TimeoutExpired
        from unittest.mock import patch

        import private_checks

        failure = TimeoutExpired(["fictional-check"], 1, b"a\nb\n", b"problem\xff\n")
        out = StringIO()
        with patch.object(private_checks.subprocess, "run", side_effect=failure):
            result = private_checks.run_checks(
                [("program", Path("fictional-check"))], Path.cwd(), out
            )
        self.assertEqual(result, 1)
        self.assertIn("    a\n    b\n    problem�\n", out.getvalue())


class FirstRunChangesTests(SetupFixture):
    """The first-run screen's single set of changes (review-dashboard/server/first_run.py)."""

    def test_declares_and_opens_every_row_in_memory_until_written(self):
        before = (self.root / "data/accounts.json").read_bytes()
        changes = setup_ledger.first_run_changes(
            self.root,
            "2026-11-05",
            [
                dict(
                    kind="bank",
                    label="Example Checking",
                    currency="USD",
                    balance="2400.00",
                ),
                dict(
                    kind="card", label="Example Card", currency="USD", balance="312.40"
                ),
                dict(
                    kind="bank", label="Travel Account", currency="EUR", balance="650"
                ),
                dict(
                    kind="person", label="Example Friend", currency="USD", balance="-20"
                ),
            ],
        )
        self.assertEqual(
            (self.root / "data/accounts.json").read_bytes(),
            before,
            "Nothing is written",
        )
        declared = changes[self.root / "data/accounts.json"]
        self.assertEqual(
            declared["accounts"]["Assets:Bank:Travel Account"],
            dict(
                kind="bank",
                currency="EUR",
                label="Travel Account",
                aliases=["travel account"],
                statement=None,
            ),
        )
        self.assertEqual(sorted(declared["commodities"]), ["EUR", "USD"])
        entries = changes[self.root / "data/expenses/2026.json"]
        assertion = {
            e["postings"][0]["account"]: e["postings"][0]["assert"] for e in entries
        }
        self.assertEqual(
            assertion["Liabilities:Credit Cards:Example Card"],
            dict(amount="-312.40", commodity="USD"),
        )
        self.assertEqual(
            assertion["Assets:People:Example Friend"],
            dict(amount="-20.00", commodity="USD"),
        )
        self.assertEqual(changes[self.root / "ledger.json"]["startDate"], "2026-11-05")
        self.write(changes)

    def test_an_account_declared_earlier_is_opened_once_and_conflicts_are_refused(self):
        self.add(kind="bank", label="Example Checking", aliases=["checking"])
        changes = setup_ledger.first_run_changes(
            self.root,
            "2026-11-05",
            [dict(kind="bank", label="Example Checking", currency="USD", balance="5")],
        )
        self.assertEqual(
            changes[self.root / "data/accounts.json"]["accounts"][
                "Assets:Bank:Example Checking"
            ]["aliases"],
            ["checking"],
        )
        with self.assertRaisesRegex(ValueError, "already a bank account in USD"):
            setup_ledger.first_run_changes(
                self.root,
                "2026-11-05",
                [
                    dict(
                        kind="bank",
                        label="Example Checking",
                        currency="EUR",
                        balance="5",
                    )
                ],
            )
        with self.assertRaisesRegex(ValueError, "decimal places"):
            setup_ledger.first_run_changes(
                self.root,
                "2026-11-05",
                [dict(kind="bank", label="Other", currency="USD", balance="5.001")],
            )
        with self.assertRaisesRegex(ValueError, "at least one"):
            setup_ledger.first_run_changes(self.root, "2026-11-05", [])


if __name__ == "__main__":
    unittest.main()
