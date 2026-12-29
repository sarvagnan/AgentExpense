"""Offline browser-box boundary, lifecycle and scheduler tests; never invoke Incus."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

MODULE_PATH = Path(__file__).resolve().parents[2] / "tools/browser-box/browser_box.py"
SPEC = importlib.util.spec_from_file_location("browser_box", MODULE_PATH)
box = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = box
SPEC.loader.exec_module(box)


class BrowserBoxTests(unittest.TestCase):
    def setUp(self):
        scratch = Path(
            os.environ.get("EXPENSES_TEST_TMP", "/tmp/agentexpense-browser-box")
        )
        scratch.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        environment = patch.dict(
            os.environ, {"BROWSER_BOX_CLIENT_REGISTRY": str(self.root / "clients")}
        )
        environment.start()
        self.addCleanup(environment.stop)
        box.CANCELLED.clear()
        box.STOP_DEADLINE = None
        self.addCleanup(box.CANCELLED.clear)

    def write(self, name, text="source"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def listing(self, names, *, tracked=()):
        tagged = [*(f"? {name}" for name in names), *tracked]
        return patch.object(
            box.subprocess,
            "check_output",
            side_effect=[
                str(self.root) + "\n",
                b"\0".join(os.fsencode(name) for name in tagged) + b"\0",
            ],
        )

    def test_tracked_and_untracked_working_files_deleted_files_and_git_command(self):
        self.write("scripts/ledger/store.py", "uncommitted edit")
        self.write("new.py", "untracked")
        with self.listing(
            ["new.py", "new.py"], tracked=["H scripts/ledger/store.py", "H deleted.py"]
        ) as command:
            files = box.pack_source(self.root, self.root / "source.tar.gz")
        self.assertEqual(files, ["new.py", "scripts/ledger/store.py"])
        self.assertEqual(
            command.call_args.args[0][-5:],
            ["ls-files", "-co", "--exclude-standard", "-t", "-z"],
        )
        with tarfile.open(self.root / "source.tar.gz") as archive:
            self.assertEqual(
                archive.extractfile("scripts/ledger/store.py").read(),
                b"uncommitted edit",
            )

    def test_conflicted_source_is_refused(self):
        self.write("scripts/conflicted.py")
        with (
            self.listing([], tracked=["M scripts/conflicted.py"] * 3),
            self.assertRaisesRegex(
                box.BoxError, "merge conflict.*scripts/conflicted.py"
            ),
        ):
            box.source_files(self.root)

    def test_present_skip_worktree_file_is_packed(self):
        self.write("scripts/hidden.py")
        with self.listing([], tracked=["S scripts/hidden.py"]):
            self.assertEqual(box.source_files(self.root), ["scripts/hidden.py"])

    def test_fake_guest_publishes_its_entry_marker_atomically(self):
        from contextlib import redirect_stdout
        from runpy import run_path

        marker = self.root / "entered.json"
        (self.root / "instances.json").write_text('{"case": {}}')
        replace = Path.replace
        published = []

        def observe(path, target):
            if target == marker:
                self.assertFalse(marker.exists())
                published.append(json.loads(path.read_text()))
            return replace(path, target)

        with (
            patch.dict(os.environ, {"BOX_FAKE_HOME": str(self.root)}),
            patch.object(
                sys,
                "argv",
                [
                    "incus",
                    "--project",
                    "agentexpense-ci",
                    "exec",
                    "configured:case",
                    "--",
                    "/opt/browser-box/guest_case.py",
                    "launch",
                ],
            ),
            patch.object(Path, "replace", observe),
            redirect_stdout(io.StringIO()),
        ):
            run_path(str(Path(__file__).with_name("browser_box_fake.py")))
        self.assertEqual(
            published, [dict(pid=os.getpid(), container="configured:case")]
        )
        self.assertEqual(json.loads(marker.read_text()), published[0])

    def test_private_paths_fail_closed(self):
        names = [
            "ledger/data/expenses/a.json",
            "tmp/a",
            "local.json",
            "auth.json",
            "nested/auth.json",
            ".codex/config.toml",
            "nested/.codex/x",
            ".git/config",
            ".npmrc",
            ".netrc",
            ".pypirc",
            ".ssh/identity",
            ".aws/config",
            "nested/AUTH.JSON",
            ".env",
            ".env.production",
            "secrets/private.key",
            "cert.pem",
            "credentials.json",
            "/absolute",
            "../outside",
            "nested/../../escape",
            "nested\\auth.json",
            "personal/ledger.json",
            "backup/data/accounts.json",
            "private/books.ledger",
            "data/accounts.json",
            "backup/data/expenses/2026.json",
        ]
        for name in names:
            with self.subTest(name=name), self.assertRaises(box.BoxError):
                box.check_path(name)

    def test_nested_ledger_fragments_and_untracked_documents_are_refused(self):
        for name in [
            "copy/Bills/2026/receipt.pdf",
            "copy/drafts/d1/upload.jpg",
            "copy/data/additions/2026.jsonl",
            "copy/data/card-statements.json",
            "copy/data/prices/fund.json",
            "copy/data/forecast.json",
            "copy/data/recurring-settings.json",
            "copy/data/fuel-log.json",
            "copy/data/trash.json",
            "copy/data/trash-files/id/file.dat",
            "deep/copy/forecast.json",
            "deep/copy/export.prices",
            "deep/copy/LEDGER.JSON",
            "Ledger/evidence.dat",
            "LOCAL.JSON",
            "scratch/nested/receipt.pdf",
            "scratch/nested/photo.png",
            "scratch/nested/book.xlsx",
            "scratch/nested/statement.csv",
        ]:
            with self.subTest(name=name), self.listing([name]):
                self.write(name)
                with self.assertRaises(box.BoxError):
                    box.pack_source(self.root, self.root / "refused.tar.gz")

    def test_public_tracked_documents_and_known_asset_fixture_folders_are_allowed(self):
        names = [
            "docs/sample.pdf",
            "review-dashboard/public/icon.png",
            "fixtures/statements/demo/statement.xlsx",
            "fixtures/ledgers/demo/Bills/receipt.jpg",
        ]
        for name in names:
            self.write(name)
        raw = (
            b"\0".join(
                (("H " if name == "docs/sample.pdf" else "? ") + name).encode()
                for name in names
            )
            + b"\0"
        )
        with patch.object(
            box.subprocess, "check_output", side_effect=[str(self.root) + "\n", raw]
        ):
            self.assertEqual(box.source_files(self.root), sorted(names))

    def test_pinned_download_checks_reject_wrong_bytes_before_extraction(self):
        import hashlib

        script = (box.TOOLS / "build.sh").read_text()
        helper = script.split("verify_download() {", 1)[1].split("\n}", 1)[0]
        archive = self.write("download.bin", "test archive")
        expected = hashlib.sha256(archive.read_bytes()).hexdigest()
        command = [
            "bash",
            "-c",
            "verify_download() {" + helper + '\n}\nverify_download "$1" "$2"',
            "check",
            str(archive),
        ]
        self.assertEqual(
            subprocess.run([*command, expected], capture_output=True).returncode, 0
        )
        self.assertNotEqual(
            subprocess.run([*command, "0" * 64], capture_output=True).returncode, 0
        )
        for name, extract in [
            ("fnm", "unzip fnm.zip"),
            ("uv", "tar -xzf uv.tar.gz"),
            ("rustup", "./rustup-init"),
        ]:
            archive_name = {"fnm": "fnm.zip", "rustup": "rustup-init"}.get(
                name, name + ".tar.gz"
            )
            self.assertRegex(box.PINS[name + "_sha256"], r"^[0-9a-f]{64}$")
            self.assertLess(
                script.index("verify_download " + archive_name), script.index(extract)
            )

    def test_refuses_entire_bundle_before_exporting_private_path(self):
        self.write("fine.py")
        self.write("ledger/private.json")
        with (
            self.listing(["fine.py", "ledger/private.json"]),
            self.assertRaises(box.BoxError),
        ):
            box.pack_source(self.root, self.root / "source.tar.gz")
        self.assertFalse((self.root / "source.tar.gz").exists())

    def test_ignored_files_are_not_enumerated_or_read(self):
        self.write("fine.py")
        self.write("ledger/auth.json", "do not read")
        with (
            self.listing(["fine.py"]),
            patch.object(Path, "read_text", side_effect=AssertionError("private read")),
        ):
            self.assertEqual(box.source_files(self.root), ["fine.py"])

    def test_agent_home_source_is_refused_before_git_runs(self):
        with patch.object(box.subprocess, "check_output") as command:
            with self.assertRaisesRegex(box.BoxError, "credential directory"):
                box.source_files(self.root / ".codex")
        command.assert_not_called()

    def test_rejects_symlink_and_nonregular_file(self):
        target = self.write("target.py")
        (self.root / "linked.py").symlink_to(target)
        with (
            self.listing(["linked.py"]),
            self.assertRaisesRegex(box.BoxError, "symlink"),
        ):
            box.source_files(self.root)
        (self.root / "folder").mkdir()
        with self.listing(["folder"]), self.assertRaisesRegex(box.BoxError, "non-file"):
            box.source_files(self.root)

    def test_rejects_linked_parent_and_subdirectory_checkout(self):
        (self.root / "real").mkdir()
        self.write("real/a.py")
        (self.root / "link").symlink_to(self.root / "real", target_is_directory=True)
        with (
            self.listing(["link/a.py"]),
            self.assertRaisesRegex(box.BoxError, "symlink"),
        ):
            box.source_files(self.root)
        with patch.object(
            box.subprocess, "check_output", return_value=str(self.root.parent) + "\n"
        ):
            with self.assertRaisesRegex(box.BoxError, "checkout root"):
                box.source_files(self.root)

    def test_fixtures_and_unfilled_template_are_allowed(self):
        names = [
            "fixtures/ledgers/asha/ledger.json",
            "fixtures/page-data/expected/fuel-log.json",
            "scripts/ledger/store.py",
            "templates/ledger/ledger.json",
            "templates/ledger/data/accounts.json",
        ]
        for name in names:
            value = "{{id}}" if name == "templates/ledger/ledger.json" else "{}"
            if name == "templates/ledger/data/accounts.json":
                value = '{"commodities":["{{currency}}"],"accounts":{}}'
            self.write(name, value)
        with self.listing(names):
            self.assertEqual(box.source_files(self.root), sorted(names))
        self.write("templates/ledger/ledger.json", '{"id":"real-ledger"}')
        with self.listing(names), self.assertRaisesRegex(box.BoxError, "populated"):
            box.source_files(self.root)

    def test_image_hash_changes_for_each_lock_and_pins_but_not_application_edit(self):
        for name in box.IMAGE_HASH_INPUTS:
            self.write(name, name)
        original = box.image_hash(self.root)
        self.write("application.py", "new source")
        self.assertEqual(original, box.image_hash(self.root))
        for name in box.IMAGE_HASH_INPUTS:
            self.write(name, "changed")
            self.assertNotEqual(original, box.image_hash(self.root))
            self.write(name, name)
        with patch.dict(box.PINS, {"uv": "different"}):
            self.assertNotEqual(original, box.image_hash(self.root))

    def test_populated_or_extended_templates_are_refused(self):
        for name, content in [
            (
                "templates/ledger/data/accounts.json",
                '{"accounts":{"Personal":{}},"commodities":["{{currency}}"]}',
            ),
            ("templates/ledger/data/forecast.json", '[{"private":true}]'),
            ("templates/ledger/Bills/private.txt", "private"),
        ]:
            self.write(name, content)
            with self.listing([name]), self.assertRaises(box.BoxError):
                box.source_files(self.root)

    def test_incomplete_archive_missing_collection_metadata_is_refused(self):
        (self.root / "results").mkdir()
        with self.assertRaises(FileNotFoundError):
            box.collection_metadata({}, self.root)

    def test_recovery_requires_collection_metadata_before_marking_collected(self):
        case = box.Case("asha", "chromium", "light", 1440)
        guest = dict(state="finished", exit=0, outcome="passed", archive_ready=True)
        for metadata in (
            None,
            {"partial": False},
            {"partial": True, "skipped": ["run.log"]},
        ):
            with self.subTest(metadata=metadata):
                incus = MagicMock()
                incus.remote = "configured"
                incus.launch.side_effect = box.Infrastructure(
                    "Lost the launch response"
                )
                incus.owned_instance.return_value = {"status": "Running"}
                args = SimpleNamespace(case_deadlines={}, timeout=60)

                def recover(_incus, _name, folder, *, metadata=metadata, **_options):
                    results = folder / "results"
                    results.mkdir()
                    (results / "exit").write_text("0\n")
                    if metadata is not None:
                        (results / "collection.json").write_text(json.dumps(metadata))

                with (
                    patch.object(box, "guest_status", return_value=guest),
                    patch.object(
                        box, "collect_results", side_effect=recover
                    ) as collect,
                    tempfile.TemporaryDirectory(dir=self.root) as output,
                ):
                    record = box.run_attempt(
                        incus,
                        "fictional",
                        self.root / "source.tar.gz",
                        Path(output),
                        case,
                        1,
                        args,
                    )
                    saved = json.loads(
                        (Path(record["folder"]) / "result.json").read_text()
                    )
                collect.assert_called_once()
                self.assertIs(collect.call_args.kwargs["allow_cancel"], False)
                self.assertEqual(saved, record)
                self.assertEqual(record["outcome"], "passed")
                self.assertEqual(record["collected"], metadata == {"partial": False})
                self.assertEqual("collectionError" in record, not record["collected"])
                if metadata is None:
                    self.assertTrue(record["collection"]["partial"])

    def test_case_parsing(self):
        for persona in ("asha", "sam", "jordan", "empty"):
            for engine in ("chromium", "firefox", "webkit"):
                for theme in ("light", "dark"):
                    for width in (1440, 412):
                        case = box.parse_case(f"{persona}:{engine}:{theme}:{width}")
                        self.assertEqual(case, box.Case(persona, engine, theme, width))
        for text in (
            "asha",
            "asha:chrome:light:1440",
            "asha:webkit:light:320",
            "owner:chromium:dark:412",
            "asha:chromium:blue:412",
            "asha:chromium:light:1440;id",
        ):
            with self.subTest(text=text), self.assertRaises(argparse.ArgumentTypeError):
                box.parse_case(text)

    def test_concurrency_is_bounded_and_retry_keeps_slot_and_case(self):
        for invalid in ("0", "3", "-1", "unlimited"):
            with self.subTest(jobs=invalid), self.assertRaises(SystemExit) as failure:
                box.main(["--jobs", invalid])
            self.assertEqual(failure.exception.code, 2)
        lock, arrived, release = threading.Lock(), threading.Event(), threading.Event()
        active = peak = 0
        calls = []

        def attempt(case, number):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
                calls.append((case, number))
                if active == 2:
                    arrived.set()
            self.assertTrue(release.wait(5))
            with lock:
                active -= 1
            return {"outcome": "failed" if number == 1 else "passed"}

        cases = [
            box.Case(p, "chromium", "light", 1440)
            for p in ("asha", "sam", "jordan", "empty")
        ]
        with ThreadPoolExecutor(max_workers=1) as controller:
            pending = controller.submit(box.run_cases, cases, 2, attempt)
            try:
                self.assertTrue(arrived.wait(5))
                self.assertEqual(peak, 2)
            finally:
                release.set()
            records = pending.result(timeout=5)
        self.assertEqual(peak, 2)
        self.assertEqual([len(attempts) for attempts in records], [2] * 4)
        self.assertCountEqual(calls, [(case, n) for case in cases for n in (1, 2)])

    def test_run_launch_is_ephemeral_profileless_and_has_no_nic(self):
        incus = box.Incus("configured", "agentexpense-ci")
        with (
            patch.object(incus, "project_instances", return_value=[]),
            patch.object(
                incus, "call", return_value=SimpleNamespace(returncode=0)
            ) as call,
            patch.object(
                incus,
                "owned_instance",
                return_value={"expanded_devices": {"root": {"type": "disk"}}},
            ),
        ):
            incus.launch("configured:browser-box-hash", "owned")
        command = call.call_args.args
        self.assertIn("--no-profiles", command)
        self.assertIn("--ephemeral", command)
        config = json.loads(call.call_args.kwargs["input_text"])
        self.assertEqual(config["config"]["limits.cpu"], "2")
        self.assertEqual(config["config"]["limits.memory"], "3GiB")
        self.assertEqual(set(config["devices"]), {"root"})
        with (
            patch.object(incus, "project_instances", return_value=[]),
            patch.object(incus, "call", return_value=SimpleNamespace(returncode=0)),
            patch.object(
                incus,
                "owned_instance",
                return_value={"expanded_devices": {"eth0": {"type": "nic"}}},
            ),
        ):
            with self.assertRaisesRegex(box.BoxError, "no network"):
                incus.launch("configured:image", "owned")

    def test_cleanup_lists_exact_owned_instance_before_stop_and_checks_removal(self):
        incus = box.Incus("configured", "agentexpense-ci")
        owned = {
            "name": "owned",
            "status": "Running",
            "config": {"user.browser-box.owner": incus.owner},
        }
        results = [
            SimpleNamespace(stdout=json.dumps([owned])),
            SimpleNamespace(stdout=""),
            SimpleNamespace(stdout="[]"),
            SimpleNamespace(stdout="[]"),
        ]
        with patch.object(incus, "call", side_effect=results) as call:
            incus.cleanup("owned", ephemeral=True)
        self.assertEqual(
            [c.args[0] for c in call.call_args_list], ["list", "stop", "list", "list"]
        )
        self.assertEqual(call.call_args_list[0].args[1:3], ("configured:", "^owned$"))
        self.assertEqual(call.call_args_list[1].args[1], "configured:owned")
        owned["config"] = {}
        with patch.object(
            incus, "call", return_value=SimpleNamespace(stdout=json.dumps([owned]))
        ) as call:
            with self.assertRaisesRegex(box.BoxError, "not created"):
                incus.cleanup("owned", ephemeral=True)
        self.assertEqual(call.call_count, 1)

    def test_generated_case_script_is_offline_and_pins_context_without_host_environment(
        self,
    ):
        script = box.case_script(
            box.parse_case("sam:webkit:dark:412"), "browser-capture", "rules", "rules-"
        )
        for text in (
            "TZ=Asia/Kolkata",
            "LC_ALL=en_US.UTF-8",
            "UV_OFFLINE=1",
            "UV_NO_SYNC=1",
            "npm_config_offline=true",
            "TRACE_SCREENSHOTS=0",
            "BROWSER_CASE=dark-412",
            "BROWSER_FOCUS=rules",
            "fnm exec --using=.node-version -- make browser-capture",
        ):
            self.assertIn(text, script)
        self.assertNotIn("os.environ", script)
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)

    def test_result_extraction_refuses_paths_and_links(self):
        for name, kind in (
            ("../escape", tarfile.REGTYPE),
            ("/absolute", tarfile.REGTYPE),
            ("link", tarfile.SYMTYPE),
        ):
            archive_path = self.root / "results.tar.gz"
            with tarfile.open(archive_path, "w:gz") as archive:
                member = tarfile.TarInfo(name)
                member.type = kind
                member.linkname = "/outside"
                archive.addfile(member)
            with self.assertRaises(box.BoxError):
                box.unpack_results(archive_path, self.root / "unpacked")
        with tarfile.open(archive_path, "w:gz") as archive:
            member = tarfile.TarInfo("run.log")
            member.size = 2
            archive.addfile(member, io.BytesIO(b"ok"))
        box.unpack_results(archive_path, self.root / "unpacked")
        self.assertEqual((self.root / "unpacked/run.log").read_text(), "ok")


if __name__ == "__main__":
    unittest.main()
