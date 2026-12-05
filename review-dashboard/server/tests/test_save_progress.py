"""Worker progress waits follow the atomic result records."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from support import Fixture


class SaveProgressTests(Fixture):
    def test_scheduler_error_does_not_abort_a_contended_save(self):
        from ledger_lock import ledger_lock

        scheduling = Event()

        def broken_schedule(*_):
            scheduling.set()
            raise OSError("Fictional scheduler failure")

        with self.client(worker=False) as client, ThreadPoolExecutor(1) as threads:
            progress = client.app.state.drafts.save_progress
            with (
                patch.object(
                    progress,
                    "loop",
                    SimpleNamespace(call_soon_threadsafe=broken_schedule),
                ),
                ledger_lock(self.ledger),
            ):
                saved = threads.submit(
                    client.post,
                    "/api/settings/name",
                    headers={"X-Save-Attempt": "a" * 32},
                    json={"name": "Fictional Scheduler Test"},
                )
                self.assertTrue(scheduling.wait(3))
            self.assertEqual(saved.result(10).status_code, 200)
            self.assertEqual(
                client.get("/api/settings").json()["name"], "Fictional Scheduler Test"
            )

    def test_lock_progress_is_correlated_and_only_reports_contention(self):
        from ledger_lock import ledger_lock

        with self.client(worker=False) as client, ThreadPoolExecutor(1) as threads:
            target = "write/" + "a" * 32
            other = "write/" + "b" * 32

            def rename(key, name):
                return client.post(
                    "/api/settings/name",
                    headers={"X-Save-Attempt": key.split("/")[1]},
                    json={"name": name},
                )

            def snapshot(*targets, cursor=""):
                result = client.get(
                    "/api/save-progress", params={"target": targets, "cursor": cursor}
                )
                self.assertEqual(result.status_code, 200, result.text)
                return result.json()

            self.assertEqual(rename(other, "Uncontended Ledger").status_code, 200)
            initial = snapshot(target, other)
            self.assertFalse(initial.get("stages"))
            with ledger_lock(self.ledger):
                saved = threads.submit(rename, target, "Contended Ledger")
                waiting = snapshot(target, other, cursor=initial["cursor"])
                self.assertEqual(waiting["stages"], {target: "Waiting for the ledger"})
                self.assertFalse(saved.done())
            self.assertEqual(saved.result(10).status_code, 200)
            acquired = snapshot(target, other, cursor=waiting["cursor"])
            self.assertEqual(acquired["stages"], {target: "Writing"})

    def test_publication_wakes_for_completed_and_failed_builds(self):
        with self.client(worker=False) as client:
            job = client.app.state.data_refresh
            self.assertTrue(job.wait_idle())
            original = job.runner
            for error in (None, "Fictional build failure"):
                with self.subTest(error=error), ThreadPoolExecutor(1) as threads:

                    def build(candidate, error=error):
                        if error:
                            raise ValueError(error)
                        original(candidate)

                    before = job.status()
                    target = f"data@{before['epoch']}.{before['version']}"
                    attach = client.get("/api/save-progress", params={"target": target})
                    self.assertFalse(attach.json()["ready"])
                    with patch.object(job, "runner", build):
                        waiting = threads.submit(
                            client.get,
                            "/api/save-progress",
                            params={
                                "target": target,
                                "cursor": attach.json()["cursor"],
                            },
                        )
                        job.retry()
                        reply = waiting.result(20)
                    self.assertEqual(reply.status_code, 200, reply.text)
                    status = reply.json()["data"]
                    self.assertEqual(status["epoch"], before["epoch"])
                    self.assertGreater(status["version"], before["version"])
                    self.assertEqual(status["refresh_error"], error)
                    self.assertEqual(status["data_stale"], bool(error))
                    self.assertTrue(job.wait_idle())

    def test_attaching_to_a_completed_draft_returns_immediately(self):
        with self.client(worker=False) as client:
            drafts = client.app.state.drafts
            draft = drafts.create()
            drafts.completed(draft, {"entry_id": "fictional"})
            target = "drafts/" + draft["id"]
            response = client.get("/api/save-progress", params={"target": target})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["ready"], [target])

    def test_a_closed_progress_loop_does_not_fail_a_durable_draft_write(self):
        with self.client(worker=False) as client:
            drafts = client.app.state.drafts
            draft = drafts.create()
            progress = drafts.save_progress
            loop = asyncio.new_event_loop()
            loop.close()
            with (
                patch.object(progress, "loop", loop),
                patch.object(progress, "waiters", {object(): ({}, None)}),
            ):
                drafts.completed(draft, {"entry_id": "fictional"})
            self.assertEqual(
                drafts.get(draft["id"])["result"], {"entry_id": "fictional"}
            )

    def test_statement_terminal_write_wakes_a_held_request(self):
        with self.client(worker=False) as client, ThreadPoolExecutor(1) as threads:
            statements = client.app.state.statements
            session = statements.create(b"test", "Fictional.csv")
            session["state"] = "applying"
            statements.put(session)
            target = f"statements/{session['id']}@{session['queued_at']}"
            params = {"target": target}
            initial = client.get("/api/save-progress", params=params)
            self.assertEqual(initial.status_code, 200, initial.text)
            self.assertEqual(initial.json()["ready"], [])
            params["cursor"] = initial.json()["cursor"]
            reached = Event()
            progress = client.app.state.drafts.save_progress
            snapshot = progress.snapshot

            def observe(targets):
                result = snapshot(targets)
                reached.set()
                return result

            with patch.object(progress, "snapshot", observe):
                waiting = threads.submit(
                    client.get, "/api/save-progress", params=params
                )
                self.assertTrue(reached.wait(3))
                self.assertFalse(waiting.done())
                session.update(state="failed", error="Fictional refusal")
                statements.put(session)
                self.assertEqual(waiting.result(3).json()["ready"], [target])


class WaiterTests(unittest.IsolatedAsyncioTestCase):
    async def test_snapshot_race_timeout_disconnect_shutdown_and_cap(self):
        from save_progress import SaveProgress

        progress = SaveProgress(None, None, lambda: None)
        target = "drafts/" + "a" * 32
        incoming = asyncio.Queue()
        sampled = asyncio.Event()
        release = Event()
        loop = asyncio.get_running_loop()
        ready = []

        async def wait(cursor):
            return await progress.wait(incoming.get, [target], cursor)

        def snapshot(_targets):
            value = list(ready)
            loop.call_soon_threadsafe(sampled.set)
            if not release.wait(3):
                raise AssertionError("Snapshot did not resume")
            return value, None

        with (
            patch.object(progress, "snapshot", snapshot),
            patch.object(progress, "capacity", 1),
        ):
            release.set()
            first = await wait("")
            cursor = first["cursor"]
            sampled.clear()
            release.clear()
            waiting = asyncio.create_task(wait(cursor))
            await asyncio.wait_for(sampled.wait(), 1)
            from fastapi import HTTPException

            with self.assertRaises(HTTPException) as full:
                await wait(cursor)
            self.assertEqual(full.exception.status_code, 503)
            ready.append(target)
            progress.notify(target)
            release.set()
            self.assertEqual((await asyncio.wait_for(waiting, 1))["ready"], [target])
            ready.clear()
            cursor = (await wait(""))["cursor"]
            with patch.object(progress, "timeout", 0.01):
                self.assertEqual(await wait(cursor), {"cursor": cursor, "ready": []})
            for stop in (
                lambda: incoming.put_nowait({"type": "http.disconnect"}),
                progress.close,
            ):
                sampled.clear()
                release.clear()
                waiting = asyncio.create_task(wait(cursor))
                await asyncio.wait_for(sampled.wait(), 1)
                stop()
                with self.assertRaises(HTTPException):
                    await asyncio.wait_for(waiting, 1)
                self.assertFalse(progress.waiters)
                release.set()
