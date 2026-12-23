"""Release wheel verification with synthetic assets and no network."""

from hashlib import sha256
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import core_wheel


class CoreWheelTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=os.environ.get("EXPENSES_TEST_TMP"))
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_platform_and_prerelease_filenames(self):
        for system, machine, tag in (
            ("Linux", "x86_64", "manylinux_2_28_x86_64"),
            ("Darwin", "arm64", "macosx_11_0_arm64"),
        ):
            with (
                patch("platform.system", return_value=system),
                patch("platform.machine", return_value=machine),
            ):
                self.assertEqual(
                    core_wheel.wheel_name("0.3.0-rc.1"),
                    f"agentexpense_core-0.3.0rc1-cp314-abi3-{tag}.whl",
                )
        with (
            patch("platform.system", return_value="Linux"),
            patch("platform.machine", return_value="aarch64"),
        ):
            with self.assertRaisesRegex(ValueError, "no release wheel"):
                core_wheel.wheel_name("0.3.0")

    def test_local_checksum_refuses_changed_bytes_and_duplicate_names(self):
        wheel = self.root / "core.whl"
        wheel.write_bytes(b"verified bytes")
        sums = self.root / core_wheel.SUMS
        entry = f"{core_wheel.digest(wheel)}  {wheel.name}\n"
        sums.write_text(entry)
        self.assertEqual(
            core_wheel.expected_sum(sums, wheel.name), core_wheel.digest(wheel)
        )
        wheel.write_bytes(b"changed bytes")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch"):
            core_wheel.verify(wheel, core_wheel.expected_sum(sums, wheel.name))
        sums.write_text(entry * 2)
        with self.assertRaisesRegex(ValueError, "exactly one"):
            core_wheel.expected_sum(sums, wheel.name)

    def test_remote_requires_immutable_release_matching_the_checkout_and_asset_digests(
        self,
    ):
        wheel = self.root / "core.whl"
        payload = b"fictional wheel"
        sums = f"{sha256(payload).hexdigest()}  {wheel.name}\n".encode()
        assets = [
            {"name": name, "id": index, "digest": "sha256:" + sha256(body).hexdigest()}
            for index, (name, body) in enumerate(
                ((core_wheel.SUMS, sums), (wheel.name, payload))
            )
        ]

        def fetch(immutable=True, commit="tag-commit", manifest=sums):
            responses = {
                "v0.3.0": json.dumps(
                    {"tag_name": "v0.3.0", "immutable": immutable, "assets": assets}
                ).encode(),
                "commits/v0.3.0": json.dumps({"sha": commit}).encode(),
                core_wheel.SUMS: manifest,
                wheel.name: payload,
            }

            def request(url, accept, environ):
                endpoint = (
                    "/".join(url.split("/")[-2:])
                    if "/commits/" in url
                    else url.rsplit("/", 1)[-1]
                )
                return BytesIO(responses[endpoint])

            with patch.object(
                core_wheel, "github_repo", return_value="example/agentexpense"
            ):
                with patch.object(core_wheel, "github_request", side_effect=request):
                    core_wheel.fetch_release(
                        self.root, "v0.3.0", "tag-commit", wheel, {}
                    )

        with self.assertRaisesRegex(ValueError, "no published immutable"):
            fetch(immutable=False)
        with self.assertRaisesRegex(ValueError, "different commit"):
            fetch(commit="different")
        with self.assertRaisesRegex(ValueError, "SHA-256 mismatch for SHA256SUMS"):
            fetch(manifest=b"replaced")
        fetch()
        self.assertEqual(wheel.read_bytes(), payload)

    def test_development_install_does_not_contact_the_release_host(self):
        (self.root / "VERSION").write_text("0.3.0\n")
        with patch.object(core_wheel, "release_checkout", return_value=None):
            with patch.object(core_wheel, "fetch_release") as fetch:
                core_wheel.install(self.root, {})
        fetch.assert_not_called()

    def test_bad_local_wheel_leaves_python_and_never_runs_pip(self):
        (self.root / "VERSION").write_text("0.3.0\n")
        site = self.root / "site-packages"
        site.mkdir()
        (site / core_wheel.RELEASE).mkdir()
        (site / core_wheel.DEV).mkdir()
        wheel = self.root / "agentexpense_core-0.3.0-cp314-abi3-macosx_11_0_arm64.whl"
        wheel.write_bytes(b"original")
        wheel.with_name(core_wheel.SUMS).write_text(
            f"{core_wheel.digest(wheel)}  {wheel.name}\n"
        )
        wheel.write_bytes(b"damaged")
        with (
            patch.object(
                core_wheel,
                "release_checkout",
                return_value=("0.3.0", "v0.3.0", "tag-commit"),
            ),
            patch.object(core_wheel, "site_packages", return_value=site),
            patch.object(core_wheel, "wheel_name", return_value=wheel.name),
            patch.object(core_wheel.subprocess, "run") as pip,
            patch.object(sys, "stderr", new_callable=StringIO) as stderr,
        ):
            core_wheel.install(self.root, {"CORE_WHEEL": str(wheel), "UV_OFFLINE": "1"})
        self.assertIn("SHA-256 mismatch", stderr.getvalue())
        pip.assert_not_called()
        self.assertFalse((site / core_wheel.RELEASE).exists())

        # The release falls back while an older checkout still sees its dev wheel.
        hook = (site / core_wheel.HOOKS[core_wheel.RELEASE]).read_text()
        dev_path = str(site / core_wheel.DEV)
        with patch.object(sys, "path", [dev_path]):
            exec(hook)
            self.assertEqual(sys.path, [])
        (self.root / "VERSION").write_text("0.2.0\n")
        with patch.object(sys, "path", [dev_path]):
            exec(hook)
            self.assertEqual(sys.path, [dev_path])
