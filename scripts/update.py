"""Update AgentExpense to a newer release tag, upgrade the ledger, and roll back on failure.

`make update` (or `make update ARGS="--yes"`). The steps, as docs/RELEASING.md describes:

1. `make doctor`; stop on blocking problems.
2. Refuse when the application checkout has local changes or commits that the release
   doesn't contain. Customisations belong in the ledger or the ignored local.json.
3. Fetch tags from the configured remote, pick the newest release above VERSION
   (pre-releases only with --pre) and show the changelog sections in between.
4. Ask for confirmation unless --yes.
5. Check out the release, detached at its tag (`jj new <tag>` in a jj-colocated clone,
   `git switch --detach <tag>` in a git clone), then reinstall dependencies that differ
   from the release's lockfiles, and the release's Rust wheel and page (`make install`).
6. `make doctor` for the release, then `make upgrade-ledger` for the selected ledger.
7. `make update-checks`: version agreement and the release's page, plus
   `make verify-data` and dashboard data generation when a ledger is selected.
8. Lift the SQLite maintenance fence before restarting a configured server, then
   wait until it stays up before discarding the checkpoint.
9. On any failure after checkout: return to the previous checkout, reinstall its
   dependencies, native wheel and page, and restore the ledger if its revision permits.
   Restart the service when rollback leaves it safe to run.

`--check` stops after step 3. `--status FILE` also records the progress and the result in
FILE for the dashboard, which starts both from Settings (server/maintenance.py).

Git fetch reads the configured remote. Dependency installation can also fetch
the release's wheel and page, and packages from their usual sources.
"""

from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener
from xml.parsers.expat import ExpatError

APPLICATION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APPLICATION / "scripts"))
import check_version  # noqa: E402
import local_settings  # noqa: E402
import releases  # noqa: E402
import core_wheel  # noqa: E402
import release_page  # noqa: E402
from ledger.ledger_lock import ledger_lock  # noqa: E402

CUSTOMISATIONS = (
    "Customisations belong in your ledger (its AGENTS.md, rules and settings) or in the "
    "application's ignored local.json, not in application files."
)
JJ = ("jj", "--config", "snapshot.max-new-file-size=0")


class UpdateError(Exception):
    """A failure to report; nothing after checkout has happened yet unless rollback says so."""


class Refusal(UpdateError):
    """make update refuses before changing anything."""


def output(command, cwd, environ=None, check=True):
    result = subprocess.run(
        command, cwd=cwd, env=environ, capture_output=True, text=True
    )
    if check and result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise UpdateError(
            f"{' '.join(command[:3])} failed" + (f": {detail[-1]}" if detail else ".")
        )
    # Keep leading spaces: git status --porcelain columns start with one.
    return result.stdout.rstrip() if check else result


class Status:
    """The progress and result of this run, as JSON in --status FILE; nothing without it."""

    def __init__(self, path=None, *, clock=time.time):
        self.path, self.clock = Path(path) if path else None, clock
        self.record = {}
        if self.path:
            try:
                value = json.loads(self.path.read_text())
                self.record = value if isinstance(value, dict) else {}
            except (OSError, ValueError):
                pass

    def write(self, **changes):
        self.record.update(changes)
        if not self.path:
            return
        try:
            temporary = self.path.with_suffix(".updating")
            temporary.write_text(json.dumps(self.record) + "\n")
            temporary.replace(self.path)
        except OSError as exc:  # The update matters more than its report.
            print(f"Could not record progress: {exc}", file=sys.stderr, flush=True)

    def finish(self, state, **changes):
        self.write(state=state, finished_at=self.clock(), **changes)


class Checkout:
    """The application clone: plain git, or jj colocated with git."""

    def __init__(self, root):
        self.root = Path(root)
        if not (self.root / ".git").exists():
            raise Refusal(
                "make update needs a git clone or a jj clone colocated with git; "
                f"{self.root} has no .git."
            )
        self.jj = (self.root / ".jj").is_dir()

    def git(self, *args, check=True):
        return output(("git", *args), self.root, check=check)

    def jj_run(self, *args):
        return output((*JJ, *args), self.root)

    def local_changes(self):
        if self.jj:
            return self.jj_run("diff", "-r", "@", "--name-only").splitlines()
        return [
            line[3:]
            for line in self.git(
                "status", "--porcelain", "--untracked-files=normal"
            ).splitlines()
        ]

    def current(self):
        if self.jj:
            parents = self.jj_run(
                "log", "-r", "@-", "--no-graph", "-T", 'commit_id ++ "\\n"'
            ).split()
            if len(parents) != 1:
                raise Refusal(
                    "The working-copy commit has more than one parent; make update needs a single checkout."
                )
            return parents[0]
        return self.git("rev-parse", "HEAD")

    def state(self):
        """Where to return to: the commit, and the git branch when one is checked out."""
        branch = (
            None
            if self.jj
            else (
                self.git(
                    "symbolic-ref", "-q", "--short", "HEAD", check=False
                ).stdout.strip()
                or None
            )
        )
        return {"commit": self.current(), "branch": branch}

    def fetch(self, remote):
        if self.git("remote", "get-url", remote, check=False).returncode:
            raise Refusal(
                f"There is no git remote named {remote}. Set updates.remote in local.json or pass --remote."
            )
        self.git("fetch", "--tags", "--quiet", remote)

    def tags(self):
        return self.git("tag", "--list", "v*").split()

    def commit_of(self, tag):
        return self.git(
            "rev-parse", "--verify", "--quiet", f"refs/tags/{tag}^{{commit}}"
        )

    def show(self, revision, path):
        result = self.git("show", f"{revision}:{path}", check=False)
        return result.stdout if result.returncode == 0 else None

    def contains(self, ancestor, descendant):
        return (
            self.git(
                "merge-base", "--is-ancestor", ancestor, descendant, check=False
            ).returncode
            == 0
        )

    def checkout(self, commit):
        if self.jj:
            self.jj_run("new", commit)
        else:
            self.git(
                "-c",
                "advice.detachedHead=false",
                "switch",
                "--quiet",
                "--discard-changes",
                "--detach",
                commit,
            )

    def restore(self, state):
        if self.jj:
            self.jj_run("new", state["commit"])
        elif state["branch"]:
            self.git("switch", "--quiet", "--discard-changes", state["branch"])
            if self.git("rev-parse", "HEAD") != state["commit"]:
                raise UpdateError(
                    f"branch {state['branch']} no longer points at {state['commit'][:12]}"
                )
        else:
            self.git(
                "-c",
                "advice.detachedHead=false",
                "switch",
                "--quiet",
                "--discard-changes",
                "--detach",
                state["commit"],
            )


class Ledger:
    """The selected SQLite ledger."""

    def __init__(self, root):
        from ledger_manifest import CONVERT_FIRST, sqlite_identity

        self.root = Path(root)
        if sqlite_identity(self.root, standalone=True) is None:
            raise Refusal(
                f"The ledger at {self.root} still uses the older JSON storage. {CONVERT_FIRST}"
            )

    def commit(self):
        from ledger_manifest import sqlite_identity

        # The release being installed may have changed the database's schema.
        _, incarnation, number = sqlite_identity(
            self.root, standalone=True, any_schema=True
        )
        return f"{incarnation}-{number:020}"


class Service:
    """Restart a configured systemd user unit or launchd agent and wait until it stays up."""

    timeout = 30.0
    interval = 1.0
    # Longer than a crash loop's few seconds up between RestartSec=5 waits.
    stable = 10
    # Starting reads the ledger and may finish an interrupted save first.
    answer_timeout = 60.0

    def __init__(
        self,
        kind,
        name,
        *,
        run=subprocess.run,
        clock=time.monotonic,
        sleep=time.sleep,
        uid=None,
        healthy=None,
    ):
        self.healthy = healthy or self.server_answers
        self.kind, self.name, self.run, self.clock, self.sleep = (
            kind,
            name,
            run,
            clock,
            sleep,
        )
        self.uid = os.getuid() if uid is None else uid
        self.definition = None

    def command(self, action):
        if self.kind == "systemd":
            return [
                "systemctl",
                "--user",
                "is-active" if action == "status" else action,
                self.name,
            ]
        target = f"gui/{self.uid}/{self.name}"
        if action == "stop":
            return ["launchctl", "bootout", target]
        return (
            ["launchctl", "kickstart", "-k", target]
            if action == "restart"
            else ["launchctl", "print", target]
        )

    @staticmethod
    def launchd_definition(status):
        return next(
            (
                line.strip().partition(" = ")[2]
                for line in status.splitlines()
                if line.strip().startswith("path = ")
            ),
            "",
        )

    def environment(self):
        """The variables that the service's loaded definition sets."""
        command = (
            ["systemctl", "--user", "show", "-p", "Environment", "--value", self.name]
            if self.kind == "systemd"
            else self.command("status")
        )
        result = self.run(command, capture_output=True, text=True)
        if result.returncode:
            raise ValueError("service lookup failed")
        if self.kind == "systemd":
            return dict(word.split("=", 1) for word in shlex.split(result.stdout))
        definition = Path(self.launchd_definition(result.stdout))
        if not definition.is_absolute():
            raise ValueError("missing launchd plist path")
        return plistlib.loads(definition.read_bytes()).get("EnvironmentVariables", {})

    def ledger_path(self):
        try:
            configured = self.environment().get("LEDGER_DIR")
        except (OSError, ValueError, AttributeError, ExpatError) as exc:
            raise Refusal(
                f"{self.describe()} could not be inspected for LEDGER_DIR. Check the service in local.json "
                "and its loaded definition before updating."
            ) from exc
        if configured and (
            not isinstance(configured, str) or not Path(configured).is_absolute()
        ):
            raise Refusal(f"{self.describe()} must set LEDGER_DIR to an absolute path.")
        return Path(configured).resolve() if configured else None

    def stop(self, *, cancel_restart=False):
        if self.kind == "launchd":
            status = self.run(self.command("status"), capture_output=True, text=True)
            if status.returncode:
                return False
            definition = self.launchd_definition(status.stdout)
            if not definition or not Path(definition).is_absolute():
                raise UpdateError(
                    f"{self.describe()} has no definition path for stopping and restarting it."
                )
        elif not cancel_restart and self.status() == "failed":
            return False
        result = self.run(self.command("stop"), capture_output=True, text=True)
        if result.returncode:
            raise UpdateError(
                f"{self.describe()} could not stop for SQLite maintenance."
            )
        if self.kind == "launchd":
            self.definition = definition
        return True

    def status(self):
        """'up', 'starting' or 'failed'."""
        result = self.run(self.command("status"), capture_output=True, text=True)
        if self.kind == "systemd":
            state = result.stdout.strip()
            return (
                "up"
                if state == "active"
                else "starting"
                if state in ("activating", "reloading")
                else "failed"
            )
        if result.returncode:
            return "failed"
        return (
            "up"
            if any(
                line.strip() == "state = running" for line in result.stdout.splitlines()
            )
            else "starting"
        )

    def restart(self):
        if self.definition:
            loaded = self.run(
                ["launchctl", "bootstrap", f"gui/{self.uid}", self.definition],
                capture_output=True,
                text=True,
            )
            if loaded.returncode:
                raise UpdateError(f"{self.describe()} could not reload its definition.")
            self.definition = None
        result = self.run(self.command("restart"), capture_output=True, text=True)
        if result.returncode:
            detail = (result.stderr or result.stdout).strip().splitlines()
            raise UpdateError(
                f"{self.describe()} did not restart"
                + (f": {detail[-1]}" if detail else ".")
            )
        deadline, stable = self.clock() + self.timeout, 0
        while True:
            state = self.status()
            if state == "failed":
                raise UpdateError(f"{self.describe()} stopped after its restart.")
            stable = stable + 1 if state == "up" else 0
            if stable >= self.stable:
                return self.wait_for_answer()
            if self.clock() >= deadline:
                raise UpdateError(
                    f"{self.describe()} was not running steadily {int(self.timeout)} seconds after its restart."
                )
            self.sleep(self.interval)

    @staticmethod
    def server_answers(port):
        try:
            # Never through a proxy: the server listens on this computer.
            with build_opener(ProxyHandler({})).open(
                f"http://127.0.0.1:{port}/api/health", timeout=5
            ) as reply:
                return json.load(reply).get("ok") is True
        except (OSError, URLError, ValueError, AttributeError):
            return False

    def wait_for_answer(self):
        """A process can run without serving. Ask it, when its definition names the port."""
        try:
            port = int(self.environment()["EXPENSES_PORT"])
        except (OSError, ValueError, KeyError, AttributeError, ExpatError):
            return
        deadline = self.clock() + self.answer_timeout
        while not self.healthy(port):
            if self.clock() >= deadline:
                raise UpdateError(
                    f"{self.describe()} is running but did not answer on port {port} "
                    f"within {int(self.answer_timeout)} seconds."
                )
            self.sleep(self.interval)

    def describe(self):
        return (
            f"The systemd user unit {self.name}"
            if self.kind == "systemd"
            else f"The launchd agent {self.name}"
        )


class Updater:
    def __init__(
        self,
        args,
        *,
        application=APPLICATION,
        environ=None,
        stdin=None,
        out=None,
        service_factory=Service,
        status=None,
    ):
        self.status, self.holding = status or Status(), False
        self.args, self.application = args, Path(application)
        self.environ = dict(os.environ if environ is None else environ)
        # Each make below is a run of its own; never pass on make update's own ARGS.
        for name in ("MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES", "MAKELEVEL", "ARGS"):
            self.environ.pop(name, None)
        self.stdin, self.out = stdin or sys.stdin, out or sys.stdout
        self.service_factory = service_factory

    def say(self, text=""):
        print(text, file=self.out, flush=True)

    def make(self, *targets, step, environ=None):
        self.status.write(step=step)
        self.say(f"\n==> {step}: make {' '.join(targets)}")
        result = subprocess.run(
            ["make", "--no-print-directory", *targets],
            cwd=self.application,
            env=self.environ if environ is None else environ,
        )
        if result.returncode:
            raise UpdateError(
                f"{step} failed (make {' '.join(targets)} exited with status {result.returncode})."
            )

    def sqlite_tool(self, action, root, destination=None):
        command = [
            "uv",
            "run",
            "--locked",
            "--offline",
            "--project",
            "review-dashboard/server",
            "python",
            "scripts/ledger/format3_snapshot.py",
            action,
            "--root",
            str(root),
        ]
        if destination is not None:
            command.extend(("--destination", str(destination)))
        result = subprocess.run(
            command,
            cwd=self.application,
            env=self.environ,
            capture_output=True,
            text=True,
        )
        if result.returncode:
            raise UpdateError(
                f"SQLite {action} failed. Check that the server is stopped and the native store is available."
            )
        return Path(result.stdout.strip()) if result.stdout.strip() else None

    def sqlite_checks(self, root):
        projection = self.sqlite_tool("verify", root)
        self.make("check-version", step="Checking versions")
        with tempfile.TemporaryDirectory(prefix="agentexpense-update-views-") as folder:
            self.make(
                "build-dashboard",
                step="Building sealed dashboard views",
                environ=dict(
                    self.environ, LEDGER_DIR=str(projection), DASHBOARD_DATA_DIR=folder
                ),
            )

    def ledger_root(self, service):
        configured = self.environ.get("LEDGER_DIR")
        nested = self.application / "ledger"
        default = nested.resolve() if nested.exists() or nested.is_symlink() else None
        root = Path(configured).expanduser().resolve() if configured else default
        if service:
            controller = self.service_factory(*service)
            service_root = controller.ledger_path() or default
            if root and service_root and root != service_root:
                raise Refusal(
                    f"Selected LEDGER_DIR {root} differs from the ledger used by {controller.describe()}: "
                    f"{service_root}. Set LEDGER_DIR to the service ledger and retry."
                )
            root = root or service_root
        if root is not None and not root.is_dir():
            raise Refusal(
                f"LEDGER_DIR {root} is not a folder. Check the selected ledger path."
            )
        return root

    def confirm(self, current, target):
        if self.args.yes:
            return True
        self.say(f"\nUpdate AgentExpense {current} to {target}? [y/N] ")
        answer = self.stdin.readline()
        return answer.strip().lower() in ("y", "yes")

    def choose(self, app, current):
        tags = app.tags()
        if self.args.to:
            target = releases.parse(self.args.to)
            if not target:
                raise Refusal(
                    f"{self.args.to} is not a release version (vMAJOR.MINOR.PATCH)."
                )
            if target.tag not in tags:
                raise Refusal(f"There is no release tag {target.tag} on the remote.")
            if target < current:
                raise Refusal(
                    f"{target.tag} is older than the installed {current}; make update never downgrades. "
                    'To go back, follow "Going back" in docs/RELEASING.md.'
                )
            if target == current:
                raise Refusal(f"AgentExpense {current} is already installed.")
            return target
        found = releases.newer(tags, current, pre=self.args.pre)
        return found[0] if found else None

    def run(self):
        self.say("==> Checking prerequisites: make doctor")
        self.status.write(step="Checking prerequisites")
        if subprocess.run(
            ["make", "--no-print-directory", "doctor"],
            cwd=self.application,
            env=self.environ,
        ).returncode:
            raise Refusal(
                "make doctor found blocking problems. Fix the rows marked FAIL, then run make update again."
            )
        app = Checkout(self.application)
        changes = app.local_changes()
        if changes:
            listed = ", ".join(changes[:5]) + (
                f" and {len(changes) - 5} more" if len(changes) > 5 else ""
            )
            raise Refusal(
                f"The application checkout has local changes ({listed}). make update needs a clean checkout. "
                + CUSTOMISATIONS
                + " Commit them elsewhere or discard them, then run make update again."
            )
        local = local_settings.read_local(self.application)
        updates = local_settings.update_settings(local)
        remote = self.args.remote or updates["remote"]
        self.args.pre = self.args.pre or updates["pre"]
        service = local_settings.service_settings(local)
        current = releases.Version((self.application / "VERSION").read_text())
        self.say(
            f"Installed: AgentExpense {current}. Fetching release tags from {remote}."
        )
        app.fetch(remote)
        target = self.choose(app, current)
        if not target:
            latest = releases.releases(app.tags(), pre=self.args.pre)
            self.say(
                f"AgentExpense {current} is up to date"
                + (f" (latest release {latest[0].tag})." if latest else ".")
            )
            self.status.finish("current")
            return 0
        commit = app.commit_of(target.tag)
        base = app.current()
        if not app.contains(base, commit):
            raise Refusal(
                f"This checkout ({base[:12]}) has commits that {target.tag} does not contain, so updating would drop them. "
                + CUSTOMISATIONS
            )
        tagged = (app.show(commit, "VERSION") or "").strip()
        if tagged != str(target):
            raise Refusal(
                f"{target.tag} contains VERSION {tagged or '(none)'}, not {target}; the release is malformed."
            )
        root = self.ledger_root(service)
        if root:
            self.environ["LEDGER_DIR"] = str(root)
        ledger = Ledger(root) if root else None
        notes = releases.changelog_sections(
            app.show(commit, "CHANGELOG.md") or "", current, target
        )
        self.say(
            f"\nChanges from {current} to {target}:\n\n"
            + (notes or "(The changelog has no sections for these versions.)")
        )
        self.status.write(to=str(target), notes=notes)
        if self.args.check:
            self.status.finish("available")
            return 0
        if not self.confirm(current, target):
            self.say("Update cancelled; nothing changed.")
            return 1
        with tempfile.TemporaryDirectory(prefix="agentexpense-update-core-") as folder:
            wheel_checkpoint = Path(folder)
            try:
                core_wheel.checkpoint(self.application, wheel_checkpoint, self.environ)
                release_page.checkpoint(self.application, wheel_checkpoint)
            except (OSError, subprocess.SubprocessError) as exc:
                raise Refusal(
                    f"Could not preserve the current Rust core and page ({exc})."
                ) from exc
            return self.apply_release(
                app, commit, ledger, service, current, target, remote, wheel_checkpoint
            )

    def apply_release(
        self, app, commit, ledger, service, current, target, remote, wheel_checkpoint
    ):
        previous = app.state()
        checkpoint = snapshot_dir = controller = None
        if ledger:
            controller = self.service_factory(*service) if service else None
            self.status.write(step="Saving a checkpoint of the ledger")
            fence = ledger.root / ".format3/update"
            if fence.exists():
                raise Refusal(
                    "An earlier update did not finish and still holds the ledger. "
                    'See "Going back" in docs/RELEASING.md.'
                )
            # A stop that is interrupted may still take effect, so remember what ran before.
            running = bool(controller) and controller.status() != "failed"
            try:
                if controller:
                    controller.stop()
                snapshot_dir = Path(
                    tempfile.mkdtemp(
                        prefix=".release-checkpoint-", dir=ledger.root / "drafts"
                    )
                )
                snapshot = self.sqlite_tool("publish-update", ledger.root, snapshot_dir)
                checkpoint = {"commit": ledger.commit(), "snapshot": snapshot}
            except BaseException as exc:
                self.holding = True
                # Nothing is installed yet: lift this update's own fence and carry on as before.
                with ledger_lock(ledger.root):
                    fence.unlink(missing_ok=True)
                if snapshot_dir:
                    shutil.rmtree(snapshot_dir, ignore_errors=True)
                if running:
                    controller.restart()
                if isinstance(exc, KeyboardInterrupt):
                    raise UpdateError(
                        "Interrupted before installing anything."
                        + (" The server was started again." if running else "")
                    ) from exc
                raise
        if ledger:
            self.say(f"Ledger checkpoint: {checkpoint['commit']}")
        self.say(f"\n==> Checking out {target.tag}")
        progress = {
            "step": f"Checking out {target.tag}",
            "controller": controller,
            "wheel_checkpoint": wheel_checkpoint,
        }
        try:
            self.status.write(step=progress["step"])
            app.checkout(commit)
            progress["step"] = "Installing dependencies"
            self.make(
                "install",
                step=progress["step"],
                environ=dict(self.environ, AGENTEXPENSE_CORE_REMOTE=remote),
            )
            progress["step"] = f"Checking prerequisites for {target}"
            self.make("doctor", step=progress["step"])
            if ledger:
                progress["step"] = "Upgrading the ledger"
                self.make("upgrade-ledger", step=progress["step"])
            progress["step"] = "Checking the installation"
            if snapshot_dir:
                self.sqlite_checks(ledger.root)
            else:
                self.make("update-checks", step=progress["step"])
            if problem := check_version.frontend_problem(str(target), self.application):
                raise UpdateError(problem)
            if service:
                progress["step"] = "Restarting the server"
                self.say(f"\n==> {progress['step']}")
                self.status.write(step=progress["step"])
                if controller:
                    with ledger_lock(ledger.root):
                        progress["restart_revision"] = ledger.commit()
                        (ledger.root / ".format3/update").unlink()
                (controller or self.service_factory(*service)).restart()
        except (
            BaseException
        ) as exc:  # Including Ctrl-C: never leave a half-updated installation.
            self.holding = True
            reason = (
                str(exc)
                if isinstance(exc, UpdateError)
                else (
                    "Interrupted."
                    if isinstance(exc, KeyboardInterrupt)
                    else f"{progress['step']} failed: {exc}"
                )
            )
            restored = self.rollback(
                app,
                previous,
                ledger,
                checkpoint,
                progress,
                service,
                current,
                target,
                reason,
            )
            if snapshot_dir and restored:
                shutil.rmtree(snapshot_dir)
            return 1
        if snapshot_dir:
            if not controller:
                (ledger.root / ".format3/update").unlink()
            shutil.rmtree(snapshot_dir)
        self.status.finish("done")
        self.say(
            f"\nAgentExpense updated from {current} to {target}."
            + (" The server was restarted." if service else "")
        )
        return 0

    def rollback(
        self,
        app,
        previous,
        ledger,
        checkpoint,
        progress,
        service,
        current,
        target,
        reason,
    ):
        self.say(
            f'\n==> Update to {target} failed during "{progress["step"]}". Rolling back.'
        )
        self.status.write(step=f"Going back to {current}")
        done, problems = [], []
        restarted = "server restarted on the previous release"

        def attempt(description, action):
            try:
                action()
                done.append(description)
            except (
                BaseException
            ) as exc:  # Keep going: report every part that could not be restored.
                problems.append(f"{description}: {exc}")

        controller = progress.get("controller")
        restart_revision = progress.get("restart_revision")
        fenced_revision = None

        def refence():
            nonlocal fenced_revision
            fence = ledger.root / ".format3/update"
            marker = f"{checkpoint['snapshot'].relative_to(ledger.root.resolve())}\n"
            # Finish any write that took the ledger lock before the fence.
            with ledger_lock(ledger.root):
                if fence.exists():
                    if fence.read_text() != marker:
                        raise UpdateError("Another update holds the maintenance fence.")
                else:
                    temporary = fence.with_name(".update.format3-tmp")
                    temporary.unlink(missing_ok=True)
                    temporary.write_text(marker)
                    temporary.replace(fence)
                fenced_revision = ledger.commit()

        if restart_revision is not None:
            # Stop also cancels a pending systemd restart while the unit is inactive.
            attempt(
                "server stopped for SQLite rollback",
                lambda: controller.stop(cancel_restart=True),
            )
            attempt("SQLite maintenance fence reinstated", refence)
        sqlite_moved = (
            fenced_revision is not None and fenced_revision != restart_revision
        )
        attempt(
            f"application returned to {current} ({previous['commit'][:12]}"
            + (f", branch {previous['branch']})" if previous["branch"] else ")"),
            lambda: app.restore(previous),
        )
        if not problems:
            attempt(
                f"dependencies reinstalled for {current} where they differed",
                lambda: self.make(
                    "install",
                    step="Reinstalling dependencies",
                    environ=dict(self.environ, AGENTEXPENSE_RESTORE_CORE="1"),
                ),
            )
            if wheel_checkpoint := progress.get("wheel_checkpoint"):
                attempt(
                    f"Rust core installation restored for {current}",
                    lambda: core_wheel.restore(
                        self.application, wheel_checkpoint, self.environ
                    ),
                )
                if (wheel_checkpoint / "dist").is_dir():
                    attempt(
                        f"dashboard page restored for {current}",
                        lambda: release_page.restore(
                            self.application, wheel_checkpoint
                        ),
                    )
            if ledger and not sqlite_moved:
                attempt(
                    f"ledger restored to its checkpoint {checkpoint['commit'][:12]}",
                    lambda: self.sqlite_tool(
                        "restore-update", checkpoint["snapshot"], ledger.root
                    ),
                )
                if not problems:
                    attempt(
                        "journal and dashboard rebuilt",
                        lambda: self.sqlite_checks(ledger.root),
                    )
                if not problems:
                    (ledger.root / ".format3/update").unlink(missing_ok=True)
            else:
                attempt(
                    "dashboard page checked",
                    lambda: self.make("build-frontend", step="Rebuilding"),
                )
            if service and not sqlite_moved and (not checkpoint or not problems):
                attempt(
                    restarted,
                    lambda: (controller or self.service_factory(*service)).restart(),
                )
        if sqlite_moved:
            problems.append(
                f"the ledger moved on from {restart_revision} to {fenced_revision} "
                "after the fence was lifted. The live ledger and sealed checkpoint "
                f"at {checkpoint['snapshot']} were kept."
            )
        self.say(f"\nUpdate failed: {reason}")
        self.say(
            f"Nothing from {target} remains installed."
            if not problems
            else 'Rollback was incomplete; see below and docs/RELEASING.md ("Going back").'
        )
        for item in done:
            self.say(f"  restored: {item}")
        for item in problems:
            self.say(f"  NOT restored: {item}")
        if problems and ledger:
            if (ledger.root / ".format3/update").exists():
                self.say(
                    "  SQLite writes remain fenced: every save is refused until recovery is "
                    f"finished. Sealed checkpoint: {checkpoint['snapshot']}"
                )
            if controller and restarted not in done:
                self.say(f"  {controller.describe()} was left stopped.")
        self.status.finish(
            "failed", message=reason, restored=not problems, problems=problems
        )
        return not problems

    def interrupted(self, *_):
        """Ctrl-C, or a stop request from the service manager."""
        # Once this run is putting things back, finish that instead of stopping halfway.
        if not self.holding:
            raise KeyboardInterrupt


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Update AgentExpense to the newest release; see docs/RELEASING.md."
    )
    parser.add_argument(
        "--yes", action="store_true", help="skip the confirmation prompt"
    )
    parser.add_argument(
        "--pre",
        action="store_true",
        help="include pre-release tags such as v0.3.0-rc.1",
    )
    parser.add_argument(
        "--remote",
        help="git remote to read tags from (default: updates.remote in local.json, else origin)",
    )
    parser.add_argument(
        "--to",
        help="update to this release tag instead of the newest one (never older)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="only say whether an update is available and what it changes",
    )
    parser.add_argument(
        "--status", help="also record progress and the result in this JSON file"
    )
    args = parser.parse_args(argv)
    status = Status(args.status)
    updater = Updater(args, status=status)
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, updater.interrupted)
    try:
        return updater.run()
    except KeyboardInterrupt:
        status.finish("failed", message="Interrupted before anything changed.")
        print(
            "\nmake update: cancelled before anything changed.",
            file=sys.stderr,
            flush=True,
        )
        return 1
    except (Refusal, UpdateError, ValueError) as exc:
        status.finish(
            "refused" if isinstance(exc, Refusal) else "failed", message=str(exc)
        )
        print(f"make update: {exc}", file=sys.stderr, flush=True)
        return 2 if isinstance(exc, Refusal) else 1


if __name__ == "__main__":
    sys.exit(main())
