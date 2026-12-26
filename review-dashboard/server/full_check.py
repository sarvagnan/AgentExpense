"""Run the full checks from Settings › Installation & updates.

The same two commands as in a terminal, each in its own process: `make doctor` (this
computer) and `make verify-data` (the whole ledger, then hledger when it is installed).
They read a leased export, so saving goes on meanwhile. Results stay in memory until the
server stops: a saved result would only look newer than it is.
"""

import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading

from agent import now

TIMEOUT = 600


def start_thread(target):
    threading.Thread(target=target, name="full-check", daemon=True).start()


class FullCheck:
    def __init__(
        self, settings, environment, *, run=subprocess.run, start=start_thread
    ):
        self.settings, self.environment = settings, environment
        self.run, self.start = run, start
        self.scripts = Path(settings.application) / "scripts"
        self.mutex, self.running, self.result = threading.Lock(), False, None

    def status(self):
        return {"running": self.running, "result": self.result}

    def request(self):
        with self.mutex:
            if self.running:
                return self.status()
            self.running = True
        self.start(self.check)
        return self.status()

    def check(self):
        try:
            self.result = {
                "finished_at": now(),
                "computer": self.computer(),
                "ledger": self.ledger(),
            }
            self.result["finished_at"] = now()
        finally:
            self.running = False

    def command(self, *command):
        """The finished command, or in plain words why it has no result."""
        try:
            return self.run(
                list(map(str, command)),
                cwd=self.settings.application,
                env=self.environment(),
                capture_output=True,
                text=True,
                timeout=TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return f"The check didn’t finish within {TIMEOUT // 60} minutes."
        except OSError as exc:
            return f"The check could not start: {exc}"

    def computer(self):
        # The computer's own Python, which is one of the things it checks.
        python = shutil.which("python3", path=self.environment()["PATH"]) or "python3"
        done = self.command(python, self.scripts / "doctor.py", "--json")
        if isinstance(done, str):
            return {"ok": False, "rows": [], "message": done}
        try:
            rows = json.loads(done.stdout)
        except ValueError:
            return {"ok": False, "rows": [], "message": ending(done)}
        return {"ok": done.returncode == 0, "rows": rows, "message": ""}

    def ledger(self):
        done = self.command(
            sys.executable,
            self.scripts / "ledger/second_check.py",
            "verify",
            "--root",
            self.settings.ledger,
        )
        if isinstance(done, str):
            return {"ok": False, "message": done}
        return {
            "ok": done.returncode == 0,
            "message": done.stdout.strip() if done.returncode == 0 else ending(done),
        }


def ending(done):
    """The end of what a failed command said, where a Python error puts its reason."""
    return (done.stderr or done.stdout).strip()[-1500:] or "It gave no reason."
