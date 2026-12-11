"""Exercise the real detached supervisor with shell doubles, never a browser."""

import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from test_browser_box import box
from browser_box_lifecycle import process_identity

if os.environ.get("BROWSER_BOX_SLOW_TESTS") != "1":
    # Starts real controller, guest and client processes; make test-browser-box sets this.
    raise unittest.SkipTest(
        "slow browser-box process tests run with make test-browser-box"
    )


class GuestSupervisorTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(
            os.environ.get("EXPENSES_TEST_TMP", "/tmp/agentexpense-browser-box")
        )
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.script = self.root / "case.sh"
        self.collector = self.root / "collect.py"
        self.collector.write_text("pass\n")
        self.addCleanup(self.stop_guest)

    def command(self, action, timeout=30):
        return [
            sys.executable,
            "-B",
            str(box.TOOLS / "guest_case.py"),
            action,
            "--root",
            str(self.runtime),
            "--script",
            str(self.script),
            "--collector",
            str(self.collector),
            "--timeout",
            str(timeout),
        ]

    def read_status(self):
        result = subprocess.run(
            self.command("status"),
            text=True,
            capture_output=True,
            check=True,
            timeout=5,
        )
        return json.loads(result.stdout)

    def finished(self):
        deadline = time.monotonic() + 9
        while time.monotonic() < deadline:
            state = self.read_status()
            if state["state"] == "finished":
                return state
            time.sleep(0.05)
        self.fail("Guest did not finish within its offline watchdog bound")

    def stop_guest(self):
        subprocess.run(self.command("stop"), capture_output=True, timeout=5)
        try:
            pid = json.loads((self.runtime / "started.json").read_text())[
                "supervisor_pid"
            ]
        except FileNotFoundError:
            return
        deadline = time.monotonic() + 6
        while process_identity(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        if process_identity(pid):
            os.kill(pid, signal.SIGKILL)

    def test_launch_is_detached_idempotent_and_output_never_uses_exec_pipe(self):
        self.script.write_text(
            "touch " + shlex.quote(str(self.runtime / "test.started")) + "\n"
            "echo start >> "
            + shlex.quote(str(self.runtime / "starts"))
            + "\n"
            + shlex.quote(sys.executable)
            + " -c 'print(\"x\"*2000000)'\nsleep .2\n"
        )
        first = subprocess.run(
            self.command("launch"),
            capture_output=True,
            text=True,
            check=True,
            timeout=2,
        )
        second = subprocess.run(
            self.command("launch"),
            capture_output=True,
            text=True,
            check=True,
            timeout=2,
        )
        self.assertEqual(
            json.loads(first.stdout)["supervisor_pid"],
            json.loads(second.stdout)["supervisor_pid"],
        )
        self.assertEqual(self.finished()["outcome"], "passed")
        self.assertEqual((self.runtime / "starts").read_text(), "start\n")
        self.assertGreater((self.runtime / "run.log").stat().st_size, 2000000)
