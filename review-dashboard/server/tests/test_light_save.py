"""Held-work tests for the shared commit worker, indexes and background publication."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import threading
import time
import unittest
from unittest.mock import patch

from support import FORMAT3, Fixture, format2_only
from ledger_lock import ledger_lock
from store import load, dump, read_json
import strict_check


class LightSaveTests(Fixture):
    def test_snapshot_failure_keeps_commit_visible_and_can_retry(self):
        with self.client(worker=False) as client:
            job = self.idle(client)
            stages = ("snapshot", "serve_requests") if FORMAT3 else ("snapshot",)
            for stage in stages:
                with self.subTest(stage=stage):
                    self.check_refresh_failure(client, job, stage)

    def check_refresh_failure(self, client, job, stage):
        release, waiting = threading.Event(), threading.Event()
        error = f"injected {stage} failure"
        name = f"Saved despite {stage} failure"

        def fail(**kwargs):
            if FORMAT3:
                self.assertTrue(release.wait(10))
            raise OSError(error)

        with patch.object(job, stage, side_effect=fail):
            result = client.post("/api/settings/name", json={"name": name})
            if FORMAT3:
                wait = job.condition.wait

                def observed_wait(timeout=None):
                    waiting.set()
                    return wait(timeout)

                with (
                    patch.object(job.condition, "wait", observed_wait),
                    ThreadPoolExecutor(1) as pool,
                ):
                    settled = pool.submit(job.wait_idle, 10)
                    try:
                        self.assertTrue(waiting.wait(5))
                    finally:
                        release.set()
                    self.assertTrue(settled.result(3))
        self.assertEqual(result.status_code, 200, result.text)
        self.assertTrue(result.json()["data_stale"])
        if not FORMAT3:
            self.assertIn(error, result.json()["refresh_error"])
        self.assertIn(error, job.status()["refresh_error"])
        self.assertEqual(read_json(self.view / "ledger.json")["name"], name)
        self.assertEqual(client.post("/api/data-refresh").status_code, 200)
        self.idle(client)

    def idle(self, client):
        job = client.app.state.data_refresh
        self.assertTrue(job.wait_idle(30), "data builder did not settle")
        self.assertFalse(job.status()["data_stale"], job.status())
        return job

    def audit_only_save(self, client):
        from outcomes import OutcomeTransaction, draft_event
        from transactions import clean

        drafts = client.app.state.drafts
        draft = drafts.create("Fictional audit-only outcome")
        draft["saved_at"] = draft["created_at"]
        record = draft_event(draft, "not_expense")
        if FORMAT3:
            from audit import audit_path, line_bytes

            path = audit_path(self.ledger, record)
            self.freeze(0o644)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("ab") as stream:
                    stream.write(line_bytes(record))
                self.checkpoint("Seed an audit-only SQLite change")
            finally:
                self.freeze(0)
        else:
            with ledger_lock(self.ledger) as fd:
                self.assertTrue(clean(self.ledger))
                OutcomeTransaction(self.settings, drafts, draft, record).apply_record(
                    fd
                )
        revision = self.head()
        job = client.app.state.data_refresh
        if FORMAT3:
            job.request(revision, day=job.today())
        with job.condition:
            self.assertTrue(
                job.condition.wait_for(
                    lambda: (
                        job.pending
                        and job.pending["eligible"]
                        and job.pending["commit"] == revision
                    ),
                    10,
                ),
                f"No queued refresh for audit revision {revision}",
            )
        return revision

    def test_day_invalidation_survives_an_audit_only_save_superseding_its_build(self):
        import gzip

        with (
            patch.dict(os.environ, {"DASHBOARD_TODAY": "2026-11-01"}),
            self.client(worker=False) as client,
        ):
            job = self.idle(client)
            entered, release = threading.Event(), threading.Event()
            original = job.runner

            def held(candidate):
                if not entered.is_set():
                    entered.set()
                    if not release.wait(20):
                        raise RuntimeError("daily build was not released")
                original(candidate)

            job.runner = held
            with patch.dict(os.environ, {"DASHBOARD_TODAY": "2026-11-02"}):
                try:
                    with ledger_lock(self.ledger):
                        job.prepare_current(force=True)
                    self.assertTrue(entered.wait(10))
                    revision = self.audit_only_save(client)
                finally:
                    release.set()
                self.idle(client)
                self.assertEqual(job.status()["ready"], revision)
                value = client.get(f"/api/data/{job.generation}/dashboard.json.gz")
                self.assertEqual(
                    json.loads(gzip.decompress(value.content))["meta"]["today"],
                    "2026-11-02",
                )
                provenance = json.loads(
                    (job.folder / job.generation / "provenance.json").read_text()
                )
                self.assertEqual(provenance["day"], "2026-11-02")
                self.assertEqual(provenance["builder"], job.builder)

    def extension_baseline(self):
        from support import entry, posting
        from save_service import SaveService

        definition = {
            "name": "work",
            "description": "Fictional work fields.",
            "fields": {
                "client": {
                    "type": "text",
                    "filled-by": "agent",
                    "description": "Client.",
                    "journal-tag": "work-client",
                },
                "billable": {
                    "type": "yes-no",
                    "filled-by": "person",
                    "description": "Billable.",
                    "journal-tag": "work-billable",
                },
            },
        }
        path = self.ledger / "extensions/work.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(definition))
        manifest = read_json(self.ledger / "ledger.json")
        manifest["extensions"]["work"] = {"ask": True}
        dump(self.ledger / "ledger.json", manifest)
        year = self.ledger / "data/expenses/2026.json"
        rows = [
            entry(
                "a" * 16,
                "2026-10-29",
                "Fictional work payment",
                [posting("Expenses:Food", "1.00"), posting("Assets:Cash", "-1.00")],
                extensions={
                    "fuel": None,
                    "work": {"client": "Fixture client", "billable": True},
                },
            )
        ]
        dump(year, rows)
        service = SaveService(self.settings)
        service.start()
        self.addCleanup(service.close)
        self.assertIsNotNone(service.index)
        definition["fields"] = dict(reversed(list(definition["fields"].items())))
        path.write_text(json.dumps(definition))
        return service, year, rows

    def test_extension_order_change_cannot_reuse_a_canonical_verdict_on_reload(self):
        from check_store import _check

        service, year, rows = self.extension_baseline()
        with self.assertRaisesRegex(ValueError, "is not canonical"):
            _check(self.ledger, emit=lambda *args: None)
        with ledger_lock(self.ledger):
            service.before()
        self.assertIsNone(
            service.index, "A reload accepted what the full verifier refused"
        )

    def test_extension_order_change_cannot_skip_an_unchanged_document_write(self):
        from check_store import _check

        service, year, rows = self.extension_baseline()
        old = year.read_bytes()
        dump(year, rows)
        self.assertNotEqual(year.read_bytes(), old)
        _check(self.ledger, emit=lambda *args: None)

    def test_old_current_generation_is_retained_for_ten_minutes_after_supersession(
        self,
    ):
        with self.client(worker=False) as client:
            job = self.idle(client)
            generation = job.generation
            at = time.time()
            os.utime(job.folder / generation, (at - 3600, at - 3600))
            for seconds, expected in [(0, 200), (599, 200), (601, 404)]:
                with (
                    self.subTest(seconds_after_supersession=seconds),
                    patch("data_refresh.time.time", return_value=at + seconds),
                ):
                    response = client.post(
                        "/api/settings/name",
                        json={"name": f"Retention fixture {seconds}"},
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    self.idle(client)
                    self.assertEqual(
                        client.get(
                            f"/api/data/{generation}/dashboard.json.gz"
                        ).status_code,
                        expected,
                    )

    def test_async_daily_failure_backs_off_and_cannot_supersede_a_persons_retry(self):
        from daily_refresh import DailyRefresh

        clock = [0]
        with (
            patch.dict(os.environ, {"DASHBOARD_TODAY": "2026-11-01"}),
            self.client(worker=False) as client,
        ):
            job = self.idle(client)
            original, attempts = job.runner, []

            def fail(candidate):
                attempts.append(candidate["id"])
                raise RuntimeError("injected daily failure")

            job.runner = fail
            daily = DailyRefresh(
                self.settings, clock=lambda: clock[0], today=lambda: "2026-11-02"
            )
            with patch.dict(os.environ, {"DASHBOARD_TODAY": "2026-11-02"}):
                daily.tick()
                self.assertTrue(job.wait_idle(10))
                failure = job.status()["refresh_error"]
                for value in (30, 60, 599):
                    clock[0] = value
                    daily.tick()
                    self.assertTrue(job.wait_idle(10))
                    self.assertEqual(
                        len(attempts),
                        1,
                        "Maintenance retried a failed async builder before its backoff",
                    )
                    self.assertEqual(job.status()["refresh_error"], failure)
                entered, release = threading.Event(), threading.Event()

                def held(candidate):
                    attempts.append(candidate["id"])
                    entered.set()
                    if not release.wait(20):
                        raise RuntimeError("Retry was not released")
                    original(candidate)

                job.runner = held
                try:
                    self.assertEqual(client.post("/api/data-refresh").status_code, 200)
                    self.assertTrue(entered.wait(10))
                    candidate = job.latest_candidate
                    clock[0] = 630
                    daily.tick()
                    self.assertEqual(
                        job.latest_candidate,
                        candidate,
                        "Maintenance overtook the person’s Retry",
                    )
                finally:
                    release.set()
                self.idle(client)
                clock[0] = 660
                daily.tick()
                self.assertTrue(job.wait_idle(10))
                self.assertEqual(len(attempts), 2)

    def test_many_commits_make_one_running_build_and_one_latest_queued_build(self):
        with self.client(worker=False) as client:
            job = self.idle(client)
            entered, release = threading.Event(), threading.Event()
            original = job.runner
            seen = []

            def held(candidate):
                self.assertTrue(
                    candidate["source"].is_relative_to(self.ledger / "drafts")
                )
                seen.append(candidate["commit"])
                if len(seen) == 1:
                    entered.set()
                    if not release.wait(30):
                        raise RuntimeError("test did not release builder")
                original(candidate)

            job.runner = held
            try:
                first = client.post(
                    "/api/settings/name", json={"name": "First fixture"}
                )
                self.assertEqual(first.status_code, 200, first.text)
                self.assertTrue(entered.wait(10))
                self.assertTrue(first.json()["data_stale"])
                for number in range(4):
                    result = client.post(
                        "/api/settings/name", json={"name": f"Latest fixture {number}"}
                    )
                    self.assertEqual(result.status_code, 200, result.text)
                latest = result.json()["commit_id"]
                self.assertEqual(len(seen), 1)
                with job.condition:
                    self.assertTrue(
                        job.condition.wait_for(
                            lambda: (job.pending or {}).get("commit") == latest, 10
                        )
                    )
                self.assertTrue(json.loads(job.record.read_text())["stale"])
                old = job.generation
                self.assertEqual(
                    client.get("/api/data-status").json()["generation"], old
                )
            finally:
                release.set()
            self.idle(client)
            self.assertEqual(len(seen), 2)
            self.assertEqual(seen[-1], latest)
            self.assertEqual(job.ready, latest)
            self.assertFalse(json.loads(job.record.read_text())["stale"])
            value = client.get(f"/api/data/{job.generation}/dashboard.json.gz")
            self.assertEqual(value.status_code, 200)
            import gzip

            self.assertEqual(
                json.loads(gzip.decompress(value.content))["meta"]["ledger"]["name"],
                "Latest fixture 3",
            )

    def test_failed_build_keeps_previous_generation_and_retry_repairs_it(self):
        with self.client(worker=False) as client:
            job = self.idle(client)
            previous = job.generation
            original = job.runner
            job.runner = lambda candidate: (_ for _ in ()).throw(
                RuntimeError("injected builder failure")
            )
            result = client.post("/api/settings/name", json={"name": "Saved fixture"})
            self.assertEqual(result.status_code, 200)
            self.assertTrue(job.wait_idle(10))
            self.assertEqual(job.generation, previous)
            self.assertTrue(job.status()["data_stale"])
            self.assertIn("injected builder failure", job.status()["refresh_error"])
            job.runner = original
            self.assertEqual(client.post("/api/data-refresh").status_code, 200)
            self.idle(client)
            self.assertNotEqual(job.generation, previous)

    @format2_only("format2-transaction")
    def test_refresh_refuses_large_untracked_store_input_before_snapshotting(self):
        with self.client(worker=False) as client:
            job = self.idle(client)
            generation = job.generation
            (self.ledger / "data/expenses/2099.json").write_text(
                "[" + " " * (2 * 1024 * 1024) + "]"
            )
            response = client.post("/api/data-refresh")
            self.assertEqual(response.status_code, 409)
            self.assertIn("Finish the ledger changes", response.json()["detail"])
            self.assertEqual(job.generation, generation)
            self.assertIsNone(job.pending)

    def test_process_exit_between_commit_and_build_is_repaired_on_startup(self):
        # A real abrupt exit, rather than normal lifespan cleanup, leaves the
        # pre-commit durable marker and old complete generation on disk.
        script = self.base / "crash.py"
        script.write_text(
            """import sys,os,threading\nfrom pathlib import Path\nsys.path[:0]=sys.argv[1:3]\nfrom settings import Settings\nfrom app import create_app\nfrom fastapi.testclient import TestClient\ns=Settings(application=Path(sys.argv[3]),ledger=Path(sys.argv[4]),dashboard_data=Path(sys.argv[5]),state_dir=Path(sys.argv[6]),dev=True,codex=sys.argv[7],ledger_check=False)\na=create_app(s,start_worker=False)\nwith TestClient(a) as c:\n j=a.state.data_refresh\n assert j.wait_idle(30)\n j.runner=lambda candidate:threading.Event().wait(60)\n assert c.post('/api/settings/name',json={'name':'Committed before exit'}).status_code==200\n assert j.status()['data_stale']\n os._exit(0)\n"""
        )
        from support import SERVER, APPLICATION

        result = subprocess.run(
            [
                os.sys.executable,
                str(script),
                str(SERVER),
                str(APPLICATION / "scripts/ledger"),
                str(self.application),
                str(self.ledger),
                str(self.settings.dashboard_data),
                str(self.base / "crash-state"),
                str(self.fake),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(
            json.loads((self.ledger / "drafts/data-refresh.json").read_text())["stale"]
        )
        with self.client(worker=False) as client:
            job = self.idle(client)
            self.assertEqual(job.wanted, job.ready)
            self.assertFalse(json.loads(job.record.read_text())["stale"])


class MixedSaveAgreementTests(unittest.TestCase):
    def test_mixed_server_saves_match_full_journal_reports_and_dashboard(self):
        import tempfile
        from bench_save import Bench
        from incremental_check import LedgerIndex
        from generate_ledger import render
        from compare_outputs import snapshot, normalize
        from store import _model_memos

        checked, stores = [], []
        from save_checks import SaveChecks, _core

        original = LedgerIndex.check
        run_checks = SaveChecks.run
        case = self

        def verdict(function):
            try:
                function()
                return None
            except ValueError as exc:
                return type(exc).__name__, str(exc)

        def agreement(index, documents, root):
            incremental = verdict(lambda: original(index, documents, root))
            full = verdict(lambda: strict_check.check(documents, root))
            case.assertEqual(incremental, full)
            from check_store import _check, check_card_statements
            from store import validate

            loaded = documents, validate(documents, root)
            inc_store = verdict(
                lambda: _check(
                    root,
                    loaded=loaded,
                    strict_checker=lambda d, r: original(index, d, r),
                    membership_checker=index.check_membership,
                    emit=lambda *args: None,
                )
            )
            full_store = verdict(
                lambda: _check(
                    root,
                    loaded=loaded,
                    strict_checker=strict_check.check,
                    membership_checker=check_card_statements,
                    emit=lambda *args: None,
                )
            )
            case.assertEqual(inc_store, full_store)
            stores.append(1)
            checked.append(1)
            if full is not None:
                strict_check.check(documents, root)

        def compare_checks(checks, root, loaded, canonical_cache, emit):
            if checks.index is not None:
                agreement(checks.index, loaded[0], root)
            result = run_checks(checks, root, loaded, canonical_cache, emit)
            if _core() is not None:
                case.assertIsNotNone(checks.validated)
            return result

        class CheckedBench(Bench):
            def record(self, *args, **kwargs):
                result = super().record(*args, **kwargs)
                documents = load(self.ledger)
                case.assertEqual(
                    (self.ledger / "expense_ledger.ledger").read_text(),
                    render(documents, self.ledger),
                )
                # Full store verification also runs without the model memo.
                memo = _model_memos.pop(self.ledger.resolve(), None)
                try:
                    from check_store import _check

                    _check(self.ledger, emit=lambda *args: None)
                finally:
                    if memo is not None:
                        _model_memos[self.ledger.resolve()] = memo
                return result

            def rename(self, rep):
                result = super().rename(rep)
                if rep == self.reps:
                    full = snapshot(self.ledger)
                    journal = (self.ledger / "expense_ledger.ledger").read_text()
                    from compare_outputs import strip_header

                    case.assertEqual(full["journal"], strip_header(journal))
                    from second_check import find_hledger

                    hledger = find_hledger()
                    if hledger:
                        for name, args in [
                            ("print", ["print"]),
                            ("bal", ["bal", "--flat"]),
                            ("bal-cost", ["bal", "--flat", "-B"]),
                            ("reg", ["reg"]),
                        ]:
                            actual = subprocess.check_output(
                                [
                                    hledger,
                                    "-f",
                                    str(self.ledger / "expense_ledger.ledger"),
                                    *args,
                                ],
                                text=True,
                            )
                            case.assertEqual(actual, full[name])
                    for key, expected in normalize(full, ()).items():
                        if not key.startswith("dashboard/"):
                            continue
                        actual = json.loads(
                            (
                                self.settings.dashboard_data
                                / "app/data"
                                / key.split("/", 1)[1]
                            ).read_text()
                        )
                        if "meta" in actual:
                            actual["meta"].pop("generatedAt", None)
                        case.assertEqual(actual, expected, key)
                return result

        with (
            tempfile.TemporaryDirectory(
                prefix="mixed-save-", dir=os.environ["EXPENSES_TEST_TMP"]
            ) as temp,
            patch.dict(os.environ),
        ):
            with patch.object(SaveChecks, "run", compare_checks):
                bench = CheckedBench(Path(temp), None, 1, 7)
                bench.run()
                self.assertEqual(len(bench.samples), 9)
                self.assertGreaterEqual(len(checked), 9)
                self.assertGreaterEqual(len(stores), 9)
