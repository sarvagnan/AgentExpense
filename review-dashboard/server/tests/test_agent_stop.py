"""The owner's Stop for the item the agent works on: who wins, what is kept, what ends."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
import uuid

from support import Fixture, meta, ready
from cited_statement_fixtures import answer as cited_answer, file_bytes
from store import dump
from test_ledger_check import lunch
from audit import records
import agent
import ledger_check
import receipts
from agent_gate import get_gate
from agent_pause import AgentPause
from agent_stop import AgentRun, AgentStops
from drafts import Drafts
from ledger_check import LedgerCheck
from transactions import Transaction

ACCOUNT = "Assets:Deposits:Cited Export"
LUNCH = ready(new=False) | {"attachment-names": []}
TOO_LATE = "Too late to stop. It is being saved."


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def until(condition, seconds=20):
    end = time.monotonic() + seconds
    while not (value := condition()):
        assert time.monotonic() < end, "The condition was never reached"
        time.sleep(0.01)
    return value


class AgentStopTests(Fixture):
    def held(self):
        """The two processes of the agent run that is hanging now."""
        path = self.config.with_suffix(".held")
        return until(lambda: path.exists() and json.loads(path.read_text() or "null"))

    def stop(self, client, item, *, kind="drafts"):
        body = dict(attempt=item["queued_at"])
        return client.post(f"/api/{kind}/{item['id']}/stop", json=body)

    def working(self, client, text="lunch", *, upload=False):
        identity = self.create(client, text, upload=upload)
        self.save(client, identity)
        return self.wait_condition(client, identity, lambda d: d["state"] == "working")

    def assert_stopped(self, client, draft):
        self.assertEqual(draft["state"], "failed", draft)
        self.assertTrue(draft["stopped"])
        self.assertIsNone(draft["error"])
        self.assertIsNone(draft["waiting"])
        self.assertFalse(draft.get("stop_requested"))
        self.assertFalse(draft.get("audit_pending"))
        self.assertEqual(draft.get("consecutive_timeouts", 0), 0)
        self.assertFalse(client.app.state.worker.pause.blocked())

    def test_stop_ends_the_process_group_keeps_the_item_and_starts_the_next(self):
        self.set_answers(dict(kind="held"), LUNCH)
        with self.client(timeout=60) as client:
            draft = self.working(client, upload=True)
            pids = self.held()
            following = self.create(client, "second lunch", upload=False)
            self.save(client, following)
            before, count = self.head(), len(records(self.view))
            started = time.monotonic()
            response = self.stop(client, draft)
            self.assertLess(time.monotonic() - started, 2)
            self.assertEqual(response.status_code, 200, response.text)
            self.assert_stopped(client, response.json())
            until(lambda: not any(map(alive, pids)), 2)
            stopped = response.json()
            for key in ("text", "files", "questions", "pieces"):
                self.assertEqual(stopped[key], draft[key])
            self.assertEqual(stopped["runs"][-1]["outcome"], "stopped")
            self.assertEqual(stopped["runs"][-1]["error"], "Stopped by the owner")
            events = client.get(f"/api/drafts/{draft['id']}/events").json()["events"]
            self.assertIn("lookup", [event["type"] for event in events])
            self.assertEqual(events[-1]["outcome"], "stopped")
            self.assertEqual(self.wait(client, following, "added")["state"], "added")
            again = self.stop(client, draft)
            self.assertEqual(again.status_code, 200, again.text)
            self.assert_stopped(client, again.json())
            self.assertNotEqual(self.head(), before)
            # Only the second item reached the ledger and its audit log.
            self.assertEqual(
                [line["draft_id"] for line in records(self.view)[count:]], [following]
            )

    def test_an_old_stop_never_reaches_the_run_that_retry_started(self):
        self.set_answers(dict(kind="held"), LUNCH)
        with self.client(timeout=60) as client:
            draft = self.working(client)
            self.held()
            with ThreadPoolExecutor(2) as tabs:
                answers = list(tabs.map(lambda _: self.stop(client, draft), range(2)))
            self.assertEqual([a.status_code for a in answers], [200, 200])
            original, held, release = agent.run, threading.Event(), threading.Event()

            def run(*args, **kwargs):
                held.set()
                assert release.wait(20)
                return original(*args, **kwargs)

            with patch("agent.run", side_effect=run):
                retried = client.post(f"/api/drafts/{draft['id']}/retry").json()
                self.assertFalse(retried.get("stopped"))
                self.assertTrue(held.wait(20))
                late = self.stop(client, draft)
                self.assertEqual(late.status_code, 409)
                self.assertIn("started again", late.json()["detail"])
                release.set()
                added = self.wait(client, draft["id"], "added")
            self.assertEqual(
                [run["outcome"] for run in added["runs"]], ["stopped", "ready"]
            )

    def test_stop_before_the_agent_starts_ends_the_isolation_check(self):
        self.config.write_text(json.dumps(dict(steps=[dict(answer=LUNCH)])))
        settings = json.loads(self.config.read_text())
        self.config.write_text(json.dumps(settings | dict(probe_mode="slow")))
        with self.client(timeout=60) as client:
            draft = self.working(client)
            started = time.monotonic()
            response = self.stop(client, draft)
            self.assertLess(time.monotonic() - started, 2)
            self.assert_stopped(client, response.json())
            self.assertFalse(self.calls())

    def test_a_stopped_check_ends_at_once_and_blames_nobody(self):
        self.end_check(lambda run, deleted: setattr(run, "stopping", True))

    def test_deleting_the_entry_ends_its_check_and_blames_nobody(self):
        self.end_check(lambda run, deleted: deleted.set())

    def end_check(self, end):
        settings = json.loads(self.config.read_text())
        self.config.write_text(json.dumps(settings | dict(probe_mode="slow")))
        gate = get_gate(self.settings)
        before = gate.status()
        deleted = threading.Event()
        run = AgentRun("now", threading.RLock(), deleted)
        failures = []

        def check():
            try:
                gate.require_ready(cancel=run)
            except ValueError as exc:
                failures.append(exc)

        thread = threading.Thread(target=check)
        thread.start()
        probe = self.config.with_suffix(".probe")
        pids = until(lambda: probe.exists() and json.loads(probe.read_text() or "null"))
        end(run, deleted)
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(failures), 1)
        until(lambda: not any(map(alive, pids)), 2)
        self.assertEqual(gate.status(), before)
        self.assertFalse(gate.cache_path.exists())
        self.config.write_text(json.dumps(settings))
        gate.require_ready()
        self.assertEqual(gate.status()["state"], "ready")

    def test_stop_wins_until_the_answer_is_accepted(self):
        original = agent.run
        with self.client() as client, ThreadPoolExecutor(1) as page:
            calls = []

            def run(*args, **kwargs):
                result = original(*args, **kwargs)
                # The answer is here, and the worker has not taken it yet.
                draft = client.app.state.drafts.get(args[1]["id"])
                calls.append(page.submit(self.stop, client, draft))
                until(
                    lambda: client.app.state.drafts.get(draft["id"]).get(
                        "stop_requested"
                    )
                )
                return result

            before = self.head()
            with patch("agent.run", side_effect=run):
                identity = self.create(client, upload=False)
                self.save(client, identity)
                draft = self.wait_condition(
                    client, identity, lambda d: d["state"] in ("failed", "added")
                )
            self.assertEqual(calls[0].result().status_code, 200)
            self.assert_stopped(client, draft)
            self.assertIsNone(draft.get("proposal"))
            self.assertEqual(draft["runs"][-1]["outcome"], "stopped")
            self.assertEqual(self.head(), before)

    def test_stop_during_the_save_is_refused_and_the_entry_is_added(self):
        original, held, release = (
            Transaction.apply,
            threading.Event(),
            threading.Event(),
        )

        def apply(*args, **kwargs):
            held.set()
            assert release.wait(20)
            return original(*args, **kwargs)

        self.set_answers(LUNCH)
        with self.client() as client, patch.object(Transaction, "apply", apply):
            draft = self.working(client)
            self.assertTrue(held.wait(20))
            response = self.stop(client, draft)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["detail"], TOO_LATE)
            release.set()
            added = self.wait(client, draft["id"], "added")
            self.assertEqual(added["runs"][-1]["outcome"], "ready")
            self.assertFalse(added.get("stopped"))
            self.assertEqual(self.stop(client, draft).status_code, 409)

    def test_a_stop_leaves_waiting_items_and_other_work_alone(self):
        self.set_answers(dict(kind="held"), LUNCH)
        with self.client(timeout=60) as client:
            draft = self.working(client)
            pids = self.held()
            waiting = self.create(client, "second lunch", upload=False)
            self.save(client, waiting)
            queued = client.get(f"/api/drafts/{waiting}").json()
            self.assertEqual(self.stop(client, queued).status_code, 409)
            self.assertTrue(all(map(alive, pids)))
            self.assertEqual(
                client.get(f"/api/drafts/{draft['id']}").json()["state"], "working"
            )
            self.assertEqual(client.delete(f"/api/drafts/{waiting}").status_code, 204)
            self.assertEqual(self.stop(client, draft).status_code, 200)

    def test_a_waiting_stop_answers_when_the_item_is_queued_again(self):
        changed = threading.Condition(threading.RLock())
        stops = AgentStops(changed)
        stops.open("item", "attempt").stopping = True
        waiting = threading.Event()

        def stop():
            with changed:
                waiting.set()
                return changed.wait_for(lambda: not stops.stopping("item"), timeout=20)

        with ThreadPoolExecutor(1) as page:
            begun = time.monotonic()
            answer = page.submit(stop)
            self.assertTrue(waiting.wait(20))
            stops.close("item")
            self.assertTrue(answer.result())
            self.assertLess(time.monotonic() - begun, 10)

    def test_a_stop_survives_a_restart(self):
        with self.client(worker=False) as client:
            drafts, worker = client.app.state.drafts, client.app.state.worker
            draft = drafts.create("Fictional lunch")
            draft.update(
                state="working",
                saved_at=agent.now(),
                queued_at=agent.now(),
                stop_requested=True,
                runs=[agent.started_run(self.settings)],
            )
            drafts.put(draft)
            reading = drafts.create("Fictional receipt")
            reading.update(
                state="added",
                saved_at=agent.now(),
                completed_at=agent.now(),
                stop_requested=True,
                receipt_reading=dict(
                    state="reading",
                    queued_at=agent.now(),
                    run=agent.started_run(self.settings),
                ),
            )
            drafts.put(reading)
            sessions = client.app.state.statements
            session = sessions.create(file_bytes("INR", "csv"), "Unmapped.csv")
            session.update(
                stop_requested=True,
                agent_requested=True,
                reading_run=agent.started_run(self.settings),
            )
            sessions.put(session)
            worker.stop_event.set()  # Recovery only: no queued work runs.
            worker.start()
            self.addCleanup(worker.close)
            current = drafts.get(draft["id"])
            self.assert_stopped(client, current)
            self.assertEqual(current["runs"][-1]["outcome"], "stopped")
            receipt = drafts.get(reading["id"])["receipt_reading"]
            self.assertEqual((receipt["state"], receipt["stopped"]), ("failed", True))
            statement = sessions.get(session["id"])
            self.assertEqual(statement["state"], "couldnt_read")
            self.assertEqual(statement["failure_reason"], "stopped")
            self.assertEqual(statement["runs"][-1]["outcome"], "stopped")

    def test_fix_in_words_stops_and_can_be_asked_again(self):
        self.set_answers(
            dict(kind="held"),
            dict(status="question", message="Which lunch?", changes=[]),
        )
        with self.client(timeout=60) as client:
            draft = client.post(
                "/api/changes/words",
                json=dict(text="Lunch was a course", operation=uuid.uuid4().hex),
            ).json()
            self.held()
            stopped = self.stop(client, draft)
            self.assertEqual(stopped.status_code, 200, stopped.text)
            self.assert_stopped(client, stopped.json())
            self.assertEqual(
                [said["text"] for said in stopped.json()["words"]["exchange"]],
                ["Lunch was a course"],
            )
            response = client.post("/api/changes/words", json=dict(draft=draft["id"]))
            self.assertEqual(response.status_code, 201, response.text)
            self.assertFalse(response.json().get("stopped"))
            self.wait(client, draft["id"], "question")

    def test_a_ledger_check_fix_stops_without_pausing_the_agent(self):
        dump(self.ledger / "data/expenses/2026.json", [lunch("1" * 16)])
        self.settings = replace(self.settings, ledger_check=True)
        drafts = Drafts(self.ledger)
        check = LedgerCheck(self.settings, hledger="fictional-hledger")
        check.drafts = drafts
        self.addCleanup(check.close)
        finding = dict(
            kind="account",
            title="Fictional",
            summary="Fictional finding",
            entry_id="1" * 16,
            accounts=["Assets:Cash"],
        )
        check.write(
            dict(
                commit="b" * 40,
                checked_at="2026-11-01T00:00:00+00:00",
                outcome="fail",
                failure=dict(finding=finding, changed=[], app_problem=False),
            )
        )
        worker = self.app_worker(drafts)
        worker.pause = AgentPause(self.ledger, settings=self.settings)
        draft = check.fix(drafts, SimpleNamespace(wake=threading.Event()))

        def run(settings, item, folder, *, cancel=None):
            with drafts.mutex:
                drafts.stops.request(draft["id"], draft["queued_at"])
            raise agent.stopped(agent.started_run(settings))

        with patch("agent.run", run), patch.object(ledger_check, "now", agent.now):
            claimed, timing = worker.start_draft(draft, lane="agent")
            worker.run_draft(claimed, timing)
        current = drafts.get(draft["id"])
        self.assertEqual(current["state"], "failed")
        self.assertTrue(current["stopped"])
        self.assertEqual(current["ledger_fix"]["state"], "failed")
        self.assertEqual(current["runs"][-1]["outcome"], "stopped")
        self.assertFalse(current.get("audit_pending"))
        self.assertFalse(worker.pause.blocked())

    def test_a_statement_stops_and_retry_reads_it_again(self):
        declarations = self.stored("data/accounts.json")
        currency = self.stored("ledger.json")["defaultCurrency"]
        declarations["accounts"][ACCOUNT] = meta(
            kind="bank", currency=currency, label="Cited Export"
        )
        dump(self.ledger / "data/accounts.json", declarations)
        self.set_answers(dict(kind="held"), cited_answer(currency))
        with self.client(timeout=60) as client:
            sessions = client.app.state.statements
            session = sessions.create(file_bytes(currency, "csv"), "Unmapped.csv")
            session.update(agent_requested=True, assigned_account=ACCOUNT)
            sessions.put(session)
            client.app.state.worker.wake.set()
            pids = self.held()
            session = client.get(f"/api/statements/{session['id']}").json()
            self.assertTrue(session["reading_run"])
            response = self.stop(client, session, kind="statements")
            self.assertEqual(response.status_code, 200, response.text)
            until(lambda: not any(map(alive, pids)), 2)
            stopped = response.json()
            self.assertEqual(stopped["state"], "couldnt_read")
            self.assertEqual(stopped["failure_reason"], "stopped")
            self.assertIsNone(stopped["error"])
            self.assertFalse(stopped.get("audit_pending"))
            self.assertEqual(stopped["runs"][-1]["outcome"], "stopped")
            again = self.stop(client, session, kind="statements")
            self.assertEqual(again.status_code, 200, again.text)
            listed = client.get("/api/statements?view=queue-v1").json()["sessions"]
            self.assertEqual(listed[0]["failure_reason"], "stopped")
            path = f"/api/statements/{session['id']}"
            self.assertEqual(client.post(path + "/retry").status_code, 200)
            late = self.stop(client, session, kind="statements")
            self.assertEqual(late.status_code, 409)
            until(lambda: sessions.get(session["id"])["state"] == "found")

    def test_a_receipt_reading_stops_and_the_payment_stays(self):
        self.stop_reading(delete=False)

    def test_a_stopped_receipt_reading_stays_stopped_when_its_entry_is_deleted(self):
        self.stop_reading(delete=True)

    def stop_reading(self, *, delete):
        dump(
            self.ledger / "data/expenses/2026.json",
            [lunch("1" * 16) | dict(evidence=["Bills/2026-10-29/lunch.png"])],
        )
        (self.ledger / "Bills/2026-10-29").mkdir()
        (self.ledger / "Bills/2026-10-29/lunch.png").write_bytes(b"fictional")
        self.settings = replace(self.settings, timeout=60)
        drafts = Drafts(self.ledger)
        draft = drafts.create("Usual payment")
        draft.update(
            state="added",
            saved_at=agent.now(),
            completed_at=agent.now(),
            result=dict(outcome="ready", entry_id="1" * 16),
            receipt_reading=dict(
                state="queued",
                queued_at=agent.now(),
                entry_id="1" * 16,
                sources=["Bills/2026-10-29/lunch.png"],
            ),
        )
        drafts.put(draft)
        worker = self.app_worker(drafts)

        def run(settings, item, folder, *, cancel=None):
            with drafts.mutex:
                drafts.stops.request(draft["id"], draft["receipt_reading"]["queued_at"])
            self.assertTrue(cancel and cancel.is_set())
            if delete:
                worker.receipt_cancellations["1" * 16].set()
            raise agent.stopped(agent.started_run(settings))

        with patch("agent.run", run):
            receipts.read(worker, draft)
        current = drafts.get(draft["id"])
        self.assertEqual(current["state"], "added")
        self.assertEqual(current["receipt_reading"]["state"], "failed")
        self.assertTrue(current["receipt_reading"]["stopped"])
        self.assertNotIn("stop_requested", current)
        self.assertFalse(current.get("audit_pending"))
        self.assertFalse(worker.pause.blocked())
        with self.client(worker=False) as client:
            retried = client.post(f"/api/drafts/{draft['id']}/retry").json()
            self.assertEqual(retried["receipt_reading"]["state"], "queued")
            self.assertNotIn("stopped", retried["receipt_reading"])
