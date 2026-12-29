"""Check for, install and restart into releases from Settings › Installation & updates.

Only for a server that runs as the systemd user unit named in local.json. The work is
`scripts/update.py`, the same as `make update`: this module starts it and reads the
progress it records in the state directory. An update stops the server, and stopping a
unit stops everything in it, so the update runs in a transient unit of its own. It
installs only the newest release that the last check or the daily one found.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

import local_settings
import releases

CHECK_TIMEOUT = 180
FIELDS = ("action", "state", "to", "notes", "step", "message", "restored", "problems")
RUNNING = ("active", "activating", "deactivating", "reloading")


def own_unit():
    """The systemd unit this process runs in, or '' elsewhere."""
    try:
        return Path("/proc/self/cgroup").read_text().strip().rpartition("/")[2]
    except OSError:
        return ""


def start_thread(target):
    threading.Thread(target=target, name="release-check", daemon=True).start()


class Maintenance:
    def __init__(
        self,
        settings,
        *,
        run=subprocess.run,
        start=start_thread,
        clock=time.time,
        unit=own_unit,
    ):
        self.settings, self.run, self.start, self.clock = settings, run, start, clock
        self.application = Path(settings.application)
        self.path = Path(settings.state_dir) / "update-run.json"
        self.mutex, self.checking = threading.Lock(), False
        try:
            service = local_settings.service_settings(
                local_settings.read_local(self.application)
            )
        except (OSError, ValueError):
            service = None
        # A server started by hand is not the one that restarting the unit would restart.
        self.service = (
            service[1]
            if service and service[0] == "systemd" and unit() == service[1]
            else None
        )
        if self.service:
            self.job = self.service.removesuffix(".service") + "-update.service"
            record = self.read()
            if record.get("state") == "running" and record["action"] != "install":
                if record["action"] == "restart":
                    self.write(dict(record, state="done", finished_at=self.clock()))
                else:
                    self.path.unlink()  # The check stopped with the previous server.

    def read(self):
        try:
            value = json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) and value.get("action") else {}

    def write(self, record):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".next")
        temporary.write_text(json.dumps(record) + "\n")
        temporary.replace(self.path)

    def version(self):
        return (self.application / "VERSION").read_text().strip()

    def begin(self, action, **values):
        self.write(
            dict(
                action=action,
                state="running",
                installed=self.version(),
                started_at=self.clock(),
                **values,
            )
        )

    def fail(self, message):
        self.write(
            dict(
                self.read(),
                state="failed",
                message=message,
                finished_at=self.clock(),
            )
        )

    def current(self):
        """The recorded run, after noticing an update that ended without its result."""
        record = self.read()
        if record.get("state") != "running" or record["action"] != "install":
            return record
        found = self.run(
            ["systemctl", "--user", "is-active", self.job],
            capture_output=True,
            text=True,
        )
        if found.stdout.strip() in RUNNING:
            return record
        with self.mutex:
            record = self.read()  # It may have finished between the two readings.
            if record.get("state") == "running":
                self.fail(
                    "The update stopped without a result. On the computer that runs "
                    f"AgentExpense, see journalctl --user -u {self.job}."
                )
                record = self.read()
        return record

    def shown(self):
        """The recorded run, unless `make update` has changed the version since it."""
        record = self.current()
        if not record or record.get("state") == "running":
            return record
        possible = {record.get("installed")}
        if record["action"] == "install":
            if record.get("state") == "done":
                possible = {record.get("to")}
            elif not record.get("restored"):
                possible.add(record.get("to"))
        return record if self.version() in possible else {}

    def offer(self, record, latest):
        """The newest release that the last check or the daily one found, or None."""
        found = [latest, record.get("to") if record.get("state") == "available" else ""]
        versions = [v for v in map(releases.parse, filter(None, found)) if v]
        return str(max(versions)) if versions else None

    def status(self, latest=None):
        """`latest` is the newer release that the daily check found, if it is on."""
        if not self.service:
            return {"manage": False}
        record = self.shown()
        return {
            "manage": True,
            "latest": self.offer(record, latest),
            "run": {key: record[key] for key in FIELDS if key in record} or None,
        }

    def environment(self):
        # The update replaces this server's own Python environment, so it must not run in it.
        own = Path(sys.prefix) / "bin"
        return {
            "PATH": os.pathsep.join(
                folder
                for folder in os.environ.get("PATH", os.defpath).split(os.pathsep)
                if folder and Path(folder) != own
            ),
            "LEDGER_DIR": str(self.settings.ledger),
            "GIT_TERMINAL_PROMPT": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def inherited(self):
        """This server's environment for a command that must not run in the server's own."""
        return {
            **{
                name: value
                for name, value in os.environ.items()
                if name != "VIRTUAL_ENV" and not name.startswith("EXPENSES_")
            },
            **self.environment(),
        }

    def command(self, *options):
        python = shutil.which("python3", path=self.environment()["PATH"])
        return [
            python or "python3",
            str(self.application / "scripts/update.py"),
            *options,
            "--status",
            str(self.path),
        ]

    def request(self, body, latest=None):
        """Start what the owner chose; its progress is in `status`."""
        if not self.service:
            raise ValueError(
                "This server can’t update itself. Run make update on the computer that runs it."
            )
        action = body.get("action")
        offered = self.offer(self.shown(), latest)
        with self.mutex:
            record = self.read()
            if self.checking or record.get("state") == "running":
                raise ValueError(
                    "A check, update or restart is already running. Wait for it to finish."
                )
            if action == "check":
                self.begin("check")
                self.checking = True
            elif action == "install":
                if not offered or body.get("to") != offered:
                    raise ValueError("Check for updates again before installing.")
                self.install(offered)
            elif action == "restart":
                self.begin("restart")
                self.launch(
                    ["systemctl", "--user", "restart", "--no-block", self.service],
                    "The server could not be restarted",
                )
            else:
                raise ValueError("Choose check, install or restart.")
        if action == "check":
            self.start(self.check)
        return self.status(latest)

    def check(self):
        message = None
        try:
            result = self.run(
                self.command("--check"),
                cwd=self.application,
                env=self.inherited(),
                capture_output=True,
                text=True,
                timeout=CHECK_TIMEOUT,
            )
            message = (result.stderr or result.stdout).strip()[-300:]
        except subprocess.TimeoutExpired:
            message = "The check took too long. Try again later."
        except OSError as exc:
            message = str(exc)
        finally:
            with self.mutex:
                self.checking = False
                if self.read().get("state") == "running":
                    self.fail(message or "The check ended without a result.")

    def install(self, target):
        environment = [
            f"--setenv={name}={value}" for name, value in self.environment().items()
        ]
        self.begin("install", to=target, step="Starting")
        self.launch(
            [
                *("systemd-run", "--user", "--quiet", "--collect"),
                f"--unit={self.job}",
                f"--working-directory={self.application}",
                # A stop request reaches only the updater, which then puts everything back.
                "--property=KillMode=mixed",
                "--property=TimeoutStopSec=600",
                *environment,
                "--",
                *self.command("--yes", "--to", "v" + target),
            ],
            "The update could not be started",
        )

    def launch(self, command, problem):
        try:
            result = self.run(command, capture_output=True, text=True)
        except OSError as exc:
            detail = str(exc)
        else:
            # Stopping this server also stops the command that asked for it, which then
            # reports the signal. The next server records the restart.
            if result.returncode <= 0:
                return
            detail = (result.stderr or result.stdout).strip()
        self.fail(f"{problem}: {detail[-300:] or 'no reason was given'}")
