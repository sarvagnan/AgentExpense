"""make service with a fake systemctl, a temporary configuration folder and invented paths."""

from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import install_expense_service as installer  # noqa: E402

UNIT = "expense-dashboard.service"
SYSTEMCTL = """#!/bin/sh
echo "$@" >> "$FAKE_LOG"
[ "$2" = show ] && echo "$FAKE_FOLDER"
exit 0
"""


class InstallTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name).resolve()
        self.app, self.log = base / "expenses-next", base / "log"
        self.units = base / "config/systemd/user"
        source = self.app / "review-dashboard/server" / UNIT
        source.parent.mkdir(parents=True)
        source.write_bytes(
            (SCRIPTS.parent / "review-dashboard/server" / UNIT).read_bytes()
        )
        (base / "ledger").mkdir()
        (base / "ledger/ledger.json").write_text("{}")
        (base / "bin").mkdir()
        for name, text in (("systemctl", SYSTEMCTL), ("uv", "#!/bin/sh\n")):
            (base / "bin" / name).write_text(text)
            (base / "bin" / name).chmod(0o755)
        for patcher in (
            patch.object(installer, "APPLICATION", self.app),
            patch.dict(
                os.environ,
                PATH=f"{base / 'bin'}:/bin:/usr/bin",
                XDG_CONFIG_HOME=str(base / "config"),
                LEDGER_DIR=str(base / "ledger"),
                FAKE_LOG=str(self.log),
                FAKE_FOLDER="",
            ),
            patch("sys.stdout", new_callable=StringIO),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def configure(self, **service):
        (self.app / "local.json").write_text(json.dumps({"service": service}))

    def live(self, folder):
        self.units.mkdir(parents=True, exist_ok=True)
        unit = self.units / UNIT
        unit.write_text(
            f"[Service]\nWorkingDirectory={folder}/review-dashboard/server\n"
        )
        return unit

    def changes(self):
        """The systemctl calls that act on units."""
        return [
            line.removeprefix("--user ")
            for line in self.log.read_text().splitlines()
            if not line.startswith(("--user show", "--user show-environment"))
        ]

    def test_installs_the_unit_that_local_json_names(self):
        live = self.live("/srv/expenses")
        before = live.read_bytes()
        self.configure(systemd="expenses-next.service")
        installer.install()
        self.assertEqual(live.read_bytes(), before)
        self.assertIn(
            f"WorkingDirectory={self.app}/review-dashboard/server",
            (self.units / "expenses-next.service").read_text(),
        )
        self.assertEqual(
            self.changes(), ["daemon-reload", "restart expenses-next.service"]
        )

    def test_refuses_to_take_over_another_installation(self):
        live = self.live("/srv/expenses")
        before = live.read_bytes()
        with self.assertRaisesRegex(ValueError, r'"service": \{"systemd"'):
            installer.install()
        self.assertEqual(live.read_bytes(), before)
        self.assertEqual([p.name for p in self.units.iterdir()], [UNIT])
        self.assertEqual(self.changes(), [])

    def test_refuses_when_only_systemd_knows_the_other_folder(self):
        os.environ["FAKE_FOLDER"] = "/srv/expenses/review-dashboard/server"
        with self.assertRaisesRegex(ValueError, "/srv/expenses"):
            installer.install()
        self.assertFalse(self.units.exists())
        self.assertEqual(self.changes(), [])

    def test_the_first_installation_and_its_own_unit_still_work(self):
        installer.install()
        self.live(self.app)
        os.environ["FAKE_FOLDER"] = f"{self.app}/review-dashboard/server"
        installer.install()
        self.assertIn("ExecStart=", (self.units / UNIT).read_text())
        self.assertEqual(self.changes(), ["daemon-reload", f"restart {UNIT}"] * 2)

    def test_a_launchd_label_is_refused(self):
        self.configure(launchd="org.example.agentexpense")
        with self.assertRaisesRegex(ValueError, "launchd"):
            installer.install()
        self.assertFalse(self.units.exists())


if __name__ == "__main__":
    unittest.main()
