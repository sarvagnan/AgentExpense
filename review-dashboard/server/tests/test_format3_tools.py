"""Outside the dashboard: the price job, verify, private checks and snapshots."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import date
from functools import partial
from importlib.util import module_from_spec, spec_from_file_location
import io
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from support import Fixture, entry, posting
from audit import stamp
import format3_snapshot
from settings import APPLICATION
from store import dump, read_json

NAV = (APPLICATION / "scripts/prices/fixtures/nav-response.txt").read_text()


def load(name, path):
    spec = spec_from_file_location(name, APPLICATION / path)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


price_job = load("format3_price_job", "scripts/prices/fetch_fund_navs.py")
private_checks = load("format3_private_checks", "scripts/setup/private_checks.py")


def rename(session, name):
    return session.plan(
        "setup",
        dict(action="change_name", name=name),
        lambda: dict(
            versions=session.versions("ledger"),
            documents=session.documents("ledger.json"),
        ),
        lambda: dict(
            time=stamp(),
            actor="user",
            operation_id=secrets.token_hex(16),
            audit_id=secrets.token_hex(16),
        ),
        key=secrets.token_hex(16),
    )


def wait_for(predicate, timeout=60):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("Condition was never reached")
        time.sleep(0.05)


class Format3ToolsTests(Fixture):
    def price_ledger(self):
        manifest = read_json(self.ledger / "ledger.json")
        manifest["modules"] = dict(
            investments=dict(prices="mutual-fund-nav"),
            history=dict(oldLedger=None),
            weeklyReview=False,
        )
        dump(self.ledger / "ledger.json", manifest)
        accounts = read_json(self.ledger / "data/accounts.json")
        accounts["commodities"].append("DEMOFUND")
        dump(self.ledger / "data/accounts.json", accounts)
        dump(
            self.ledger / "data/prices/fund-sources.json",
            {"DEMOFUND": ["999", "999001", "FICTIONAL0001"]},
        )
        (self.ledger / price_job.PRICE_PATH).write_text(
            '; test prices\n\nP 2026-09-27 "DEMOFUND" 19.0000 INR\n'
        )

    def recorded(self):
        """The NAV source with its recorded response: never the network."""
        original = price_job.load_source

        def source(identity, root):
            loaded = original(identity, root)
            loaded.download = lambda url: NAV
            return loaded

        return patch.object(price_job, "load_source", source)

    def audit_lines(self):
        return sum(
            len(path.read_text().splitlines())
            for path in (self.view / "data/additions").glob("*.jsonl")
        )

    def run_prices(self):
        return price_job.update(self.ledger, date(2026, 10, 1), date(2026, 10, 3))

    def test_the_price_job_saves_through_the_seam_replays_after_a_stop_and_publishes(
        self,
    ):
        self.price_ledger()
        self.activate_format3()
        before, audit = self.head(), self.audit_lines()

        def stopped(result, current):
            raise KeyboardInterrupt  # The job stops after its commit, before its follow-up.

        merge = price_job.merge

        def interrupt_after_commit(*args, **options):
            self.assertFalse(options.get("manual"))
            self.assertIsNone(options.get("post_commit"))
            return merge(*args, **{**options, "post_commit": stopped})

        with self.client(worker=False) as client, self.recorded():
            refresh = client.app.state.data_refresh
            self.assertTrue(refresh.wait_idle(60))
            with (
                patch.object(
                    price_job,
                    "merge",
                    interrupt_after_commit,
                ),
                self.assertRaises(KeyboardInterrupt),
            ):
                self.run_prices()
            saved = self.head()
            self.assertNotEqual(saved, before)
            self.assertEqual(self.last_change(), "Add fund prices through 2026-10-02")
            output = io.StringIO()
            with (
                redirect_stdout(output),
                patch.object(price_job, "ledger_root", return_value=self.ledger),
                patch.object(
                    sys,
                    "argv",
                    ["fetch_fund_navs", "--from", "2026-10-01", "--to", "2026-10-03"],
                ),
            ):
                # The rerun finds the receipt: no new prices.
                self.assertEqual(price_job.main(), 0)
            self.assertNotIn("committed them", output.getvalue())
            self.assertEqual(self.head(), saved)  # A replay, not a second change.
            refresh.tick()  # The server's maintenance tick publishes.
            self.assertTrue(refresh.wait_idle(60))
            self.assertEqual(refresh.status()["ready"], saved)
        self.assertEqual(
            (self.view / price_job.PRICE_PATH).read_text(),
            '; test prices\n\nP 2026-09-27 "DEMOFUND" 19.0000 INR\n'
            'P 2026-10-01 "DEMOFUND" 20.2500 INR\nP 2026-10-02 "DEMOFUND" 20.5000 INR\n',
        )
        self.assertEqual(self.audit_lines(), audit)  # A price save has no audit line.

    def test_a_direct_price_run_commits_and_a_run_with_nothing_new_saves_nothing(self):
        self.price_ledger()
        self.activate_format3()
        before = self.head()
        with self.recorded():
            self.assertTrue(self.run_prices())
            saved = self.head()
            self.assertNotEqual(saved, before)
            # Another download with nothing new (a different range) is a no-op without a change.
            self.assertFalse(
                price_job.update(self.ledger, date(2026, 10, 2), date(2026, 10, 3))
            )
        self.assertEqual(self.head(), saved)

    def make_verify(self, root, hledger):
        result = subprocess.run(
            ["make", "--no-print-directory", "verify-data"],
            cwd=self.application,
            env={
                **os.environ,
                "LEDGER_DIR": str(root),
                "LEDGER_PYTHON": sys.executable,
                "HLEDGER": str(hledger),
                "HLEDGER_BIN": str(hledger),
            },
            capture_output=True,
            text=True,
            timeout=300,
        )
        findings = [
            line
            for line in result.stdout.splitlines()
            if line.startswith(("Generated ", "Verified ", "Unbilled ", "  unbilled "))
            or line.startswith("hledger")
        ]
        return result.returncode, findings, result.stderr

    def test_setup_clis_commit_and_audit_a_points_opening_balance(self):
        dump(
            self.ledger / "data/expenses/2026.json",
            [
                entry(
                    "12" * 8,
                    "2026-10-06",
                    "Fictional lunch",
                    [
                        posting("Expenses:Food", "10.00", "INR"),
                        posting("Assets:Cash", "-10.00", "INR"),
                    ],
                )
            ],
        )
        self.activate_format3()
        before = self.head()
        for target, args in (
            ("add-account", '--kind points --label "Fern Rewards" --currency FERNPTS'),
            ("opening-balances", '--date 2026-10-01 "Fern Rewards=500"'),
        ):
            result = subprocess.run(
                ["make", "--no-print-directory", target, f"ARGS={args}"],
                cwd=APPLICATION,
                env={
                    **os.environ,
                    "LEDGER_DIR": str(self.ledger),
                    "UV_OFFLINE": "1",
                    "UV_NO_SYNC": "1",
                },
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Committed.", result.stdout)
            self.assertNotEqual(self.head(), before)
            before = self.head()

        view = self.view
        accounts = read_json(view / "data/accounts.json")["accounts"]
        self.assertEqual(accounts["Assets:Points:Fern Rewards"]["currency"], "FERNPTS")
        self.assertEqual(read_json(view / "ledger.json")["startDate"], "2026-10-01")
        held = read_json(view / "data/expenses/2026.json")[0]["postings"][0]
        self.assertEqual(held["assert"], {"amount": "500.00", "commodity": "FERNPTS"})
        audit = [
            json.loads(line)
            for path in (view / "data/additions").glob("*.jsonl")
            for line in path.read_text().splitlines()
        ]
        setup = [row for row in audit if row.get("note") == "Setup via command line"]
        self.assertEqual([row["actor"] for row in setup], ["user", "user"])
        self.assertIn("Add account Assets:Points:Fern Rewards", setup[0]["message"])
        self.assertIn("Record opening balances", setup[1]["message"])
        self.assertEqual(setup[1]["entries"][0]["action"], "added")
        status, _, errors = self.make_verify(self.ledger, shutil.which("hledger"))
        self.assertEqual(status, 0, errors)

    def test_verify_reports_what_format_2_reports(self):
        receipt = "Bills/2026-10-05/fictional-receipt.md"
        (self.ledger / receipt).parent.mkdir(parents=True)
        (self.ledger / receipt).write_text("Fictional receipt\n")
        dump(
            self.ledger / "data/expenses/2026.json",
            [
                entry(
                    "0000000000000001",
                    "2026-10-05",
                    "Fictional lunch",
                    [
                        posting("Expenses:Food", "120.00"),
                        posting("Assets:Cash", "-120.00"),
                    ],
                    evidence=[receipt],
                )
            ],
        )
        self.checkpoint("Fictional entry with evidence")
        twin = self.base / "twin"
        shutil.copytree(
            self.ledger,
            twin,
            ignore=shutil.ignore_patterns(".jj", ".git", ".lock", "drafts"),
        )
        self.activate_format3()
        passing, failing = self.base / "hledger-passes", self.base / "hledger-fails"
        passing.write_text("#!/bin/sh\nexit 0\n")
        failing.write_text(
            '#!/bin/sh\necho "hledger: Error: /x/expense_ledger.ledger:3:" >&2\n'
            'echo "could not balance this transaction" >&2\nexit 1\n'
        )
        for script in (passing, failing):
            script.chmod(0o755)
        status, findings, _ = self.make_verify(twin, passing)
        self.assertEqual(status, 0)
        self.assertIn("hledger second check: passed", findings)
        self.assertEqual(self.make_verify(self.ledger, passing)[:2], (0, findings))
        # A planted hledger refusal reads the same on both formats.
        status, findings, error = self.make_verify(twin, failing)
        self.assertNotEqual(status, 0)
        finding = error.split("make")[0]
        self.assertIn("hledger second check failed", finding)
        status, findings3, error3 = self.make_verify(self.ledger, failing)
        self.assertNotEqual(status, 0)
        self.assertEqual((findings3, error3.split("make")[0]), (findings, finding))
        # A filed evidence file removed by hand: both refuse and name it.
        (twin / receipt).unlink()
        (self.ledger / receipt).unlink()
        for root in (twin, self.ledger):
            status, _, error = self.make_verify(root, passing)
            self.assertNotEqual(status, 0)
            self.assertIn(
                f"0000000000000001: missing or invalid evidence path {receipt!r}", error
            )

    def test_private_checks_read_the_committed_store(self):
        checks = self.ledger / "checks"
        checks.mkdir()
        (checks / "test_view.py").write_text(
            "import json, os, unittest\nfrom pathlib import Path\n\n\n"
            "class View(unittest.TestCase):\n"
            "    def test_the_store_as_format_2_files(self):\n"
            '        root = Path(os.environ["LEDGER_DIR"])\n'
            "        self.assertEqual(Path.cwd(), root)\n"
            '        manifest = json.loads((root / "ledger.json").read_text())\n'
            '        self.assertEqual(manifest["format"], 2)\n'
            '        json.loads((root / "data/accounts.json").read_text())\n'
        )
        self.activate_format3()
        output = io.StringIO()
        self.assertEqual(private_checks.run(self.ledger, output), 0, output.getvalue())
        self.assertIn("1 of 1 private checks passed.", output.getvalue())

    def test_restored_evidence_keeps_its_original_revision(self):
        from format3_snapshot import publish_snapshot, install_snapshot
        from format3_store import connect, revision
        from review_lookup import validate_evidence
        from uuid import uuid4

        path = "Bills/proof.md"
        (self.ledger / path).write_bytes(b"Fictional payment")
        self.checkpoint("Fictional evidence")
        prior = self.head()
        snapshot = publish_snapshot(self.ledger, self.base / "backups")
        restored = self.base / "restored"
        restored.mkdir()
        install_snapshot(snapshot, restored)
        current = revision(restored)
        self.assertNotEqual(prior, current)
        self.assertEqual(
            connect(restored).review_source(prior, path), b"Fictional payment"
        )
        validate_evidence(restored, current, [dict(path=path, revision=prior)])
        for invalid in (
            str(uuid4()) + prior[36:],
            prior[:37] + f"{int(prior[37:]) + 1:020}",
        ):
            with self.assertRaisesRegex(ValueError, "invalid_evidence_revision"):
                validate_evidence(
                    restored, current, [dict(path=path, revision=invalid)]
                )

    def restore(self, snapshot):
        target = self.base / f"restored-{secrets.token_hex(4)}"
        subprocess.run(
            [
                sys.executable,
                str(self.application / "scripts/ledger/format3_snapshot.py"),
                "restore",
                "--root",
                str(snapshot),
                "--destination",
                str(target),
            ],
            check=True,
            capture_output=True,
            timeout=300,
        )
        from format3_store import connect

        return connect(target).snapshot(["ledger.json"])[1]["ledger.json"]["name"]

    def test_the_snapshot_command_waits_for_the_lock_keeps_the_newest_and_installs(
        self,
    ):
        from format3_snapshot import verify_snapshot
        from ledger_lock import ledger_lock
        from ledger_writer import LedgerWriter

        self.activate_format3()
        destination = self.base / "backups"

        def publish():
            return subprocess.Popen(
                [
                    sys.executable,
                    str(self.application / "scripts/ledger/format3_snapshot.py"),
                    "publish",
                    "--root",
                    str(self.ledger),
                    "--destination",
                    str(destination),
                    "--keep",
                    "1",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

        with ledger_lock(self.ledger):
            job = publish()
            time.sleep(0.5)
            self.assertIsNone(job.poll())  # It waits for the ledger lock.
        output, error = job.communicate(timeout=300)
        self.assertEqual(job.returncode, 0, error)
        first = output.strip()
        with LedgerWriter(self.ledger).session() as session:
            rename(session, "River Ledger")()
        job = publish()
        output, error = job.communicate(timeout=300)
        self.assertEqual(job.returncode, 0, error)
        snapshot = destination / output.strip().rsplit("/", 1)[-1]
        self.assertNotEqual(output.strip(), first)
        self.assertEqual(
            [path.name for path in destination.iterdir() if path.is_dir()],
            [snapshot.name],
        )
        state = verify_snapshot(snapshot)
        self.assertEqual(f"{state[1]}-{state[2]:020}", self.head())
        self.assertEqual(self.restore(snapshot), "River Ledger")

    def test_pruning_goes_by_revision_and_a_damaged_snapshot_never_fails_it(self):
        from format3_snapshot import MANIFEST, publish_snapshot
        from ledger_lock import ledger_lock
        from ledger_writer import LedgerWriter

        self.activate_format3()
        destination, published, errors = self.base / "backups", [], io.StringIO()
        for name in ("River Ledger", "Cedar Ledger", "Fern Ledger"):
            with LedgerWriter(self.ledger).session() as session:
                rename(session, name)()
            published.append(publish_snapshot(self.ledger, destination))
        oldest, middle, newest = published
        os.utime(oldest)  # Copied or touched later: its folder looks the newest.
        damaged = destination / (oldest.name[:-16] + "0" * 16)
        damaged.mkdir()
        (damaged / MANIFEST).write_text("{")
        with redirect_stderr(errors):
            kept = publish_snapshot(self.ledger, destination, keep=2)
        self.assertEqual(kept, newest)
        self.assertEqual(
            {path for path in destination.iterdir() if path.is_dir()},
            {middle, newest, damaged},
        )
        self.assertIn(f"Kept {damaged.name}", errors.getvalue())
        # Saves wait only for the copy, not while it is hashed and synced.
        held = []

        def hashed(generation, body=format3_snapshot.manifest_body):
            with ledger_lock(self.ledger, blocking=False):
                held.append(False)
            return body(generation)

        with patch.object(format3_snapshot, "manifest_body", hashed):
            publish_snapshot(
                self.ledger, destination, lock=partial(ledger_lock, self.ledger)
            )
        self.assertEqual(held, [False])

    def test_the_snapshot_command_says_a_folder_of_files_must_be_converted(self):
        done = subprocess.run(
            [
                sys.executable,
                str(self.application / "scripts/ledger/format3_snapshot.py"),
                "publish",
                "--root",
                str(self.ledger),
                "--destination",
                str(self.base / "backups"),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(done.returncode, 1)
        self.assertNotIn("Traceback", done.stderr)
        self.assertIn("Convert it with AgentExpense 0.3.17", done.stderr)

    def test_a_snapshot_taken_during_a_save_holds_one_whole_revision(self):
        from format3_snapshot import MANIFEST, publish_snapshot
        from format3_store import Compatibility, connect
        from ledger_writer import LedgerWriter, retain

        self.activate_format3()
        before, inside = self.head(), threading.Event()

        class Slow(Compatibility):
            def fault(self, point):
                if (
                    point == "receipt"
                ):  # Inside the write transaction, before its commit.
                    inside.set()
                    time.sleep(0.5)

        def save():
            retain(self.ledger, connect(self.ledger, callbacks=Slow()))
            with LedgerWriter(self.ledger).session() as session:
                rename(session, "River Ledger")()

        writer = threading.Thread(target=save)
        writer.start()
        self.assertTrue(inside.wait(60))
        # The backup API on its own (the sync mirror would wait for the save instead).
        snapshot = publish_snapshot(self.ledger, self.base / "sync")
        writer.join(60)
        _, incarnation, number = json.loads((snapshot / MANIFEST).read_text())["state"]
        held = f"{incarnation}-{number:020}"
        self.assertIn(held, (before, self.head()))
        self.assertEqual(
            self.restore(snapshot),
            "Offline fixture" if held == before else "River Ledger",
        )

    def test_a_sync_snapshot_never_makes_a_planned_save_stale(self):
        from format3_snapshot import mirror
        from ledger_writer import LedgerWriter

        receipt = self.ledger / "Bills/2026-10-05/fictional-receipt.md"
        receipt.parent.mkdir(parents=True)
        receipt.write_text("Fictional receipt\n")  # Filed evidence: the backup pins it.
        self.checkpoint("Fictional evidence")
        self.activate_format3()
        before, deferred = self.head(), False
        with LedgerWriter(self.ledger).session() as session:
            save = rename(session, "River Ledger")
            try:  # What the mirror's timer thread can do between a plan and its apply.
                mirror(self.ledger, self.base / "sync")
            except BlockingIOError:
                deferred = True
            save()  # The backup's pins made this a stale-write refusal.
        self.assertTrue(deferred)
        self.assertNotEqual(self.head(), before)
        mirror(self.ledger, self.base / "sync")
        with self.assertRaisesRegex(Exception, "is missing; is its volume mounted"):
            mirror(self.ledger, self.base / "unmounted/sync")

    def test_saves_keep_one_snapshot_in_the_sync_folder(self):
        from format3_server import sync_snapshot
        from format3_snapshot import MIRRORED
        from ledger_writer import LedgerWriter

        self.activate_format3()
        folder = self.base / "sync"

        def mirrored():
            try:
                return json.loads((folder / MIRRORED).read_text())["revision"]
            except FileNotFoundError:
                return None

        overrides = dict(snapshot_folder=str(folder), snapshot_delay=0)
        with self.client(worker=False, **overrides) as client:
            for name in ("River Ledger", "Cedar Ledger"):
                response = client.post("/api/settings/name", json={"name": name})
                self.assertEqual(response.status_code, 200, response.text)
                commit = response.json()["commit_id"]
                wait_for(lambda commit=commit: mirrored() == commit)
            self.assertTrue(client.app.state.data_refresh.wait_idle(60))
        # A commit made outside the server is mirrored on the worker's maintenance tick.
        with LedgerWriter(self.ledger).session() as session:
            rename(session, "Fern Ledger")()
        sync_snapshot(replace(self.settings, **overrides))
        wait_for(lambda: mirrored() == self.head())
        # The record comes first, then the older snapshot goes.
        wait_for(lambda: len([path for path in folder.iterdir() if path.is_dir()]) == 1)
        (snapshot,) = [path for path in folder.iterdir() if path.is_dir()]
        self.assertEqual(self.restore(snapshot), "Fern Ledger")

    def test_the_sync_snapshot_rewrites_only_what_changed(self):
        import format3_snapshot
        from format3_snapshot import SnapshotError
        from format3_snapshot import MANIFEST, MIRROR, MIRRORED, mirror
        from format3_snapshot import publish_snapshot, verify_snapshot
        from ledger_writer import LedgerWriter

        evidence = [f"Bills/2026-10-05/fictional-receipt-{n}.md" for n in range(3)]
        for n, name in enumerate(evidence):
            (self.ledger / name).parent.mkdir(parents=True, exist_ok=True)
            (self.ledger / name).write_text(f"Fictional receipt {n}\n" * 2000)
        self.checkpoint("Fictional evidence")
        self.activate_format3()
        folder = self.base / "sync"
        older = publish_snapshot(self.ledger, folder)  # What 0.3.0 left in the folder.
        snapshot = folder / MIRROR

        def files():
            return {
                path.relative_to(snapshot).as_posix(): (
                    path.stat().st_ino,
                    path.stat().st_size,
                    path.stat().st_mtime_ns,
                )
                for path in snapshot.rglob("*")
                if path.is_file()
            }

        def save(name):
            with LedgerWriter(self.ledger).session() as session:
                rename(session, name)()

        first = mirror(self.ledger, folder)
        self.assertFalse(older.exists())
        self.assertFalse((snapshot / ".format3/recovery").exists())
        before = files()
        self.assertLessEqual(set(evidence), set(before))
        save("River Ledger")
        second = mirror(self.ledger, folder)
        self.assertNotEqual(first, second)
        after = files()
        changed = {path for path in after if after[path] != before.get(path)}
        self.assertIn("ledger.sqlite3", changed)
        self.assertIn(MANIFEST, changed)
        self.assertFalse(changed & set(evidence), changed)
        self.assertEqual([p.name for p in folder.iterdir() if p.is_dir()], [MIRROR])
        record = json.loads((folder / MIRRORED).read_text())
        self.assertEqual((record["revision"], record["snapshot"]), (second, MIRROR))
        for finder in (snapshot / ".DS_Store", snapshot / "Bills/.DS_Store"):
            finder.write_bytes(
                b"Finder metadata"
            )  # What a Mac adds; restore ignores it.
        verify_snapshot(snapshot)
        self.assertEqual(self.restore(snapshot), "River Ledger")
        # An update cut short claims nothing, and restore refuses it; the next one completes it.
        save("Cedar Ledger")
        with (
            patch.object(format3_snapshot, "atomic_write", side_effect=OSError("cut")),
            self.assertRaisesRegex(OSError, "cut"),
        ):
            mirror(self.ledger, folder)
        self.assertFalse((folder / MIRRORED).exists())
        with self.assertRaisesRegex(SnapshotError, "incomplete"):
            verify_snapshot(snapshot)
        self.assertEqual(mirror(self.ledger, folder), self.head())
        self.assertEqual(self.restore(snapshot), "Cedar Ledger")
        self.assertEqual(
            {path: after[path] for path in evidence},
            {path: files()[path] for path in evidence},
        )

    def test_a_0_3_0_sync_record_is_mirrored_into_snapshot_after_the_update(self):
        from format3_server import Mirror, sync_snapshot
        from format3_snapshot import MANIFEST, MIRROR, MIRRORED, publish_snapshot

        self.activate_format3()
        folder = self.base / "sync"
        older = publish_snapshot(self.ledger, folder)
        record = dict(revision=self.head(), snapshot=older.name, mirrored_at="")
        (folder / MIRRORED).write_text(json.dumps(record) + "\n")  # As 0.3.0 left it.
        self.assertIsNone(Mirror(self.ledger, folder, 0).requested)
        overrides = dict(snapshot_folder=str(folder), snapshot_delay=0)
        sync_snapshot(replace(self.settings, **overrides))
        wait_for(lambda: (folder / MIRROR / MANIFEST).is_file() and not older.exists())
        wait_for(lambda: (folder / MIRRORED).is_file())
        self.assertEqual(Mirror(self.ledger, folder, 0).requested, self.head())

    def test_an_export_reads_like_the_store_it_came_from(self):
        """Review previews read a frozen copy, which has files and no database."""
        from read_cache import committed_inputs

        self.activate_format3()
        view = self.view
        for paths in (None, ["ledger.json"], []):
            with self.subTest(paths=paths):
                _, saved, lines, *_ = committed_inputs(self.ledger, paths, audit=True)
                _, copied, rows, *_ = committed_inputs(view, paths, audit=True)
                names = {path.relative_to(self.ledger): v for path, v in saved.items()}
                found = {path.relative_to(view): v for path, v in copied.items()}
                self.assertEqual(found, {path: names[path] for path in found})
                self.assertEqual(bool(found), bool(names))
                self.assertEqual(rows, lines)

    def test_audit_list_reads_the_committed_store(self):
        from contextlib import redirect_stderr
        from audit import main

        def audit(*args):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                try:
                    main(["--root", str(self.ledger), *args])
                    code = 0
                except SystemExit as exc:
                    code = exc.code
            return code, out.getvalue(), err.getvalue()

        def save(name):
            with self.client(worker=False) as client:
                response = client.post("/api/settings/name", json={"name": name})
                self.assertEqual(response.status_code, 200, response.text)

        listings = [
            ("list",),
            ("list", "--since", "1d"),
            ("list", "--since", "1d", "--json"),
            ("list", "--unreviewed"),
            ("list", "--unreviewed", "--json"),
        ]
        save("River Ledger")
        found = [audit(*args) for args in listings]
        self.assertEqual([code for code, *_ in found], [0] * len(listings))
        self.assertEqual(len(json.loads(found[2][1])), 1)
        save(
            "Cedar Ledger"
        )  # Read from the store: the frozen root files are unreadable.
        self.assertEqual(len(json.loads(audit("list", "--json")[1])), 2)


class SnapshotSettingsTests(unittest.TestCase):
    def test_local_json_names_an_absolute_folder_and_a_delay(self):
        sys.path.insert(0, str(APPLICATION / "scripts"))
        from local_settings import snapshot_settings

        self.assertIsNone(snapshot_settings({}))
        self.assertEqual(
            snapshot_settings({"snapshots": {"folder": "/sync/expenses"}}),
            ("/sync/expenses", 60.0),
        )
        for value in (
            {"folder": "relative/folder"},
            {"folder": "/sync", "delay": True},
            {"folder": "/sync", "delay": -1},
            {"folder": "/sync", "other": 1},
            {"delay": 5},
            [],
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                snapshot_settings({"snapshots": value})
