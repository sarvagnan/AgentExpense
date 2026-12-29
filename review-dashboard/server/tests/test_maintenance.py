"""Updates and restarts started from the page: fake commands, no service and no network."""

import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

from support import Fixture
from maintenance import Maintenance

UNIT = "example-expenses.service"


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            prefix="maintenance-", dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp")
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "local.json").write_text(
            json.dumps({"service": {"systemd": UNIT}})
        )
        (self.root / "VERSION").write_text("0.4.0\n")
        self.path = self.root / "state/update-run.json"
        self.calls, self.active, self.returncode = [], "active", 0
        self.result = {}

    def maintenance(self, *, unit=UNIT, start=None):
        settings = SimpleNamespace(
            application=self.root,
            state_dir=self.root / "state",
            ledger=self.root / "ledger",
        )
        return Maintenance(
            settings,
            run=self.run_command,
            start=start or (lambda target: target()),
            clock=lambda: 7.0,
            unit=lambda: unit,
        )

    def run_command(self, command, **options):
        self.calls.append((command, options))
        if "is-active" in command:
            return SimpleNamespace(returncode=0, stdout=self.active + "\n", stderr="")
        if "--check" in command and self.result:
            self.record(**self.result)
        return SimpleNamespace(
            returncode=self.returncode, stdout="", stderr="Not permitted.\n"
        )

    def record(self, **values):
        self.path.parent.mkdir(exist_ok=True)
        old = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.path.write_text(json.dumps({**old, **values}))

    def test_only_the_configured_unit_can_be_managed(self):
        for unit in ("", "session-2.scope", "another.service"):
            maintenance = self.maintenance(unit=unit)
            self.assertEqual(maintenance.status(), {"manage": False})
            with self.assertRaisesRegex(ValueError, "Run make update"):
                maintenance.request({"action": "restart"})
        (self.root / "local.json").write_text('{"service": {"launchd": "example"}}')
        self.assertEqual(self.maintenance().status(), {"manage": False})
        self.assertEqual(self.calls, [])

    def test_check_then_install_only_the_offered_release(self):
        maintenance = self.maintenance()
        self.assertEqual(
            maintenance.status(), {"manage": True, "latest": None, "run": None}
        )
        self.result = dict(state="available", to="0.5.0", notes="## [0.5.0]\n\n- New.")
        run = maintenance.request({"action": "check"})["run"]
        self.assertEqual((run["state"], run["to"]), ("available", "0.5.0"))
        command, options = self.calls.pop()
        self.assertEqual(
            command[1:],
            [
                str(self.root / "scripts/update.py"),
                "--check",
                "--status",
                str(self.path),
            ],
        )
        self.assertEqual(options["env"]["LEDGER_DIR"], str(self.root / "ledger"))
        self.assertNotIn("VIRTUAL_ENV", options["env"])
        for target in (None, "0.4.9", "0.6.0"):
            with self.assertRaisesRegex(ValueError, "Check for updates again"):
                maintenance.request({"action": "install", "to": target})
        self.assertEqual(self.calls, [])
        run = maintenance.request({"action": "install", "to": "0.5.0"})["run"]
        self.assertEqual((run["action"], run["state"]), ("install", "running"))
        command = self.calls[0][0]
        self.assertEqual(command[:4], ["systemd-run", "--user", "--quiet", "--collect"])
        self.assertIn("--unit=example-expenses-update.service", command)
        self.assertIn(f"--setenv=LEDGER_DIR={self.root / 'ledger'}", command)
        self.assertEqual(
            command[-5:], ["--yes", "--to", "v0.5.0", "--status", str(self.path)]
        )
        for action in ("check", "install", "restart"):
            with self.assertRaisesRegex(ValueError, "already running"):
                maintenance.request({"action": action, "to": "0.5.0"})

    def test_the_update_does_not_run_in_the_environment_it_replaces(self):
        own = str(Path(sys.prefix) / "bin")
        self.addCleanup(os.environ.__setitem__, "PATH", os.environ["PATH"])
        os.environ["PATH"] = os.pathsep.join((own, "/usr/bin", "/bin"))
        self.assertEqual(self.maintenance().environment()["PATH"], "/usr/bin:/bin")

    def test_a_check_without_a_result_is_reported(self):
        maintenance = self.maintenance()
        run = maintenance.request({"action": "check"})["run"]
        self.assertEqual((run["state"], run["message"]), ("failed", "Not permitted."))
        # It can be tried again.
        self.result = dict(state="current")
        self.assertEqual(
            maintenance.request({"action": "check"})["run"]["state"], "current"
        )

    def test_one_check_at_a_time(self):
        held = []
        maintenance = self.maintenance(start=held.append)
        maintenance.request({"action": "check"})
        with self.assertRaisesRegex(ValueError, "already running"):
            maintenance.request({"action": "check"})
        self.assertEqual(len(held), 1)

    def test_an_update_that_cannot_start_or_dies_is_reported(self):
        self.record(action="check", state="available", to="0.5.0", installed="0.4.0")
        self.returncode = 1
        run = self.maintenance().request({"action": "install", "to": "0.5.0"})["run"]
        self.assertEqual(run["state"], "failed")
        self.assertEqual(
            run["message"], "The update could not be started: Not permitted."
        )
        self.record(action="install", state="running")
        self.active = "inactive"
        run = self.maintenance().status()["run"]
        self.assertEqual(run["state"], "failed")
        self.assertIn("example-expenses-update.service", run["message"])

    def test_an_update_goes_on_while_the_server_restarts(self):
        self.record(action="install", state="running", to="0.5.0", step="Restarting")
        self.assertEqual(self.maintenance().status()["run"]["state"], "running")
        self.record(state="done")
        (self.root / "VERSION").write_text("0.5.0\n")
        self.assertEqual(self.maintenance().status()["run"]["state"], "done")

    def test_a_result_is_dropped_once_make_update_changed_the_version(self):
        for values in (
            dict(action="install", state="done", to="0.5.0", installed="0.4.0"),
            dict(action="check", state="available", to="0.6.0", installed="0.5.0"),
            dict(action="check", state="current", installed="0.5.0"),
            dict(action="install", state="failed", to="0.5.0", installed="0.4.0"),
        ):
            with self.subTest(**values):
                self.path.unlink(missing_ok=True)
                self.record(**values)
                (self.root / "VERSION").write_text("0.5.0\n")
                self.assertIsNotNone(self.maintenance().status()["run"])
                (self.root / "VERSION").write_text("0.6.0\n")
                self.assertEqual(
                    self.maintenance().status(),
                    {"manage": True, "latest": None, "run": None},
                )
        with self.assertRaisesRegex(ValueError, "Check for updates again"):
            self.maintenance().request({"action": "install", "to": "0.6.0"})

    def test_the_release_that_the_daily_check_found_can_be_installed(self):
        self.record(action="check", state="available", to="0.10.0", installed="0.4.0")
        maintenance = self.maintenance()
        self.assertEqual(maintenance.status("0.9.0")["latest"], "0.10.0")
        self.assertEqual(maintenance.status("0.11.0")["latest"], "0.11.0")
        with self.assertRaisesRegex(ValueError, "Check for updates again"):
            maintenance.request({"action": "install", "to": "0.10.0"}, "0.11.0")
        run = maintenance.request({"action": "install", "to": "0.11.0"}, "0.11.0")[
            "run"
        ]
        self.assertEqual((run["state"], run["to"]), ("running", "0.11.0"))

    def test_restart_is_done_when_the_next_server_starts(self):
        maintenance = self.maintenance()
        maintenance.request({"action": "restart"})
        self.assertEqual(
            self.calls[0][0], ["systemctl", "--user", "restart", "--no-block", UNIT]
        )
        self.assertEqual(maintenance.status()["run"]["state"], "running")
        self.assertEqual(self.maintenance().status()["run"]["state"], "done")

    def test_a_restart_that_stops_its_own_command_has_not_failed(self):
        self.returncode = -15
        run = self.maintenance().request({"action": "restart"})["run"]
        self.assertEqual(run["state"], "running")
        self.returncode = 1
        self.path.unlink()
        run = self.maintenance().request({"action": "restart"})["run"]
        self.assertEqual(
            run["message"], "The server could not be restarted: Not permitted."
        )

    def test_a_check_that_a_restart_ended_is_forgotten(self):
        self.record(action="check", state="running")
        self.assertIsNone(self.maintenance().status()["run"])


class EndpointTests(Fixture):
    def test_only_an_allowed_writer_can_start_anything(self):
        with self.client(worker=False, dev=False) as client:
            self.assertFalse(client.get("/api/update").json()["manage"])
            refused = client.post("/api/update", json={"action": "restart"})
            self.assertEqual(refused.status_code, 403)
        with self.client(worker=False) as client:
            foreign = client.post(
                "/api/update",
                json={"action": "restart"},
                headers={"Origin": "https://elsewhere.example"},
            )
            self.assertEqual(foreign.status_code, 403)
            refused = client.post("/api/update", json={"action": "restart"})
            self.assertEqual(refused.status_code, 409)
            self.assertIn("make update", refused.json()["detail"])


if __name__ == "__main__":
    unittest.main()
