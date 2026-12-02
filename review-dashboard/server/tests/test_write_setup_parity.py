"""W6 parity through the existing settings transaction."""

from datetime import date
import importlib.util
import json
import os
import secrets
import shutil
import sys
from types import SimpleNamespace
from uuid import UUID
from unittest import skipUnless
from unittest.mock import patch

from support import FORMAT3, Fixture
from write_parity import OPERATION, WriteParity, files
from currency_settings import (
    SettingsRecords,
    create_account,
    update_currency,
    update_name,
    update_weekly_review,
)
from first_run import add_account, save_about, save_opening, setup_ledger
import commit
import extension_update
from setup import new_ledger
from settings import APPLICATION
from store import dump, format_store, read_json
from ledger_lock import ledger_lock
from transactions import Transaction, jj
from write_commands import versions

PERSONA_SENSITIVE = True


class Format3AccountIntake(Fixture):
    @skipUnless(FORMAT3, "Format 3 has native intake receipts")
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


class NameWriteParity(WriteParity):
    def test_name_and_audit_bytes(self):
        observed = self.compare_write(
            lambda settings: update_name(settings, "  Île Ledger  ")
        )
        self.assertEqual(observed["result"]["name"], "Île Ledger")
        self.assertTrue(
            observed["messages"][0].startswith("Change ledger name\n\nDraft: ")
        )
        self.assertEqual(len(observed["audit"]), 1)

    def test_same_name_is_an_audit_only_change(self):
        observed = self.compare_write(
            lambda settings: update_name(settings, "Offline fixture")
        )
        row = json.loads(next(iter(observed["audit"].values())))
        self.assertEqual(row["paths"], [])

    def test_name_input_refusal(self):
        observed = self.compare_write(
            lambda settings: update_name(settings, "One\nTwo"), plans=0
        )
        self.assertEqual(
            observed["refusal"], ("ValueError", "Enter a name on one line", None)
        )
        self.assertEqual(observed["messages"], [])

    def test_fault_after_audit_append_rolls_back(self):
        def run(settings):
            with patch(
                "commit.verify", side_effect=ValueError("injected verification failure")
            ):
                return update_name(settings, "River Ledger")

        observed = self.compare_write(run)
        self.assertIn("injected verification failure", observed["refusal"][1])
        self.assertEqual(observed["files"], files(self.ledger))
        self.assertEqual(observed["messages"], [])

    def test_recovery_after_interruption_uses_the_same_before_images(self):
        def run(settings):
            with (
                patch(
                    "commit.verify",
                    side_effect=ValueError("injected verification failure"),
                ),
                patch.object(
                    Transaction,
                    "rollback",
                    side_effect=RuntimeError("interrupted before rollback"),
                ),
            ):
                return update_name(settings, "River Ledger")

        def recover(settings):
            store = SettingsRecords(settings.ledger)
            (journal,) = store.root.glob("*/transaction.json")
            row = json.loads((journal.parent / "record.json").read_text())
            self.assertNotEqual(files(settings.ledger), files(self.ledger))
            with ledger_lock(settings.ledger):
                self.assertIsNone(Transaction(settings, store, row).recover())

        observed = self.compare_write(run, recover=recover)
        self.assertEqual(observed["files"], files(self.ledger))
        self.assertEqual(observed["messages"], [])

    def test_native_failure_falls_back_before_apply(self):
        with (
            patch.dict(os.environ, EXPENSES_CORE="1"),
            patch.object(
                self.core, "plan_write", side_effect=RuntimeError("planner unavailable")
            ),
            self.assertLogs("write_commands", "WARNING"),
        ):
            result = update_name(self.settings, "River Ledger")
        self.assertEqual(result["name"], "River Ledger")

    def test_dependency_change_refuses_before_the_commit_callback(self):
        before = files(self.ledger)

        def changed(root, revision=None):
            current = versions(root, revision)
            if revision is None:
                current["working_copy"] = "another revision"
            return current

        with (
            patch.dict(os.environ, EXPENSES_CORE="1"),
            patch("write_commands.versions", side_effect=changed),
            patch("currency_settings.commit_settings") as persist,
            self.assertRaisesRegex(self.core.WriteConflict, "changed before the write"),
        ):
            update_name(self.settings, "River Ledger")
        persist.assert_not_called()
        self.assertEqual(files(self.ledger), before)


PRICE_SPEC = importlib.util.spec_from_file_location(
    "price_job", APPLICATION / "scripts/prices/fetch_fund_navs.py"
)
price_job = importlib.util.module_from_spec(PRICE_SPEC)
PRICE_SPEC.loader.exec_module(price_job)
DEFINITION = {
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
DAY = "2026-10-01"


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


def hand_save(root, message="Hand change", actor="user"):
    return commit.commit(root, message, actor=actor, emit=lambda *args: None)


def stage_extension(root, definition=DEFINITION):
    path = root / "extensions/project.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(definition) + "\n")
    manifest = root / "ledger.json"
    settings = read_json(manifest)
    settings["extensions"]["project"] = {"ask": False}
    dump(manifest, settings)


class FreshSetupParity(WriteParity):
    def test_settings_and_first_run_refuse_drift_after_projection(self):
        from currency_settings import commit_settings

        for operation in (save_schedule, save_first_opening):
            with self.subTest(operation=operation.__name__):

                def run(settings):
                    path = settings.ledger / "ledger.json"
                    before = files(settings.ledger)
                    saved = {}

                    def edited(*args, **kwargs):
                        manifest = read_json(path)
                        manifest["name"] = "Fictional concurrently edited name"
                        dump(path, manifest)
                        saved["bytes"] = path.read_bytes()
                        return commit_settings(*args, **kwargs)

                    with patch("currency_settings.commit_settings", side_effect=edited):
                        with self.assertRaisesRegex(
                            ValueError, "changed before the write"
                        ):
                            operation(settings)
                    self.assertEqual(
                        files(settings.ledger),
                        {**before, "ledger.json": saved["bytes"]},
                    )

                self.compare_write(
                    run,
                    expect_clean=False,
                    plans=1 if operation is save_schedule else 3,
                )
                for path in self.base.glob("ledger-parity-*"):
                    shutil.rmtree(path)

    def test_about_save(self):
        observed = self.compare_write(save_first_about, plans=2)
        self.assertEqual(observed["result"]["name"], "Cedar Ledger")
        self.assertEqual(len(observed["audit"]), 1)

    def test_first_run_statement_account(self):
        observed = self.compare_write(save_first_account, plans=2)
        self.assertEqual(
            observed["result"]["account"], "Liabilities:Credit Cards:Cedar Card"
        )

    def test_opening_reuses_an_account_and_replays_once(self):
        setup_ledger.apply(
            self.ledger,
            lambda: setup_ledger.account_changes(
                self.ledger, kind="card", label="Cedar Card", currency="USD"
            ),
        )
        self.checkpoint("Declare a fictional card")

        def run(settings):
            opening = save_first_opening(settings)
            self.assertEqual(opening, save_first_opening(settings))
            return opening

        observed = self.compare_write(run, plans=3)
        self.assertEqual(
            observed["result"]["accounts"],
            [
                "Assets:Cash",
                "Liabilities:Credit Cards:Cedar Card",
                "Assets:Bank:Cedar Checking",
            ],
        )
        self.assertEqual(len(observed["messages"]), 1)
        self.assertIn(
            b'"amount": "-14.25"', observed["files"]["data/expenses/2026.json"]
        )

    def test_about_noop(self):
        observed = self.compare_write(
            lambda settings: save_about(settings, "Offline fixture", "INR"), plans=0
        )
        self.assertEqual(
            observed["result"],
            dict(name="Offline fixture", currency="INR", unchanged=True),
        )
        self.assertEqual(observed["audit"], {})

    def test_settings_faults_after_audit_append(self):
        cases = [
            (save_schedule, 2),
            (save_default, 2),
            (save_account_currency, 2),
            (save_account, 2),
            (save_first_about, 2),
            (save_first_account, 2),
            (save_first_opening, 4),
        ]
        # Each operation gets independent copies of the same seed.
        base = self.base
        for index, (operation, plans) in enumerate(cases):
            with self.subTest(operation=operation.__name__):
                self.base = base / str(index)
                self.base.mkdir()

                def run(settings):
                    with patch(
                        "commit.verify",
                        side_effect=ValueError("injected verification failure"),
                    ):
                        return operation(settings)

                observed = self.compare_write(run, plans=plans)
                self.assertEqual(observed["files"], files(self.ledger))
                self.assertEqual(observed["audit"], {})
                self.assertEqual(observed["messages"], [])
        self.base = base

    def test_invalid_schedule_and_replay_refuse_before_writes(self):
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

        self.compare_write(run, plans=3)

    def test_duplicate_first_run_statement_account(self):
        setup_ledger.apply(
            self.ledger,
            lambda: setup_ledger.account_changes(
                self.ledger, kind="card", label="Cedar Card", currency="EUR"
            ),
        )
        self.checkpoint("Declare a fictional card")
        error = "An account called Cedar Card already exists. Choose it, or use another name."
        observed = self.compare_write(
            save_first_account, refusals={error: "duplicate_account"}
        )
        self.assertEqual(observed["refusal"], ("duplicate_account", error, None))

    def test_bad_opening_input_does_not_plan_or_write(self):
        def run(settings):
            rows = [
                dict(
                    kind="bank", label="Cedar Checking", currency="EUR", balance="3.141"
                )
            ]
            return save_opening(settings, DAY, rows, today=date.fromisoformat(DAY))

        observed = self.compare_write(
            run
        )  # The proposed account was only declared in memory.
        self.assertIn(
            "EUR amounts have at most 2 decimal places", observed["refusal"][1]
        )
        self.assertEqual(observed["files"], files(self.ledger))

    def test_duplicate_dashboard_account(self):
        def run(settings):
            return create_account(settings, "bank", "Cedar Checking", "EUR")

        setup_ledger.apply(
            self.ledger,
            lambda: setup_ledger.account_changes(
                self.ledger, kind="bank", label="Cedar Checking", currency="EUR"
            ),
        )
        self.checkpoint("Declare a fictional account")
        error = "An account with this name already exists"
        observed = self.compare_write(run, refusals={error: "duplicate_account"})
        self.assertEqual(observed["refusal"], ("duplicate_account", error, None))
        self.assertEqual(observed["messages"], [])

    def test_staged_account_and_opening_failures_restore_prior_bytes(self):
        actual = setup_ledger.dump
        base = self.base
        for action in ("account", "opening"):
            with self.subTest(action=action):
                self.base = base / action
                self.base.mkdir()

                def run(settings):
                    def dump_then_fail(path, value):
                        actual(path, value)
                        raise RuntimeError("interrupted staged setup")

                    def changes():
                        if action == "account":
                            return setup_ledger.account_changes(
                                settings.ledger, kind="bank", label="Cedar Checking"
                            )
                        return setup_ledger.opening_changes(
                            settings.ledger, DAY, ["Assets:Cash=15.00"]
                        )

                    with patch.object(setup_ledger, "dump", side_effect=dump_then_fail):
                        setup_ledger.apply(settings.ledger, changes)

                observed = self.compare_write(run)
                self.assertEqual(observed["refusal"][1], "interrupted staged setup")
                self.assertEqual(observed["files"], files(self.ledger))
        self.base = base

    def test_new_ledger_commit_bytes_and_cleanup(self):
        def run(settings):
            target = settings.ledger / "drafts/new-ledger"
            target.parent.mkdir()
            with (
                patch.object(new_ledger.uuid, "uuid4", return_value=UUID(int=1)),
                patch.dict(
                    os.environ,
                    LEDGER_PYTHON=sys.executable,
                ),
            ):
                created = new_ledger.create(
                    target,
                    " Cedar Ledger ",
                    "EUR",
                    "en-IE",
                    "jj",
                    date.fromisoformat(DAY),
                )
                result = {key: value for key, value in created.items() if key != "path"}
                result["files"] = files(target)
                result["description"] = jj(
                    target, "log", "-r", "main", "--no-graph", "-T", "description"
                )
                with patch.object(
                    new_ledger,
                    "first_commit",
                    side_effect=new_ledger.SetupError("injected publication failure"),
                ):
                    with self.assertRaisesRegex(
                        new_ledger.SetupError, "injected publication failure"
                    ):
                        new_ledger.create(
                            target.with_name("rollback"),
                            "Cedar Ledger",
                            "EUR",
                            vcs="jj",
                        )
                self.assertFalse(target.with_name("rollback").exists())
            return result

        observed = self.compare_write(run, plans=2)
        self.assertEqual(observed["result"]["defaultCurrency"], "EUR")
        self.assertIn(
            "Create ledger from the AgentExpense template",
            observed["result"]["description"],
        )

    def test_uncovered_hand_commit_needs_no_actor_or_audit(self):
        def run(settings):
            path = settings.ledger / "ledger.json"
            dump(path, {**read_json(path), "name": "Cedar Ledger"})
            return dict(commit_id=hand_save(settings.ledger, actor=None))

        observed = self.compare_write(run)
        self.assertEqual(observed["messages"], ["Hand change\n"])
        self.assertEqual(observed["audit"], {})

    def test_price_source_change_during_download_leaves_file_alone(self):
        def run(settings):
            downloaded = ("old-source", {}, {(DAY, "CEDAR", "EUR"): "8"})
            with (
                patch.object(price_job, "price_source", return_value="new-source"),
                patch.object(price_job, "download", return_value=downloaded),
            ):
                return dict(changed=price_job.update(settings.ledger))

        observed = self.compare_write(run)
        self.assertEqual(observed["result"], dict(changed=False))
        self.assertEqual(observed["files"], files(self.ledger))

    def test_hand_verification_failure_preserves_staged_edits(self):
        def run(settings):
            evidence = settings.ledger / "Bills/pending.txt"
            evidence.write_text("Fictional evidence\n")
            with patch(
                "commit.verify", side_effect=ValueError("injected verification failure")
            ):
                return hand_save(settings.ledger)

        observed = self.compare_write(run, expect_clean=False)
        self.assertIn("Bills/pending.txt", observed["files"])
        self.assertEqual(observed["audit"], {})
        self.assertEqual(observed["messages"], [])

    def test_extension_failure_restores_entries_and_keeps_definition(self):
        setup_ledger.apply(
            self.ledger,
            lambda: setup_ledger.opening_changes(
                self.ledger, DAY, ["Assets:Cash=15.00"]
            ),
        )
        self.checkpoint("Record a fictional opening")

        def run(settings):
            stage_extension(settings.ledger)
            with patch(
                "commit.verify", side_effect=ValueError("injected verification failure")
            ):
                extension_update.update(settings.ledger, "project", actor="user")

        observed = self.compare_write(run, plans=2, expect_clean=False)
        self.assertEqual(
            observed["files"]["data/expenses/2026.json"],
            files(self.ledger)["data/expenses/2026.json"],
        )
        self.assertIn(b'"project"', observed["files"]["ledger.json"])
        self.assertEqual(observed["audit"], {})
        self.assertEqual(observed["messages"], [])

    def test_extension_listing_updates_a_trash_entry(self):
        from support import entry, posting

        archived = entry(
            "b" * 16,
            DAY,
            "Fictional payment",
            [posting("Expenses:Food", "12.00"), posting("Assets:Cash", "-12.00")],
        )
        dump(
            self.ledger / "data/trash.json",
            [
                {
                    "id": "c" * 32,
                    "entry": archived,
                    "reason": "",
                    "index": 0,
                    "files": [],
                    "kept": [],
                    "removed-at": "2026-10-02T12:00:00+00:00",
                    "added-at": None,
                    "rule-changes": [],
                    "duplicate-links": {},
                },
            ],
        )
        self.checkpoint("Record fictional Trash")

        def run(settings):
            stage_extension(settings.ledger)
            result = extension_update.update(settings.ledger, "project", actor="user")
            return dict(changed=result["changed"], commit_id=result["commit"])

        observed = self.compare_write(run, plans=2)
        self.assertEqual(observed["result"]["changed"], 1)
        self.assertEqual(
            json.loads(observed["files"]["data/trash.json"])[0]["entry"]["extensions"],
            {"fuel": None, "project": None},
        )

    def test_extension_refuses_to_remove_a_valued_field(self):
        setup_ledger.apply(
            self.ledger,
            lambda: setup_ledger.opening_changes(
                self.ledger, DAY, ["Assets:Cash=15.00"]
            ),
        )
        self.checkpoint("Record a fictional opening")

        def run(settings):
            root = settings.ledger
            stage_extension(root)
            extension_update.update(root, "project", commit=False)
            year = root / "data/expenses/2026.json"
            rows = read_json(year)
            rows[0]["extensions"]["project"] = {"reference": "Cedar studio"}
            dump(year, rows)
            field = DEFINITION["fields"]["reference"]
            stage_extension(root, {**DEFINITION, "fields": {"title": field}})
            extension_update.update(root, "project", commit=False)

        error = "Not changed: 1 entries hold values in reference. Clear those values (Edit entry) or keep the field, then run this again."
        observed = self.compare_write(
            run, plans=2, expect_clean=False, refusals={error: "valued_extension_field"}
        )
        self.assertEqual(observed["refusal"], ("valued_extension_field", error, None))
        self.assertIn(b"Cedar studio", observed["files"]["data/expenses/2026.json"])

    def test_account_currency_refuses_a_live_transaction(self):
        from support import entry, posting

        year = self.ledger / "data/expenses/2026.json"
        dump(
            year,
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
        self.checkpoint("Record fictional payment")
        error = f"Assets:Cash: currency is fixed by transaction {'f' * 16} on {DAY}"
        observed = self.compare_write(
            save_account_currency, refusals={error: "transaction_currency"}
        )
        self.assertEqual(observed["refusal"], ("transaction_currency", error, None))
        self.assertEqual(observed["files"], files(self.ledger))

    def test_staged_currency_write_rollback(self):
        import set_account_currency

        actual = set_account_currency.dump

        def run(settings):
            def dump_then_fail(path, value):
                actual(path, value)
                raise RuntimeError("interrupted staged currency change")

            with (
                patch.object(set_account_currency, "dump", side_effect=dump_then_fail),
                patch.object(
                    sys,
                    "argv",
                    [
                        "set_account_currency",
                        "--root",
                        str(settings.ledger),
                        "Assets:Cash",
                        "EUR",
                    ],
                ),
            ):
                set_account_currency.main()

        observed = self.compare_write(run)
        self.assertEqual(observed["files"], files(self.ledger))
        self.assertEqual(observed["refusal"][1], "interrupted staged currency change")

    def test_scheduled_price_commit_and_failed_build(self):
        base = self.base
        for fail in (False, True):
            with self.subTest(failed_build=fail):
                self.base = base / str(fail)
                self.base.mkdir()

                def run(settings):
                    root = settings.ledger
                    prices = root / price_job.PRICE_PATH

                    def publish(command, *, env, pass_fds, check):
                        self.assertEqual(command[-1], "--ledger-locked")
                        self.assertEqual(int(env[price_job.LOCK_FD_ENV]), pass_fds[0])
                        self.assertTrue(check)
                        self.assertIn('P 2026-10-02 "CEDAR" 8 EUR', prices.read_text())
                        if fail:
                            raise RuntimeError("injected scheduled build failure")
                        message = env["EXPENSES_PRICE_COMMIT_MESSAGE"]
                        if not message:
                            latest = prices.read_text().splitlines()[-1].split()[1]
                            message = "Add fund prices through " + latest
                        jj(root, "commit", "-m", message, price_job.PRICE_PATH)
                        jj(root, "bookmark", "set", "main", "-r", "@-")

                    downloaded = (
                        "test-source",
                        {},
                        {("2026-10-02", "CEDAR", "EUR"): "8"},
                    )
                    with (
                        patch.object(
                            price_job, "price_source", return_value="test-source"
                        ),
                        patch.object(price_job, "download", return_value=downloaded),
                        patch.object(
                            price_job, "subprocess", SimpleNamespace(run=publish)
                        ),
                    ):
                        return dict(changed=price_job.update(root, scheduled=True))

                observed = self.compare_write(run)
                self.assertEqual(
                    observed["messages"],
                    [] if fail else ["Add fund prices through 2026-10-02\n"],
                )
                if fail:
                    self.assertEqual(observed["files"], files(self.ledger))
                else:
                    self.assertIn(price_job.PRICE_PATH, observed["files"])
                self.assertEqual(observed["audit"], {})
        self.base = base

    def test_format_fault_keeps_already_formatted_staged_files(self):
        import store

        actual = store.dump

        def run(settings):
            root = settings.ledger
            accounts = root / "data/accounts.json"
            accounts.write_text(json.dumps(read_json(accounts)))

            def dump_then_fail(path, *args):
                if path != accounts:
                    raise RuntimeError("interrupted format")
                actual(path, *args)

            with patch.object(store, "dump", side_effect=dump_then_fail):
                format_store(root)

        observed = self.compare_write(run)
        self.assertEqual(observed["files"], files(self.ledger))
        self.assertEqual(observed["refusal"][1], "interrupted format")


class AshaSetupParity(WriteParity):
    persona = "asha"

    def setUp(self):
        super().setUp()
        for path in self.ledger.iterdir():
            if path.name not in (".git", ".jj"):
                shutil.rmtree(path) if path.is_dir() else path.unlink()
        shutil.copytree(
            APPLICATION / "fixtures/ledgers" / self.persona,
            self.ledger,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("expense_ledger.ledger", ".lock", "drafts"),
        )
        (self.ledger / ".gitignore").write_text(
            "/drafts/\n/.lock\n/expense_ledger.ledger\n"
        )
        self.checkpoint("Select fictional persona")

    def compare_write(self, run, **kwargs):
        def with_fixture_ids(settings):
            # Asha's historical sample line owns the first deterministic audit ID.
            secrets.token_hex(16)
            return run(settings)

        return super().compare_write(with_fixture_ids, **kwargs)

    def test_input_refusals_leave_the_persona_untouched(self):
        def run(settings):
            root = settings.ledger
            accounts = root / "data/accounts.json"
            declared = read_json(accounts)
            commodity = read_json(root / "ledger.json")["defaultCurrency"]
            cases = [
                (lambda: update_name(settings, " "), "Enter a name on one line"),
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
                    lambda: setup_ledger.account_changes(
                        root,
                        kind="bank",
                        label="Cedar Account",
                        reader="missing-reader",
                        readers=(),
                    ),
                    "Unknown statement reader",
                ),
                (
                    lambda: extension_update.update(root, "../invalid"),
                    "NAME must be an extension name",
                ),
                (
                    lambda: price_job.parse_directives("P 2026-10-01 CEDAR 0 EUR"),
                    "Invalid price directive",
                ),
                (lambda: new_ledger.choose_vcs("unknown"), "VCS must be jj or git"),
                (lambda: hand_save(root, actor="unknown"), "by=user or by=agent"),
                (lambda: hand_save(root, message=" "), "usage: make commit"),
            ]
            for action, reason in cases:
                with self.assertRaisesRegex(ValueError, reason):
                    action()

            # A malformed canonical-format candidate must leave the staged bytes alone.
            before = accounts.read_bytes()
            accounts.write_text(json.dumps({**declared, "unexpected": commodity}))
            malformed = accounts.read_bytes()
            try:
                with self.assertRaisesRegex(ValueError, "unexpected"):
                    format_store(root)
                self.assertEqual(accounts.read_bytes(), malformed)
            finally:
                accounts.write_bytes(before)

        observed = self.compare_write(run, plans=3)
        self.assertEqual(observed["files"], files(self.ledger))
        self.assertEqual(observed["messages"], [])

    def test_weekly_schedule(self):
        observed = self.compare_write(save_schedule, plans=2)
        self.assertEqual(observed["result"]["day"], "Tuesday")
        self.assertEqual(len(observed["messages"]), 1)

    def test_default_currency(self):
        current = read_json(self.ledger / "ledger.json")["defaultCurrency"]
        currency = "GBP" if current == "EUR" else "EUR"
        observed = self.compare_write(
            lambda settings: update_currency(settings, currency), plans=2
        )
        self.assertEqual(observed["result"]["currency"], currency)
        self.assertEqual(len(observed["messages"]), 1)

    def test_cli_setup_and_format_stage_without_audit(self):
        def run(settings):
            root = settings.ledger
            account = setup_ledger.apply(
                root,
                lambda: setup_ledger.account_changes(
                    root, kind="loan", label="Cedar Loan"
                ),
            )
            start = read_json(root / "ledger.json").get("startDate", DAY)
            setup_ledger.apply(
                root,
                lambda: setup_ledger.opening_changes(root, start, [(account, "20")]),
            )
            count = format_store(root)
            return dict(account=account, formatted=count)

        observed = self.compare_write(run, plans=3, expect_clean=False)
        self.assertEqual(observed["result"]["account"], "Liabilities:Loans:Cedar Loan")
        self.assertEqual(observed["messages"], [])
        self.assertEqual(
            observed["audit"],
            {
                path: data
                for path, data in files(self.ledger).items()
                if path.startswith("data/additions/")
            },
        )

    def test_first_run_respects_persona_activity(self):
        from first_run import is_fresh

        if is_fresh(self.ledger):
            observed = self.compare_write(save_first_about, plans=2)
            self.assertEqual(observed["result"]["name"], "Cedar Ledger")
        else:
            observed = self.compare_write(save_first_about, plans=0)
            self.assertIn("setup is finished", observed["refusal"][1])
            self.assertEqual(observed["messages"], [])

    def test_rename(self):
        observed = self.compare_write(
            lambda settings: update_name(settings, "Cedar Ledger")
        )
        self.assertEqual(observed["result"]["name"], "Cedar Ledger")

    def test_create_dashboard_account(self):
        observed = self.compare_write(save_account, plans=2)
        self.assertEqual(observed["result"]["account"], "Assets:Wallet:Cedar Transit")

    def test_account_currency_in_settings(self):
        account = setup_ledger.apply(
            self.ledger,
            lambda: setup_ledger.account_changes(
                self.ledger, kind="loan", label="Cedar Loan", currency="USD"
            ),
        )
        self.checkpoint("Declare a fictional loan")
        observed = self.compare_write(
            lambda settings: update_currency(settings, "EUR", account), plans=2
        )
        self.assertEqual(observed["result"]["account"], account)

    def test_extension_listing_and_hand_audit(self):
        def run(settings):
            stage_extension(settings.ledger)
            result = extension_update.update(settings.ledger, "project", actor="agent")
            result["commit_id"] = result.pop("commit")
            return result

        observed = self.compare_write(run, plans=2)
        self.assertTrue(observed["result"]["listed"])
        self.assertIn("Added-by: agent (extension update)", observed["messages"][0])

    def test_hand_change_attaches_evidence_and_discards_no_data(self):
        def run(settings):
            path = settings.ledger / "Bills/hand-note.txt"
            path.parent.mkdir(exist_ok=True)
            path.write_text("Fictional hand note.\n")
            return dict(commit_id=hand_save(settings.ledger, "File a note", "agent"))

        observed = self.compare_write(run)
        self.assertEqual(observed["messages"], ["File a note\n"])
        self.assertIn(
            b'"path":"Bills/hand-note.txt","status":"added"',
            b"".join(observed["audit"].values()),
        )

    def test_price_merge_prefers_overlap_from_concurrent_writer(self):
        def run(settings):
            path = settings.ledger / price_job.PRICE_PATH
            path.parent.mkdir(exist_ok=True)
            before = path.read_text() if path.exists() else ""
            start = date(2026, 10, 1)
            source = SimpleNamespace(commodities=("CEDAR",))

            def fetch(*_):
                path.write_text(before + "P 2026-10-01 CEDAR 7 EUR\n")
                return "P 2026-10-01 CEDAR 5 EUR\nP 2026-10-02 CEDAR 8.0 EUR\n"

            source.fetch = fetch
            with (
                patch.object(price_job, "price_source", return_value="test-source"),
                patch.object(price_job, "load_source", return_value=source),
            ):
                self.assertTrue(
                    price_job.update(settings.ledger, start, date(2026, 10, 2))
                )
            return dict(changed=True)

        observed = self.compare_write(run, expect_clean=False)
        prices = observed["files"][price_job.PRICE_PATH]
        self.assertIn(b'P 2026-10-01 "CEDAR" 7 EUR\n', prices)
        self.assertIn(b'P 2026-10-02 "CEDAR" 8.0 EUR\n', prices)
        self.assertEqual(observed["messages"], [])


class JordanSetupParity(AshaSetupParity):
    persona = "jordan"


class SamSetupParity(AshaSetupParity):
    persona = "sam"


class EmptySetupParity(AshaSetupParity):
    persona = "empty"
