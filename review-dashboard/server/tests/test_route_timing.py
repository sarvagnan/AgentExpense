"""API measurements stay scoped to one request and contain no client data."""

import fcntl
import json
import os
from unittest.mock import patch

from support import FORMAT3, Fixture
from route_timing import LOG
import save_timing


class RouteTimingTests(Fixture):
    def test_opt_in_records_templates_status_and_cache(self):
        identity = "abc0" * 8
        with (
            patch.dict(os.environ, {"EXPENSES_ROUTE_TIMING": "1"}),
            self.client(worker=False, dev=False) as client,
            self.assertLogs(LOG, "INFO") as logs,
        ):
            for _ in range(2):
                self.assertEqual(client.get("/expenses/api/rules").status_code, 200)
            self.assertEqual(
                client.post(f"/expenses/api/rules/operations/{identity}").status_code,
                403,
            )
            self.assertEqual(
                client.get(f"/api/data/{identity}/private-name").status_code, 404
            )
            self.assertEqual(client.get("/api/private-name").status_code, 404)
            self.assertEqual(client.get("/private-name").status_code, 404)
        rows = [
            json.loads(record.getMessage().removeprefix("route-timing "))
            for record in logs.records
        ]
        self.assertEqual(
            [(row["method"], row["route"], row["status"]) for row in rows],
            [
                ("GET", "/api/rules", 200),
                ("GET", "/api/rules", 200),
                ("POST", "/api/rules/operations/{identity}", 403),
                ("GET", "/api/data/{generation}/{name}", 404),
                ("GET", "<unmatched>", 404),
            ],
        )
        self.assertEqual(
            [row["cache_hit"] for row in rows],
            [None, None, None, None, None]
            if FORMAT3
            else [False, True, None, None, None],
        )
        self.assertNotIn(identity, json.dumps(rows))
        self.assertNotIn("private-name", json.dumps(rows))

    def test_lock_timeout_records_wait(self):
        lock = (
            self.ledger / ".format3" / "export.lock"
            if FORMAT3
            else self.ledger / ".lock"
        )
        with (
            patch.dict(os.environ, {"EXPENSES_ROUTE_TIMING": "1"}),
            patch("app.REQUEST_LOCK_WAIT", 0.2),
            self.client(worker=False) as client,
            lock.open("a+b") as holder,
            self.assertLogs(LOG, "INFO") as logs,
        ):
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
            self.assertEqual(client.get("/api/rules").status_code, 503)
        (record,) = logs.records
        row = json.loads(record.getMessage().removeprefix("route-timing "))
        self.assertEqual(row["status"], 503)
        # The deadline also covers work before the lock, so only require a recorded wait.
        self.assertGreater(row["lock_wait_ms"], 0)
        self.assertGreaterEqual(row["duration_ms"], row["lock_wait_ms"])

    def test_default_off(self):
        with (
            patch.dict(os.environ, {"EXPENSES_ROUTE_TIMING": "0"}),
            self.client(worker=False) as client,
            self.assertNoLogs(LOG, "INFO"),
        ):
            self.assertEqual(client.get("/api/rules").status_code, 200)

    def test_checked_settings_keep_the_callers_lock_sample(self):
        def rename(_settings, name):
            save_timing._lock_wait(0.025)
            return {"name": name}

        with (
            patch.dict(os.environ, {"EXPENSES_ROUTE_TIMING": "1"}),
            self.client() as client,
            patch("currency_settings.update_name", rename),
            self.assertLogs(LOG, "INFO") as logs,
        ):
            self.assertEqual(
                client.post(
                    "/api/settings/name", json={"name": "Timing fixture"}
                ).status_code,
                200,
            )
            self.assertEqual(client.get("/api/health").status_code, 200)
        rows = [
            json.loads(record.getMessage().removeprefix("route-timing "))
            for record in logs.records
        ]
        self.assertEqual([row["lock_wait_ms"] for row in rows], [25, 0])
