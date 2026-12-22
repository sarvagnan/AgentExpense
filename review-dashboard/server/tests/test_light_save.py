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

from support import Fixture
from ledger_lock import ledger_lock
from store import read_json


class LightSaveTests(Fixture):
    def test_snapshot_failure_keeps_commit_visible_and_can_retry(self):
        with self.client(worker=False) as client:
            job = self.idle(client)
            stages = ("snapshot", "serve_requests")
            for stage in stages:
                with self.subTest(stage=stage):
                    self.check_refresh_failure(client, job, stage)

    def check_refresh_failure(self, client, job, stage):
        release, waiting = threading.Event(), threading.Event()
        error = f"injected {stage} failure"
        name = f"Saved despite {stage} failure"

        def fail(**kwargs):
            self.assertTrue(release.wait(10))
            raise OSError(error)

        with patch.object(job, stage, side_effect=fail):
            result = client.post("/api/settings/name", json={"name": name})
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
        from outcomes import draft_event

        drafts = client.app.state.drafts
        draft = drafts.create("Fictional audit-only outcome")
        draft["saved_at"] = draft["created_at"]
        record = draft_event(draft, "not_expense")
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
        revision = self.head()
        job = client.app.state.data_refresh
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

    def test_a_build_that_fails_at_once_is_not_started_again(self):
        with self.client(worker=False) as client:
            job = self.idle(client)
            attempts, discarded = [], job.discard

            def fail(candidate):
                attempts.append(candidate["id"])
                raise RuntimeError("injected quick failure")

            def discard_after_the_build(candidate):
                # The request thread finishes its own work only once the build has failed.
                job.thread.join(10)
                discarded(candidate)

            work = self.settings.ledger / "drafts/superseded"
            job.runner = fail
            with patch.object(job, "discard", discard_after_the_build):
                with job.condition:
                    job.pending = dict(
                        id="superseded", work=work, source=work, eligible=False
                    )
                job.prepare_current(force=True)
                self.assertTrue(job.wait_idle(10))
            self.assertEqual(len(attempts), 1)
            self.assertIn("injected", job.status()["refresh_error"])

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
        from compare_outputs import normalize, snapshot, strip_header
        from format3_store import pinned_export
        from generate_ledger import render

        case, saves = self, []

        class CheckedBench(Bench):
            def record(self, *args, **kwargs):
                from check_store import _check
                from store import load

                result = super().record(*args, **kwargs)
                with pinned_export(self.ledger) as view:
                    _check(view, emit=lambda *args: None)
                    case.assertEqual(
                        (view / "expense_ledger.ledger").read_text(),
                        render(load(view), view),
                    )
                saves.append(1)
                return result

            def rename(self, rep):
                result = super().rename(rep)
                if rep == self.reps:
                    with pinned_export(self.ledger) as view:
                        full = snapshot(view)
                        journal = (view / "expense_ledger.ledger").read_text()
                    case.assertEqual(full["journal"], strip_header(journal))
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
            bench = CheckedBench(Path(temp), None, 1, 7)
            bench.run()
            self.assertEqual(len(bench.samples), 9)
            self.assertGreaterEqual(len(saves), 9)
