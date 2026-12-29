"""Worker deadlines and check completion use controlled clocks/events, not sleeps."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import secrets
import threading
from unittest.mock import patch

from fastapi.testclient import TestClient
from support import Fixture, ready
from agent_gate import get_gate
from drafts import Drafts
import worker as worker_module
from worker import Worker
from statements import Statements
from app import create_app


class WorkerWakeTests(Fixture):
    def test_earlier_adds_only_share_recent_submitted_question_summaries(self):
        drafts = Drafts(self.ledger)
        at = datetime.now(timezone.utc)
        current = drafts.create("Current")
        current.update(saved_at=at.isoformat(), state="working")

        def waiting(minutes, **changes):
            draft = drafts.create("Private typed details")
            draft.update(
                saved_at=(at - timedelta(minutes=minutes)).isoformat(),
                state="question",
                runs=[dict(outcome="question")],
                description=f"Submission {minutes}",
                unsent_answer="Unsent reply",
            )
            draft.update(changes)
            drafts.put(draft)
            return draft

        for changes in (
            dict(state="editing"),
            dict(state="added"),
            dict(state="failed"),
            dict(trashed_at=at.isoformat()),
            dict(discard_requested=True),
            dict(correction=True),
            dict(ledger_fix=True),
            dict(bill_request=True),
            dict(usual_payment=True),
            dict(finished_by="owner"),
            dict(runs=[]),
        ):
            waiting(1, **changes)
        waiting(-1)
        waiting(1441)
        self.assertEqual(worker_module.earlier_adds(drafts, current), [])
        for minutes in range(2, 8):
            waiting(minutes)
        newest = waiting(1, description="x" * 500)
        hints = worker_module.earlier_adds(drafts, current)
        self.assertEqual(
            hints[0], dict(submitted=newest["client_time"][:10], summary="x" * 160)
        )
        self.assertEqual(
            [hint["summary"] for hint in hints[1:]],
            [f"Submission {n}" for n in range(2, 6)],
        )

    def test_pause_and_claim_expiry_resume_queued_work_when_the_deadline_fires(self):
        for kind, expected in [("pause", 5), ("claim", 3), ("claim-at-inspection", 0)]:
            with self.subTest(kind=kind), self.client(worker=False) as client:
                answer = ready(new=False)
                answer["attachment-names"] = []
                self.set_answers(answer)
                worker, drafts = client.app.state.worker, client.app.state.drafts
                worker.sqlite_ready = threading.Event()  # As `start` does.
                wall, monotonic = [datetime.now(timezone.utc)], [100]
                worker.pause.clock = drafts.clock = lambda: wall[0]
                clock_reads = []

                def clock():
                    clock_reads.append(1)
                    if kind == "claim-at-inspection" and len(clock_reads) == 3:
                        wall[0] += timedelta(seconds=3)
                        monotonic[0] += 3
                    return monotonic[0]

                worker.clock = clock
                worker.daily_refresh.next_check = float("inf")
                identity = self.create(client, upload=False)
                self.save(client, identity)
                if kind == "pause":
                    worker.pause.fail("transient")
                else:
                    draft = drafts.get(identity)
                    drafts.claim(draft)
                    draft["claim"]["expires_at"] = (
                        wall[0] + timedelta(seconds=3)
                    ).isoformat()
                    drafts.put(draft)
                fired = []
                case = self

                class Event:
                    def set(self):
                        pass

                    def clear(self):
                        pass

                    def wait(self, delay):
                        if drafts.get(identity)["state"] == "added":
                            worker.stop_event.set()
                            return
                        case.assertEqual(delay, expected)
                        fired.append(delay)
                        wall[0] += timedelta(seconds=delay)
                        monotonic[0] += delay

                worker.wake = Event()
                worker.loop()
                self.assertEqual(fired, [expected])
                self.assertEqual(drafts.get(identity)["state"], "added")

    def test_editing_proposal_is_ignored_while_an_agent_holds_the_barrier(self):
        drafts = Drafts(self.ledger)
        draft = drafts.create("Editing a fictional purchase")
        draft["proposal"] = ready(new=False)
        drafts.put(draft)
        worker = Worker(self.settings, drafts)
        worker.clock = lambda: 100
        worker.agent_thread = threading.Thread()
        worker.barrier = ("", "")

        self.assertEqual(worker.idle_delay(130), 30)

    def test_finished_pause_recheck_wakes_the_worker(self):
        wall = [datetime.now(timezone.utc)]
        worker = self.app_worker(Drafts(self.ledger))
        worker.pause.clock = lambda: wall[0]
        worker.pause.fail("auth")
        wall[0] += timedelta(seconds=30)
        entered, release = threading.Event(), threading.Event()

        class Gate:
            def require_ready(self, **kwargs):
                entered.set()
                if not release.wait(10):
                    raise RuntimeError("pause check was not released")

        worker.pause.tick(Gate())
        self.assertTrue(entered.wait(10))
        release.set()
        worker.pause.check_thread.join(10)
        self.assertFalse(worker.pause.check_thread.is_alive())
        self.assertTrue(
            worker.wake.is_set(), "The completed pause check left work asleep"
        )

    def test_idle_wait_uses_every_unsignalled_deadline(self):
        wall = datetime.now(timezone.utc)

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return wall.astimezone(tz) if tz else wall.replace(tzinfo=None)

        for name, pause, claims, waiting, expected in [
            ("maintenance", False, [], None, 30),
            ("pause", True, [], None, 5),
            ("claim", False, [9, 3], None, 3),
            (
                "check-wait",
                False,
                [],
                "Waiting for the ledger check of the latest save.",
                0.5,
            ),
            (
                "writer-wait",
                False,
                [],
                "Waiting for other ledger changes to finish.",
                0.5,
            ),
            ("agent-statement", True, [], "agent", 5),
            ("minimum", True, [2], "Waiting for other ledger changes to finish.", 0.5),
        ]:
            with self.subTest(deadline=name):
                root = self.base / name
                root.mkdir()
                settings = replace(self.settings, ledger=root)
                drafts = Drafts(root, clock=lambda: wall)
                worker = Worker(settings, drafts)
                worker.clock = lambda: 100
                worker.pause.clock = lambda: wall
                worker.daily_refresh.next_check = float("inf")
                if pause:
                    worker.pause.fail("transient")
                for seconds in claims:
                    draft = drafts.create("Claimed fictional words")
                    draft.update(
                        state="queued",
                        queued_at=wall.isoformat(),
                        claim={
                            "token": "fixture",
                            "expires_at": (
                                wall + timedelta(seconds=seconds)
                            ).isoformat(),
                        },
                    )
                    drafts.put(draft)
                if waiting:
                    worker.statements = Statements(settings)
                    worker.statements.agent_pause = worker.pause
                    worker.statements.put(
                        dict(
                            id=secrets.token_hex(16),
                            state="agent_waiting" if waiting == "agent" else "applying",
                            waiting=None if waiting == "agent" else waiting,
                            queued_at=wall.isoformat(),
                            created_at=wall.isoformat(),
                            last_check=wall.timestamp(),
                        )
                    )
                delays = []

                class Event:
                    def set(self):
                        pass

                    def clear(self):
                        pass

                    def wait(self, delay):
                        delays.append(delay)
                        worker.stop_event.set()

                worker.wake = Event()
                with patch("statements.datetime", Clock):
                    worker.loop()
                self.assertEqual(delays, [expected])

    def test_check_completion_wakes_the_worker_on_success_and_failure(self):
        for failure in (False, True):
            with self.subTest(failure=failure):
                app = create_app(
                    replace(self.settings, ledger_check=True), start_worker=False
                )
                check = app.state.ledger_check
                check.hledger = "/bin/false"
                entered, release = threading.Event(), threading.Event()

                def held(root, commit, base):
                    entered.set()
                    if not release.wait(20):
                        raise RuntimeError("check was not released")
                    if failure:
                        raise RuntimeError("injected check failure")
                    return dict(ok=True, seconds=0)

                check.runner = held
                with TestClient(app):
                    try:
                        self.assertTrue(entered.wait(10))
                        app.state.worker.wake.clear()
                    finally:
                        release.set()
                    self.assertTrue(check.wait_idle(10))
                    self.assertTrue(
                        app.state.worker.wake.is_set(),
                        "An ended check did not notify the worker",
                    )


class AgentLaneTests(Fixture):
    """Human operations and ready commits never wait for an agent's model run."""

    def entry(self, description, status="confirmed"):
        import agent
        from store import entries

        drafts = Drafts(self.ledger)
        draft = drafts.create(description)
        draft.update(saved_at=agent.now(), state="working")
        answer = ready(new=False)
        answer["attachment-names"] = []
        answer["entry"].update(description=description, status=status)
        result = self.save_add(drafts, draft, answer)
        drafts.completed(draft, result)
        return next(e for e in entries(self.load()) if e["id"] == result["entry_id"])

    def prompt(self, pool, call, *args, **kwargs):
        # A guard, not a timing: before the agent lane these waited for the held agent.
        return pool.submit(call, *args, **kwargs).result(timeout=30)

    def test_human_actions_answer_and_commit_while_an_agent_runs(self):
        from concurrent.futures import ThreadPoolExecutor
        from review import snapshot
        from store import entries, load

        corrected, deleted = self.entry("Willow lunch"), self.entry("Alder tea")
        reviewed = self.entry("Maple soup", status="pending")
        self.set_answers(ready(new=False))
        with (
            self.held_agent() as (started, release, runs),
            self.client() as client,
            ThreadPoolExecutor(1) as pool,
        ):
            first = self.create(client)
            self.save(client, first)
            self.assertTrue(started.wait(60), "the first agent never started")
            third = self.create(client, "Fictional words to discard", upload=False)
            self.save(client, third)
            try:
                url = "/api/entries/" + corrected["id"]
                opened = client.post(url + "/correction-form").json()
                proposal = opened["hand_form"]
                proposal["entry"]["description"] = "Willow checked lunch"
                retention = client.get(f"/api/entries/{deleted['id']}/retention")
                versions = snapshot(self.view)["entries"]
                for path, body in [
                    (
                        url + "/corrections/" + secrets.token_hex(16),
                        dict(
                            version=opened["correction"]["version"],
                            proposal=proposal,
                            sources=[],
                            approved_accounts=[],
                        ),
                    ),
                    (
                        "/api/retention/operations/" + secrets.token_hex(16),
                        dict(
                            action="delete",
                            entry_id=deleted["id"],
                            version=retention.json()["version"],
                        ),
                    ),
                    (
                        "/api/retention/operations/" + secrets.token_hex(16),
                        dict(action="queue-discard", item_id=third),
                    ),
                    (
                        "/api/review/actions",
                        dict(
                            action="keep-pending",
                            request_id=secrets.token_hex(16),
                            entry_id=reviewed["id"],
                            entry_ids=[reviewed["id"]],
                            versions={
                                reviewed["id"]: versions[reviewed["id"]]["version"]
                            },
                        ),
                    ),
                ]:
                    with self.subTest(path=path):
                        response = self.prompt(pool, client.post, path, json=body)
                        self.assertEqual(response.status_code, 200, response.text)
                # Its own Discard stays refused in plain words until the run ends.
                refused = self.prompt(pool, client.delete, "/api/drafts/" + first)
                self.assertEqual(refused.status_code, 409, refused.text)
                self.assertIn("agent is already working", refused.text)
                self.assertEqual(client.app.state.drafts.get(first)["state"], "working")
            finally:
                release.set()
            added = self.wait(client, first, "added")
        rows = {e["id"]: e for e in entries(load(self.view))}
        self.assertEqual(rows[corrected["id"]]["description"], "Willow checked lunch")
        self.assertNotIn(deleted["id"], rows)
        self.assertIn(added["result"]["entry_id"], rows)
        # The agent's result committed after the human changes, on their version.
        self.assertTrue(self.last_change().startswith("Add "), self.last_change())
        self.assertEqual(runs, [first])

    def test_a_due_weekly_review_does_not_spin_the_line_while_an_agent_runs(self):
        self.set_answers(ready(new=False))
        with self.held_agent() as (started, release, _), self.client() as client:
            worker = client.app.state.worker
            first = self.create(client)
            self.save(client, first)
            self.assertTrue(started.wait(60), "the first agent never started")
            passes, timeouts, idle = [], [], threading.Event()
            next_work, wait = worker.next_work, worker.wake.wait

            def counted(lane):
                passes.append(lane)
                return next_work(lane)

            def waited(timeout=None):
                if threading.current_thread() is worker.thread:
                    timeouts.append(timeout)
                    idle.set()
                return wait(timeout)

            try:
                with (
                    patch.object(worker, "next_work", side_effect=counted),
                    patch.object(worker.wake, "wait", side_effect=waited),
                ):
                    worker.weekly.next_check = 0  # Due, but the lane holds the slot.
                    worker.wake.set()
                    for _ in range(3):
                        worker.call(lambda: None, "test")
                    self.assertTrue(idle.wait(30), "the line never went idle")
                    line = passes.count("line")
            finally:
                release.set()
            self.wait(client, first, "added")
        # A few passes per wake, not a loop waiting zero seconds.
        self.assertLessEqual(line, 12, passes)
        self.assertNotIn(0, timeouts)

    def test_an_unexpected_lane_error_fails_that_draft_and_the_lane_continues(self):
        self.set_answers(ready(new=False))
        with self.client() as client:
            worker = client.app.state.worker
            first, second = self.create(client), self.create(client, "dinner")
            process, outcome, raised = worker.process, worker_module.queue_outcome, []

            def broken(draft):
                if draft["id"] == first:
                    raise RuntimeError("fictional fault")
                return process(draft)

            def outcome_once(*args):
                if not raised:
                    raised.append(args)
                    raise RuntimeError("fictional audit fault")
                return outcome(*args)

            with (
                self.assertLogs(level="ERROR") as logs,
                patch.object(worker, "process", side_effect=broken),
                patch("worker.queue_outcome", side_effect=outcome_once),
            ):
                self.save(client, first)
                self.save(client, second)
                failed = self.wait(client, first, "failed")
                self.wait(client, second, "added")
            self.assertTrue(worker.agent_thread.is_alive())
        self.assertIn("Retry", failed["error"])
        self.assertTrue(raised)
        self.assertIn("Agent lane item failed", "\n".join(logs.output))

    def test_a_result_made_stale_during_its_run_is_held_with_its_reason(self):
        from concurrent.futures import ThreadPoolExecutor
        from store import entries, load

        answer = ready(new=False)
        answer["new-accounts"] = ["Assets:Bank:Rowan"]
        answer["entry"]["postings"][1]["account"] = "Assets:Bank:Rowan"
        self.set_answers(answer)
        before = entries(self.load())
        with (
            self.held_agent() as (started, release, runs),
            self.client() as client,
            ThreadPoolExecutor(1) as pool,
        ):
            first = self.create(client)
            self.save(client, first)
            self.assertTrue(started.wait(60), "the first agent never started")
            try:
                # The owner declares the agent's new account in another currency.
                created = self.prompt(
                    pool,
                    client.post,
                    "/api/accounts",
                    json=dict(kind="bank", name="Rowan", currency="USD"),
                )
                self.assertEqual(created.status_code, 201, created.text)
            finally:
                release.set()
            held = self.wait_condition(
                client, first, lambda d: d["state"] in ("question", "failed")
            )
        # The commit checks the current accounts: the agent gets one correction run
        # with that failure, then the draft fails with its reason and Retry.
        self.assertEqual(held["state"], "failed", held)
        self.assertIn("Assets:Bank:Rowan (USD)", held["error"])
        self.assertEqual(runs, [first, first])
        self.assertEqual(entries(load(self.view)), before)

    def test_a_stop_during_a_run_requeues_it_and_the_next_start_adds_it(self):
        self.set_answers(ready(new=False))
        with self.held_agent() as (started, release, runs):
            with self.client() as client:
                first = self.create(client)
                self.save(client, first)
                self.assertTrue(started.wait(60), "the first agent never started")
                stop = client.app.state.worker.stop_event
                threading.Thread(
                    target=lambda: stop.wait(120) and release.set(), daemon=True
                ).start()
            stopped = Drafts(self.ledger).get(first)
            self.assertEqual(stopped["state"], "queued")
            self.assertEqual(stopped["runs"][-1]["outcome"], "interrupted")
            # A restart is a new process: it does not share the stopped server's gate.
            get_gate.cache_clear()
            with self.client() as client:
                self.assertEqual(self.wait(client, first, "added")["state"], "added")
        recorded = Drafts(self.ledger).get(first)["runs"]
        # Every agent call is recorded: interrupted, then the run that added it. A
        # loaded machine can time out the fake (2 s) in between; the worker retries
        # that run by design and it saves nothing.
        self.assertEqual(runs, [first] * len(recorded))
        self.assertEqual(recorded[0]["outcome"], "interrupted")
        self.assertEqual(recorded[-1]["outcome"], "ready")
        for run in recorded[1:-1]:
            self.assertEqual(run.get("failure_kind"), "timeout", run)
