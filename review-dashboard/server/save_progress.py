"""Wake bounded async waits after atomic worker record updates."""

import asyncio
from contextlib import suppress
import json
import re
from secrets import token_hex
from time import perf_counter

from anyio import move_on_after
from fastapi import HTTPException

import route_timing


TARGET = re.compile(r"(drafts|statements)/[a-f0-9]{32}(?:@[^@]{1,64})?")


class SaveProgress:
    timeout = 25
    capacity = 32

    def __init__(self, drafts, statements):
        self.stores = {"drafts": drafts, "statements": statements}
        self.waiters = {}
        self.loop, self.closed = None, False
        self.epoch, self.version = token_hex(8), 0

    def notify(self, source):
        if self.waiters and (loop := self.loop) is not None:
            with suppress(
                RuntimeError
            ):  # The loop can close before the callback is queued.
                loop.call_soon_threadsafe(self.publish, source)

    def publish(self, source):
        for event, (targets, _) in self.waiters.items():
            if source in targets:
                self.version += 1
                event.set()

    def snapshot(self, targets):
        ready = []
        for target in targets:
            source, _, attempt = target.partition("@")
            kind, identity = source.split("/")
            filename = "draft.json" if kind == "drafts" else "session.json"
            try:
                # Atomic replacement provides a coherent record without either writer mutex.
                record = json.loads(
                    (self.stores[kind].folder(identity) / filename).read_bytes()
                )
            except FileNotFoundError:
                record = {}
            if (
                record.get("state") not in ("queued", "working", "applying")
                or record.get("trashed_at")
                or record.get("discarded_until")
                or attempt
                and record.get("save_attempt", record.get("queued_at")) != attempt
            ):
                ready.append(target)
        return ready

    def close(self):
        self.closed = True
        for _, cancellation in self.waiters.values():
            cancellation.cancel()

    async def wait(self, receive, targets, cursor):
        if self.closed or len(self.waiters) >= self.capacity:
            raise HTTPException(503, "Save progress is busy")
        if not 1 <= len(targets) <= 64 or any(not TARGET.fullmatch(t) for t in targets):
            raise HTTPException(422, "Invalid save progress targets")
        self.loop = asyncio.get_running_loop()
        event = asyncio.Event()
        cancellation = move_on_after(self.timeout)
        self.waiters[event] = (
            {target.split("@", 1)[0] for target in targets},
            cancellation,
        )

        async def disconnected():
            while (await receive())["type"] != "http.disconnect":
                pass
            cancellation.cancel()

        disconnect = asyncio.create_task(disconnected())
        try:
            with cancellation:
                while True:
                    event.clear()
                    version = self.version
                    ready = await asyncio.to_thread(self.snapshot, targets)
                    if version != self.version:
                        continue
                    if ready or not cursor.startswith(self.epoch + "."):
                        return {"cursor": f"{self.epoch}.{version}", "ready": ready}
                    started = perf_counter()
                    try:
                        await event.wait()
                    finally:
                        if (sample := route_timing.current.get()) is not None:
                            sample.excluded_wait += perf_counter() - started
            if self.closed or disconnect.done():
                raise HTTPException(503 if self.closed else 499)
            return {"cursor": cursor, "ready": []}
        finally:
            del self.waiters[event]
            disconnect.cancel()
