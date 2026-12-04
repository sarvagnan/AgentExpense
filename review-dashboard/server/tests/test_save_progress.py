"""Worker progress waits follow the atomic result records."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import unittest
from unittest.mock import patch

from support import Fixture


class SaveProgressTests(Fixture):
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

        progress = SaveProgress(None, None)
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
            return value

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
