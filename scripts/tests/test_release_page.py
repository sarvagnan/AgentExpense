"""The page a release ships: packing, installing, refusing and restoring it, with no network."""

from email.message import Message
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_version
import core_wheel
import dependencies
import node_toolchain
import release_page

VERSION = "0.4.0"
NAME = release_page.page_name(VERSION)


class ReleasePageTests(unittest.TestCase):
    """`app` is a clean checkout at its release tag, still serving an older page."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=os.environ.get("EXPENSES_TEST_TMP"))
        self.addCleanup(directory.cleanup)
        self.app = Path(directory.name) / "application"
        self.assets = Path(directory.name) / "assets"
        self.source = self.app / "review-dashboard/app/page.tsx"
        self.source.parent.mkdir(parents=True)
        self.source.write_text("page\n")
        (self.app / "VERSION").write_text(VERSION + "\n")
        (self.app / ".gitignore").write_text("dist/\n/tmp/\n")
        self.git("init", "--quiet")
        self.git("add", ".")
        identity = ("-c", "user.name=Test", "-c", "user.email=test@example.invalid")
        self.git(*identity, "commit", "--quiet", "-m", "release")
        self.git("tag", f"v{VERSION}")
        self.write_page(VERSION, "shipped")
        self.asset = release_page.pack(self.assets, self.app)
        self.sums = self.assets / core_wheel.SUMS
        self.sums.write_text(f"{core_wheel.digest(self.asset)}  {NAME}\n")
        self.write_page("0.3.17", "before")

    def git(self, *arguments):
        subprocess.run(["git", *arguments], cwd=self.app, check=True)

    @property
    def dist(self):
        return self.app / release_page.DIST

    def write_page(self, version, text):
        self.dist.mkdir(exist_ok=True)
        (self.dist / "index.html").write_text(text)
        (self.dist / ".app-version").write_text(version + "\n")

    def served(self):
        return (self.dist / "index.html").read_text()

    def install(self, **environ):
        environ = environ or {"RELEASE_PAGE": str(self.asset), "UV_OFFLINE": "1"}
        return release_page.install(self.app, environ)

    def assert_refused(self, reason, **environ):
        with self.assertRaisesRegex(ValueError, reason) as refusal:
            self.install(**environ)
        self.assertIn(f"page of v{VERSION}", str(refusal.exception))
        self.assertIn("Nothing was replaced", str(refusal.exception))
        self.assertEqual(self.served(), "before")
        self.assertEqual(list((self.app / "tmp").glob("*")), [])

    def test_installs_the_page_once_and_keeps_nothing_of_the_old_one(self):
        (self.dist / "old-asset.js").write_text("old")
        self.assertTrue(self.install())
        self.assertEqual(self.served(), "shipped")
        self.assertFalse((self.dist / "old-asset.js").exists())
        self.assertIsNone(check_version.frontend_problem(VERSION, self.app))
        # An installed page needs no asset again; a page built here does not count as one.
        self.assertTrue(self.install(UV_OFFLINE="1"))
        (self.dist / release_page.MARKER).unlink()
        with self.assertRaisesRegex(ValueError, "offline install needs RELEASE_PAGE"):
            self.install(UV_OFFLINE="1")

    def test_a_wrong_checksum_keeps_the_old_page(self):
        self.asset.write_bytes(self.asset.read_bytes() + b"changed")
        self.assert_refused(f"SHA-256 mismatch for {NAME}")

    def test_a_page_of_another_version_keeps_the_old_page(self):
        with patch.object(release_page, "read_version", return_value="0.3.17"):
            other = release_page.pack(self.assets, self.app)
        other.rename(self.asset)
        self.sums.write_text(f"{core_wheel.digest(self.asset)}  {NAME}\n")
        self.assert_refused("Built frontend version 0.3.17 differs")

    def download(self, release):
        """`install` from a GitHub release with this metadata, or without a release."""

        def request(url, accept, environ):
            if "/releases/tags/" in url:
                if release is None:
                    raise HTTPError(url, 404, "Not Found", Message(), BytesIO())
                return BytesIO(json.dumps(release).encode())
            if "/commits/" in url:
                commit = check_version.git(self.app, "rev-parse", "HEAD")
                return BytesIO(json.dumps({"sha": commit}).encode())
            return BytesIO((self.assets / url.rsplit("/", 1)[-1]).read_bytes())

        return (
            patch.object(
                core_wheel, "github_repo", return_value="example/agentexpense"
            ),
            patch.object(core_wheel, "github_request", side_effect=request),
        )

    def test_downloads_the_page_or_says_that_the_release_lacks_it(self):
        files = [
            {"name": path.name, "id": 1, "digest": f"sha256:{core_wheel.digest(path)}"}
            for path in (self.sums, self.asset)
        ]
        release = {"tag_name": f"v{VERSION}", "immutable": True}
        for value, reason in (
            (None, f"GitHub has no published release v{VERSION}"),
            (
                {**release, "assets": files[:1]},
                f"the GitHub release v{VERSION} has no file {NAME}",
            ),
        ):
            repo, request = self.download(value)
            with self.subTest(reason=reason), repo, request:
                self.assert_refused(reason, DOWNLOAD="1")
        repo, request = self.download({**release, "assets": files})
        with repo, request:
            self.assertTrue(self.install(DOWNLOAD="1"))
        self.assertEqual(self.served(), "shipped")

    def test_other_checkouts_build_their_own_page(self):
        self.source.write_text("a local change\n")
        self.assertFalse(self.install())
        self.git("checkout", "--quiet", "--", ".")
        self.git("tag", "--delete", f"v{VERSION}")
        self.assertFalse(self.install())
        self.assertEqual(self.served(), "before")

    def test_install_uses_node_only_where_the_page_is_built(self):
        for release, npm in ((None, 1), (("0.4.0", "v0.4.0", "commit"), 0)):
            with (
                self.subTest(release=release),
                patch.object(dependencies, "shipped_page", return_value=release),
                patch.dict(os.environ),
                patch.object(
                    node_toolchain, "node_environment", return_value={}
                ) as node,
                patch.object(dependencies, "install_npm") as install_npm,
                patch.object(dependencies, "install_python"),
                patch.object(core_wheel, "install"),
                patch.object(release_page, "install") as page,
            ):
                dependencies.main(["install"])
                self.assertEqual((node.call_count, install_npm.call_count), (npm, npm))
                page.assert_called_once_with()

    def test_pack_refuses_a_ledgers_files(self):
        self.write_page(VERSION, "with data")
        (self.dist / "bills").symlink_to(self.assets)
        with self.assertRaisesRegex(ValueError, "holds a ledger's files"):
            release_page.pack(self.assets, self.app)
        (self.dist / "bills").unlink()
        (self.dist / "data").mkdir()
        with self.assertRaisesRegex(ValueError, "holds a ledger's files"):
            release_page.pack(self.assets, self.app)

    def test_a_checkpoint_brings_back_the_page_as_it_was(self):
        checkpoint = self.assets / "checkpoint"
        checkpoint.mkdir()
        (self.app / "VERSION").write_text("0.3.17\n")
        (self.dist / "bills").symlink_to("../gone")  # As a build of 0.3.17 leaves it.
        release_page.checkpoint(self.app, checkpoint)
        self.git("checkout", "--quiet", "--", ".")
        self.assertTrue(self.install())
        release_page.restore(self.app, checkpoint)
        self.assertEqual(self.served(), "before")
        self.assertTrue((self.dist / "bills").is_symlink())
        self.assertFalse((self.dist / release_page.MARKER).exists())

    def test_a_stale_page_is_not_kept_for_a_rollback(self):
        release_page.checkpoint(self.app, self.assets)
        self.assertFalse((self.assets / "dist").exists())


if __name__ == "__main__":
    unittest.main()
