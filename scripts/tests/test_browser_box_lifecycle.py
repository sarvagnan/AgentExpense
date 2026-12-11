"""Controller lifecycle tests use local subprocess doubles, never Incus/network."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from test_browser_box import box
import browser_box_lifecycle as lifecycle

if os.environ.get("BROWSER_BOX_SLOW_TESTS") != "1":
    # Starts real controller, guest and client processes; make test-browser-box sets this.
    raise unittest.SkipTest(
        "slow browser-box process tests run with make test-browser-box"
    )

FAKE_INCUS = Path(__file__).with_name("browser_box_fake.py").read_text()


class LifecycleTests(unittest.TestCase):
    def setUp(self):
        # The runner accepts run folders only under this root, so the shared test
        # temporary folder (EXPENSES_TEST_TMP under make test) cannot hold them.
        scratch = Path("/tmp/agentexpense-browser-box/tests")
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        box.CANCELLED.clear()
        box.STOP_DEADLINE = None
        self.addCleanup(box.CANCELLED.clear)
        self.controllers = []
        self.addCleanup(self.stop_controllers)

    def stop_controllers(self):
        for pid in self.controllers:
            if lifecycle.process_identity(pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        deadline = time.monotonic() + 5
        while (
            any(lifecycle.process_identity(pid) for pid in self.controllers)
            and time.monotonic() < deadline
        ):
            time.sleep(0.02)

    def until(self, function, timeout=40):
        # This bounds fixture setup/result publication, including multiple
        # process-heavy attempts. Stop timing has its own unchanged assertion.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = function()
            if result:
                return result
            time.sleep(0.02)
        evidence = []
        for path in self.root.glob("*-output/runner.json"):
            evidence.append(str(path) + "\n" + path.read_text())
            log = path.with_name("runner.log")
            if log.exists():
                evidence.append(log.read_text()[-4000:])
        self.fail(
            "Timed out waiting for the owned subprocess evidence\n"
            + "\n".join(evidence)
        )

    def read(self, path):
        try:
            return json.loads(path.read_text())
        except FileNotFoundError:
            return None

    def start_fake(
        self,
        name,
        fake=None,
        extra_environment=None,
        config=None,
        timeout=30,
        cases=None,
        reconnect_timeout=4,
        infrastructure_retries=2,
    ):
        fake = fake or self.root / name
        fake.mkdir(exist_ok=True)
        binary = fake / "incus"
        binary.write_text("#!" + sys.executable + "\n" + FAKE_INCUS)
        binary.chmod(0o755)
        if config is not None:
            (fake / "faults.json").write_text(json.dumps(config))
        environment = {
            **os.environ,
            "BOX_FAKE_HOME": str(fake),
            "BROWSER_BOX_REMOTE": "configured",
            "BROWSER_BOX_PROJECT": "agentexpense-ci",
            "BROWSER_BOX_CLIENT_REGISTRY": str(fake / "clients"),
            "BROWSER_BOX_POOL": "fictional",
            "PATH": str(fake) + os.pathsep + os.environ["PATH"],
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        environment.update(extra_environment or {})
        output = self.root / (name + "-output")
        launch = subprocess.run(
            [
                sys.executable,
                "-B",
                str(box.TOOLS / "browser_box.py"),
                "--jobs",
                "2" if cases else "1",
                "--output",
                str(output),
                "--timeout",
                str(timeout),
                "--reconnect-timeout",
                str(reconnect_timeout),
                "--infrastructure-retries",
                str(infrastructure_retries),
                *(cases or ["asha:chromium:light:1440"]),
            ],
            env=environment,
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(launch.returncode, 0, launch.stderr)
        pid = self.read(output / "launcher.json")["pid"]
        self.controllers.append(pid)
        # The host's Git launcher can initialise its developer-tool cache under
        # a fresh test TMPDIR. Separate source/image preparation from the case
        # checks; the measured stop bound below remains unchanged.
        self.until(
            lambda: (
                s
                if (s := self.read(output / "runner.json"))
                and (s.get("image") or s["status"] in ("finished", "cancelled"))
                else None
            ),
            timeout=60,
        )
        return output, fake, environment, pid

    def test_term_hup_int_clean_owned_instances_and_checkpoint_results(self):
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            with self.subTest(signal=sig):
                output, fake, environment, pid = self.start_fake("signal-" + str(sig))
                self.until(lambda: self.read(fake / "entered.json"))
                if sig == signal.SIGTERM:
                    stopped = subprocess.run(
                        [
                            sys.executable,
                            "-B",
                            str(box.TOOLS / "browser_box.py"),
                            "--stop",
                            str(output),
                        ],
                        env=environment,
                        text=True,
                        capture_output=True,
                        timeout=5,
                    )
                    self.assertEqual(stopped.returncode, 0, stopped.stderr)
                else:
                    os.kill(pid, sig)
                state = self.until(
                    lambda: (
                        s
                        if (s := self.read(output / "runner.json"))
                        and s["status"] == "cancelled"
                        else None
                    )
                )
                self.assertEqual(
                    state["exit"], 130, (output / "runner.log").read_text()
                )
                self.assertEqual(self.read(fake / "instances.json"), {})
                record = self.read(output / "summary.json")["cases"][0][0]
                self.assertTrue(record["cleaned"])
                self.assertEqual(record["outcome"], "stopped")
                self.assertEqual(len(self.read(output / "summary.json")["cases"][0]), 1)

    def test_stale_cleanup_skips_alive_unknown_foreign_and_untagged_owners(self):
        incus = box.Incus("configured", "agentexpense-ci")

        def instance(name, token, state):
            return {
                "name": name,
                "status": "Running",
                "config": {
                    "user.browser-box.owner": token,
                    "user.browser-box.controller": json.dumps(
                        {"token": token, "state": state}
                    ),
                },
            }

        records = [
            instance("dead", "a" * 32, "dead"),
            instance("alive", "b" * 32, "alive"),
            instance("unknown", "c" * 32, "unknown"),
            {"name": "untagged", "config": {}},
            {"name": "legacy", "config": {"user.browser-box.owner": "d" * 32}},
        ]
        with (
            patch.object(incus, "project_instances", return_value=records),
            patch.object(
                box,
                "owner_status",
                side_effect=lambda record: record.get("state", "unknown"),
            ),
            patch.object(incus, "remove_stale") as remove,
        ):
            report = incus.reap_stale()
        remove.assert_called_once_with(
            "dead", "a" * 32, records[0]["config"]["user.browser-box.controller"]
        )
        self.assertEqual(len(report), 5)


if __name__ == "__main__":
    unittest.main()
