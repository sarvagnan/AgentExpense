"""Signing an agent in from the page: a fake program, no network and no real sign-in."""

import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

from settings import Settings
from sign_in import SignIn
from support import Fixture

# What codex-cli 0.180.0 and Claude Code 2.1.358 print when they have no terminal.
FAKE = r"""
import os, sys, time
from pathlib import Path
home = Path(os.environ.get("CODEX_HOME") or os.environ["CLAUDE_CONFIG_DIR"])
mode = Path(sys.argv[0]).with_suffix(".mode").read_text()
Path(sys.argv[0]).with_suffix(".seen").write_text(os.environ["BROWSER"])
if sys.argv[1:] == ["login", "--device-auth"]:
    sys.stdout.write("\nWelcome to Codex [v\x1b[90m0.180.0\x1b[0m]\n\n1. Open this link\n   \x1b[94mhttps://auth.example.invalid/dev")
    sys.stdout.flush()
    time.sleep(0.1)  # A link in two pieces must not be shown half.
    print("ice\x1b[0m\n\n2. Enter this one-time code \x1b[90m(expires in 15 minutes)\x1b[0m\n   \x1b[94mAB12-C3D4E\x1b[0m\n", flush=True)
    if mode == "refused":
        sys.exit("Error: device code request was declined")
    while mode == "wait" or not home.joinpath("approved").exists():
        time.sleep(0.02)
else:
    assert sys.argv[1:] == ["auth", "login"]
    print("If the browser didn't open, visit:\nhttps://claude.example.invalid/authorize?state=private")
    sys.stdout.write("Paste code here if prompted > ")
    sys.stdout.flush()
    if sys.stdin.readline() != "good-code#state\n":
        print("Couldn't log in: That code wasn't accepted. See https://claude.example.invalid/help .")
        sys.exit(1)
home.joinpath("signed-in").touch()
"""


class Gate:
    def __init__(self, state="signed out", error=None):
        self.state, self.error, self.checks = state, error, 0

    def status(self):
        return {"state": self.state}

    def require_ready(self, *, force):
        assert force
        self.checks += 1
        if self.error:
            raise ValueError(self.error)
        self.state = "ready"


class Pause:
    def __init__(self, kind=None):
        self.kind = kind

    def episode(self):
        return {"kind": self.kind} if self.kind else None

    def success(self):
        self.kind = None


class SignInTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            prefix="sign-in-", dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp")
        )
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.program = self.root / "program"
        self.program.write_text(f"#!{sys.executable}\n" + FAKE)
        self.program.chmod(0o755)
        self.mode("")
        self.roles, self.woken = [], []

    def mode(self, value):
        self.program.with_suffix(".mode").write_text(value)

    def sign_in(self, adapter="codex", **options):
        settings = Settings(
            adapter=adapter,
            codex=str(self.program),
            agent_binary=str(self.program),
            state_dir=self.root / "state",
            dashboard_data=self.root / "dashboard",
        )
        self.home = settings.agent_home
        value = SignIn(
            settings,
            lambda: [(settings, gate, pause) for gate, pause in self.roles],
            signed_in=lambda: self.woken.append(True),
            **options,
        )
        self.addCleanup(value.close)
        return value

    def until(self, sign_in, *states):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            run = sign_in.request({"action": "status"})["run"]
            if run["state"] in states:
                return run
            time.sleep(0.01)
        self.fail(f"Still {run['state']}")

    def test_codex_shows_a_link_and_code_then_checks_the_agent(self):
        sign_in = self.sign_in()
        waiting, other = Gate("ready"), Gate("ready")
        self.roles = [(waiting, pause := Pause("auth")), (other, Pause("transient"))]
        self.assertEqual(sign_in.request({"action": "status"}), {"run": None})
        sign_in.request({"action": "start", "adapter": "codex"})
        self.assertEqual(
            self.until(sign_in, "waiting"),
            {
                "adapter": "codex",
                "name": "Codex",
                "state": "waiting",
                "link": "https://auth.example.invalid/device",
                "code": "AB12-C3D4E",
            },
        )
        # A second page follows the same sign-in, and nothing opens on the server's screen.
        first = sign_in.process
        sign_in.request({"action": "start", "adapter": "codex"})
        self.assertIs(sign_in.process, first)
        browser = Path(self.program.with_suffix(".seen").read_text())
        self.assertEqual(browser.name, "true")
        with self.assertRaisesRegex(ValueError, "isn’t waiting for a code"):
            sign_in.request({"action": "code", "code": "x"})
        (self.home / "approved").touch()
        self.assertEqual(
            self.until(sign_in, "done"),
            {"adapter": "codex", "name": "Codex", "state": "done"},
        )
        self.assertTrue((self.home / "signed-in").exists())
        # Only the role that waited for the sign-in is checked now.
        self.assertEqual((waiting.checks, other.checks), (1, 0))
        self.assertEqual((pause.kind, self.woken), (None, [True]))

    def test_claude_takes_a_pasted_code_and_says_why_one_is_refused(self):
        sign_in = self.sign_in("claude")
        self.roles = [(gate := Gate(error="Paused by the check"), Pause("auth"))]
        sign_in.request({"action": "start", "adapter": "claude"})
        run = self.until(sign_in, "waiting")
        self.assertTrue(run["paste"])
        self.assertEqual(
            run["link"], "https://claude.example.invalid/authorize?state=private"
        )
        for code in (None, "", "two\nlines", "two words", "x" * 5000):
            with self.assertRaisesRegex(ValueError, "Paste the whole code"):
                sign_in.request({"action": "code", "code": code})
        sign_in.request({"action": "code", "code": "wrong"})
        run = self.until(sign_in, "failed")
        self.assertEqual(
            run["message"],
            "Couldn't log in: That code wasn't accepted. See  .",
        )
        self.assertNotIn("link", run)
        self.assertEqual(gate.checks, 0)
        sign_in.request({"action": "start", "adapter": "claude"})
        self.until(sign_in, "waiting")
        sign_in.request({"action": "code", "code": " good-code#state "})
        self.until(sign_in, "done")
        # A failed check keeps the pause; the agent's own status gives the reason.
        self.assertEqual((gate.checks, self.roles[0][1].kind), (1, "auth"))

    def test_cancel_time_limit_refusal_and_shutdown_end_the_program(self):
        self.mode("wait")
        sign_in = self.sign_in()
        sign_in.request({"action": "start", "adapter": "codex"})
        self.until(sign_in, "waiting")
        self.assertEqual(
            sign_in.request({"action": "cancel"})["run"],
            {"adapter": "codex", "name": "Codex", "state": "cancelled"},
        )
        self.assertIsNotNone(sign_in.process.poll())
        sign_in.limit = 0.5
        sign_in.request({"action": "start", "adapter": "codex"})
        self.assertIn("ran out of time", self.until(sign_in, "failed")["message"])
        sign_in.limit = 60
        self.mode("refused")
        sign_in.request({"action": "start", "adapter": "codex"})
        self.assertEqual(
            self.until(sign_in, "failed")["message"],
            "Error: device code request was declined",
        )
        self.mode("wait")
        sign_in.request({"action": "start", "adapter": "codex"})
        self.until(sign_in, "waiting")
        sign_in.close()
        self.assertIsNotNone(sign_in.process.poll())
        with self.assertRaisesRegex(ValueError, "stopping"):
            sign_in.request({"action": "start", "adapter": "codex"})
        self.assertFalse((self.home / "signed-in").exists())

    def test_only_agents_in_use_that_need_no_terminal(self):
        sign_in = self.sign_in()
        for adapter in ("claude", "pi", "openai", None):
            with self.assertRaisesRegex(ValueError, "can’t be signed in from the page"):
                sign_in.request({"action": "start", "adapter": adapter})
        with self.assertRaisesRegex(ValueError, "Choose status"):
            sign_in.request({})
        self.program.unlink()
        with self.assertRaisesRegex(ValueError, "Codex is not"):
            sign_in.request({"action": "start", "adapter": "codex"})
        self.assertIsNone(sign_in.request({"action": "status"})["run"])


class RouteTests(Fixture):
    def test_only_those_who_may_save_can_read_the_link(self):
        route = "/api/agent-sign-in"
        with self.client(worker=False, dev=False) as client:
            refused = client.post(route, json={"action": "status"})
            self.assertEqual(refused.status_code, 403)
            self.assertIn(client.get(route).status_code, (404, 405))
        with self.client(worker=False) as client:
            reply = client.post(route, json={"action": "status"})
            self.assertEqual((reply.status_code, reply.json()), (200, {"run": None}))
            self.assertEqual(reply.headers["cache-control"], "no-store")
            wrong = client.post(route, json={"action": "start", "adapter": "pi"})
            self.assertEqual(wrong.status_code, 409)


if __name__ == "__main__":
    unittest.main()
