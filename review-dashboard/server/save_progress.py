"""Wake bounded async waits after atomic worker record updates."""

import asyncio
from collections import deque
from contextlib import suppress
from functools import partial
import json
import re
from secrets import token_hex
from time import perf_counter

from anyio import move_on_after
from fastapi import HTTPException
from ledger_lock import lock_progress

import route_timing


TARGET = re.compile(
    r"(drafts|statements)/[a-f0-9]{32}(?:@[^@]{1,64})?|"
    r"write/[a-f0-9]{32}|data@[a-f0-9]{32}\.[0-9]{1,16}"
)


def observe_lock(progress, target):
    return lock_progress.set(
        partial(progress.notify, target) if progress and target else None
    )


class SaveProgress:
    timeout = 25
    capacity = 32

    def __init__(self, drafts, statements, data_status):
        self.stores = {"drafts": drafts, "statements": statements}
        self.data_status = data_status
        self.stages = deque(maxlen=256)
        self.waiters = {}
        self.loop, self.closed = None, False
        self.epoch, self.version = token_hex(8), 0

    def notify(self, source, stage=None):
        if (stage or self.waiters) and (loop := self.loop) is not None:
            with suppress(
                Exception
            ):  # Progress is best-effort, including during shutdown.
                loop.call_soon_threadsafe(self.publish, source, stage)

    def publish(self, source, stage):
        version = self.version + 1
        if stage:
            self.version = version
            self.stages.append((version, source, stage))
        source = source.partition("@")[0]
        for event, (targets, _) in self.waiters.items():
            if source in targets:
                self.version = version
                event.set()

    def snapshot(self, targets):
        ready, data = [], None
        for target in targets:
            source, _, attempt = target.partition("@")
            if source == "data":
                epoch, version = attempt.split(".")
                status = self.data_status()
                if (not status["data_stale"] or status["refresh_error"]) and (
                    status["epoch"] != epoch or status["version"] > int(version)
                ):
                    ready.append(target)
                    data = status
                continue
            if source.startswith("write/"):
                continue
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
        return ready, data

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
        keys = set(targets)
        self.waiters[event] = (
            {target.split("@", 1)[0] for target in targets},
            cancellation,
        )

        async def disconnected():
            while (await receive())["type"] != "http.disconnect":
                pass
            cancellation.cancel()

        disconnect = asyncio.create_task(disconnected())
        match = re.fullmatch(self.epoch + r"\.([0-9]{1,16})", cursor)
        after = int(match[1]) if match else -1
        try:
            with cancellation:
                while True:
                    event.clear()
                    version = self.version
                    ready, data = await asyncio.to_thread(self.snapshot, targets)
                    if version != self.version:
                        continue
                    stages = {
                        key: stage
                        for at, key, stage in self.stages
                        if at > after and key in keys
                    }
                    if ready or stages or after < 0:
                        return dict(
                            cursor=f"{self.epoch}.{version}",
                            ready=ready,
                            stages=stages,
                            data=data,
                        )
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
