"""Settings, first-run, command-line setup, price and hand-change writes on a SQLite ledger."""

from contextlib import redirect_stdout
from datetime import date
import importlib.util
import io
import json
import os
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

from support import Fixture, entry, hand_edit, posting
from write_case import FIRST_ID, OPERATION, WriteCase
from currency_settings import (
    create_account,
    update_currency,
    update_name,
    update_weekly_review,
)
from first_run import add_account, is_fresh, save_about, save_opening
import extension_update
import hand_commit
import setup_ledger
from settings import APPLICATION
from store import commodities, dump, format_store, read_json

PERSONA_SENSITIVE = True

PRICE_SPEC = importlib.util.spec_from_file_location(
    "price_job", APPLICATION / "scripts/prices/fetch_fund_navs.py"
)
assert PRICE_SPEC and PRICE_SPEC.loader
price_job = importlib.util.module_from_spec(PRICE_SPEC)
PRICE_SPEC.loader.exec_module(price_job)
DAY = "2026-10-01"


def save_name(settings):
    return update_name(settings, "River Ledger")


def save_schedule(settings):
    return update_weekly_review(settings, True, "Tuesday", OPERATION, lambda: DAY)


def save_default(settings):
    return update_currency(settings, "EUR")


def save_account_currency(settings):
    return update_currency(settings, "EUR", "Assets:Cash")


def save_account(settings):
    return create_account(settings, "wallet", "Cedar Transit", "EUR")


def save_first_account(settings):
    return add_account(settings, "card", "Cedar Card", "EUR")


def save_first_about(settings):
    return save_about(settings, "Cedar Ledger", "EUR")


def save_first_opening(settings):
    return save_opening(
        settings,
        DAY,
        [
            dict(
                kind="bank", label="Cedar Checking", currency="EUR", balance="1,240.00"
            ),
            dict(kind="card", label="Cedar Card", currency="USD", balance="14.25"),
        ],
        today=date.fromisoformat(DAY),
        operation_id=OPERATION,
    )


def make_setup(settings, *args):
    """`make add-account` or `make opening-balances`. Returns what it prints."""
    output = io.StringIO()
    with redirect_stdout(output):
        setup_ledger.main(["--root", str(settings.ledger), *args])
    return output.getvalue().strip()


def make_commit(settings, message, actor):
    """`make commit`, without `make hand-edit` before it."""
    said = dict(EXPENSES_COMMIT_MESSAGE=message, EXPENSES_COMMIT_ACTOR=actor)
    with patch.dict(os.environ, said), redirect_stdout(io.StringIO()):
        hand_commit.main(["commit", "--root", str(settings.ledger)])


class Format3AccountIntake(Fixture):
    def test_intake_replays_the_account_and_refuses_a_different_spec(self):
        from format3_store import connect
        from rules_service import digest

        intake = ("a" * 32, "b" * 32)
        with self.client(worker=False):
            result = create_account(
                self.settings, "card", "Fictional Intake Card", "EUR", intake=intake
            )
            again = create_account(
                self.settings, "card", " Fictional Intake Card ", "EUR", intake=intake
            )
            self.assertEqual(again["commit_id"], result["commit_id"])
            with self.assertRaisesRegex(ValueError, "This setup request changed"):
                create_account(
                    self.settings, "card", "Fictional Intake Card", "GBP", intake=intake
                )
            intake_digest = digest([*intake, "account"])
            (receipt,) = connect(self.ledger).receipts(intake_digest[:32])
            self.assertEqual(
                receipt["request_hash"],
                digest([intake_digest, "card", "Fictional Intake Card", "EUR"]),
            )
            self.assertEqual(receipt["result"]["account"], result["account"])
            self.assertEqual(self.head(), result["commit_id"])


class SetupCase(WriteCase):
    def lines(self, observed):
        """The audit lines the write added."""
        before = self.files()
        return [
            json.loads(line)
            for path, data in observed["audit"].items()
            for line in data.removeprefix(before.get(path, b"")).splitlines()
        ]

    def declare_fund(self):
        path = self.ledger / "data/accounts.json"
        declared = read_json(path)
        known = commodities(declared)
        declared["commodities"] += [c for c in ("CEDAR", "EUR") if c not in known]
        dump(path, declared)

    def assert_unchanged(self, observed):
        self.assertEqual(observed["files"], self.files())
        self.assertEqual(observed["messages"], [])

    def document(self, observed, path):
        return json.loads(observed["files"][path])

    def assert_settings_change(self, observed, description, paths, marker=FIRST_ID):
        """One change with its marker, and one audit line that names every changed path."""
        self.assertEqual(
            observed["messages"], [f"{description}\n\nDraft: {marker:032x}"]
        )
        self.assertEqual(observed["result"]["commit_id"], 0)
        (line,) = self.lines(observed)
        self.assertEqual(
            (line["kind"], line["actor"], line["message"]),
            ("change", "user", observed["messages"][0]),
        )
        self.assertEqual([row["path"] for row in line["paths"]], paths)
        return line


class SettingsWrites(SetupCase):
    """Writes on the small offline ledger, which has no entries: setup is still open."""

    def seed_payment(self):
        dump(
            self.ledger / "data/expenses/2026.json",
            [
                entry(
                    "f" * 16,
                    DAY,
                    "Fictional payment",
                    [
                        posting("Expenses:Food", "12.00"),
                        posting("Assets:Cash", "-12.00"),
                    ],
                )
            ],
        )

    def seed_account(self, kind, label, currency):
        changes, account = setup_ledger.account_changes(
            self.ledger, kind=kind, label=label, currency=currency
        )
        for path, value in changes.items():
            dump(path, value)
        return account

    def test_name_and_its_audit_line(self):
        observed = self.write(lambda settings: update_name(settings, "  Île Ledger  "))
        self.assertEqual(observed["result"]["name"], "Île Ledger")
        self.assertEqual(self.document(observed, "ledger.json")["name"], "Île Ledger")
        self.assert_settings_change(observed, "Change ledger name", ["ledger.json"])

    def test_same_name_saves_nothing(self):
        observed = self.write(lambda settings: update_name(settings, "Offline fixture"))
        self.assertEqual(observed["result"], dict(name="Offline fixture", commit_id=-1))
        self.assert_unchanged(observed)

    def test_a_failed_save_changes_nothing(self):
        for operation in (
            save_name,
            save_schedule,
            save_default,
            save_account_currency,
            save_account,
            save_first_about,
            save_first_account,
            save_first_opening,
            lambda settings: make_setup(
                settings, "account", "--kind", "bank", "--label", "Cedar Checking"
            ),
            lambda settings: make_setup(
                settings, "opening", "--date", DAY, "Assets:Cash=15.00"
            ),
        ):
            with self.subTest(operation=operation.__name__):

                def run(settings, operation=operation):
                    with self.failing_save(RuntimeError("injected save failure")):
                        return operation(settings)

                observed = self.write(run, refusals=True)
                self.assertEqual(observed["refusal"][1], "injected save failure")
                self.assert_unchanged(observed)

    def test_about_save(self):
        observed = self.write(save_first_about)
        self.assertEqual(
            observed["result"], dict(name="Cedar Ledger", currency="EUR", commit_id=0)
        )
        manifest = self.document(observed, "ledger.json")
        self.assertEqual(
            (manifest["name"], manifest["defaultCurrency"]), ("Cedar Ledger", "EUR")
        )
        self.assert_settings_change(
            observed, "Set name and main currency in first run", ["ledger.json"]
        )

    def test_about_without_a_change_saves_nothing(self):
        observed = self.write(
            lambda settings: save_about(settings, "Offline fixture", "INR")
        )
        self.assertEqual(
            observed["result"],
            dict(name="Offline fixture", currency="INR", unchanged=True, commit_id=-1),
        )
        self.assert_unchanged(observed)

    def test_first_run_statement_account(self):
        observed = self.write(save_first_account)
        account = "Liabilities:Credit Cards:Cedar Card"
        self.assertEqual(
            observed["result"],
            dict(account=account, currency="EUR", label="Cedar Card", commit_id=0),
        )
        self.assertEqual(
            self.document(observed, "data/accounts.json")["accounts"][account],
            dict(
                kind="card",
                currency="EUR",
                label="Cedar Card",
                aliases=["cedar card"],
                statement=None,
            ),
        )
        self.assert_settings_change(
            observed,
            "Add Cedar Card account (EUR) in first run",
            ["data/accounts.json"],
        )

    def test_duplicate_first_run_statement_account(self):
        self.seed_account("card", "Cedar Card", "EUR")
        error = "An account called Cedar Card already exists. Choose it, or use another name."
        observed = self.write(save_first_account, refusals={error: "duplicate_account"})
        self.assertEqual(observed["refusal"], ("duplicate_account", error, None))
        self.assert_unchanged(observed)

    def test_opening_reuses_an_account_and_replays_once(self):
        self.seed_account("card", "Cedar Card", "USD")

        def run(settings):
            opening = save_first_opening(settings)
            self.assertEqual(opening, save_first_opening(settings))
            return opening

        observed = self.write(run)
        self.assertEqual(
            observed["result"]["accounts"],
            [
                "Assets:Cash",
                "Liabilities:Credit Cards:Cedar Card",
                "Assets:Bank:Cedar Checking",
            ],
        )
        self.assertEqual(
            [
                (row["date"], row["description"], row["postings"][0]["assert"])
                for row in self.document(observed, "data/expenses/2026.json")
            ],
            [
                (DAY, "Opening balance", dict(amount=amount, commodity=currency))
                for amount, currency in (("1240.00", "EUR"), ("-14.25", "USD"))
            ],
        )
        self.assertEqual(self.document(observed, "ledger.json")["startDate"], DAY)
        line = self.assert_settings_change(
            observed,
            "Record opening balances for 2 accounts in first run",
            ["data/accounts.json", "data/expenses/2026.json", "ledger.json"],
            int(OPERATION, 16),
        )
        self.assertEqual([row["action"] for row in line["entries"]], ["added"] * 2)

    def test_bad_opening_input_does_not_save_its_new_account(self):
        def run(settings):
            rows = [
                dict(
                    kind="bank", label="Cedar Checking", currency="EUR", balance="3.141"
                )
            ]
            return save_opening(settings, DAY, rows, today=date.fromisoformat(DAY))

        error = "EUR amounts have at most 2 decimal places: '3.141'."
        observed = self.write(run, refusals={error: "ValueError"})
        self.assert_unchanged(observed)

    def test_schedule_replays_and_refuses_an_invalid_day_or_a_changed_request(self):
        def run(settings):
            with self.assertRaisesRegex(
                ValueError, "Invalid ledger.json.modules.weeklyReviewDay"
            ):
                update_weekly_review(
                    settings, True, "Fictional day", OPERATION, lambda: DAY
                )
            first = save_schedule(settings)
            self.assertEqual(first, save_schedule(settings))
            with self.assertRaisesRegex(ValueError, "This setup request changed"):
                update_weekly_review(settings, False, "Tuesday", OPERATION, lambda: DAY)
            return first

        observed = self.write(run)
        modules = self.document(observed, "ledger.json")["modules"]
        self.assertEqual(modules["weeklyReviewEnabledOn"], DAY)
        self.assert_settings_change(
            observed,
            "Change weekly review schedule",
            ["ledger.json"],
            int(OPERATION, 16),
        )

    def test_duplicate_dashboard_account(self):
        self.seed_account("bank", "Cedar Checking", "EUR")
        error = "An account with this name already exists"
        observed = self.write(
            lambda settings: create_account(settings, "bank", "Cedar Checking", "EUR"),
            refusals={error: "duplicate_account"},
        )
        self.assertEqual(observed["refusal"], ("duplicate_account", error, None))
        self.assert_unchanged(observed)

    def test_account_currency_refuses_a_live_transaction(self):
        self.seed_payment()
        error = f"Assets:Cash: currency is fixed by transaction {'f' * 16} on {DAY}"
        observed = self.write(
            save_account_currency, refusals={error: "transaction_currency"}
        )
        self.assertEqual(observed["refusal"], ("transaction_currency", error, None))
        self.assert_unchanged(observed)

    def test_an_interrupted_currency_command_restores_the_hand_edit(self):
        """`make set-account-currency` with LEDGER_DIR at an open hand edit."""
        import set_account_currency

        make_setup(self.settings, "opening", "--date", DAY, "Assets:Cash=15.00")
        with redirect_stdout(io.StringIO()):
            hand_commit.main(["edit", "--root", str(self.ledger)])
        tree = hand_commit.find(self.ledger)
        command = ["set_account_currency", "--root", str(tree), "Assets:Cash", "EUR"]
        before, actual, written = hand_commit.digests(tree), dump, []

        def fail_after_the_second_file(path, value):
            actual(path, value)
            written.append(path)
            if len(written) == 2:
                raise RuntimeError("interrupted currency change")

        with (
            patch.object(sys, "argv", command),
            patch.object(
                set_account_currency, "dump", side_effect=fail_after_the_second_file
            ),
            self.assertRaisesRegex(RuntimeError, "interrupted currency change"),
        ):
            set_account_currency.main()
        self.assertEqual(hand_commit.digests(tree), before)
        with patch.object(sys, "argv", command), redirect_stdout(io.StringIO()):
            set_account_currency.main()
        (opening,) = read_json(tree / "data/expenses/2026.json")
        self.assertEqual(
            [(row["amount"], row["commodity"]) for row in opening["postings"]],
            [("15.00", "EUR"), ("-15.00", "EUR")],
        )

    def test_currency_commands_change_the_ledger(self):
        self.activate_format3()
        for command, arguments in (
            ("set-default-currency", "EUR"),
            ("set-account-currency", "Assets:Cash EUR"),
        ):
            with self.subTest(command=command):
                result = subprocess.run(
                    [
                        *("make", "--no-print-directory", command),
                        f"ARGS={arguments}",
                    ],
                    cwd=self.application,
                    env={
                        **os.environ,
                        "LEDGER_DIR": str(self.ledger),
                        "LEDGER_PYTHON": sys.executable,
                    },
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertEqual(result.returncode, 0, result.stderr[-300:])

    def test_a_price_source_changed_during_the_download_saves_nothing(self):
        self.declare_fund()

        def run(settings):
            downloaded = ("old-source", {}, {(DAY, "CEDAR", "EUR"): "8"})
            with (
                patch.object(price_job, "price_source", return_value="new-source"),
                patch.object(price_job, "download", return_value=downloaded),
            ):
                return dict(changed=price_job.update(settings.ledger))

        observed = self.write(run)
        self.assertEqual(observed["result"], dict(changed=False))
        self.assert_unchanged(observed)

    def test_the_price_job_saves_one_change_or_nothing_after_a_failure(self):
        self.declare_fund()
        for fail in (False, True):
            with self.subTest(fail=fail):

                def run(settings, fail=fail):
                    downloaded = (
                        "test-source",
                        {},
                        {("2026-10-02", "CEDAR", "EUR"): "8"},
                    )
                    failure = self.failing_save(RuntimeError("injected save failure"))
                    with (
                        patch.object(
                            price_job, "price_source", return_value="test-source"
                        ),
                        patch.object(price_job, "download", return_value=downloaded),
                        redirect_stdout(io.StringIO()),
                    ):
                        if fail:
                            with failure:
                                price_job.update(settings.ledger, scheduled=True)
                        return dict(
                            changed=price_job.update(settings.ledger, scheduled=True)
                        )

                observed = self.write(run, refusals=True if fail else None)
                if fail:
                    self.assertEqual(observed["refusal"][1], "injected save failure")
                    self.assert_unchanged(observed)
                    continue
                self.assertEqual(observed["result"], dict(changed=True))
                self.assertEqual(
                    observed["messages"], ["Add fund prices through 2026-10-02"]
                )
                self.assertIn(
                    b'P 2026-10-02 "CEDAR" 8 EUR\n',
                    observed["files"][price_job.PRICE_PATH],
                )
                self.assertEqual(observed["audit"], {})


class PersonaSetup(SetupCase):
    """The same writes on a whole fictional ledger."""

    def setUp(self):
        super().setUp()
        self.use_persona()

    def test_input_refusals_leave_the_ledger_untouched(self):
        def run(settings):
            for action, reason in (
                (lambda: update_name(settings, " "), "Enter a name on one line"),
                (lambda: update_name(settings, "One\nTwo"), "Enter a name on one line"),
                (
                    lambda: update_weekly_review(
                        settings, True, "Bad day", OPERATION, lambda: DAY
                    ),
                    "weeklyReviewDay",
                ),
                (lambda: update_currency(settings, "eur"), "three-letter uppercase"),
                (
                    lambda: update_currency(settings, "EUR", "Assets:Bank:Undeclared"),
                    "declared balance-sheet",
                ),
                (
                    lambda: create_account(settings, "unknown", "Cedar Account", "EUR"),
                    "Choose an account kind",
                ),
                (
                    lambda: create_account(settings, "bank", "Cedar:Account", "EUR"),
                    "without a colon",
                ),
                (
                    lambda: create_account(settings, "bank", "Cedar Account", "ZZZ"),
                    "supported currency",
                ),
                (
                    lambda: save_about(settings, "Cedar Ledger", "ZZZ"),
                    "supported currency",
                ),
                (lambda: add_account(settings, "cash", "Cash", "EUR"), "Bank or Card"),
                (lambda: save_opening(settings, "invalid", []), "calendar date"),
                (
                    lambda: save_opening(
                        settings, "2099-01-01", [], today=date.fromisoformat(DAY)
                    ),
                    "in the future",
                ),
                (
                    lambda: save_opening(settings, DAY, []),
                    "between one and a hundred accounts",
                ),
                (
                    lambda: extension_update.plan(settings.ledger, "../invalid"),
                    "NAME must be an extension name",
                ),
                (
                    lambda: price_job.parse_directives("P 2026-10-01 CEDAR 0 EUR"),
                    "Invalid price directive",
                ),
                (
                    lambda: make_commit(settings, "Hand change", "unknown"),
                    "by=user or by=agent",
                ),
                (lambda: make_commit(settings, " ", "user"), "usage: make commit"),
            ):
                with self.assertRaisesRegex(ValueError, reason):
                    action()
            with self.assertRaisesRegex(SystemExit, "Unknown statement reader"):
                make_setup(
                    settings,
                    *("account", "--kind", "bank", "--label", "Cedar Account"),
                    *("--reader", "missing-reader"),
                )

        observed = self.write(run)
        self.assert_unchanged(observed)

    def test_formatting_a_malformed_document_leaves_its_bytes_alone(self):
        """`make format` with LEDGER_DIR at an open hand edit."""

        def run(settings):
            with redirect_stdout(io.StringIO()):
                hand_commit.main(["edit", "--root", str(settings.ledger)])
            tree = hand_commit.find(settings.ledger)
            accounts = tree / "data/accounts.json"
            malformed = json.dumps({**read_json(accounts), "unexpected": True})
            accounts.write_text(malformed)
            with self.assertRaisesRegex(ValueError, "unexpected"):
                format_store(tree)
            self.assertEqual(accounts.read_text(), malformed)
            make_commit(settings, "Fictional malformed edit", "user")

        observed = self.write(run, refusals=True)
        self.assertIn("unexpected", observed["refusal"][1])
        self.assertIn("Nothing was committed", observed["refusal"][1])
        self.assert_unchanged(observed)

    def test_weekly_schedule(self):
        observed = self.write(save_schedule)
        self.assertEqual(
            observed["result"], dict(enabled=True, day="Tuesday", commit_id=0)
        )
        modules = self.document(observed, "ledger.json")["modules"]
        self.assertEqual(
            (modules["weeklyReview"], modules["weeklyReviewDay"]), (True, "Tuesday")
        )
        self.assertEqual(len(observed["messages"]), 1)

    def test_default_currency(self):
        currency = "GBP" if self.currency == "EUR" else "EUR"
        observed = self.write(lambda settings: update_currency(settings, currency))
        self.assertEqual(
            observed["result"], dict(currency=currency, account=None, commit_id=0)
        )
        self.assertEqual(
            self.document(observed, "ledger.json")["defaultCurrency"], currency
        )
        self.assert_settings_change(
            observed,
            f"Change default currency to {currency}",
            ["ledger.json"],
        )

    def test_setup_commands_declare_and_open_a_loan(self):
        account = "Liabilities:Loans:Cedar Loan"
        start = read_json(self.ledger / "ledger.json").get("startDate", DAY)

        def run(settings):
            return dict(
                account=make_setup(
                    settings, "account", "--kind", "loan", "--label", "Cedar Loan"
                ),
                opening=make_setup(
                    settings, "opening", "--date", start, "Cedar Loan=20"
                ),
            )

        observed = self.write(run)
        self.assertEqual(
            observed["result"],
            dict(
                account=f"Declared {account}. Committed.",
                opening=f"Recorded 1 opening balance(s) on {start} and set startDate. Committed.",
            ),
        )
        self.assertEqual(
            [message.splitlines()[0] for message in observed["messages"]],
            [f"Add account {account}", "Record opening balances"],
        )
        self.assertEqual(
            [(row["actor"], row["note"]) for row in self.lines(observed)],
            [("user", "Setup via command line")] * 2,
        )
        # Money owed is typed as a positive amount and held as a negative one.
        (opening,) = [
            row
            for row in self.document(observed, f"data/expenses/{start[:4]}.json")
            if row["postings"][0]["account"] == account
        ]
        owed = dict(amount="-20.00", commodity=self.currency)
        self.assertEqual(opening["postings"][0]["assert"], owed)

    def test_first_run_closes_once_the_ledger_has_entries(self):
        fresh = is_fresh(self.ledger)
        observed = self.write(save_first_about, refusals=None if fresh else True)
        if fresh:
            self.assertEqual(observed["result"]["name"], "Cedar Ledger")
            return
        self.assertIn("setup is finished", observed["refusal"][1])
        self.assert_unchanged(observed)

    def test_create_dashboard_account(self):
        observed = self.write(save_account)
        account = "Assets:Wallet:Cedar Transit"
        self.assertEqual(
            observed["result"], dict(account=account, currency="EUR", commit_id=0)
        )
        self.assertEqual(
            self.document(observed, "data/accounts.json")["accounts"][account],
            dict(
                kind="wallet",
                currency="EUR",
                label="Cedar Transit",
                aliases=["cedar transit"],
                statement=None,
            ),
        )
        self.assert_settings_change(
            observed,
            "Add Cedar Transit account (EUR)",
            ["data/accounts.json"],
        )

    def test_account_currency_in_settings(self):
        changes, account = setup_ledger.account_changes(
            self.ledger, kind="loan", label="Cedar Loan", currency="USD"
        )
        for path, value in changes.items():
            dump(path, value)
        observed = self.write(
            lambda settings: update_currency(settings, "EUR", account)
        )
        self.assertEqual(
            observed["result"], dict(currency="EUR", account=account, commit_id=0)
        )
        accounts = self.document(observed, "data/accounts.json")["accounts"]
        self.assertEqual(accounts[account]["currency"], "EUR")
        self.assert_settings_change(
            observed,
            f"Change account {account} currency to EUR",
            ["data/accounts.json"],
        )

    def test_extension_listing_reaches_every_entry_with_its_actor(self):
        definition = {
            "name": "project",
            "description": "Fictional project costs.",
            "fields": {
                "reference": {
                    "type": "text",
                    "filled-by": "person",
                    "description": "Project reference.",
                    "journal-tag": "project-reference",
                }
            },
        }

        def run(settings):
            with redirect_stdout(io.StringIO()):
                hand_commit.main(["edit", "--root", str(settings.ledger)])
                tree = hand_commit.find(settings.ledger)
                (tree / "extensions").mkdir(exist_ok=True)
                (tree / "extensions/project.json").write_text(json.dumps(definition))
                manifest = read_json(tree / "ledger.json")
                manifest["extensions"]["project"] = {"ask": False}
                dump(tree / "ledger.json", manifest)
                result = extension_update.update(
                    settings.ledger, "project", actor="agent"
                )
            return dict(listed=result["listed"], changed=result["changed"])

        observed = self.write(run)
        rows = [
            row
            for path in observed["files"]
            if path.startswith("data/expenses/")
            for row in self.document(observed, path)
        ]
        self.assertTrue(all(row["extensions"]["project"] is None for row in rows))
        self.assertTrue(observed["result"]["listed"])
        self.assertGreaterEqual(observed["result"]["changed"], len(rows))
        (message,) = observed["messages"]
        self.assertEqual(
            message.splitlines(),
            [
                "Update extension project via make extension-update",
                "",
                "Listed: yes",
                "Fields added: none",
                "Fields removed: none",
                f"Entries changed: {observed['result']['changed']}",
                "Added-by: agent (extension update)",
            ],
        )

    def test_a_hand_change_without_entries_or_files_needs_no_actor_or_audit(self):
        self.declare_fund()

        def change(tree):
            manifest = read_json(tree / "ledger.json")
            dump(tree / "ledger.json", {**manifest, "name": "Cedar Ledger"})
            prices = tree / price_job.PRICE_PATH
            prices.parent.mkdir(parents=True, exist_ok=True)
            with prices.open("a") as file:
                file.write('P 2026-10-02 "CEDAR" 8 EUR\n')

        observed = self.write(
            lambda settings: hand_edit(settings.ledger, change, "Hand change", "")
        )
        self.assertIsNone(observed["refusal"])
        self.assertEqual(observed["messages"], ["Hand change"])
        self.assertEqual(self.document(observed, "ledger.json")["name"], "Cedar Ledger")
        self.assertEqual(self.lines(observed), [])

    def test_a_price_saved_during_the_download_wins(self):
        self.declare_fund()

        def run(settings):
            def other_writer(tree):
                path = tree / price_job.PRICE_PATH
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a") as file:
                    file.write("P 2026-10-01 CEDAR 7 EUR\n")

            def fetch(*_):
                hand_edit(settings.ledger, other_writer, "Another price", "")
                return "P 2026-10-01 CEDAR 5 EUR\nP 2026-10-02 CEDAR 8.0 EUR\n"

            source = SimpleNamespace(commodities=("CEDAR",), fetch=fetch)
            with (
                patch.object(price_job, "price_source", return_value="test-source"),
                patch.object(price_job, "load_source", return_value=source),
            ):
                return dict(
                    changed=price_job.update(
                        settings.ledger, date(2026, 10, 1), date(2026, 10, 2)
                    )
                )

        observed = self.write(run)
        self.assertEqual(observed["result"], dict(changed=True))
        prices = observed["files"][price_job.PRICE_PATH].decode().splitlines()
        self.assertEqual(
            [line for line in prices if "CEDAR" in line],
            ['P 2026-10-01 "CEDAR" 7 EUR', 'P 2026-10-02 "CEDAR" 8.0 EUR'],
        )
        self.assertEqual(
            observed["messages"],
            ["Another price", "Add fund prices through 2026-10-02"],
        )
        self.assertEqual(self.lines(observed), [])
