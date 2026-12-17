"""Controlled calendar and FIFO tests for scheduled weekly review."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
import json
from secrets import token_hex
from threading import Event, Thread
import time
from unittest import skipUnless
from unittest.mock import Mock, patch

from support import FORMAT3, Fixture, entry, format2_only, posting, ready
import test_weekly_review_batch as batch_tests
import audit
from adapters.base import AdapterError, Result
from drafts import Drafts
from ledger_lock import ledger_lock
from store import dump, read_json
from transactions import Transaction
from worker import Worker


class WeeklyReviewTests(Fixture):
    add = batch_tests.WeeklyReviewBatchTests.add
    clock = batch_tests.WeeklyReviewBatchTests.clock
    answer = batch_tests.WeeklyReviewBatchTests.answer
    large_statement = batch_tests.WeeklyReviewBatchTests.large_statement
    inspect_pass = batch_tests.WeeklyReviewBatchTests.inspect_pass

    def worker(self, *, today="2026-11-23"):
        worker = Worker(self.settings, Drafts(self.ledger))
        worker.weekly.today = lambda: today
        worker.weekly.gate = Mock()
        worker.daily_refresh.tick = Mock()
        return worker

    def wait_for(self, condition):
        deadline = time.monotonic() + 25
        while not condition():
            self.assertLess(
                time.monotonic(),
                deadline,
                "Weekly review did not reach the expected state",
            )
            time.sleep(0.02)

    def test_the_agent_checks_pass_on_this_ledger_format(self):
        from adapters.cli import CLI
        from agent_gate import AgentGate, fingerprint
        from ledger_manifest import activated

        offline = dict(
            version=Mock(return_value="fixture"),
            offline_check=Mock(),
            signed_in=Mock(return_value=True),
            live_probe=Mock(),
        )
        manifest = read_json(self.ledger / "ledger.json")
        manifest.setdefault("modules", {})["history"] = {"oldLedger": "older.ledger"}
        dump(self.ledger / "ledger.json", manifest)
        (self.ledger / "older.ledger").write_text("; fictional archive\n")
        self.checkpoint("Fictional older ledger beside this one")
        with self.client(worker=False), patch.multiple(CLI, **offline):
            self.assertEqual(activated(self.ledger), FORMAT3)
            for adapter in ("claude", "pi", "opencode"):
                with self.subTest(adapter=adapter, role="add"):
                    adder = replace(
                        self.settings, adapter=adapter, allow_unisolated=True
                    )
                    self.assertIn("adapter policy", fingerprint(adder, "fixture"))
            for adapter in ("claude", "codex", "pi"):
                with self.subTest(adapter=adapter):
                    reviewer = replace(self.settings, role="review", adapter=adapter)
                    names = {
                        tool["name"]
                        for tool in fingerprint(reviewer, "fixture")["review_inventory"]
                    }
                    self.assertIn("review_pending", names)
            from adapters import get_adapter
            from adapters.base import LookupTools, Task

            lookups = LookupTools.for_settings(self.settings, probe=True)
            self.assertIn("search_old_ledger", {t["name"] for t in lookups.definitions})
            # The weekly review's answer limit never applies to a long statement in Add.
            long = {"text": "x" * (129 * 1024)}
            self.set_answers(long)
            work = self.base / "long-answer"
            work.mkdir()
            task = Task("Fictional", (), lookups, {}, time.monotonic() + 20, work=work)
            self.assertEqual(get_adapter(self.settings).run(task).answer, long)
            gate = AgentGate(replace(self.settings, role="review", adapter="claude"))
            self.addCleanup(gate.close)
            gate.require_ready()
            self.assertEqual(gate.status(), dict(state="ready", reason=None))
            # The result is kept across saves: the check describes tools, not entries.
            self.add()
            self.checkpoint("Fictional save after the check")
            gate.require_ready()
            offline["live_probe"].assert_called_once()

    def review(self, task):
        if "fine" in task.schema["properties"]:
            notes = json.loads(task.lookups.call("review_run_facts", {})["data"])
            checked = [
                row["line_id"]
                for row in notes["verdicts"]
                if row.get("verdict") == "ok"
            ]
            return Result(
                dict(
                    fine=[dict(lines=checked, reason="Checked fictional records")]
                    if checked
                    else [],
                    decisions=[row["id"] for row in notes["decisions"]],
                    patterns=[],
                )
            )
        lines = []
        for row in task.lookups.call("review_pending", {})["items"]:
            task.lookups.call("review_audit_line", {"line_id": row["id"]})
            lines.append(
                dict(line=row["id"], verdict="ok", note="Checked fictional record")
            )
        return Result(dict(lines=lines, rules=[]))

    def start_review(self, weekly):
        return weekly.action("start", "a" * 32, None)["run_id"]

    def state(self, weekly):
        return weekly.state()["active"]

    def finish_event(self, weekly):
        finish = Event()
        write = weekly.write

        def observe(state):
            write(state)
            if state["active"] is None and weekly.state()["active"] is None:
                finish.set()

        return finish, patch.object(weekly, "write", side_effect=observe)

    def test_reference_failure_resumes_remaining_31_batches_after_restart(self):
        """Keep prior commits and finish one summary after the owner retries."""
        reference = "1234567890123456789"
        identity = "0" * 16
        expense = entry(
            identity,
            "2026-01-02",
            "Fictional workshop",
            [posting("Assets:Cash", "-10.00"), posting("Expenses:Food", "10.00")],
            references={"reference": reference, "order-id": []},
        )
        dump(self.ledger / "data/expenses/2026.json", [expense])
        manifest = read_json(self.ledger / "ledger.json")
        manifest["auditStart"] = {"after": None}
        dump(self.ledger / "ledger.json", manifest)
        lines = [
            self.add(entry_id=identity, outcome="added") if index == 6 else self.add()
            for index in range(93)
        ]
        self.checkpoint("Fictional 31-batch recovery sources")
        self.activate_format3()
        reviewed, summaries, report_pages = [], [], []

        def invoke(task):
            if "fine" in task.schema["properties"]:
                chunks, args = [], {}
                while True:
                    page = task.lookups.call("review_run_facts", args)
                    chunks.append(page["data"])
                    if not page.get("next"):
                        break
                    args = dict(cursor=page["next"])
                facts = json.loads("".join(chunks))
                report_pages.append(len(chunks))
                summaries.append(facts)
                return Result(
                    dict(
                        fine=[
                            dict(
                                reason="Checked fictional records",
                                lines=[
                                    row["line_id"]
                                    for row in facts["verdicts"]
                                    if row.get("verdict") == "ok"
                                ],
                            )
                        ],
                        decisions=[row["id"] for row in facts["decisions"]],
                        patterns=[],
                    )
                )
            answer = []
            for source in task.lookups.call("review_pending", {})["items"]:
                reviewed.append(source["id"])
                for call in source["required"]:
                    task.lookups.call(call["tool"], call["arguments"])
                if source["id"] == lines[6]:
                    answer.append(
                        dict(
                            line=source["id"],
                            verdict="issue",
                            title="Check the payment date",
                            points=[f"The payment reference is {reference}."],
                            decide=f"Which date was payment reference {reference} paid?",
                            evidence=[],
                            suggestion={"kind": "question-only"},
                        )
                    )
                else:
                    answer.append(
                        dict(
                            line=source["id"],
                            verdict="ok",
                            note="Checked fictional record",
                        )
                    )
            return Result(dict(lines=answer, rules=[]))

        adapter = Mock(run=Mock(side_effect=invoke))
        worker = self.worker()
        weekly = worker.weekly
        run_id = self.start_review(weekly)
        with patch("adapters.get_adapter", return_value=adapter):
            # Simulate the old validator refusing the legitimate reference twice.
            with patch("weekly_review_batch.owner_references", return_value=set()):
                for _ in range(25):
                    weekly.next_check = 0
                    weekly.tick()
                    if self.state(weekly).get("error"):
                        break
            stopped = self.state(weekly)
            self.assertEqual(stopped["index"], 2, stopped)
            self.assertEqual(len(stopped["batches"]), 31)
            self.assertIn("record or change IDs", stopped["error"])
            self.assertNotIn(reference, stopped["error"])
            self.assertFalse(summaries)
            before_restart = len(reviewed)
            worker.stop_event.set()

            worker = self.worker()
            weekly = worker.weekly
            self.assertEqual(
                weekly.action("retry", token_hex(16), run_id), {"run_id": run_id}
            )
            for _ in range(100):
                weekly.next_check = 0
                weekly.tick()
                active = self.state(weekly)
                if active is None:
                    break
                self.assertNotIn("error", active)
            self.assertIsNone(self.state(weekly))
        self.assertFalse(set(reviewed[before_restart:]) & set(lines[:6]))
        self.assertEqual(set(reviewed[before_restart:]), set(lines[6:]))
        self.assertEqual(len(summaries), 1)
        self.assertGreater(report_pages[0], 1)
        records = audit.records(self.view)
        verdicts = [row for row in records if row["kind"] == "review"]
        self.assertCountEqual([row["line_id"] for row in verdicts], lines)
        self.assertEqual(
            sum(row["kind"] == "weekly-review-summary" for row in records), 1
        )
        self.assertEqual(sum(row.get("status") == "batch" for row in records), 31)
        self.assertEqual(weekly.status(0, 20)["history"][0]["status"], "completed")

    def test_quota_fallback_rechecks_only_unfinished_pdf_and_pins_reviewer(self):
        from settings import parse_profile, profile_ids

        profiles = tuple(
            tuple(parse_profile(dict(model=m)).items())
            for m in (self.settings.model, "reserve")
        )
        ids = profile_ids(profiles)
        self.settings = replace(self.settings, timeout=30, available_profiles=profiles)
        self.add()
        self.large_statement(count=0, pages=19)
        (self.ledger / "drafts").mkdir(exist_ok=True)
        (self.ledger / "drafts/agent-selection.json").write_text(
            json.dumps(dict(add=ids[0], review=ids[0], reviewFallbacks=[ids[1]]))
        )
        weekly = self.worker().weekly
        run_id = self.start_review(weekly)
        now = self.clock
        weekly.pause.clock = lambda: now
        calls = []

        def invoke(profile, task):
            nonlocal now
            if "fine" in task.schema["properties"]:
                self.assertEqual(profile.model, self.settings.model)
                return self.review(task)
            if "findings" in task.schema["properties"]:
                calls.append(profile.model)
                if len(calls) == 2:
                    raise AdapterError("quota", kind="usage_limit")
                if len(calls) == 3:
                    now += timedelta(hours=2)
            return self.inspect_pass(task)

        with (
            patch(
                "agent_gate.get_gate",
                return_value=Mock(status=Mock(return_value={"state": "ready"})),
            ),
            patch(
                "adapters.get_adapter",
                side_effect=lambda s: Mock(run=lambda t: invoke(s, t)),
            ),
        ):
            for _ in range(35):
                weekly.next_check = 0
                weekly.tick()
                active = self.state(weekly)
                if not active:
                    break
                self.assertEqual(active["run_id"], run_id)
                self.assertFalse(active.get("error"), active)
                if len(calls) == 2 and weekly.pause.routes()[0][1]:
                    weekly = self.worker().weekly
                    weekly.pause.clock = lambda: now
                    break
            for _ in range(35):
                weekly.next_check = 0
                weekly.tick()
                if not self.state(weekly):
                    break
            self.assertIsNone(self.state(weekly))
        self.assertEqual(calls, [self.settings.model] * 2 + ["reserve"] * 4)
        rows = audit.records(self.view)
        self.assertEqual(
            [r["model"] for r in rows if r.get("status") == "batch"],
            [self.settings.model, "reserve"],
        )
        self.assertEqual(sum(r["kind"] == "review" for r in rows), 2)
        self.assertEqual(sum(r["kind"] == "weekly-review-summary" for r in rows), 1)

    def test_old_failed_statement_retries_with_prior_batches_and_resumable_slices(self):
        from weekly_review_batch import save

        self.settings = replace(self.settings, timeout=15)
        ordinary = self.add()
        self.large_statement()
        worker = self.worker()
        weekly = worker.weekly
        run_id = self.start_review(weekly)
        adapter = Mock(run=Mock(side_effect=self.review))
        with patch("adapters.get_adapter", return_value=adapter):
            for _ in range(10):
                weekly.next_check = 0
                weekly.tick()
                if self.state(weekly).get("index") == 1:
                    break
            self.assertEqual(self.state(weekly)["index"], 1)
            # An existing v0.3.7 run: its plan and committed batches survive the
            # upgrade, but this single statement stopped after three deadlines.
            old = weekly.state()
            old["active"].update(
                error="The reviewer reached its deadline three times. Retry this batch.",
                consecutive_timeouts=3,
            )
            weekly.write(old)
            attempt = weekly.transaction(old["active"]).journal.with_name(
                "attempt.json"
            )
            attempt.parent.mkdir(exist_ok=True)
            save(attempt, dict(error="Old failed attempt", failures=3))
            worker.stop_event.set()
            worker = self.worker()
            weekly = worker.weekly
            weekly.action("retry", token_hex(16), run_id)
            visited = []

            def inspect(task):
                if "fine" in task.schema["properties"]:
                    return self.review(task)
                for row in task.lookups.call("review_pending", {})["items"]:
                    self.assertNotEqual(row["id"], ordinary)
                    visited.extend(
                        (c["arguments"]["evidence_id"], c["arguments"]["page"])
                        for c in row["required"]
                        if c["tool"] == "review_evidence"
                    )
                return self.inspect_pass(task)

            adapter.run.side_effect = inspect
            for _ in range(8):
                weekly.next_check = 0
                weekly.tick()
                progress = attempt.with_name("progress.json")
                if progress.exists() and read_json(progress).get("passes"):
                    break
            saved = read_json(progress)
            before = len(visited)
            adapter.run.side_effect = AdapterError("Fictional deadline", kind="timeout")
            for _ in range(3):
                weekly.next_check = 0
                weekly.tick()
            self.assertIn("error", self.state(weekly))
            self.assertEqual(read_json(progress), saved)
            worker.stop_event.set()
            worker = self.worker()
            weekly = worker.weekly
            weekly.action("retry", token_hex(16), run_id)
            adapter.run.side_effect = inspect
            for _ in range(20):
                weekly.next_check = 0
                weekly.tick()
                active = self.state(weekly)
                if active is None:
                    break
                self.assertNotIn("error", active)
            self.assertIsNone(self.state(weekly))
        completed = {
            (f["evidence"], f["page"])
            for part in saved["passes"]
            for f in part["findings"]
        }
        self.assertFalse(completed.intersection(visited[before:]))
        records = audit.records(self.view)
        self.assertEqual(sum(r["kind"] == "review" for r in records), 2)
        self.assertEqual(sum(r.get("status") == "batch" for r in records), 2)
        self.assertEqual(sum(r["kind"] == "weekly-review-summary" for r in records), 1)

    def test_existing_weekly_review_true_enables_monday_without_migration(self):
        manifest = self.ledger / "ledger.json"
        dump(manifest, {**read_json(manifest), "modules": {"weeklyReview": True}})
        reviewed, flagged, pending = [self.add() for _ in range(3)]
        for line, verdict in ((reviewed, "confirm"), (flagged, "propose removal")):
            row = audit.event(
                "review",
                line_id=line,
                verdict=verdict,
                note="Checked fictional record",
                reviewer="Offline",
            )
            with audit.audit_path(self.ledger, row).open("a") as stream:
                stream.write(json.dumps(row) + "\n")
        self.checkpoint("Legacy fictional settings and verdicts")
        before = {
            path: path.read_bytes()
            for path in [manifest, *self.ledger.glob("data/additions/*.jsonl")]
        }

        weekly = self.worker(today="2026-11-24").weekly
        status = weekly.status(0, 1)
        self.assertEqual(
            (status["enabled"], status["day"], status["enabled_on"]),
            (True, "Monday", None),
        )
        self.assertTrue(weekly.tick())
        run = self.state(weekly)
        self.assertEqual((run["trigger"], run["slot"]), ("scheduled", "2026-11-23"))
        self.assertTrue(weekly.tick())
        batches = read_json(weekly.plan_path(run))["batches"]
        self.assertEqual(
            [line for batch in batches for line in batch["lines"]], [pending]
        )
        self.assertEqual(
            [item["line"] for batch in batches for item in batch.get("carry", [])],
            [flagged],
        )
        self.assertEqual(
            {
                row["line_id"]: row["verdict"]
                for row in audit.records(self.view)
                if row["kind"] == "review"
            },
            {reviewed: "ok", flagged: "issue"},
        )
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_weekly_slot_clock_handles_missed_weeks(self):
        from weekly_review_service import due_slot

        modules = dict(
            weeklyReview=True,
            weeklyReviewDay="Wednesday",
            weeklyReviewEnabledOn="2026-11-12",
        )
        self.assertIsNone(due_slot(modules, "2026-11-17", None))
        self.assertEqual(due_slot(modules, "2026-11-18", None), "2026-11-16")
        self.assertEqual(due_slot(modules, "2026-12-01", None), "2026-11-23")
        self.assertIsNone(
            due_slot(
                {**modules, "weeklyReviewDay": "Monday"}, "2026-11-23", "2026-11-23"
            )
        )
        self.assertEqual(
            due_slot(dict(weeklyReview=True), "2026-11-23", None), "2026-11-23"
        )
        self.assertIsNone(due_slot(dict(weeklyReview=False), "2026-11-23", None))

        with self.client(worker=False) as client:
            weekly = client.app.state.worker.weekly
            weekly.today = lambda: "2026-11-24"
            configure = "/api/settings/weekly-review"
            config = dict(enabled=True, day="Wednesday", request_id="1" * 32)
            first = client.post(configure, json=config)
            self.assertEqual(first.status_code, 200, first.text)
            weekly.today = lambda: "2026-11-25"
            self.assertEqual(
                client.post(configure, json=config).json()["commit_id"],
                first.json()["commit_id"],
            )
            self.assertEqual(
                client.post(configure, json={**config, "day": "Friday"}).status_code,
                409,
            )
            self.assertEqual(
                client.post(configure, json={**config, "day": "Funday"}).status_code,
                422,
            )
            url = "/api/review/weekly"
            status = client.get(url).json()
            self.assertEqual(
                (status["enabled"], status["day"], status["enabled_on"]),
                (True, "Wednesday", "2026-11-24"),
            )
            first = client.post(url, json=dict(action="start", request_id="2" * 32))
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(
                client.post(url, json=dict(action="start", request_id="3" * 32)).json(),
                first.json(),
            )
            while weekly.tick():
                # Explicitly partial close before attempting reviewed work.
                if self.state(weekly) and self.state(weekly)["slot"]:
                    break
            run = self.state(weekly)
            self.assertEqual(run["slot"], "2026-11-23")
            body = dict(
                action="close-partial", request_id="4" * 32, run_id=run["run_id"]
            )
            self.assertEqual(client.post(url, json=body).status_code, 200)
            weekly.tick()
            history = client.get(url + "?limit=1").json()["history"]
            self.assertEqual(
                (history[0]["status"], history[0]["checked"]), ("partial", 0)
            )
            self.assertEqual(client.post(url, json=body).json(), first.json())
            self.assertFalse(weekly.tick())
            disabled = client.post(
                configure,
                json=dict(enabled=False, day="Wednesday", request_id="5" * 32),
            )
            self.assertEqual(disabled.status_code, 200, disabled.text)
            status = client.get(url).json()
            self.assertEqual(
                (status["enabled"], status["day"], status["enabled_on"]),
                (False, "Wednesday", None),
            )

    def test_review_call_yields_after_deadline(self):
        lines = [self.add() for _ in range(2)]
        self.checkpoint("Two fictional audit lines")
        worker = self.worker()
        first, release, foreground, prepared, publish = (Event() for _ in range(5))
        calls = []

        def invoke(task):
            calls.append(task)
            if len(calls) == 1:
                first.set()
                if release.wait(20):
                    replace(task, deadline=0).remaining()
                raise AssertionError("Timed call was never released")
            self.assertTrue(foreground.is_set())
            if len(calls) == 2:
                self.assertEqual(
                    self.state(worker.weekly)["batches"],
                    [dict(lines=[line], rules={}) for line in lines],
                )
                self.assertEqual(worker.weekly.status(0, 20)["active"]["checked"], 0)
                prepared.set()
                self.assertTrue(publish.wait(20))
            return self.review(task)

        observed = []

        def enqueue(signal):
            def work():
                observed.append(
                    len(
                        [
                            row
                            for row in audit.records(self.view)
                            if row["kind"] == "review"
                        ]
                    )
                )
                signal.set()

            job = Thread(target=worker.call, args=(work,), daemon=True)
            job.start()
            # An owner's call finishes while the reviewer is still thinking.
            self.assertTrue(signal.wait(20))
            return job

        with patch("adapters.get_adapter", return_value=Mock(run=invoke)):
            run_id = self.start_review(worker.weekly)
            worker.start()
            try:
                self.assertTrue(first.wait(20))
                self.assertEqual(worker.weekly.status(0, 20)["active"]["checked"], 0)
                job = enqueue(foreground)
                release.set()
                self.assertTrue(prepared.wait(20))
                saved = enqueue(Event())
                publish.set()
                self.wait_for(lambda: self.state(worker.weekly) is None)
                job.join(2)
                saved.join(2)
            finally:
                release.set()
                publish.set()
                worker.close()
        self.assertEqual(observed, [0, 0])
        self.assertEqual(len(calls), 4)
        self.assertEqual(
            [
                row["line_id"]
                for row in audit.records(self.view)
                if row["kind"] == "review"
            ],
            lines,
        )
        finish = worker.weekly.status(0, 20)["history"][0]
        self.assertEqual(
            (finish["run_id"], finish["status"], finish["checked"]),
            (run_id, "partial", 2),
        )
        self.assertTrue(finish["history_errors"])

    def test_review_starts_after_the_idle_agent_lane_held_the_slot(self):
        self.add()
        self.checkpoint("One fictional audit line")
        worker = self.worker()
        started, sleeping = Event(), Event()
        idle_delay = worker.idle_delay

        def asleep(next_maintenance):
            sleeping.set()
            return idle_delay(next_maintenance)

        def invoke(task):
            started.set()
            return self.review(task)

        worker.idle_delay = asleep
        with patch("adapters.get_adapter", return_value=Mock(run=invoke)):
            self.start_review(worker.weekly)
            worker.agent_slot.acquire()
            try:
                try:
                    worker.start()
                    self.assertTrue(sleeping.wait(20))
                finally:
                    worker.agent_slot.release()
                # The lane can start the due review while the line is idle.
                self.assertTrue(started.wait(10))
                self.wait_for(lambda: self.state(worker.weekly) is None)
            finally:
                worker.close()

    def test_weekly_batch_and_report_yield_to_human_actions_and_queued_add(self):
        from adapters import get_adapter
        from agent import run as run_add

        corrected = entry(
            "0000000000000001",
            "2026-10-21",
            "Fictional purchase",
            [posting("Expenses:Food", "12.50"), posting("Assets:Cash", "-12.50")],
        )
        dump(self.ledger / "data/expenses/2026.json", [corrected])
        self.add()
        self.checkpoint("Fictional weekly backlog")
        self.set_answers(ready(new=False))
        batch, report, release_batch, release_report = (Event() for _ in range(4))
        batch_answered = Event()
        calls = []

        def invoke(task):
            fields = task.schema["properties"]
            stage, entered, release = (
                ("report", report, release_report)
                if "fine" in fields
                else ("batch", batch, release_batch)
            )
            calls.append(stage)
            if not entered.is_set():
                entered.set()
                self.assertTrue(release.wait(120))
            result = self.review(task)
            if stage == "batch":
                batch_answered.set()
            return result

        def add(*args, **kwargs):
            self.assertTrue(batch_answered.is_set())
            calls.append("add")
            return run_add(*args, **kwargs)

        def adapter(settings):
            return (
                Mock(run=invoke) if settings.role == "review" else get_adapter(settings)
            )

        with (
            self.client(timeout=180) as client,
            ThreadPoolExecutor(1) as pool,
            patch("adapters.get_adapter", side_effect=adapter),
            patch("agent.run", side_effect=add),
        ):
            weekly = client.app.state.worker.weekly
            weekly.gate = Mock()
            finish, observe = self.finish_event(weekly)
            url = "/api/review/weekly"

            def post(path, body, code=200):
                response = pool.submit(client.post, path, json=body).result(timeout=30)
                self.assertEqual(response.status_code, code, response.text)
                return response.json()

            with observe:
                try:
                    run_id = post(url, dict(action="start", request_id=token_hex(16)))[
                        "run_id"
                    ]
                    self.assertTrue(batch.wait(60))
                    entry_url = f"/api/entries/{corrected['id']}"
                    opened = post(entry_url + "/correction-form", {})
                    proposal = opened["hand_form"]
                    proposal["entry"]["description"] = "Checked fictional purchase"
                    post(
                        entry_url + "/corrections/" + token_hex(16),
                        dict(
                            version=opened["correction"]["version"],
                            proposal=proposal,
                            sources=[],
                            approved_accounts=[],
                        ),
                    )
                    start = dict(action="start", request_id=token_hex(16))
                    retry = dict(
                        action="retry", run_id=run_id, request_id=token_hex(16)
                    )
                    for body in (start, retry):
                        self.assertEqual(post(url, body), {"run_id": run_id})
                    post(
                        url,
                        {
                            **retry,
                            "action": "retry-summary",
                            "request_id": token_hex(16),
                        },
                        409,
                    )
                    added = self.create(client)
                    self.save(client, added)
                    self.assertEqual(calls, ["batch"])
                    release_batch.set()
                    self.assertTrue(report.wait(90))
                    self.assertEqual(calls[:2], ["batch", "add"])
                    summary = dict(
                        action="retry-summary", run_id=run_id, request_id=token_hex(16)
                    )
                    self.assertEqual(post(url, summary), {"run_id": run_id})
                finally:
                    release_batch.set()
                    release_report.set()
                self.assertTrue(finish.wait(90))
                for body in (start, retry, summary):
                    self.assertEqual(post(url, body), {"run_id": run_id})
                self.wait(client, added, "added")
        rows = [r for r in audit.records(self.view) if r.get("run_id") == run_id]
        self.assertEqual(sum(r.get("status") == "batch" for r in rows), 1)
        self.assertEqual(sum(r["kind"] == "weekly-review-summary" for r in rows), 1)
        self.assertEqual(
            sum(r.get("status") in ("completed", "partial") for r in rows), 1
        )

    @skipUnless(FORMAT3, "format 2 reads each revision from jj history")
    def test_saves_landing_as_a_step_opens_the_ledger_do_not_stop_the_review(self):
        import inspect
        import format3_store

        self.add()
        self.checkpoint("Fictional review beside saves")
        opened, moved = format3_store.pinned_export, set()

        def replaced_once(root, requested=None, **options):
            # The first open from each place finds that a save replaced its revision.
            places = tuple(frame.function for frame in inspect.stack(0)[1:3])
            if requested and places not in moved:
                moved.add(places)
                raise format3_store.RevisionMoved("revision_unavailable")
            return opened(root, requested, **options)

        adapter = Mock(run=Mock(side_effect=self.review))
        with (
            self.client(worker=False) as client,
            patch("adapters.get_adapter", return_value=adapter),
            patch("format3_store.pinned_export", replaced_once),
        ):
            weekly = client.app.state.worker.weekly
            weekly.gate = Mock()
            self.start_review(weekly)
            for _ in range(40):
                weekly.next_check = 0
                weekly.tick()
                if not (run := self.state(weekly)):
                    break
                self.assertNotIn("error", run)
            self.assertIsNone(self.state(weekly))
            self.assertEqual(weekly.status(0, 20)["history"][0]["status"], "completed")
        for place in ("_published", "freeze_run", "_run_batch", "issue_grant"):
            self.assertTrue(any(place in names for names in moved), place)
        self.assertEqual(adapter.run.call_count, 2)  # One batch and one report.

    def test_close_and_schedule_save_during_batch_stop_further_batches(self):
        for _ in range(4):
            self.add()
        self.checkpoint("Two fictional batches")
        entered, release = Event(), Event()

        def invoke(task):
            entered.set()
            self.assertTrue(release.wait(120))
            return self.review(task)

        adapter = Mock(run=Mock(side_effect=invoke))
        with (
            self.client(timeout=180) as client,
            ThreadPoolExecutor(1) as pool,
            patch("adapters.get_adapter", return_value=adapter),
        ):
            weekly = client.app.state.worker.weekly
            weekly.gate = Mock()
            finish, observe = self.finish_event(weekly)
            with observe:
                try:
                    run_id = self.start_review(weekly)
                    client.app.state.worker.wake.set()
                    self.assertTrue(entered.wait(60))
                    self.assertEqual(len(weekly.state()["active"]["batches"]), 2)
                    schedule = pool.submit(
                        client.post,
                        "/api/settings/weekly-review",
                        json=dict(
                            enabled=False, day="Tuesday", request_id=token_hex(16)
                        ),
                    ).result(timeout=30)
                    self.assertEqual(schedule.status_code, 200, schedule.text)
                    body = dict(
                        action="close-partial", run_id=run_id, request_id=token_hex(16)
                    )
                    closed = pool.submit(
                        client.post, "/api/review/weekly", json=body
                    ).result(timeout=30)
                    self.assertEqual(closed.status_code, 200, closed.text)
                finally:
                    release.set()
                self.assertTrue(finish.wait(90))
                self.assertEqual(
                    client.post("/api/review/weekly", json=body).json(), closed.json()
                )
                self.assertEqual(
                    weekly.status(0, 20)["history"][0]["status"], "partial"
                )
        adapter.run.assert_called_once()

    @format2_only("format2-transaction")
    def test_weekly_recovery_leaves_the_lanes_active_audit_save_alone(self):
        self.add()
        self.checkpoint("Fictional audit save")
        entered, release, inspected = Event(), Event(), Event()
        verified_commit = Transaction.verified_commit

        def hold_commit(tx, *args, **kwargs):
            if tx.journal.parent.name == "1" and "weekly-review" in tx.journal.parts:
                entered.set()
                self.assertTrue(release.wait(120))
            return verified_commit(tx, *args, **kwargs)

        with (
            self.client() as client,
            patch("adapters.get_adapter", return_value=Mock(run=self.review)),
            patch.object(Transaction, "verified_commit", hold_commit),
        ):
            worker = client.app.state.worker
            weekly = worker.weekly
            weekly.gate = Mock()
            finish, observe = self.finish_event(weekly)
            recover = weekly.recover

            def inspect():
                result = recover()
                if not result and entered.is_set():
                    inspected.set()
                return result

            with observe, patch.object(weekly, "recover", side_effect=inspect):
                try:
                    run_id = self.start_review(weekly)
                    worker.wake.set()
                    self.assertTrue(entered.wait(60))
                    journal = weekly.transaction(weekly.state()["active"]).journal
                    before = journal.read_bytes()
                    worker.wake.set()
                    self.assertTrue(inspected.wait(30))
                    self.assertEqual(journal.read_bytes(), before)
                finally:
                    release.set()
                self.assertTrue(finish.wait(90))
                self.assertFalse(journal.exists())
        self.assertEqual(
            sum(
                r.get("run_id") == run_id and r.get("status") == "batch"
                for r in audit.records(self.view)
            ),
            1,
        )

    def test_expired_pause_rechecks_once_and_keeps_the_new_probe_reset(self):
        from agent_gate import AgentGate
        from agent_pause import AgentPause

        current = self.clock
        worker = self.worker()
        weekly = worker.weekly
        weekly.pause.clock = lambda: current
        weekly.pause.fail("usage_limit")
        current += timedelta(hours=1)
        reset = current + timedelta(days=1)
        gate = AgentGate(self.settings.for_role("review"))
        self.addCleanup(gate.close)
        weekly.gate = gate
        limited = AdapterError(
            "private diagnostic", kind="usage_limit", reset_at=reset.isoformat()
        )
        with patch.object(gate, "_check", side_effect=limited) as probe:
            self.assertFalse(weekly.can_call())
            pause = weekly.pause.status()
            self.assertEqual(pause["attempt"], 2)
            self.assertEqual(pause["resumes_at"], reset.isoformat())
            self.assertNotIn(
                "private diagnostic", str((gate.status(), weekly.waiting, pause))
            )
            self.assertIsNone(worker.pause.status())
            weekly.pause = AgentPause(
                self.ledger, clock=lambda: current, settings=gate.settings
            )
            current = reset - timedelta(seconds=1)
            self.assertFalse(weekly.can_call())
            probe.assert_called_once()
            current = reset
            limited.reset_at = None
            self.assertFalse(weekly.can_call())
            self.assertEqual(probe.call_count, 2)
            self.assertEqual(
                weekly.pause.status()["resumes_at"],
                (reset + timedelta(hours=1)).isoformat(),
            )
            current += timedelta(hours=1)
            probe.side_effect = None
            self.assertFalse(weekly.can_call())
            self.assertTrue(weekly.can_call())
            self.assertEqual(probe.call_count, 3)

    def test_review_restarts_and_role_pauses_are_independent(self):
        self.add()
        path = self.ledger / "ledger.json"
        dump(path, {**read_json(path), "modules": {"weeklyReview": True}})
        self.checkpoint("Fictional pending review")
        worker = self.worker()
        tick = 100
        current = self.clock
        worker.clock = lambda: tick
        worker.review_pause.clock = worker.pause.clock = lambda: current
        worker.pause.fail("usage_limit")
        run_id = self.start_review(worker.weekly)
        worker.weekly.gate.require_ready.side_effect = ValueError(
            "Reviewer needs to sign in"
        )
        adapter = Mock(
            run=Mock(
                side_effect=[
                    AdapterError("Offline fake usage limit", kind="usage_limit"),
                    *[AdapterError("Fake timeout", kind="timeout") for _ in range(3)],
                    self.review,
                ]
            )
        )
        with patch("adapters.get_adapter", return_value=adapter):
            while worker.weekly.tick():
                pass
            self.assertEqual(
                worker.weekly.status(0, 20)["active"]["reason"],
                "Reviewer needs to sign in",
            )
            adapter.run.assert_not_called()
            tick += 30
            worker.weekly.gate.status.return_value = {
                "state": "paused",
                "reason": "Retry readiness",
            }
            worker.weekly.gate.require_ready.side_effect = None
            worker.weekly.tick()
            worker.weekly.gate.require_ready.assert_called_with(
                force=True, cancel=worker.stop_event
            )
            worker.weekly.tick()
            self.assertEqual(worker.review_pause.status()["kind"], "usage_limit")
            self.assertEqual(worker.pause.status()["attempt"], 1)

            worker = self.worker()
            worker.clock = lambda: tick
            worker.review_pause.clock = worker.pause.clock = lambda: current
            self.assertEqual(self.state(worker.weekly)["run_id"], run_id)
            self.assertEqual(self.state(worker.weekly)["slot"], "2026-11-23")
            self.assertFalse(worker.weekly.tick())
            current += timedelta(minutes=16)
            tick += 30
            worker.weekly.tick()
            for _ in range(3):
                worker.weekly.tick()
            self.assertIn("deadline", self.state(worker.weekly)["error"])
            worker.weekly.action("retry", "b" * 32, run_id)
            adapter.run.side_effect = self.review
            worker.weekly.tick()
            with ledger_lock(self.ledger):
                self.assertFalse(worker.weekly.tick())
                self.assertEqual(worker.weekly.status(0, 20)["active"]["checked"], 0)
            calls = adapter.run.call_count
            dirty = self.ledger / "uncommitted-fixture"
            dirty.write_text("Fictional pending edit")
            tick += 30
            self.assertFalse(worker.weekly.tick())
            self.assertEqual(worker.weekly.status(0, 20)["active"]["checked"], 0)
            dirty.unlink()
            tick += 30
            while worker.weekly.tick():
                pass
            self.assertEqual(adapter.run.call_count, calls + 1)
            self.assertEqual(worker.weekly.status(0, 20)["history"][0]["checked"], 1)
            self.assertIsNone(worker.review_pause.status())
            self.assertEqual(worker.pause.status()["kind"], "usage_limit")

    def test_empty_finish_and_history_diagnostics(self):
        path = self.ledger / "ledger.json"
        manifest = read_json(path)
        dump(
            path,
            {
                **manifest,
                "auditStart": {"after": None},
                "modules": {"weeklyReview": True},
            },
        )
        self.checkpoint("Fictional schedule")
        worker = self.worker()
        self.assertTrue(worker.weekly.tick())  # Reserve the slot.
        self.assertTrue(worker.weekly.tick())  # Freeze.
        self.assertTrue(worker.weekly.tick())  # Read the empty plan.
        dirty = self.ledger / "uncommitted-fixture"
        dirty.write_text("Fictional pending edit")
        self.assertFalse(worker.weekly.tick())
        self.assertIsNone(self.state(worker.weekly).get("error"))
        dirty.unlink()
        worker.weekly.next_check = 0
        while worker.weekly.tick():
            pass
        status = worker.weekly.status(0, 20)
        self.assertIsNone(status["active"])
        self.assertEqual(
            (status["history"][0]["status"], status["history"][0]["slot"]),
            ("empty", "2026-11-23"),
        )
        worker.weekly.gate.require_ready.assert_not_called()

    def test_web_switch_keeps_the_run_and_resumes_after_a_quota_stop(self):
        from settings import parse_profile, profile_ids

        profiles = tuple(
            tuple(parse_profile(dict(model=m)).items())
            for m in (self.settings.model, "replacement")
        )
        self.settings = replace(self.settings, available_profiles=profiles)
        lines = [self.add() for _ in range(4)]
        self.checkpoint("Fictional backlog")
        weekly = self.worker().weekly
        run = self.start_review(weekly)
        calls = []

        def invoke(s, task):
            calls.append(s.model)
            if len(calls) == 2:
                raise AdapterError("quota", kind="usage_limit")
            return self.review(task)

        with (
            patch(
                "agent_gate.get_gate",
                return_value=Mock(status=Mock(return_value={"state": "ready"})),
            ),
            patch(
                "adapters.get_adapter",
                side_effect=lambda s: Mock(run=lambda task: invoke(s, task)),
            ),
        ):
            for _ in range(20):
                weekly.next_check = 0
                weekly.tick()
                if weekly.pause.blocked():
                    break
            self.assertTrue(weekly.pause.blocked())
            self.assertEqual(self.state(weekly)["index"], 1)
            ids = profile_ids(profiles)
            (self.ledger / "drafts/agent-selection.json").write_text(
                json.dumps(dict(add=ids[0], review=ids[1], reviewFallbacks=[ids[0]]))
            )
            for _ in range(20):
                weekly.next_check = 0
                weekly.tick()
                if not self.state(weekly):
                    break
            self.assertIsNone(self.state(weekly))
        self.assertEqual(calls, [self.settings.model] * 2 + ["replacement"] * 2)
        records = audit.records(self.view)
        self.assertEqual(
            [r["line_id"] for r in records if r["kind"] == "review"], lines
        )
        self.assertEqual(
            [(r["run_id"], r["model"]) for r in records if r.get("status") == "batch"],
            [(run, self.settings.model), (run, "replacement")],
        )
        self.assertEqual(sum(r["kind"] == "weekly-review-summary" for r in records), 1)

    def test_new_reviewer_retries_only_outstanding_frozen_work(self):
        lines = [self.add() for _ in range(4)]
        self.checkpoint("Fictional backlog")
        worker = self.worker()
        with patch("adapters.get_adapter", return_value=Mock(run=self.review)):
            old_id = self.start_review(worker.weekly)
            while worker.weekly.tick():
                pass
            self.assertTrue(worker.weekly.tick())  # Prepare the first batch.
            self.assertTrue(worker.weekly.tick())  # Commit it.
            later = self.add()
            self.checkpoint("A later fictional arrival")
            self.settings = replace(
                self.settings, review_profile=(("model", "offline-reviewer"),)
            )
            worker = self.worker()
            while worker.weekly.tick():
                pass
            old = worker.weekly.status(0, 20)["history"][0]
            self.assertEqual(
                (old["run_id"], old["status"], old["checked"]), (old_id, "partial", 3)
            )
            new_id = worker.weekly.action("retry", "c" * 32, old_id)["run_id"]
            while worker.weekly.tick():
                pass
            while worker.weekly.tick():
                pass
        history = worker.weekly.status(0, 20)["history"]
        self.assertEqual(
            (history[0]["run_id"], history[0]["model"], history[0]["checked"]),
            (new_id, "offline-reviewer", 1),
        )
        records = audit.records(self.view)
        self.assertEqual(
            [row["line_id"] for row in records if row["kind"] == "review"], lines
        )
        self.assertEqual([row["id"] for row in audit.unreviewed(records)], [later])
