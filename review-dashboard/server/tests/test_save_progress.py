"""Worker progress waits follow the atomic result records."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import unittest
from unittest.mock import patch

from support import Fixture


class SaveProgressTests(Fixture):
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

    def test_a_wait_for_another_lock_is_not_called_the_ledger(self):
        import fcntl
        from threading import Timer
        from format3_store import export_lock
        from ledger_lock import lock_progress

        self.activate_format3()
        stages = []
        with (self.ledger / ".format3/export.lock").open("a+b") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            timer = Timer(0.2, fcntl.flock, (other, fcntl.LOCK_UN))
            timer.start()
            with lock_progress.set(stages.append), export_lock(self.ledger):
                timer.join()
        self.assertEqual(stages, [])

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
