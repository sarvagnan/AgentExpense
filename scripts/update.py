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
   from the release's lockfiles (`make install`).
6. `make doctor` for the release, then `make upgrade-ledger` for the selected ledger.
7. `make update-checks`: version agreement and a verified frontend build, plus
   `make verify-data` and dashboard data generation when a ledger is selected.
8. Lift the SQLite maintenance fence before restarting a configured server, then
   wait until it stays up before discarding the checkpoint.
9. On any failure after checkout: return to the previous checkout, reinstall its
   dependencies and native wheel, and restore the ledger if its revision permits.
   Rebuild the frontend and restart the service when rollback leaves it safe to run.

Git fetch reads the configured remote. Dependency installation can also fetch
the release wheel and packages from their usual sources.
"""

from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import plistlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from xml.parsers.expat import ExpatError

APPLICATION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APPLICATION / "scripts"))
import check_version  # noqa: E402
import local_settings  # noqa: E402
import releases  # noqa: E402
import core_wheel  # noqa: E402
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
    """The selected ledger repository's checkpoint, recorded before its upgrade."""

    def __init__(self, root):
        from ledger_manifest import sqlite_identity

        self.root = Path(root)
        self.sqlite = sqlite_identity(self.root, standalone=True) is not None
        self.jj = (self.root / ".jj").is_dir()
        if not self.sqlite and not self.jj and not (self.root / ".git").exists():
            raise Refusal(
                f"The ledger at {self.root} is not a jj or git repository; "
                "initialise it (jj git init --colocate) so its upgrade can be rolled back."
            )

    def run(self, *args):
        return output((*JJ, *args) if self.jj else ("git", *args), self.root)

    def changes(self):
        if self.sqlite:
            return []
        if self.jj:
            names = self.run("diff", "-r", "@", "--name-only").splitlines()
        else:
            names = [
                line[3:]
                for line in self.run(
                    "status", "--porcelain", "--untracked-files=all"
                ).splitlines()
            ]
        return [name for name in names if name != ".lock"]

    def commit(self):
        if self.sqlite:
            from ledger_manifest import sqlite_identity

            _, incarnation, number = sqlite_identity(self.root, standalone=True)
            return f"{incarnation}-{number:020}"
        return (
            self.run("log", "-r", "@-", "--no-graph", "-T", "commit_id")
            if self.jj
            else self.run("rev-parse", "HEAD")
        )

    def checkpoint(self):
        operation = (
            self.run("op", "log", "--limit", "1", "--no-graph", "-T", "id")
            if self.jj
            else None
        )
        return {"commit": self.commit(), "operation": operation}

    def format(self):
        try:
            return json.loads((self.root / "ledger.json").read_text()).get("format")
        except (OSError, ValueError, AttributeError):
            return 0 if not (self.root / "ledger.json").exists() else None

    def restore(self, checkpoint):
        if self.jj:
            self.run("op", "restore", checkpoint["operation"])
        else:
            self.run("reset", "--quiet", "--keep", checkpoint["commit"])


class Service:
    """Restart a configured systemd user unit or launchd agent and wait until it stays up."""

    timeout = 30.0
    interval = 1.0
    # Longer than a crash loop's few seconds up between RestartSec=5 waits.
    stable = 10

    def __init__(
        self,
        kind,
        name,
        *,
        run=subprocess.run,
        clock=time.monotonic,
        sleep=time.sleep,
        uid=None,
    ):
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

    def ledger_path(self):
        command = (
            ["systemctl", "--user", "show", "-p", "Environment", "--value", self.name]
            if self.kind == "systemd"
            else self.command("status")
        )
        try:
            result = self.run(command, capture_output=True, text=True)
            if result.returncode:
                raise ValueError("service lookup failed")
            if self.kind == "systemd":
                environment = dict(
                    word.split("=", 1) for word in shlex.split(result.stdout)
                )
            else:
                definition = Path(self.launchd_definition(result.stdout))
                if not definition.is_absolute():
                    raise ValueError("missing launchd plist path")
                environment = plistlib.loads(definition.read_bytes()).get(
                    "EnvironmentVariables", {}
                )
            configured = environment.get("LEDGER_DIR")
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
                return
            if self.clock() >= deadline:
                raise UpdateError(
                    f"{self.describe()} was not running steadily {int(self.timeout)} seconds after its restart."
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
    ):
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
        remote = self.args.remote or local_settings.update_settings(local)["remote"]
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
        self.check_node(app, commit, target)
        root = self.ledger_root(service)
        if root:
            self.environ["LEDGER_DIR"] = str(root)
        ledger = Ledger(root) if root else None
        if ledger and ledger.changes():
            raise Refusal(
                f"The ledger at {root} has uncommitted changes. Commit or discard them (or wait for the "
                "server to finish saving), then run make update again."
            )
        notes = releases.changelog_sections(
            app.show(commit, "CHANGELOG.md") or "", current, target
        )
        self.say(
            f"\nChanges from {current} to {target}:\n\n"
            + (notes or "(The changelog has no sections for these versions.)")
        )
        if not self.confirm(current, target):
            self.say("Update cancelled; nothing changed.")
            return 1
        with tempfile.TemporaryDirectory(prefix="agentexpense-update-core-") as folder:
            wheel_checkpoint = Path(folder)
            try:
                core_wheel.checkpoint(self.application, wheel_checkpoint, self.environ)
            except (OSError, subprocess.SubprocessError) as exc:
                raise Refusal(
                    f"Could not preserve the current Rust core installation ({exc})."
                ) from exc
            return self.apply_release(
                app, commit, ledger, service, current, target, remote, wheel_checkpoint
            )

    def apply_release(
        self, app, commit, ledger, service, current, target, remote, wheel_checkpoint
    ):
        previous = app.state()
        checkpoint = ledger.checkpoint() if ledger and not ledger.sqlite else None
        snapshot_dir = None
        controller = None
        if ledger and ledger.sqlite:
            controller = self.service_factory(*service) if service else None
            stopped = controller.stop() if controller else False
            try:
                snapshot_dir = Path(
                    tempfile.mkdtemp(
                        prefix=".release-checkpoint-", dir=ledger.root / "drafts"
                    )
                )
                snapshot = self.sqlite_tool("publish-update", ledger.root, snapshot_dir)
            except BaseException:
                if snapshot_dir:
                    shutil.rmtree(snapshot_dir)
                if stopped:
                    controller.restart()
                raise
            checkpoint = {"commit": ledger.commit(), "snapshot": snapshot}
        if ledger:
            self.say(f"Ledger checkpoint: {checkpoint['commit']}")
        self.say(f"\n==> Checking out {target.tag}")
        progress = {
            "step": f"Checking out {target.tag}",
            "upgraded": None,
            "controller": controller,
            "wheel_checkpoint": wheel_checkpoint,
        }
        try:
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
                progress["upgraded"] = ledger.commit()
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
                if controller:
                    with ledger_lock(ledger.root):
                        progress["restart_revision"] = ledger.commit()
                        (ledger.root / ".format3/update").unlink()
                (controller or self.service_factory(*service)).restart()
        except (
            BaseException
        ) as exc:  # Including Ctrl-C: never leave a half-updated installation.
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
        format_line = f" Ledger format {ledger.format()}." if ledger else ""
        self.say(
            f"\nAgentExpense updated from {current} to {target}.{format_line}"
            + (" The server was restarted." if service else "")
        )
        return 0

    def check_node(self, app, commit, target):
        pin = (app.show(commit, ".node-version") or "").strip()
        fnm = shutil.which("fnm", path=self.environ.get("PATH"))
        if not pin or not fnm:
            return
        listed = subprocess.run(
            [fnm, "list"], env=self.environ, capture_output=True, text=True
        ).stdout
        if f"v{pin}" not in listed.split():
            raise Refusal(
                f"{target.tag} needs Node {pin}. Run fnm install {pin}, then make update again."
            )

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

        def restore_ledger():
            if "snapshot" in checkpoint:
                self.sqlite_tool("restore-update", checkpoint["snapshot"], ledger.root)
                return
            now = ledger.commit()
            if now == checkpoint["commit"]:
                return
            if now != progress["upgraded"] or ledger.changes():
                raise UpdateError(
                    f"the ledger moved on to {now[:12]} after its upgrade, so it was left there; "
                    f"its checkpoint is {checkpoint['commit'][:12]}"
                )
            with ledger_lock(ledger.root):
                ledger.restore(checkpoint)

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
            if ledger and not sqlite_moved:
                attempt(
                    f"ledger restored to its checkpoint {checkpoint['commit'][:12]}",
                    restore_ledger,
                )
                if "snapshot" in checkpoint:
                    if not problems:
                        attempt(
                            "journal and dashboard rebuilt",
                            lambda: self.sqlite_checks(ledger.root),
                        )
                    if not problems:
                        (ledger.root / ".format3/update").unlink(missing_ok=True)
                else:
                    attempt(
                        "journal and dashboard rebuilt",
                        lambda: self.make(
                            "ledger", "build-dashboard", step="Rebuilding"
                        ),
                    )
            else:
                attempt(
                    "frontend rebuilt",
                    lambda: self.make("build-frontend", step="Rebuilding"),
                )
            if (
                service
                and not sqlite_moved
                and (not checkpoint or "snapshot" not in checkpoint or not problems)
            ):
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
        if problems and ledger and ledger.sqlite:
            if (ledger.root / ".format3/update").exists():
                self.say(
                    "  SQLite writes remain fenced: every save is refused until recovery is "
                    f"finished. Sealed checkpoint: {checkpoint['snapshot']}"
                )
            if controller and restarted not in done:
                self.say(f"  {controller.describe()} was left stopped.")
        if ledger and ledger.format() is not None and not (ledger.sqlite and problems):
            self.say(f"  ledger: format {ledger.format()} at {ledger.commit()[:12]}")
        return not problems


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
    args = parser.parse_args(argv)
    try:
        return Updater(args).run()
    except KeyboardInterrupt:
        print(
            "\nmake update: cancelled before anything changed.",
            file=sys.stderr,
            flush=True,
        )
        return 1
    except (Refusal, UpdateError, ValueError) as exc:
        print(f"make update: {exc}", file=sys.stderr, flush=True)
        return 2 if isinstance(exc, Refusal) else 1


if __name__ == "__main__":
    sys.exit(main())
