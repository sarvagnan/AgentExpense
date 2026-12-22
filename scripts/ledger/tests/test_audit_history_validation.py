"""Where upgrade_ledger.py starts the audit history, in jj and plain git repositories."""

from argparse import Namespace
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import audit
import audit_changes
import commit
from store import dump, read_json
from test_ledger import Fixture, entry


class RepositoryCase(Fixture):
    """The small ledger as readable files in its own jj repository."""

    def setUp(self):
        super().setUp()
        self.config = self.root / "test-jj.toml"
        self.config.write_text(
            '[user]\nname="Offline audit test"\nemail="test@example.invalid"\n'
        )
        self.env = patch.dict(
            os.environ,
            {
                "JJ_CONFIG": str(self.config),
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        (self.root / ".gitignore").write_text(
            "/.lock\n/expense_ledger.ledger\n/test-jj.toml\n"
        )
        subprocess.run(
            ["jj", "git", "init", "--colocate", str(self.root)],
            cwd=self.root,
            check=True,
            capture_output=True,
        )
        self.jj("commit", "-m", "Baseline")
        self.jj("bookmark", "set", "main", "-r", "@-")

    def jj(self, *args):
        return subprocess.check_output(
            ["jj", "-R", str(self.root), *args],
            cwd=self.root,
            text=True,
            stderr=subprocess.PIPE,
        ).strip()

    def raw_commit(self, message):
        self.jj("commit", "-m", message)
        self.jj("bookmark", "set", "main", "-r", "@-")
        return self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")


class UpgradeAuditTests(RepositoryCase):
    def test_existing_format_two_upgrade_seeds_once_without_warning(self):
        from audit import records
        from audit_changes import unrecorded
        from ledger_manifest import read_manifest
        from upgrade_ledger import upgrade

        dump(self.year, [entry(description="Before upgrading audit support")])
        self.raw_commit("Historical owner change")
        with redirect_stdout(io.StringIO()):
            upgrade(self.root, Namespace(dry_run=True))
        self.assertNotIn("auditStart", read_manifest(self.root))
        with redirect_stdout(io.StringIO()):
            upgrade(self.root, Namespace(dry_run=False))
        self.assertIn("auditStart", read_manifest(self.root))
        self.assertEqual(unrecorded(self.root, records(self.root)), [])
        start = read_manifest(self.root)["auditStart"]
        with redirect_stdout(io.StringIO()):
            upgrade(self.root, Namespace(dry_run=False))
        self.assertEqual(start, read_manifest(self.root)["auditStart"])

    def test_current_format_dry_run_does_not_snapshot_dirty_edits(self):
        from upgrade_ledger import upgrade

        dump(self.year, [entry(description="Unsnapshotted edit")])
        before = audit_changes.read_jj(
            self.root, "op", "log", "--limit", "1", "--no-graph", "-T", "id"
        )
        with redirect_stdout(io.StringIO()):
            upgrade(self.root, Namespace(dry_run=True))
        self.assertEqual(
            audit_changes.read_jj(
                self.root, "op", "log", "--limit", "1", "--no-graph", "-T", "id"
            ),
            before,
        )
        self.assertNotIn("auditStart", read_json(self.root / "ledger.json"))


class GitBranchTests(Fixture):
    def test_upgrade_after_plain_new(self):
        from upgrade_ledger import upgrade

        case = RepositoryCase()
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.jj("new")
        parent = audit_changes.identity(case.root, "@-")["commit"]
        run = subprocess.run(
            ["make", "upgrade-ledger"],
            cwd=Path(commit.__file__).resolve().parents[2],
            env={
                **os.environ,
                "LEDGER_DIR": str(case.root),
                "LEDGER_PYTHON": sys.executable,
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(
            read_json(case.root / "ledger.json")["auditStart"], {"after": parent}
        )
        self.assertEqual(
            audit_changes.unrecorded(case.root, audit.records(case.root)), []
        )
        before = audit_changes.identity(case.root, "main")["commit"]
        with redirect_stdout(io.StringIO()):
            upgrade(case.root, Namespace(dry_run=False))
        self.assertEqual(audit_changes.identity(case.root, "main")["commit"], before)

    def test_plain_git_upgrade_on_master_and_another_branch(self):
        from upgrade_ledger import upgrade, Repository

        for branch in ("master", "household"):
            with self.subTest(branch=branch):
                case = Fixture()
                case.setUp()
                try:
                    env = {
                        **os.environ,
                        "GIT_CONFIG_GLOBAL": "/dev/null",
                        "GIT_CONFIG_NOSYSTEM": "1",
                        "GIT_AUTHOR_NAME": "Offline test",
                        "GIT_COMMITTER_NAME": "Offline test",
                        "GIT_AUTHOR_EMAIL": "test@example.invalid",
                        "GIT_COMMITTER_EMAIL": "test@example.invalid",
                    }

                    def git(*args):
                        return subprocess.check_output(
                            ["git", *args],
                            cwd=case.root,
                            env=env,
                            text=True,
                            stderr=subprocess.PIPE,
                        ).strip()

                    (case.root / ".gitignore").write_text(
                        "/.lock\n/expense_ledger.ledger\n"
                    )
                    git("init", "-b", branch)
                    git("add", "-A")
                    git("commit", "-m", "Fictional baseline")
                    before = git("rev-parse", "HEAD")
                    if branch == "household":
                        run = subprocess.run(
                            ["make", "upgrade-ledger"],
                            cwd=Path(commit.__file__).resolve().parents[2],
                            env={
                                **env,
                                "LEDGER_DIR": str(case.root),
                                "LEDGER_PYTHON": sys.executable,
                            },
                            capture_output=True,
                            text=True,
                        )
                        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                    else:
                        with (
                            patch.dict(os.environ, env),
                            redirect_stdout(io.StringIO()),
                        ):
                            upgrade(case.root, Namespace(dry_run=False))
                    self.assertEqual(git("branch", "--show-current"), branch)
                    self.assertEqual(
                        read_json(case.root / "ledger.json")["auditStart"],
                        {"after": before},
                    )
                    with patch.dict(os.environ, env):
                        self.assertEqual(
                            Repository(case.root).audit_start(), {"after": before}
                        )
                finally:
                    case.doCleanups()

    def test_upgrade_outside_repository_is_clear(self):
        from upgrade_ledger import Repository

        with self.assertRaisesRegex(
            ValueError, "own repository|Initialize.*repository"
        ):
            Repository(self.root)
