"""Optional modules never open disabled data; sources and schedules stay offline."""

from contextlib import redirect_stdout
from datetime import date
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
from unittest.mock import patch

from test_ledger import Fixture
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

spec = importlib.util.spec_from_file_location(
    "price_dispatch", APPLICATION_ROOT / "scripts/prices/fetch_fund_navs.py"
)
prices = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prices)


class ModuleTests(Fixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ))
        os.environ.pop(prices.LOCK_FD_ENV, None)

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
            self.assertFalse(prices.update(self.root))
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
            self.assertFalse(prices.update(self.root))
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
            self.assertFalse(prices.update(self.root))
        self.modules(investments={"prices": "test-source"})

        class Fake:
            commodities = ("DEMO",)

            def fetch(self, start, end):
                self.bounds = (start, end)
                return "P 2026-10-01 DEMO 12.5000 USD\n"

        source = Fake()
        with patch.object(prices, "load_source", return_value=source) as factory:
            self.assertTrue(
                prices.update(self.root, date(2026, 10, 1), date(2026, 10, 2))
            )
            factory.assert_called_once_with("test-source", self.root)
            self.assertFalse(
                prices.update(self.root, date(2026, 10, 1), date(2026, 10, 2))
            )
        self.assertIn(
            "include data/prices/mutual-funds.prices",
            render(load(self.root), self.root),
        )
        self.assertEqual(source.bounds, (date(2026, 10, 1), date(2026, 10, 2)))
        before = (self.root / prices.PRICE_PATH).read_bytes()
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
                prices.update(self.root, date(2026, 10, 1), date(2026, 10, 2))
            self.assertEqual((self.root / prices.PRICE_PATH).read_bytes(), before)
        for invalid in ("../other", "unknown-source"):
            with self.assertRaises(ValueError):
                prices.load_source(invalid, self.root)

    def test_cli_download_yields_to_ledger_writers_and_merges_the_current_file(self):
        from ledger_lock import ledger_lock

        self.modules(investments={"prices": "test-source"})
        path = self.root / prices.PRICE_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        owner = self

        class Fake:
            commodities = ("DEMO",)

            def fetch(self, start, end):
                with ledger_lock(owner.root, blocking=False):
                    path.write_text("; Concurrent note\nP 2026-10-02 DEMO 7 USD\n")
                return "P 2026-10-01 DEMO 5 USD\n"

        with (
            patch.object(prices, "load_source", return_value=Fake()),
            patch.object(prices, "ledger_root", return_value=self.root),
            patch.object(
                sys,
                "argv",
                ["fetch_fund_navs", "--from", "2026-10-01", "--to", "2026-10-02"],
            ),
        ):
            self.assertEqual(prices.main(), 0)
        self.assertEqual(
            path.read_text(),
            '; Concurrent note\n\nP 2026-10-01 "DEMO" 5 USD\nP 2026-10-02 "DEMO" 7 USD\n',
        )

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

    def scheduled_price_case(self, currency):
        from test_run import signal_group

        fixture = APPLICATION_ROOT / "fixtures/ledgers/asha"
        if not fixture.is_dir():
            self.skipTest(
                "Scheduled price integration needs the Asha fixture from a full checkout"
            )
        root = self.root / "asha"
        shutil.copytree(
            fixture,
            root,
            ignore=shutil.ignore_patterns(".lock", "expense_ledger.ledger"),
        )
        shutil.copyfile(
            APPLICATION_ROOT / "templates/ledger/.gitignore", root / ".gitignore"
        )
        app = self.root / "app"
        for folder in ("scripts", "schema", "extensions"):
            shutil.copytree(APPLICATION_ROOT / folder, app / folder)
        shutil.copyfile(APPLICATION_ROOT / ".node-version", app / ".node-version")
        # Keep the real make and wrapper path while preventing nested suites and installs.
        makefile = (APPLICATION_ROOT / "Makefile").read_text()
        (app / "Makefile").write_text(
            makefile + "\nnode-modules test-ledger test-migrations: ; @:\n"
        )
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
        config = self.root / "jj.toml"
        config.write_text(
            '[user]\nname="Offline price test"\nemail="test@example.invalid"\n'
        )
        # Keep nested test wrappers in the same process group for timeout cleanup.
        test_root = str((self.root / "job").resolve())
        env = dict(
            os.environ,
            LEDGER_DIR=str(root),
            JJ_CONFIG=str(config),
            UV_OFFLINE="1",
            UV_NO_SYNC="1",
            GIT_CONFIG_GLOBAL="/dev/null",
            GIT_CONFIG_NOSYSTEM="1",
            UV_PROJECT_ENVIRONMENT=sys.prefix,
            AGENTEXPENSE_TEST_ROOT=test_root,
            AGENTEXPENSE_TEST_SUPERVISED=test_root,
        )
        for name in (
            "MAKEFLAGS",
            "GNUMAKEFLAGS",
            "MFLAGS",
            "MAKEOVERRIDES",
            "MAKELEVEL",
            "LEDGER_PYTHON",
            prices.LOCK_FD_ENV,
        ):
            env.pop(name, None)

        def jj(*args):
            return subprocess.check_output(
                ["jj", "--quiet", *args], cwd=root, env=env, text=True, timeout=10
            ).strip()

        jj("git", "init", "--colocate")
        jj("commit", "-m", "Price fixture")
        jj("bookmark", "set", "main", "-r", "@-")

        def run(**job_env):
            with subprocess.Popen(
                ["/bin/sh", "scripts/prices/update_fund_prices.sh"],
                cwd=app,
                env={**env, **job_env},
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
                    self.fail(
                        f"Scheduled price publish timed out after 60 seconds:\n{output}"
                    )
                return job.returncode, output

        return root, jj, run

    def test_scheduled_prices_commit_on_main_and_release_the_lock(self):
        from ledger_lock import ledger_lock

        root, jj, run = self.scheduled_price_case("INR")
        status, output = run()
        self.assertEqual(status, 0, output)
        self.assertEqual(
            jj("log", "-r", "main", "--no-graph", "-T", "description"),
            "Add fund prices through 2026-09-28",
        )
        self.assertEqual(
            jj("diff", "--summary", "-r", "main"), f"M {prices.PRICE_PATH}"
        )
        self.assertIn(
            'P 2026-09-28 "DEMOFUND" 105.0000 INR',
            jj("file", "show", "-r", "main", prices.PRICE_PATH),
        )
        self.assertEqual(jj("diff", "--summary"), "")
        self.assertIn(
            f"include {prices.PRICE_PATH}", (root / "expense_ledger.ledger").read_text()
        )
        with ledger_lock(root, blocking=False):
            pass

    def test_scheduled_prices_on_format_3_save_through_the_writer(self):
        from importlib.util import find_spec

        if not find_spec("agentexpense_core"):
            self.skipTest("Format 3 needs the optional core wheel")
        from format3_activation import activate
        from format3_store import pinned_export, revision

        root, jj, run = self.scheduled_price_case("INR")
        with redirect_stdout(io.StringIO()):
            activate(root)
        before = revision(root)
        status, output = run()
        self.assertEqual(status, 0, output)
        self.assertIn(
            "Verified the ledger with the new prices and committed them.", output
        )
        self.assertNotEqual(revision(root), before)
        with pinned_export(root) as export:
            self.assertIn(
                'P 2026-09-28 "DEMOFUND" 105.0000 INR',
                (export / prices.PRICE_PATH).read_text(),
            )
            changes = json.loads((export / "ledger-format3.json").read_bytes())
        self.assertEqual(
            changes["tables"]["changes"][-1]["message"],
            "Add fund prices through 2026-09-28",
        )

    def assert_scheduled_prices_restored(self, root, jj, before, original):
        from ledger_lock import ledger_lock

        for revision in ("main", "@-"):
            self.assertEqual(
                jj("log", "-r", revision, "--no-graph", "-T", "commit_id"), before
            )
        self.assertEqual((root / prices.PRICE_PATH).read_bytes(), original)
        self.assertFalse((root / "expense_ledger.ledger").exists())
        self.assertEqual(jj("diff", "--summary"), "")
        with ledger_lock(root, blocking=False):
            pass

    def test_scheduled_prices_refuse_an_undeclared_currency_and_restore_the_file(self):
        root, jj, run = self.scheduled_price_case("ZZZ")
        before = jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
        original = (root / prices.PRICE_PATH).read_bytes()
        status, output = run()
        self.assertNotEqual(status, 0, output)
        self.assertIn("undeclared commodity ZZZ", output)
        self.assert_scheduled_prices_restored(root, jj, before, original)

    def fail_price_bookmark(self, run, *, edit=False, fail_squash=False):
        shim = self.root / "jj"
        hand_edit = (
            f'  echo "; Later hand edit" >> "{prices.PRICE_PATH}"\n' if edit else ""
        )
        squash_error = 'case " $* " in *" squash --from "*) echo "Injected squash failure" >&2; exit 1;; esac\n'
        shim.write_text(
            "#!/bin/sh\n"
            'if [ "$1 $2 $3 $4" = "--quiet bookmark set main" ]; then\n'
            f"{hand_edit}"
            '  echo "Injected bookmark failure" >&2\n'
            "  exit 1\n"
            "fi\n"
            f"{squash_error if fail_squash else ''}"
            f'exec {shlex.quote(shutil.which("jj"))} "$@"\n'
        )
        shim.chmod(0o755)
        return run(PATH=str(self.root) + os.pathsep + os.environ["PATH"])

    def test_scheduled_prices_restore_the_file_if_updating_main_fails(self):
        root, jj, run = self.scheduled_price_case("INR")
        before = jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
        original = (root / prices.PRICE_PATH).read_bytes()
        status, output = self.fail_price_bookmark(run)
        self.assertNotEqual(status, 0, output)
        self.assertIn("Injected bookmark failure", output)
        self.assert_scheduled_prices_restored(root, jj, before, original)

    def test_scheduled_prices_keep_an_edit_when_updating_main_fails(self):
        root, jj, run = self.scheduled_price_case("INR")
        before = jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
        status, output = self.fail_price_bookmark(run, edit=True)
        self.assertNotEqual(status, 0, output)
        self.assertIn("changed after the job wrote it", output)
        self.assertIn("; Later hand edit", (root / prices.PRICE_PATH).read_text())
        self.assertEqual(jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), before)

    def test_scheduled_prices_keep_files_when_jj_rollback_fails(self):
        root, jj, run = self.scheduled_price_case("INR")
        before = jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
        status, output = self.fail_price_bookmark(run, fail_squash=True)
        self.assertNotEqual(status, 0, output)
        self.assertIn("Injected squash failure", output)
        self.assertNotIn("Traceback", output)
        self.assertEqual(
            jj("log", "-r", "main", "--no-graph", "-T", "commit_id"), before
        )
        self.assertNotEqual(
            jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), before
        )
        self.assertEqual(jj("diff", "--summary"), "")
        self.assertTrue((root / "expense_ledger.ledger").is_file())
        recovery = shlex.split(output.splitlines()[-1])
        self.assertEqual(recovery[:3], ["jj", "-R", str(root)], output)
        jj(*recovery[3:])
        self.assertEqual(jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"), before)

    def test_scheduled_prices_refuse_when_main_is_the_working_copy(self):
        root, jj, run = self.scheduled_price_case("ZZZ")
        jj("bookmark", "set", "main", "-r", "@")
        before = jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
        original = (root / prices.PRICE_PATH).read_bytes()
        status, output = run()
        self.assertNotEqual(status, 0, output)
        self.assertIn("main points at the working copy", output)
        self.assertEqual((root / prices.PRICE_PATH).read_bytes(), original)
        self.assertFalse((root / "expense_ledger.ledger").exists())
        self.assertEqual(
            jj("log", "-r", "main", "--no-graph", "-T", "commit_id"), before
        )

    def test_empty_inherited_lock_uses_normal_acquisition(self):
        from ledger_lock import LOCK_FD_ENV, ledger_lock

        with patch.dict(os.environ, {LOCK_FD_ENV: ""}), ledger_lock(self.root):
            with (
                self.assertRaises(BlockingIOError),
                ledger_lock(self.root, blocking=False),
            ):
                self.fail("The second acquisition unexpectedly took the lock")

    def test_invalid_inherited_lock_refuses_without_reopening_the_ledger_lock(self):
        from ledger_lock import LOCK_FD_ENV, ledger_lock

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
