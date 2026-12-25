"""make update's decisions and its service restart, with a controlled clock and fake commands.

The end-to-end update between tagged releases is test_update.py (make test-update).
"""

from argparse import Namespace
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import StringIO
import json
from pathlib import Path
import plistlib
import sys
import tempfile
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

APPLICATION = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(APPLICATION / "scripts"))
import releases  # noqa: E402
import update  # noqa: E402
from ledger.ledger_lock import ledger_contended  # noqa: E402


class Clock:
    def __init__(self):
        self.now, self.sleeps = 0.0, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class ServiceTests(unittest.TestCase):
    def test_systemd_reads_quoted_ledger_path(self):
        def run(command, **options):
            self.assertEqual(
                command,
                [
                    "systemctl",
                    "--user",
                    "show",
                    "-p",
                    "Environment",
                    "--value",
                    "expense-dashboard.service",
                ],
            )
            return SimpleNamespace(
                returncode=0,
                stdout='OTHER=setting "LEDGER_DIR=/tmp/fictional ledger"\n',
            )

        service = update.Service("systemd", "expense-dashboard.service", run=run)
        self.assertEqual(service.ledger_path(), Path("/tmp/fictional ledger").resolve())

    def test_launchd_reads_ledger_from_loaded_plist(self):
        with tempfile.TemporaryDirectory() as folder:
            definition = Path(folder) / "fictional service.plist"
            definition.write_bytes(
                plistlib.dumps(
                    {"EnvironmentVariables": {"LEDGER_DIR": "/tmp/fictional ledger"}}
                )
            )

            def run(command, **options):
                self.assertEqual(
                    command, ["launchctl", "print", "gui/501/org.example.agentexpense"]
                )
                return SimpleNamespace(returncode=0, stdout=f"\tpath = {definition}\n")

            service = update.Service(
                "launchd", "org.example.agentexpense", run=run, uid=501
            )
            self.assertEqual(
                service.ledger_path(), Path("/tmp/fictional ledger").resolve()
            )

    def test_unreadable_service_is_a_refusal(self):
        def run(command, **options):
            return SimpleNamespace(returncode=1, stdout="")

        service = update.Service("systemd", "expense-dashboard.service", run=run)
        with self.assertRaisesRegex(
            update.Refusal, "expense-dashboard.service could not be inspected"
        ):
            service.ledger_path()

    def service(self, kind, states, *, restart_code=0, port="", healthy=None):
        self.clock, self.commands = Clock(), []
        states = iter(states)

        def run(command, **options):
            if command[2] == "show":
                return SimpleNamespace(returncode=0, stdout=port + "\n")
            self.commands.append(command)
            if command[1:3] in (["--user", "restart"], ["kickstart", "-k"]):
                return SimpleNamespace(
                    returncode=restart_code,
                    stdout="",
                    stderr="Unit not found.\n" if restart_code else "",
                )
            # launchd's definition is read once more after the last state.
            state = next(states, "running")
            if kind == "systemd":
                return SimpleNamespace(
                    returncode=0 if state == "active" else 3,
                    stdout=state + "\n",
                    stderr="",
                )
            if state is None:
                return SimpleNamespace(
                    returncode=113, stdout="", stderr="Could not find service"
                )
            return SimpleNamespace(
                returncode=0,
                stdout=f"gui/501/x = {{\n\tstate = {state}\n}}\n",
                stderr="",
            )

        name = (
            "expense-dashboard.service"
            if kind == "systemd"
            else "org.example.agentexpense"
        )
        return update.Service(
            kind,
            name,
            run=run,
            clock=self.clock,
            sleep=self.clock.sleep,
            uid=501,
            healthy=healthy,
        )

    def test_a_running_service_must_also_answer(self):
        answers, ports = iter([False, False, True]), []

        def healthy(port):
            ports.append(port)
            return next(answers)

        self.service(
            "systemd", ["active"] * 10, port="EXPENSES_PORT=8791", healthy=healthy
        ).restart()
        self.assertEqual(ports, [8791] * 3)
        service = self.service(
            "systemd",
            ["active"] * 10,
            port="EXPENSES_PORT=8791",
            healthy=lambda _: False,
        )
        with self.assertRaisesRegex(
            update.UpdateError, "did not answer on port 8791 within 60 seconds"
        ):
            service.restart()

    def test_health_reads_the_server_itself(self):
        class Health(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok": true}' if self.path == "/api/health" else b"")

            def log_message(self, format, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Health)
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            self.assertTrue(update.Service.server_answers(server.server_port))
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
        self.assertFalse(update.Service.server_answers(server.server_port))

    def test_systemd_waits_until_the_unit_stays_active(self):
        self.service(
            "systemd",
            [
                "activating",
                "activating",
                "active",
                "activating",
                *["active"] * 10,
            ],
        ).restart()
        self.assertEqual(
            self.commands[0],
            ["systemctl", "--user", "restart", "expense-dashboard.service"],
        )
        self.assertEqual(
            self.commands[1:],
            [["systemctl", "--user", "is-active", "expense-dashboard.service"]] * 14,
        )
        # Ten consecutive active readings, one second apart; a dip starts the count again.
        self.assertEqual(self.clock.sleeps, [1.0] * 13)

    def test_launchd_kickstarts_the_agent_and_reads_its_state(self):
        self.service("launchd", ["waiting", *["running"] * 10]).restart()
        self.assertEqual(
            self.commands[0],
            ["launchctl", "kickstart", "-k", "gui/501/org.example.agentexpense"],
        )
        self.assertEqual(
            self.commands[1], ["launchctl", "print", "gui/501/org.example.agentexpense"]
        )
        self.assertEqual(self.clock.sleeps, [1.0] * 10)

    def test_launchd_sqlite_maintenance_unloads_and_reloads_the_definition(self):
        commands = []
        clock = Clock()

        def run(command, **options):
            commands.append(command)
            return SimpleNamespace(
                returncode=0,
                stdout="path = /private/tmp/test-expenses.plist\nstate = running\n",
                stderr="",
            )

        service = update.Service(
            "launchd",
            "org.example.agentexpense",
            run=run,
            uid=501,
            clock=clock,
            sleep=clock.sleep,
        )
        self.assertTrue(service.stop())
        service.restart()
        self.assertEqual(
            [command[1] for command in commands],
            # The last print reads the definition for the server's port.
            ["print", "bootout", "bootstrap", "kickstart", *["print"] * 11],
        )
        self.assertEqual(commands[2][-1], "/private/tmp/test-expenses.plist")

    def test_gives_up_after_thirty_seconds_without_a_steady_service(self):
        service = self.service("systemd", ["activating"] * 100)
        with self.assertRaisesRegex(
            update.UpdateError, "not running steadily 30 seconds after its restart"
        ):
            service.restart()
        self.assertEqual(self.clock.now, 30.0)
        self.assertEqual(self.clock.sleeps, [1.0] * 30)
        self.assertEqual(len(self.commands), 1 + 31)

    def test_a_failed_or_missing_service_stops_at_once(self):
        for kind, states in (
            ("systemd", ["failed"]),
            ("systemd", ["inactive"]),
            ("launchd", [None]),
        ):
            with self.subTest(kind=kind, states=states):
                service = self.service(kind, states)
                with self.assertRaisesRegex(
                    update.UpdateError, "stopped after its restart"
                ):
                    service.restart()
                self.assertEqual(self.clock.sleeps, [])

    def test_a_refused_restart_is_reported(self):
        with self.assertRaisesRegex(
            update.UpdateError, "did not restart: Unit not found."
        ):
            self.service("systemd", [], restart_code=5).restart()
        self.assertEqual(self.clock.sleeps, [])


class Format3UpdateTests(unittest.TestCase):
    snapshot: Path
    marker: str

    def apply(self, *, failure=None, late_write=False, restore_fails=False):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name).resolve()
        (root / "drafts").mkdir()
        self.fence = root / ".format3/update"
        self.fence.parent.mkdir()
        self.revision = root / "revision"
        self.revision.write_text("before-upgrade")
        self.release = "previous"
        self.restarts, self.makes = [], []
        state, clock = "active", Clock()
        self.output = StringIO()

        def checkout(release):
            self.assertTrue(self.fence.is_file())
            self.release = release

        def revision():
            if self.release == "new" and (self.checked or self.stopped_after_restart):
                self.assertTrue(self.fence.is_file())
                self.assertTrue(ledger_contended(root))
            return self.revision.read_text()

        self.checked = self.stopped_after_restart = False
        app = SimpleNamespace(
            state=lambda: {"commit": "previous", "branch": None},
            checkout=checkout,
            restore=lambda previous: checkout(previous["commit"]),
        )
        ledger = SimpleNamespace(root=root, commit=revision)
        self.result = lambda: json.loads((root / "status.json").read_text())

        def run(command, **options):
            nonlocal state
            action = command[2]
            if action == "is-active":
                if self.release == "new" and state in ("active", "activating"):
                    self.assertTrue(self.snapshot.is_dir())
                return SimpleNamespace(returncode=0, stdout=state + "\n")
            if action == "show":
                return SimpleNamespace(returncode=0, stdout="LEDGER_DIR=/ledger\n")
            if action == "stop":
                if self.release == "new":
                    self.assertFalse(self.fence.exists())
                    if late_write:
                        # A writer can commit just before rollback reacquires the lock.
                        with update.ledger_lock(root):
                            self.revision.write_text("saved-after-upgrade")
                    self.stopped_after_restart = True
                state = "inactive"
            else:
                self.assertEqual(action, "restart")
                self.restarts.append(self.release)
                self.assertEqual(self.snapshot.is_dir(), failure != "checkpoint")
                if self.fence.exists():
                    # The manager accepted the restart, but server startup hit the fence.
                    state = "failed"
                    return SimpleNamespace(returncode=0, stdout="")
                if failure == "inactive" and self.release == "new":
                    return SimpleNamespace(returncode=0, stdout="")
                state = "activating" if failure and self.release == "new" else "active"
            return SimpleNamespace(returncode=0, stdout="")

        def sleep(seconds):
            if failure == "interrupt" and self.release == "new":
                raise KeyboardInterrupt
            clock.sleep(seconds)

        service = update.Service(
            "systemd", "test.service", run=run, clock=clock, sleep=sleep
        )
        updater = update.Updater(
            Namespace(yes=True),
            application=root,
            environ={},
            out=self.output,
            service_factory=lambda *_: service,
            status=update.Status(root / "status.json", clock=lambda: 5),
        )

        def sqlite_tool(action, source, destination):
            if action == "publish-update":
                self.snapshot = destination / "sealed"
                self.snapshot.mkdir()
                (self.snapshot / "revision").write_text(revision())
                self.marker = f"{self.snapshot.relative_to(root)}\n"
                self.fence.write_text(self.marker)
                if failure == "checkpoint":
                    raise KeyboardInterrupt
                return self.snapshot
            self.assertEqual(action, "restore-update")
            self.assertEqual(source, self.snapshot)
            self.assertEqual(destination, root)
            self.assertEqual(self.fence.read_text(), self.marker)
            if restore_fails:
                raise update.UpdateError("SQLite restore-update failed.")
            self.revision.write_text((source / "revision").read_text())
            return None

        def make(target, *, step, environ=None):
            self.makes.append((self.release, target))
            self.assertTrue(self.fence.is_file())
            if target == "upgrade-ledger":
                self.revision.write_text("after-upgrade")

        def sqlite_checks(_root):
            self.assertTrue(self.fence.is_file())
            if failure == "checks" and self.release == "new":
                raise update.UpdateError("Installation check failed.")

        def frontend_problem(_version, _application):
            self.assertTrue(self.fence.is_file())
            self.checked = True

        with (
            patch.object(updater, "make", make),
            patch.object(updater, "sqlite_tool", sqlite_tool),
            patch.object(updater, "sqlite_checks", sqlite_checks),
            patch.object(update.check_version, "frontend_problem", frontend_problem),
            patch.object(update.core_wheel, "restore"),
        ):
            return updater.apply_release(
                app,
                "new",
                ledger,
                ("systemd", "test.service"),
                releases.Version("0.3.2"),
                releases.Version("0.3.3"),
                "origin",
                root / "wheel",
            )

    def test_startup_opens_the_store_before_the_checkpoint_is_removed(self):
        self.assertEqual(self.apply(), 0, self.output.getvalue())
        self.assertEqual(self.restarts, ["new"])
        self.assertEqual(self.revision.read_text(), "after-upgrade")
        self.assertFalse(self.fence.exists())
        self.assertFalse(self.snapshot.parent.exists())

    def test_the_result_is_recorded_for_the_page(self):
        self.apply()
        self.assertEqual(
            self.result(),
            {"step": "Restarting the server", "state": "done", "finished_at": 5},
        )
        self.apply(failure="checks")
        result = self.result()
        self.assertEqual(
            (result["state"], result["message"], result["restored"]),
            ("failed", "Installation check failed.", True),
        )
        self.apply(failure="checks", restore_fails=True)
        self.assertFalse(self.result()["restored"])
        self.assertIn("SQLite restore-update failed.", self.result()["problems"][0])

    def test_an_interrupted_checkpoint_leaves_the_server_running_and_writable(self):
        with self.assertRaisesRegex(
            update.UpdateError, "before installing anything. The server was started"
        ):
            self.apply(failure="checkpoint")
        self.assertEqual(self.restarts, ["previous"])
        self.assertEqual(self.revision.read_text(), "before-upgrade")
        self.assertFalse(self.fence.exists())
        self.assertFalse(self.snapshot.parent.exists())

    def test_an_unfinished_update_is_refused_and_keeps_its_fence(self):
        self.apply(failure="checks", restore_fails=True)
        updater = update.Updater(
            Namespace(yes=True), application=APPLICATION, environ={}
        )
        with self.assertRaisesRegex(update.Refusal, "earlier update did not finish"):
            updater.apply_release(
                SimpleNamespace(state=lambda: {"commit": "previous", "branch": None}),
                "new",
                SimpleNamespace(root=self.fence.parents[1]),
                None,
                releases.Version("0.3.2"),
                releases.Version("0.3.3"),
                "origin",
                None,
            )
        self.assertEqual(self.fence.read_text(), self.marker)

    def test_only_the_first_interrupt_stops_the_work(self):
        updater = update.Updater(
            Namespace(yes=True), application=APPLICATION, environ={}
        )
        with self.assertRaises(KeyboardInterrupt):
            updater.interrupted()
        updater.holding = True
        updater.interrupted()

    def test_failed_restart_restores_an_unmoved_ledger_and_restarts(self):
        for failure in ("timeout", "inactive"):
            with self.subTest(failure=failure):
                self.assertEqual(self.apply(failure=failure), 1)
                self.assertEqual(self.restarts, ["new", "previous"])
                self.assertTrue(self.stopped_after_restart)
                self.assertEqual(self.release, "previous")
                self.assertEqual(self.revision.read_text(), "before-upgrade")
                self.assertFalse(self.fence.exists())
                self.assertFalse(self.snapshot.parent.exists())

    def test_failed_or_interrupted_restart_preserves_a_late_write(self):
        for failure in ("timeout", "interrupt"):
            with self.subTest(failure=failure):
                self.assertEqual(self.apply(failure=failure, late_write=True), 1)
                self.assertEqual(self.restarts, ["new"])
                self.assertTrue(self.stopped_after_restart)
                self.assertEqual(self.release, "previous")
                self.assertIn(("previous", "install"), self.makes)
                self.assertIn(("previous", "build-frontend"), self.makes)
                self.assertEqual(self.revision.read_text(), "saved-after-upgrade")
                self.assertEqual(self.fence.read_text(), self.marker)
                self.assertEqual(
                    (self.snapshot / "revision").read_text(), "before-upgrade"
                )
                self.assertIn("the ledger moved on", self.output.getvalue())
                self.assertIn(str(self.snapshot), self.output.getvalue())
                self.assertIn("SQLite writes remain fenced", self.output.getvalue())
                self.assertIn("was left stopped", self.output.getvalue())
                if failure == "interrupt":
                    self.assertIn("Interrupted.", self.output.getvalue())

    def test_failure_before_restart_restores_the_checkpoint(self):
        self.assertEqual(self.apply(failure="checks"), 1)
        self.assertEqual(self.restarts, ["previous"])
        self.assertEqual(self.release, "previous")
        self.assertEqual(self.revision.read_text(), "before-upgrade")
        self.assertFalse(self.fence.exists())
        self.assertFalse(self.snapshot.parent.exists())

    def test_an_incomplete_rollback_says_what_is_fenced_and_stopped(self):
        self.assertEqual(self.apply(failure="checks", restore_fails=True), 1)
        self.assertEqual(self.restarts, [])
        self.assertEqual(self.fence.read_text(), self.marker)
        self.assertTrue(self.snapshot.is_dir())
        output = self.output.getvalue()
        self.assertIn("NOT restored: ledger restored to its checkpoint", output)
        self.assertIn(
            f"SQLite writes remain fenced: every save is refused until recovery is finished. Sealed checkpoint: {self.snapshot}",
            output,
        )
        self.assertIn("was left stopped", output)


class EnvironmentTests(unittest.TestCase):
    def test_refuses_a_ledger_of_json_files(self):
        root = APPLICATION / "fixtures/ledgers/asha"
        with self.assertRaisesRegex(
            update.Refusal, "Convert it with AgentExpense 0.3.17 first"
        ):
            update.Ledger(root)

    def test_refuses_a_shell_ledger_different_from_the_service_ledger(self):
        with tempfile.TemporaryDirectory() as folder:
            ledger = Path(folder) / "shell"
            service = SimpleNamespace(
                ledger_path=lambda: Path(folder) / "service",
                describe=lambda: "The configured service",
            )
            updater = update.Updater(
                Namespace(yes=True),
                application=folder,
                environ={"LEDGER_DIR": str(ledger)},
                service_factory=lambda *_: service,
            )
            with self.assertRaisesRegex(update.Refusal, "LEDGER_DIR.*differs"):
                updater.ledger_root(("systemd", "expense-dashboard.service"))

    def test_each_make_run_is_its_own(self):
        # make passes command-line variables on in MAKEFLAGS; ARGS=--yes must not reach upgrade-ledger.
        environ = {
            "MAKEFLAGS": " -- ARGS=--yes",
            "MFLAGS": "",
            "MAKEOVERRIDES": "${-*-command-variables-*-}",
            "MAKELEVEL": "1",
            "ARGS": "--yes",
            "PATH": "/bin",
            "LEDGER_DIR": "/ledger",
        }
        updater = update.Updater(
            Namespace(yes=True), application=APPLICATION, environ=environ
        )
        self.assertEqual(updater.environ, {"PATH": "/bin", "LEDGER_DIR": "/ledger"})


class ChooseTests(unittest.TestCase):
    TAGS = ["v0.1.0", "v0.2.0", "v0.3.0-rc.1", "nightly"]

    def choose(self, current="0.1.0", **options):
        arguments = Namespace(
            **{"to": None, "pre": False, "yes": True, "remote": None, **options}
        )
        app = SimpleNamespace(tags=lambda: self.TAGS)
        return update.Updater(arguments, application=APPLICATION, environ={}).choose(
            app, releases.Version(current)
        )

    def test_newest_release_above_the_installed_one(self):
        self.assertEqual(str(self.choose()), "0.2.0")
        self.assertIsNone(self.choose("0.2.0"))
        self.assertEqual(str(self.choose("0.2.0", pre=True)), "0.3.0-rc.1")

    def test_explicit_target(self):
        self.assertEqual(str(self.choose(to="v0.2.0")), "0.2.0")
        self.assertEqual(str(self.choose(to="0.2.0")), "0.2.0")
        for target, message in (
            ("v0.1.0", "already installed"),
            ("v0.9.0", "no release tag v0.9.0"),
            ("latest", "not a release version"),
        ):
            with (
                self.subTest(target=target),
                self.assertRaisesRegex(update.Refusal, message),
            ):
                self.choose(to=target)
        with self.assertRaisesRegex(
            update.Refusal,
            "v0.1.0 is older than the installed 0.2.0; make update never downgrades",
        ):
            self.choose("0.2.0", to="v0.1.0")


if __name__ == "__main__":
    unittest.main()
