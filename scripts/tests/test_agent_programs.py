"""Finding the installed agent programs, with stub files only: no program is started."""

import contextlib
import json
import os
from pathlib import Path
import platform
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent_programs
from agent_programs import PROGRAMS, ProgramUnavailable, find

ELF = b"\x7fELF fictional"


class AgentProgramTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(
            dir=os.environ.get("EXPENSES_TEST_TMP"), prefix="agent-programs-"
        )
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.usual = self.base / "usual"
        self.enterContext(
            mock.patch.object(agent_programs, "USUAL_FOLDERS", (str(self.usual),))
        )

    def file(self, path, content=ELF):
        path = self.base / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        path.chmod(0o755)
        return str(path)

    def package(self, adapter, launcher, content):
        """An npm install: a launcher in the package, linked from the bin folder."""
        root = Path("lib/node_modules") / PROGRAMS[adapter].package
        target = self.file(root / launcher, content)
        self.file(
            root / "package.json",
            json.dumps({"name": PROGRAMS[adapter].package}).encode(),
        )
        link = self.base / "npm-bin" / PROGRAMS[adapter].binary
        link.parent.mkdir(exist_ok=True)
        link.symlink_to(target)
        return str(link.parent)

    def test_local_json_then_path_then_usual_folders(self):
        usual, on_path, configured = (
            self.file(folder + "/codex") for folder in ("usual", "path", "own")
        )
        self.assertEqual(find("codex", search="/usr/bin-none"), usual)
        self.assertEqual(find("codex", search=str(self.base / "path")), on_path)
        self.assertEqual(
            find("codex", configured, search=str(self.base / "path")), configured
        )
        # A wrong setting is reported, never replaced by another installation.
        with self.assertRaisesRegex(ProgramUnavailable, "agentPrograms.codex"):
            find("codex", str(self.base / "gone"))
        os.unlink(usual)
        # A relative PATH entry could name a file in the current folder.
        with (
            contextlib.chdir(self.base),
            self.assertRaisesRegex(ProgramUnavailable, "not installed.*install.sh"),
        ):
            find("codex", search="path:")

    def test_node_launchers_resolve_to_the_native_program_or_are_refused(self):
        machine = {"x86_64": "x64", "aarch64": "arm64"}.get(
            platform.machine(), platform.machine()
        )
        system = platform.system().lower()
        triple = ("aarch64" if machine == "arm64" else "x86_64") + (
            "-apple-darwin" if system == "darwin" else "-unknown-linux-musl"
        )
        for adapter, launcher, content, inner in (
            (
                "codex",
                "bin/codex.js",
                b"#!/usr/bin/env node\n",
                f"vendor/{triple}/bin/codex",
            ),
            ("claude", "bin/claude.exe", b'echo "not installed"\n', "claude"),
            ("opencode", "bin/opencode.exe", b"exit 1\n", "bin/opencode"),
        ):
            with self.subTest(adapter=adapter):
                search = self.package(adapter, launcher, content)
                with self.assertRaisesRegex(ProgramUnavailable, "is a script"):
                    find(adapter, search=search)
                native = self.file(
                    f"lib/node_modules/{PROGRAMS[adapter].package}-{system}-{machine}/{inner}"
                )
                self.assertEqual(find(adapter, search=search), native)
        # A shell wrapper could start Node too.
        wrapper = self.file("own/codex", b"#!/bin/sh\nexec node codex.js\n")
        with self.assertRaisesRegex(ProgramUnavailable, "is a script"):
            find("codex", wrapper)

    def test_pi_needs_its_npm_package_and_node(self):
        standalone = self.file("own/pi")
        with self.assertRaisesRegex(ProgramUnavailable, "standalone build"):
            find("pi", standalone)
        search = self.package("pi", "dist/cli.js", b"#!/usr/bin/env node\n")
        with self.assertRaisesRegex(ProgramUnavailable, "needs Node"):
            find("pi", search=search)
        self.file("npm-bin/node")
        self.assertEqual(find("pi", search=search), search + "/pi")

    def test_an_update_changes_the_identity(self):
        program = self.file("own/codex")
        before = agent_programs.identity(program)
        self.assertEqual(before, agent_programs.identity(program))
        newer = self.file("own/newer")
        os.utime(newer, ns=(1, before[2] + 1))
        os.replace(newer, program)
        self.assertNotEqual(before, agent_programs.identity(program))

    def test_local_json_programs_are_validated(self):
        self.assertEqual(agent_programs.configured_programs({}), ())
        for value in (
            {"codex": "bin/codex"},
            {"codex": 1},
            {"other": "/bin/other"},
            [],
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                agent_programs.configured_programs({"agentPrograms": value})


if __name__ == "__main__":
    unittest.main()
