"""Optional modules never open disabled data; sources and schedules stay offline."""

from contextlib import redirect_stdout
from datetime import date
import importlib.util
import io
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from unittest.mock import patch

from sqlite_case import SqliteCase
from test_ledger import Fixture
from ledger_lock import LOCK_FD_ENV
from store import dump, load, read_json
from generate_ledger import render
from check_store import check, check_price_coverage
from ledger_manifest import (
    read_manifest,
    module_settings,
    old_ledger_path,
    deprecated_old_ledger,
)
from project_paths import APPLICATION_ROOT
from format3_store import pinned_export

spec = importlib.util.spec_from_file_location(
    "price_dispatch", APPLICATION_ROOT / "scripts/prices/fetch_fund_navs.py"
)
prices = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prices)


class ModuleTests(Fixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ))
        os.environ.pop(LOCK_FD_ENV, None)

    def modules(self, **modules):
        manifest = read_json(self.root / "ledger.json")
        manifest["modules"] = modules
        dump(self.root / "ledger.json", manifest)

    def extensions(self, **listed):
        manifest = read_json(self.root / "ledger.json")
        manifest["extensions"] = listed
        dump(self.root / "ledger.json", manifest)
        dump(
            self.year,
            [
                {**item, "extensions": {name: None for name in listed}}
                for item in read_json(self.year)
            ],
        )

    def test_defaults_and_explicit_off(self):
        self.assertEqual(
            module_settings(read_manifest(self.root)),
            dict(
                investments={"prices": None},
                history={"oldLedger": None},
                weeklyReview=False,
            ),
        )
        self.modules(investments=False)
        self.assertIs(read_manifest(self.root)["modules"]["investments"], False)
        for invalid in (True, 0, "", [], {"unexpected": True}):
            self.modules(investments=invalid)
            with self.assertRaises(ValueError):
                read_manifest(self.root)

    def test_off_store_and_journal_do_not_open_module_files(self):
        self.modules(investments=False, weeklyReview=False)
        for relative in (
            "data/fuel-log.json",
            prices.PRICE_PATH,
            "data/prices/fund-sources.json",
        ):
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("Deliberately invalid disabled data")
        original = Path.open

        def guarded(path, *args, **kwargs):
            if path.name in (
                "fuel-log.json",
                "mutual-funds.prices",
                "fund-sources.json",
            ):
                raise AssertionError("Disabled module file opened")
            return original(path, *args, **kwargs)

        with (
            patch.object(Path, "open", guarded),
            redirect_stdout(io.StringIO()) as output,
        ):
            documents = load(self.root)
            check(self.root)
            self.assertNotIn("include data/prices", render(documents, self.root))
            self.assertIsNone(prices.download_export(self.root, None, None))
        self.assertIn("does not list the fuel extension", output.getvalue())

    def test_manual_prices_preserve_journal_without_a_fetch_source(self):
        path = self.root / prices.PRICE_PATH
        path.parent.mkdir(parents=True)
        path.write_text("P 2026-10-01 DEMO 5 USD\n")
        documents = load(self.root)
        self.modules(investments={"prices": "mutual-fund-nav"})
        configured = render(documents, self.root)
        self.assertIn("include data/prices/mutual-funds.prices", configured)
        self.modules(investments={"prices": None})
        self.assertEqual(render(documents, self.root), configured)
        with patch.object(
            prices, "load_source", side_effect=AssertionError("null dispatch")
        ):
            self.assertIsNone(prices.download_export(self.root, None, None))
        path.unlink()
        self.assertNotIn("include data/prices", render(documents, self.root))

    def test_manual_price_directives_are_checked_without_initial_coverage(self):
        self.modules(investments={"prices": None})
        path = self.root / prices.PRICE_PATH
        path.parent.mkdir(parents=True)
        path.write_text("not a price directive\n")
        with self.assertRaisesRegex(ValueError, "price directive"):
            check_price_coverage(load(self.root), self.root)

    def test_fuel_on_requires_and_checks_log(self):
        self.extensions(fuel={"ask": True})
        with self.assertRaises(FileNotFoundError):
            check(self.root)
        path = self.root / "data/fuel-log.json"
        path.write_text('{"entries":null}')
        with self.assertRaisesRegex(ValueError, "entries array"):
            check(self.root)
        path.write_text('{"meta":{},"entries":[]}')
        with redirect_stdout(io.StringIO()):
            check(self.root)

    def test_weekly_review_schedule_survives_when_automatic_runs_are_off(self):
        self.modules(weeklyReview=False, weeklyReviewDay="Wednesday")
        modules = module_settings(read_manifest(self.root))
        self.assertFalse(modules["weeklyReview"])
        self.assertEqual(modules["weeklyReviewDay"], "Wednesday")

    def test_history_resolution_and_deprecated_fallback(self):
        old = self.root / "archive/old.ledger"
        old.parent.mkdir()
        old.write_text("; fictional history\n")
        self.modules(history={"oldLedger": "archive/old.ledger"})
        self.assertEqual(old_ledger_path(self.root), old.resolve())
        self.modules(history={"oldLedger": "~/old.ledger"})
        with (
            patch.object(Path, "home", return_value=old.parent),
            patch.dict("os.environ", {"HOME": str(old.parent)}),
        ):
            self.assertEqual(old_ledger_path(self.root), old.resolve())
        self.modules(history={"oldLedger": "missing"})
        self.assertIsNone(old_ledger_path(self.root))
        self.modules(history={"oldLedger": None})
        deprecated_old_ledger.cache_clear()
        self.addCleanup(deprecated_old_ledger.cache_clear)
        with (
            patch.dict("os.environ", {"EXPENSES_OLD_LEDGER": str(old)}),
            self.assertWarnsRegex(FutureWarning, "deprecated"),
        ):
            self.assertEqual(old_ledger_path(self.root), old.resolve())
            self.assertEqual(old_ledger_path(self.root), old.resolve())

    def test_fake_price_source_interface_and_null_no_dispatch(self):
        self.modules(investments={"prices": None})
        with patch.object(
            prices, "load_source", side_effect=AssertionError("null dispatch")
        ):
            self.assertIsNone(prices.download_export(self.root, None, None))
        self.modules(investments={"prices": "test-source"})

        class Fake:
            commodities = ("DEMO",)

            def fetch(self, start, end):
                self.bounds = (start, end)
                return "P 2026-10-01 DEMO 12.5000 USD\n"

        source = Fake()
        with patch.object(prices, "load_source", return_value=source) as factory:
            self.assertEqual(
                prices.download_export(self.root, date(2026, 10, 1), date(2026, 10, 2)),
                ("test-source", {}, {("2026-10-01", "DEMO", "USD"): "12.5000"}),
            )
            factory.assert_called_once_with("test-source", self.root)
        path = self.root / prices.PRICE_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("P 2026-10-01 DEMO 12.5000 USD\n")
        self.assertIn(
            "include data/prices/mutual-funds.prices",
            render(load(self.root), self.root),
        )
        self.assertEqual(source.bounds, (date(2026, 10, 1), date(2026, 10, 2)))
        for invalid in (
            "P 2026-10-01 UNKNOWN 3 USD",
            "P 2026-10-01 DEMO -3 USD",
            "P 2026-11-01 DEMO 3 USD",
            "include private.ledger",
        ):
            with (
                patch.object(prices, "load_source", return_value=source),
                patch.object(source, "fetch", return_value=invalid),
                self.assertRaises(ValueError),
            ):
                prices.download_export(self.root, date(2026, 10, 1), date(2026, 10, 2))
        for invalid in ("../other", "unknown-source"):
            with self.assertRaises(ValueError):
                prices.load_source(invalid, self.root)

    def test_nav_source_uses_ledger_mapping_and_offline_response(self):
        dump(
            self.root / "data/prices/fund-sources.json",
            {"DEMOFUND": ["999", "999001", "FICTIONAL0001"]},
        )
        source = prices.load_source("mutual-fund-nav", self.root)
        self.assertEqual(source.commodities, ("DEMOFUND",))
        response = (
            APPLICATION_ROOT / "scripts/prices/fixtures/nav-response.txt"
        ).read_text()
        with patch.object(source, "download", return_value=response) as download:
            text = source.fetch(date(2026, 10, 1), date(2026, 10, 3))
        self.assertEqual(len(prices.parse_directives(text)), 2)
        self.assertIn("20.2500 INR", text)
        self.assertIn("mf=999", download.call_args[0][0])
        with (
            patch.object(
                source,
                "download",
                return_value=response.replace("FICTIONAL0001", "OTHER"),
            ),
            self.assertRaises(ValueError),
        ):
            source.fetch(date(2026, 10, 1), date(2026, 10, 3))

    def test_empty_inherited_lock_uses_normal_acquisition(self):
        from ledger_lock import ledger_lock

        with patch.dict(os.environ, {LOCK_FD_ENV: ""}), ledger_lock(self.root):
            with (
                self.assertRaises(BlockingIOError),
                ledger_lock(self.root, blocking=False),
            ):
                self.fail("The second acquisition unexpectedly took the lock")

    def test_invalid_inherited_lock_refuses_without_reopening_the_ledger_lock(self):
        from ledger_lock import ledger_lock

        with (
            ledger_lock(self.root) as held,
            (self.root / "ledger.json").open() as other,
        ):
            closed = os.dup(held)
            os.close(closed)
            for fd, error in (
                (closed, "is not an open file descriptor"),
                (other.fileno(), "does not refer to ledger lock"),
            ):
                with (
                    self.subTest(fd=fd),
                    patch.dict(os.environ, {LOCK_FD_ENV: str(fd)}),
                ):
                    with (
                        self.assertRaisesRegex(ValueError, error),
                        ledger_lock(self.root, blocking=False),
                    ):
                        self.fail("Invalid lock handoff was accepted")

    def test_configured_price_coverage_and_missing_optional_file(self):
        account = "Holdings:Demo"
        docs = {
            self.root / "data/accounts.json": {
                "accounts": {account: {"kind": "investment"}}
            },
            self.root / "data/expenses/2026.json": [
                {
                    "date": "2026-10-01",
                    "postings": [
                        {
                            "account": account,
                            "amount": "2.000",
                            "commodity": "DEMO",
                            "cost": {"amount": "10.00", "commodity": "USD"},
                        }
                    ],
                }
            ],
        }
        self.modules(investments={"prices": None})
        check_price_coverage(docs, self.root)
        self.modules(investments={"prices": "mutual-fund-nav"})
        with self.assertRaisesRegex(ValueError, "no price"):
            check_price_coverage(docs, self.root)
        path = self.root / prices.PRICE_PATH
        path.parent.mkdir()
        path.write_text("P 2026-10-01 DEMO 5 USD\n")
        check_price_coverage(docs, self.root)

    def test_price_source_interface_version_is_enforced(self):
        directory = self.root / "sources"
        directory.mkdir()
        (directory / "fake-source.py").write_text("INTERFACE_VERSION = 2\n")
        with (
            patch.object(prices, "__file__", str(self.root / "dispatcher.py")),
            self.assertRaisesRegex(ValueError, "Unsupported price source interface"),
        ):
            prices.load_source("fake-source", self.root)


FIRST_PRICE = 'P 2026-09-27 "DEMOFUND" 104.0000 INR\n'


class SqlitePriceTests(SqliteCase):
    """The price job on a SQLite ledger (more: test_format3_tools.py and test_write_setup.py)."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ))
        os.environ.pop(LOCK_FD_ENV, None)

    def configure(self):
        manifest = read_json(self.root / "ledger.json")
        manifest["modules"] = {"investments": {"prices": "mutual-fund-nav"}}
        dump(self.root / "ledger.json", manifest)
        accounts = read_json(self.root / "data/accounts.json")
        accounts["commodities"].append("DEMOFUND")
        dump(self.root / "data/accounts.json", accounts)
        path = self.root / prices.PRICE_PATH
        path.parent.mkdir(parents=True)
        path.write_text(FIRST_PRICE)
        self.build()

    def price_file(self):
        with pinned_export(self.root) as export:
            return (export / prices.PRICE_PATH).read_text()

    def test_a_download_lets_other_writers_save_and_merges_their_prices(self):
        self.configure()
        owner = self

        class Source:
            commodities = ("DEMOFUND",)

            def fetch(self, start, end):
                path = owner.hand_edit() / prices.PRICE_PATH
                path.write_text(
                    f"; Concurrent note\n{FIRST_PRICE}P 2026-10-02 DEMOFUND 7 USD\n"
                )
                owner.commit("Save a price during the download")
                return "P 2026-10-01 DEMOFUND 5 USD\nP 2026-10-02 DEMOFUND 6 USD\n"

        arguments = ["fetch_fund_navs", "--from", "2026-10-01", "--to", "2026-10-02"]
        with (
            patch.object(prices, "load_source", return_value=Source()),
            patch.object(prices, "ledger_root", return_value=self.root),
            patch.object(sys, "argv", arguments),
        ):
            self.assertEqual(prices.main(), 0)
        self.assertEqual(
            self.price_file(),
            f"; Concurrent note\n\n{FIRST_PRICE}"
            'P 2026-10-01 "DEMOFUND" 5 USD\n'
            'P 2026-10-02 "DEMOFUND" 7 USD\n',
        )

    def run_job(self, currency):
        """The scheduled script in a copy of the application, with one invented price."""
        from test_run import signal_group

        app = self.root.parent / (self.root.name + "-app")
        self.addCleanup(shutil.rmtree, app, ignore_errors=True)
        for folder in ("scripts", "schema", "extensions"):
            shutil.copytree(APPLICATION_ROOT / folder, app / folder)
        server = app / "review-dashboard/server"
        server.mkdir(parents=True)
        for name in (".python-version", "pyproject.toml", "uv.lock"):
            shutil.copyfile(
                APPLICATION_ROOT / "review-dashboard/server" / name, server / name
            )
        (app / "scripts/prices/sources/mutual-fund-nav.py").write_text(
            'INTERFACE_VERSION = 1\nclass Source:\n    commodities = ("DEMOFUND",)\n'
            "    def __init__(self, root): pass\n    def fetch(self, start, end):\n"
            f'        return "P 2026-09-28 DEMOFUND 105.0000 {currency}\\n"\n'
        )
        env = dict(
            os.environ,
            LEDGER_DIR=str(self.root),
            UV_OFFLINE="1",
            UV_NO_SYNC="1",
            UV_PROJECT_ENVIRONMENT=sys.prefix,
        )
        with subprocess.Popen(
            ["/bin/sh", "scripts/prices/update_fund_prices.sh"],
            cwd=app,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        ) as job:
            try:
                output, _ = job.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                signal_group(job.pid, signal.SIGKILL)
                output, _ = job.communicate(timeout=5)
                self.fail(f"The price job took over 60 seconds:\n{output}")
        return job.returncode, output

    def test_the_scheduled_job_reports_a_manifest_read_failure_on_one_line(self):
        marker = self.root / "ledger.json"
        marker.unlink()
        marker.mkdir()
        status, output = self.run_job("INR")
        self.assertNotEqual(status, 0, output)
        self.assertEqual(len(output.splitlines()), 1, output)
        self.assertIn("Is a directory", output)
        self.assertIn("ledger.json", output)

    def test_the_scheduled_job_saves_prices_and_releases_the_lock(self):
        from ledger_lock import ledger_lock

        self.configure()
        status, output = self.run_job("INR")
        self.assertEqual(status, 0, output)
        self.assertIn(
            "Verified the ledger with the new prices and committed them.", output
        )
        self.assertEqual(self.messages()[-1], "Add fund prices through 2026-09-28")
        self.assertIn('P 2026-09-28 "DEMOFUND" 105.0000 INR\n', self.price_file())
        self.assertEqual(self.audit(), [])
        with ledger_lock(self.root, blocking=False):
            pass

    def test_the_scheduled_job_saves_nothing_in_an_undeclared_currency(self):
        from ledger_lock import ledger_lock

        self.configure()
        before = self.revision()
        status, output = self.run_job("ZZZ")
        self.assertNotEqual(status, 0, output)
        self.assertIn("undeclared commodity ZZZ", output)
        self.assertEqual(self.revision(), before)
        self.assertEqual(self.price_file(), FIRST_PRICE)
        with ledger_lock(self.root, blocking=False):
            pass
