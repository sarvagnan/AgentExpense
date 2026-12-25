"""Sign in to Codex or Claude Code from the page.

Runs the same command as `make agent-login`, under the agent's own home, and reads what it
prints: Codex a link and a one-time code to enter there, Claude Code a link that leads to
a code to paste back. The link, the codes and the program's output stay in this process's
memory: they are never logged or stored, and the route answers only those who may save.
One sign-in runs at a time; it ends with the server.
"""

import os
import re
import shutil
import signal
import subprocess
import threading

from adapters import get_adapter, login_environment
from agent_programs import PROGRAMS

ADAPTERS = ("codex", "claude")  # Pi signs in inside its own terminal screen.
TIME_LIMIT = 15 * 60  # Codex's one-time code expires after this.
OUTPUT_LIMIT = 64 * 1024
FIELDS = ("adapter", "name", "state", "link", "code", "paste", "message")
ENDED = ("done", "failed", "cancelled")
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
LINK = re.compile(r"https://[^\s\"'<>]+(?=\s)")  # Whole only once something follows it.
DEVICE_CODE = re.compile(r"^\s*([A-Z0-9]{4,}(?:-[A-Z0-9]{4,})+)\s*\n", re.M)


def stop(process):
    """End the program and what it started; it may already have ended."""
    for number in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, number)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            process.wait(5)
            return
        except subprocess.TimeoutExpired:
            continue


class SignIn:
    def __init__(self, settings, roles=(), *, signed_in=lambda: None, limit=TIME_LIMIT):
        """`roles` gives the (settings, gate, pause) in use now; `signed_in` wakes the worker."""
        self.settings, self.limit = settings, limit
        self.roles = roles or (lambda: ())
        self.signed_in = signed_in
        self.mutex = threading.Lock()
        self.run = self.process = self.thread = None
        self.closed = False

    def status(self):
        with self.mutex:
            run = self.run
            return {
                "run": {key: run[key] for key in FIELDS if key in run} if run else None
            }

    def choice(self, adapter):
        """The settings to sign this adapter in with. Profiles of one adapter share its home."""
        if adapter in ADAPTERS:
            review = self.settings.for_role("review")
            for settings in (self.settings.active_primary(), review.active_primary()):
                if settings.adapter == adapter:
                    return settings
            snapshot = self.settings.profile_snapshot()
            for index, profile in enumerate(snapshot.available_profiles):
                if dict(profile)["adapter"] == adapter:
                    return snapshot.approved_profile(index)
        raise ValueError("This agent can’t be signed in from the page.")

    def request(self, body):
        action = body.get("action")
        if action == "start":
            self.start(body.get("adapter"))
        elif action == "code":
            self.enter(body.get("code"))
        elif action == "cancel":
            self.cancel()
        elif action != "status":
            raise ValueError("Choose status, start, code or cancel.")
        return self.status()

    def start(self, adapter):
        settings = self.choice(adapter)
        with self.mutex:
            if self.closed:
                raise ValueError("The server is stopping.")
            if self.run and self.run["state"] not in ENDED:
                if self.run["adapter"] == adapter:
                    return  # Another page started it; both follow the same one.
                raise ValueError(
                    f"Finish or cancel the {self.run['name']} sign-in first."
                )
            # A page can't use a browser window that opens on the server's own screen.
            quiet = shutil.which("true") or "true"
            try:
                target = get_adapter(settings)
                self.process = subprocess.Popen(
                    target.login_command(),
                    env={**login_environment(target, settings), "BROWSER": quiet},
                    cwd=settings.agent_home,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            except (OSError, RuntimeError) as exc:
                raise ValueError(
                    f"{PROGRAMS[adapter].name} could not start its sign-in ({type(exc).__name__})."
                ) from None
            self.run = {
                "adapter": adapter,
                "name": PROGRAMS[adapter].name,
                "state": "starting",
            }
            self.thread = threading.Thread(
                target=self.follow,
                args=(self.run, self.process),
                name="expense-sign-in",
                daemon=True,
            )
            self.thread.start()

    def enter(self, code):
        code = code.strip() if isinstance(code, str) else ""
        if not 1 <= len(code) <= 4096 or not code.isprintable() or " " in code:
            raise ValueError("Paste the whole code from the sign-in page.")
        with self.mutex:
            if (
                not self.run
                or self.run["state"] != "waiting"
                or "paste" not in self.run
            ):
                raise ValueError(
                    "This sign-in isn’t waiting for a code. Start it again."
                )
            assert self.process and self.process.stdin
            pipe = self.process.stdin
            try:
                pipe.write(code.encode() + b"\n")
                pipe.flush()
            except OSError:
                raise ValueError("The sign-in has ended. Start it again.") from None
            self.run["state"] = "confirming"

    def cancel(self):
        with self.mutex:
            run, process = self.run, self.process
            if not run or run["state"] in (*ENDED, "checking"):
                return
            self.finish(run, "cancelled")
        stop(process)

    def close(self):
        with self.mutex:
            self.closed = True
        self.cancel()

    def finish(self, run, state, message=None):
        """Forget the link and codes with the sign-in they belong to."""
        for key in ("link", "code", "paste", "message"):
            run.pop(key, None)
        run["state"] = state
        if message:
            run["message"] = message

    def follow(self, run, process):
        timer = threading.Timer(self.limit, self.expire, (run, process))
        timer.daemon = True
        timer.start()
        text, answered = "", 0
        try:
            while chunk := os.read(process.stdout.fileno(), 65536):
                text += chunk.decode(errors="replace")
                if len(text) > OUTPUT_LIMIT:
                    stop(process)
                    break
                with self.mutex:
                    if run["state"] in ("starting", "waiting"):
                        self.read(run, ANSI.sub("", text))
                        answered = len(text)
            returncode = process.wait()
        finally:
            timer.cancel()
            process.stdin.close()
            process.stdout.close()
        with self.mutex:
            if run["state"] in ENDED:
                return
            if returncode:
                # What it said last, without a link: `text` may hold the first one.
                said = ANSI.sub("", text[answered:] or text).strip().splitlines()
                last = LINK.sub("", said[-1] + "\n").strip()[:300] if said else ""
                self.finish(
                    run, "failed", last or "It ended without saying why. Try again."
                )
                return
            self.finish(run, "checking")
        self.recheck(run)

    def read(self, run, text):
        link = LINK.search(text)
        if not link:
            return
        if run["adapter"] == "codex":
            code = DEVICE_CODE.search(text, link.end())
            if not code:
                return
            run["code"] = code[1]
        else:
            run["paste"] = True
        run.update(link=link[0], state="waiting")

    def expire(self, run, process):
        with self.mutex:
            if run["state"] in (*ENDED, "checking"):
                return
            self.finish(run, "failed", "The sign-in ran out of time. Start it again.")
        stop(process)

    def recheck(self, run):
        """Let waiting work continue now, instead of at the next 30-second look."""
        try:
            for settings, gate, pause in self.roles():
                if settings.adapter != run["adapter"]:
                    continue
                episode = pause.episode()
                waiting = episode and episode["kind"] == "auth"
                if not waiting and gate.status()["state"] != "signed out":
                    continue
                try:
                    gate.require_ready(force=True)
                except ValueError:
                    continue  # The agent's own status says what is wrong.
                if waiting:
                    pause.success()
        finally:
            with self.mutex:
                self.finish(run, "done")
            self.signed_in()
