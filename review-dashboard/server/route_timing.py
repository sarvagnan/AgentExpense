"""Opt-in request timings containing route templates and numeric metadata only."""

from contextvars import ContextVar
from dataclasses import dataclass
import json
import logging
import os
import time

from starlette.routing import Match

LOG = logging.getLogger("expenses.route_timing")


@dataclass
class Sample:
    lock_wait: float = 0.0
    cache_hit: bool | None = None
    excluded_wait: float = 0.0


current: ContextVar[Sample | None] = ContextVar("expenses_route_timing", default=None)


def lock_wait(seconds):
    if (sample := current.get()) is not None:
        sample.lock_wait += seconds


def cache_lookup(hit):
    if (sample := current.get()) is not None:
        # A request can use several caches. Any rebuild makes it a miss.
        sample.cache_hit = hit and sample.cache_hit is not False


class TimingHandler(logging.StreamHandler):
    pass


def install(app, base):
    if os.environ.get("EXPENSES_ROUTE_TIMING") != "1":
        return
    LOG.setLevel(logging.INFO)
    LOG.propagate = False
    if not any(isinstance(handler, TimingHandler) for handler in LOG.handlers):
        handler = TimingHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        LOG.addHandler(handler)
    app.add_middleware(RouteTiming, base=base.rstrip("/"), routes=app.router.routes)


class RouteTiming:
    def __init__(self, app, *, base, routes):
        self.app = app
        self.base = base
        self.routes = routes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        if self.base and path.startswith(self.base + "/"):
            path = path[len(self.base) :]
        if not (path == "/api" or path.startswith("/api/")):
            return await self.app(scope, receive, send)

        started = time.perf_counter()
        sample = Sample()
        token = current.set(sample)
        status = 500

        async def reply(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, reply)
        finally:
            duration = time.perf_counter() - started - sample.excluded_wait
            current.reset(token)
            route = scope.get("route")
            template = getattr(route, "path", "")
            if not template.startswith("/api/"):
                # Admission can refuse a request before FastAPI routes it.
                lookup = {**scope, "path": path}
                route = next(
                    (
                        r
                        for r in self.routes
                        if r.path.startswith("/api/")
                        and r.matches(lookup)[0] == Match.FULL
                    ),
                    None,
                )
                template = getattr(route, "path", "<unmatched>")
            payload = {
                "method": scope["method"],
                "route": template,
                "status": status,
                "duration_ms": round(duration * 1000, 3),
                "lock_wait_ms": round(sample.lock_wait * 1000, 3),
                "cache_hit": sample.cache_hit,
            }
            LOG.info(
                "route-timing %s", json.dumps(payload), extra={"route_timing": payload}
            )
