"""The full checks started from Settings, against a real fictional ledger."""

import json
import os
from subprocess import CompletedProcess, TimeoutExpired
from typing import Any
import unittest

from support import Fixture
from full_check import FullCheck


class FullCheckTests(Fixture):
    def check(self, run=None):
        value = FullCheck(
            self.settings,
            lambda: {"PATH": "/usr/bin:/bin"},
            start=lambda target: target(),
            **({"run": run} if run else {}),
        )
        value.request()
        self.assertFalse(value.status()["running"])
        return value.status()["result"]

    def answers(self, computer, ledger):
        def run(command, **_):
            value = computer if command[-1] == "--json" else ledger
            if isinstance(value, Exception):
                raise value
            return value

        return run

    def test_a_ledger_that_passes_and_one_that_does_not(self):
        rows = CompletedProcess([], 0, "[]", "")
        real: Any = FullCheck(self.settings, dict).run

        def run(command, **options):
            if command[-1] == "--json":
                return rows
            return real(command, **{**options, "env": dict(os.environ)})

        result = self.check(run)
        self.assertTrue(result["ledger"]["ok"], result["ledger"]["message"])
        self.assertIn("Generated", result["ledger"]["message"])

    def test_results_in_plain_words(self):
        row = dict(check="Python", status="FAIL", detail="old", fix="Install it.")
        result = self.check(
            self.answers(
                CompletedProcess([], 1, json.dumps([row]), ""),
                CompletedProcess([], 1, "", "Traceback\nValueError: missing file"),
            )
        )
        self.assertEqual(
            result["computer"], {"ok": False, "rows": [row], "message": ""}
        )
        self.assertFalse(result["ledger"]["ok"])
        self.assertIn("missing file", result["ledger"]["message"])
        result = self.check(
            self.answers(
                CompletedProcess([], 1, "", "no such file"), TimeoutExpired("x", 600)
            )
        )
        self.assertEqual(result["computer"]["message"], "no such file")
        self.assertIn("10 minutes", result["ledger"]["message"])

    def test_only_an_allowed_writer_starts_it_and_one_runs_at_a_time(self):
        with self.client(worker=False, dev=False) as client:
            self.assertEqual(client.post("/api/full-check").status_code, 403)
        with self.client(worker=False) as client:
            started = []
            client.app.state.full_check.start = started.append
            for _ in range(2):
                response = client.post("/api/full-check")
                self.assertEqual(response.status_code, 202, response.text)
                self.assertTrue(response.json()["running"])
            self.assertEqual(len(started), 1)
            self.assertTrue(client.get("/api/full-check").json()["running"])


if __name__ == "__main__":
    unittest.main()
