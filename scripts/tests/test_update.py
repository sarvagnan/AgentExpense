"""make update between tagged releases of a local bare repository; no network.

`make test-update` runs this module; it needs `make core`. It exports the files a commit of
this working copy would contain into a disposable source repository under the test root and tags:

- the installed version (VERSION): the export as it is (main stays here, as if cloned when it was the latest);
- the next minor: a release that changes only the version files and the changelog;
- the minor after it: a release whose ledger step damages the database and a receipt, so
  its own checks fail; it also builds no frontend;
- the third minor's rc.1: a pre-release, which make update ignores without --pre.

It pushes them to a bare repository, clones it (plain git and jj-colocated), gives each
clone a separate server environment, builds a fictional SQLite ledger from the asha fixture
and runs the real `make update`. The releases' wheels hold the installed Rust core. A fake
systemctl or launchctl stands in for the service manager; no real service is touched.

A second bare repository has releases that raise the ledger format with a migration.
Migrations change readable format 2 ledgers only: on a SQLite ledger the upgrade step just
checks the store. That scenario therefore starts from a format 2 ledger, and goes with it.
The test migration lives only in the disposable repository, never in migrations/.
"""

from base64 import urlsafe_b64encode
from hashlib import sha256
from contextlib import closing
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile

from test_fresh_clone import INHERITED, committed_files

APPLICATION = Path(__file__).resolve().parents[2]
ENABLED = os.environ.get("AGENTEXPENSE_UPDATE_TEST") == "1"
REASON = "slow: builds and updates disposable clones; run make test-update"

# The test release raises the current format by one, whatever it is (AGENTS.md: tests use the constant).
sys.path.insert(0, str(APPLICATION / "scripts"))
from ledger_manifest import CURRENT_FORMAT, sqlite_identity  # noqa: E402
from check_version import CORE_PACKAGES  # noqa: E402
from core_wheel import SUMS, digest, wheel_name  # noqa: E402

SERVER_PYTHON = APPLICATION / "review-dashboard/server/.venv/bin/python"
NEXT_FORMAT = CURRENT_FORMAT + 1
# The export is the installed release; the test releases are the next minors after it.
INSTALLED = (APPLICATION / "VERSION").read_text().strip()
_major, _minor = map(int, INSTALLED.split(".")[:2])
NEXT, FAILING, PRE = (f"{_major}.{_minor + step}.0" for step in (1, 2, 3))
MIGRATION = f'''"""Format {CURRENT_FORMAT} -> {NEXT_FORMAT}, only in make update's test releases: adds testField to ledger.json.

The dashboard copies the manifest into meta.ledger; that is the one declared output change.
"""
from store import dump, read_json

SOURCE_FORMAT = {CURRENT_FORMAT}
TARGET_FORMAT = {NEXT_FORMAT}
OUTPUT_CHANGES = ('$.meta.ledger.testField',)


def plan(root, options):
    manifest = read_json(root / 'ledger.json')
    return {{**manifest, 'format': {NEXT_FORMAT}, 'testField': True}}, read_json(root / 'data/accounts.json')


def apply(root, result):
    dump(root / 'ledger.json', result[0])
'''

DAMAGE = """import os
from pathlib import Path
import sqlite3

root = Path(os.environ["LEDGER_DIR"])
db = sqlite3.connect(root / "ledger.sqlite3")
with db:
    db.execute("DELETE FROM entry_postings")
db.close()
next(path for path in root.glob("Bills/**/*") if path.is_file()).write_text("damaged")
print("Injected damage: this test release must roll back.")
"""

FAKE_SERVICE = """#!/bin/sh
# Records the call; never contacts a real service manager.
printf '%s %s\\n' "$(basename "$0")" "$*" >> "$FAKE_SERVICE_LOG"
case "$(basename "$0") $1 $2" in
  "systemctl --user is-active") echo active ;;
  "systemctl --user show") printf '"LEDGER_DIR=%s"\n' "$FAKE_LEDGER_DIR" ;;
  "launchctl print "*) printf 'path = %s\nstate = running\n' "$FAKE_PLIST" ;;
esac
exit 0
"""

state = {}


def run(command, cwd, env, check=True, **options):
    result = subprocess.run(
        command, cwd=cwd, env=env, capture_output=True, text=True, **options
    )
    if check and result.returncode:
        raise AssertionError(
            f"{command} failed:\n{result.stdout[-3000:]}\n{result.stderr[-3000:]}"
        )
    return result.stdout.strip()


def update_output_excerpt(output):
    failures = re.findall(r"(?m)^(?:FAIL|ERROR):[^\n]*", output)
    return "\n".join([*failures, output[-6000:]])


def replace_once(path, old, new):
    text = path.read_text()
    if old not in text:
        raise AssertionError(f"{path}: {old!r} not found")
    path.write_text(text.replace(old, new, 1))


def bump_version(root, old, new, changes):
    """The version files a release changes, then its changelog entry."""
    (root / "VERSION").write_text(new + "\n")
    replace_once(
        root / "review-dashboard/package.json",
        f'"version": "{old}"',
        f'"version": "{new}"',
    )
    lock = root / "review-dashboard/package-lock.json"
    lines = lock.read_text().split("\n")
    hits = [
        i for i, line in enumerate(lines[:12]) if line.strip() == f'"version": "{old}",'
    ]
    assert len(hits) == 2, hits
    for i in hits:
        lines[i] = lines[i].replace(old, new)
    lock.write_text("\n".join(lines))
    replace_once(
        root / "review-dashboard/server/pyproject.toml",
        f'version = "{old}"',
        f'version = "{new}"',
    )
    replace_once(
        root / "review-dashboard/server/uv.lock",
        f'name = "expense-dashboard-server"\nversion = "{old}"',
        f'name = "expense-dashboard-server"\nversion = "{new}"',
    )
    replace_once(root / "core/Cargo.toml", f'version = "{old}"', f'version = "{new}"')
    for name in CORE_PACKAGES:
        replace_once(
            root / "core/Cargo.lock",
            f'name = "{name}"\nversion = "{old}"',
            f'name = "{name}"\nversion = "{new}"',
        )
    replace_once(
        root / "core/fuzz/Cargo.lock",
        f'name = "agentexpense-core"\nversion = "{old}"',
        f'name = "agentexpense-core"\nversion = "{new}"',
    )
    replace_once(
        root / "CHANGELOG.md",
        "## [Unreleased]\n",
        f"## [Unreleased]\n\n## [{new}] - 2026-11-05\n\n{changes}\n",
    )


def installed_core():
    """The files of the Rust core that `make core` installed for the server."""
    script = "import agentexpense_core; print(agentexpense_core.__file__)"
    found = subprocess.run(
        [SERVER_PYTHON, "-c", script], capture_output=True, text=True
    )
    if found.returncode:
        raise AssertionError("SQLite ledgers need the Rust core. Run make core.")
    folder = Path(found.stdout.strip()).parent
    return {
        path.name: path.read_bytes()
        for path in folder.iterdir()
        if path.suffix in (".py", ".so")
    }


def make_wheel(directory, version, core):
    """The installed core as this release's wheel, with its platform tag and real checksums."""
    directory.mkdir()
    wheel = directory / wheel_name(version)
    metadata = f"agentexpense_core-{version}.dist-info"
    files = {f"agentexpense_core/{name}": data for name, data in core.items()}
    files["agentexpense_core/__init__.py"] += f"\nRELEASE = {version!r}\n".encode()
    files[f"{metadata}/METADATA"] = (
        f"Metadata-Version: 2.1\nName: agentexpense-core\nVersion: {version}\n"
    ).encode()
    files[f"{metadata}/WHEEL"] = (
        f"Wheel-Version: 1.0\nRoot-Is-Purelib: false\nTag: {wheel.stem.split('-', 2)[2]}\n"
    ).encode()
    with ZipFile(wheel, "w") as archive:
        records = []
        for name, data in files.items():
            archive.writestr(name, data)
            encoded = urlsafe_b64encode(sha256(data).digest()).decode().rstrip("=")
            records.append(f"{name},sha256={encoded},{len(data)}\n")
        archive.writestr(
            f"{metadata}/RECORD", "".join(records) + f"{metadata}/RECORD,,\n"
        )
    (directory / SUMS).write_text(f"{digest(wheel)}  {wheel.name}\n")
    return wheel


def plain_release(root):
    bump_version(
        root,
        INSTALLED,
        NEXT,
        "### Changed\n\n- Nothing but the version (test release).\n\n"
        "### Upgrade notes\n\n1. Run `make update`.",
    )


def damaging_release(root):
    (root / "scripts/damage.py").write_text(DAMAGE)
    recipe = '\tHLEDGER_BIN="$(HLEDGER)" $(LEDGER_PYTHON) scripts/ledger/upgrade_ledger.py $(ARGS)\n'
    replace_once(
        root / "Makefile", recipe, recipe + "\t$(LEDGER_PYTHON) scripts/damage.py\n"
    )
    # A build that returns success but leaves dist stale, for the clone without a ledger.
    package = root / "review-dashboard/package.json"
    value = json.loads(package.read_text())
    value["scripts"]["build"] = "node --version"
    package.write_text(json.dumps(value, indent=2) + "\n")
    bump_version(
        root,
        NEXT,
        FAILING,
        "### Changed\n\n- A release that damages the ledger (test release).\n\n"
        "### Upgrade notes\n\n1. Run `make update`.",
    )


def migrating_release(root):
    """A release that raises the ledger format, as a real one would."""
    replace_once(
        root / "scripts/ledger_manifest.py",
        f"CURRENT_FORMAT = {CURRENT_FORMAT}\n",
        f"CURRENT_FORMAT = {NEXT_FORMAT}\n",
    )
    replace_once(
        root / "review-dashboard/scripts/ledger-manifest.mjs",
        f"export const CURRENT_FORMAT = {CURRENT_FORMAT};",
        f"export const CURRENT_FORMAT = {NEXT_FORMAT};",
    )
    schema = root / "schema/ledger.schema.json"
    value = json.loads(schema.read_text())
    assert value["properties"]["format"]["const"] == CURRENT_FORMAT
    value["properties"]["format"]["const"] = NEXT_FORMAT
    value["properties"]["testField"] = {"type": "boolean"}
    schema.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")
    (root / f"migrations/{NEXT_FORMAT:04d}_test_field.py").write_text(MIGRATION)
    for manifest in sorted((root / "fixtures/ledgers").glob("*/ledger.json")):
        value = json.loads(manifest.read_text())
        manifest.write_text(
            json.dumps(
                {**value, "format": NEXT_FORMAT, "testField": True},
                indent=2,
                ensure_ascii=False,
            )
            + "\n"
        )
    bump_version(
        root,
        INSTALLED,
        NEXT,
        f"### Added\n\n- Ledger format {NEXT_FORMAT}: `ledger.json` gains `testField` (test release).\n\n"
        f"### Upgrade notes\n\n1. Run `make update`; it upgrades the ledger to format {NEXT_FORMAT}.",
    )


def failing_check_release(root):
    replace_once(
        root / "Makefile",
        "verify-data: ledger\n",
        "verify-data: ledger\n\t@echo 'Injected failure: this test release must roll back.' >&2\n\t@exit 1\n",
    )
    bump_version(
        root,
        NEXT,
        FAILING,
        "### Changed\n\n- A release whose own checks fail (test release).\n\n"
        "### Upgrade notes\n\n1. Run `make update`.",
    )


def setUpModule():
    if not ENABLED:
        return
    core = installed_core()
    base = Path(
        tempfile.mkdtemp(prefix="update-", dir=os.environ.get("EXPENSES_TEST_TMP"))
    )
    environ = {key: value for key, value in os.environ.items() if key not in INHERITED}
    (base / "gitconfig").write_text(
        "[user]\n\tname = Update Fixture\n\temail = update@example.invalid\n"
        "[init]\n\tdefaultBranch = main\n[advice]\n\tdetachedHead = false\n"
    )
    (base / "jj.toml").write_text(
        '[user]\nname = "Update Fixture"\nemail = "update@example.invalid"\n'
    )
    fake = base / "fake-bin"
    fake.mkdir()
    for name in ("systemctl", "launchctl"):
        (fake / name).write_text(FAKE_SERVICE)
        (fake / name).chmod(0o755)
    environ.update(
        GIT_CONFIG_GLOBAL=str(base / "gitconfig"),
        GIT_CONFIG_NOSYSTEM="1",
        JJ_CONFIG=str(base / "jj.toml"),
        XDG_CONFIG_HOME=str(base / "config"),
        PATH=str(fake) + os.pathsep + environ["PATH"],
        GIT_TERMINAL_PROMPT="0",
        UV_OFFLINE="1",
        UV_NO_SYNC="1",
        npm_config_offline="true",
    )
    source = base / "source"
    for name in committed_files():
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(APPLICATION / name, target, follow_symlinks=False)
    run(["git", "init", "--quiet"], source, environ)

    def release(remote, version, message):
        """Commit the source as a release, and publish its tag in one bare repository."""
        run(["python3", "scripts/check_version.py"], source, environ)
        run(["git", "add", "--all"], source, environ)
        run(["git", "commit", "--quiet", "-m", message], source, environ)
        publish(remote, version)
        return run(["git", "rev-parse", "HEAD"], source, environ)

    def publish(remote, version):
        tag = f"v{version}"
        run(["git", "tag", "-f", "-a", tag, "-m", tag], source, environ)
        run(["git", "push", "--quiet", str(remote), tag], source, environ)

    remotes, commits = {}, {}
    for name, releases in (
        ("sqlite", ((NEXT, plain_release), (FAILING, damaging_release))),
        ("format 2", ((NEXT, migrating_release), (FAILING, failing_check_release))),
    ):
        remote = remotes[name] = base / f"{name}.git"
        run(["git", "init", "--quiet", "--bare", str(remote)], base, environ)
        if name == "sqlite":
            release(remote, INSTALLED, f"AgentExpense {INSTALLED}")
        else:  # Another history after the same installed release.
            run(
                ["git", "switch", "--quiet", "-C", "main", "installed"], source, environ
            )
            publish(remote, INSTALLED)
        run(["git", "branch", "-f", "installed"], source, environ)
        run(["git", "push", "--quiet", str(remote), "main"], source, environ)
        for version, change in releases:
            change(source)
            message = f"AgentExpense {version}: {change.__name__}"
            commits[name, version] = release(remote, version, message)
        publish(remote, f"{PRE}-rc.1")
    state.update(
        base=base,
        environ=environ,
        remotes=remotes,
        commits=commits,
        wheels={
            version: str(make_wheel(base / version, version, core))
            for version in (INSTALLED, NEXT, FAILING)
        },
        fake_log=base / "service.log",
    )


def tearDownModule():
    if state.get("base"):
        shutil.rmtree(state["base"], ignore_errors=True)


def install(clone):
    """Keep each fixture wheel installation separate from the host and other clones."""
    modules = clone / "review-dashboard/node_modules"
    modules.mkdir()
    for entry in (APPLICATION / "review-dashboard/node_modules").iterdir():
        if not entry.name.startswith(".vite"):
            (modules / entry.name).symlink_to(entry)
    shutil.copytree(
        APPLICATION / "review-dashboard/server/.venv",
        clone / "review-dashboard/server/.venv",
        symlinks=True,
        ignore=shutil.ignore_patterns("agentexpense-core-*", "agentexpense_core_*.pth"),
    )


def copy_asha(clone, target):
    shutil.copytree(
        clone / "fixtures/ledgers/asha",
        target,
        ignore=shutil.ignore_patterns("expense_ledger.ledger", "drafts", ".lock"),
    )


def ledger_contents(root):
    """Every row and receipt that must survive an update or its rollback."""
    skipped = ("ledger_state", "backup_pins", "evidence_operations")
    database = (root / "ledger.sqlite3").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(database, uri=True)) as db:
        names = db.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        rows = {
            name: sorted(map(repr, db.execute(f'SELECT * FROM "{name}"')))
            for (name,) in names
            if name not in skipped
        }
    receipts = {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in (root / "Bills").rglob("*")
        if path.is_file()
    }
    return rows, receipts


@unittest.skipUnless(ENABLED, REASON)
class UpdateScenario(unittest.TestCase):
    """The clone holds the installed release, and `ledger` a SQLite ledger."""

    kind = None  # The application clone: plain git, or jj colocated with git.
    remote = "sqlite"
    service = None
    shell_ledger = True

    @classmethod
    def setUpClass(cls):
        if cls.kind is None:
            raise unittest.SkipTest("base class")
        base, environ = state["base"], dict(state["environ"])
        cls.clone, cls.ledger = base / cls.__name__, base / f"{cls.__name__} ledger"
        if cls.kind == "jj":
            run(
                [
                    "jj",
                    "git",
                    "clone",
                    "--colocate",
                    str(state["remotes"][cls.remote]),
                    str(cls.clone),
                ],
                base,
                environ,
            )
        else:
            run(
                [
                    "git",
                    "clone",
                    "--quiet",
                    str(state["remotes"][cls.remote]),
                    str(cls.clone),
                ],
                base,
                environ,
            )
        install(cls.clone)
        environ["FAKE_SERVICE_LOG"] = str(state["fake_log"])
        if cls.service:
            (cls.clone / "local.json").write_text(
                json.dumps({"service": dict([cls.service])})
            )
            cls.make_ledger(environ)
            plist = base / f"{cls.__name__}.plist"
            plist.write_bytes(
                plistlib.dumps(
                    {"EnvironmentVariables": {"LEDGER_DIR": str(cls.ledger)}}
                )
            )
            environ.update(
                LEDGER_DIR=str(cls.ledger),
                FAKE_LEDGER_DIR=str(cls.ledger),
                FAKE_PLIST=str(plist),
            )
        cls.environ = environ
        installed = run(
            ["make", "--no-print-directory", "install"],
            cls.clone,
            dict(environ, CORE_WHEEL=state["wheels"][INSTALLED]),
        )
        if f"Installed Rust core {INSTALLED}" not in installed:
            raise AssertionError(installed)
        cls.initial = cls.app_commit()
        if cls.service:
            cls.record_ledger()

    @classmethod
    def app_commit(cls):
        if cls.kind == "jj":
            return run(
                ["jj", "log", "-r", "@-", "--no-graph", "-T", "commit_id"],
                cls.clone,
                cls.environ,
            )
        return run(["git", "rev-parse", "HEAD"], cls.clone, cls.environ)

    @classmethod
    def make_ledger(cls, environ):
        copy_asha(cls.clone, cls.ledger)
        run(
            [SERVER_PYTHON, "scripts/fixtures/sqlite_ledger.py", str(cls.ledger)],
            APPLICATION,
            environ,
        )

    @classmethod
    def record_ledger(cls):
        """What the ledger holds before any update."""
        cls.identity = sqlite_identity(cls.ledger)
        cls.checkpoint = f"{cls.identity[1]}-{cls.identity[2]:020}"
        cls.contents = ledger_contents(cls.ledger)

    def assert_ledger_unchanged(self):
        """The same saves, rows and receipts, with no fence or checkpoint left behind."""
        self.assertEqual(sqlite_identity(self.ledger)[::2], self.identity[::2])
        self.assertEqual(ledger_contents(self.ledger), self.contents)
        self.assertFalse((self.ledger / ".format3/update").exists())
        self.assertEqual(list(self.ledger.glob("drafts/.release-checkpoint-*")), [])

    def update(self, *arguments, answer=None, wheel=FAILING):
        # make reports any failing recipe as status 2; the output says which outcome it was.
        state["fake_log"].unlink(missing_ok=True)
        command = ["make", "--no-print-directory", "update"] + (
            ["ARGS=" + " ".join(arguments)] if arguments else []
        )
        environ = dict(self.environ, CORE_WHEEL=state["wheels"][wheel])
        if not self.shell_ledger:
            environ.pop("LEDGER_DIR", None)
        try:
            result = subprocess.run(
                command,
                cwd=self.clone,
                env=environ,
                input=answer,
                text=True,
                stdin=None if answer is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=2400,
            )
        except subprocess.TimeoutExpired as exc:
            self.fail(
                f"Update timed out after {exc.timeout}s.\n"
                + update_output_excerpt((exc.output or b"").decode(errors="replace"))
            )
        return result.returncode, result.stdout

    def make(self, *targets):
        return subprocess.run(
            ["make", "--no-print-directory", *targets],
            cwd=self.clone,
            env=self.environ,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=600,
        )

    def check_refuses_local_changes(self):
        readme = self.clone / "README.md"
        original = readme.read_bytes()
        readme.write_bytes(original + b"\nA local edit.\n")
        try:
            code, output = self.update("--yes")
        finally:
            readme.write_bytes(original)
        self.assertEqual(code, 2, update_output_excerpt(output))
        self.assertIn("The application checkout has local changes (README.md)", output)
        self.assertIn("local.json", output)
        self.assertNotIn("Checking out", output)
        self.assert_previous_release_intact(output)
        self.assert_ledger_unchanged()
        self.assertEqual(self.service_calls(), [])

    def service_calls(self):
        return (
            state["fake_log"].read_text().splitlines()
            if state["fake_log"].exists()
            else []
        )

    def clean(self, root):
        if (root / ".jj").is_dir():
            return (
                run(["jj", "diff", "-r", "@", "--name-only"], root, self.environ) == ""
            )
        return run(["git", "status", "--porcelain"], root, self.environ) == ""

    @property
    def dist(self):
        return self.clone / "review-dashboard/dist"

    def assert_frontend_version(self, version):
        self.assertTrue((self.dist / "index.html").is_file())
        self.assertEqual((self.dist / ".app-version").read_text().strip(), version)

    def wheel_version(self):
        return run(
            [
                str(self.clone / "review-dashboard/server/.venv/bin/python"),
                "-I",
                "-c",
                "import agentexpense_core; print(agentexpense_core.RELEASE)",
            ],
            self.clone,
            self.environ,
        )

    def assert_previous_release_intact(self, output):
        self.assertEqual(
            (self.clone / "VERSION").read_text().strip(), INSTALLED, output[-4000:]
        )
        self.assertEqual(self.app_commit(), self.initial)
        self.assertEqual(self.wheel_version(), INSTALLED)
        self.assertTrue(self.clean(self.clone), output[-4000:])
        if self.kind == "git":
            self.assertEqual(
                run(
                    ["git", "symbolic-ref", "--short", "HEAD"], self.clone, self.environ
                ),
                "main",
            )

    def restarts(self):
        return [
            call
            for call in self.service_calls()
            if re.search(" (restart|kickstart) ", call)
        ]

    def assert_rolled_back(self, output, step):
        """What every failed update says and leaves, whatever the ledger."""
        self.assertNotIn("[y/N]", output)
        self.assertIn("Upgrading the ledger: make upgrade-ledger", output)
        self.assertIn(f"Installed Rust core {FAILING}", output)
        self.assertIn(f'Update to {FAILING} failed during "{step}"', output)
        self.assertIn(f"Nothing from {FAILING} remains installed.", output)
        self.assertIn(
            f"restored: ledger restored to its checkpoint {self.checkpoint[:12]}",
            output,
        )
        self.assertIn("restored: journal and dashboard rebuilt", output)
        self.assertIn(
            f"restored: Rust core installation restored for {INSTALLED}", output
        )
        self.assertNotIn("NOT restored", output)
        self.assert_previous_release_intact(output)
        self.assert_frontend_version(INSTALLED)
        # The previous release still works with the restored ledger.
        verify = self.make("verify-data")
        self.assertEqual(verify.returncode, 0, verify.stdout[-4000:])
        # Only the rollback restarts the service: the release failed before its restart.
        self.assertEqual(len(self.restarts()), 1, self.service_calls())

    def assert_updated(self, output, *, prompt, ledger_format):
        self.assertEqual(
            f"Update AgentExpense {INSTALLED} to {NEXT}? [y/N]" in output, prompt
        )
        self.assertIn(
            f"AgentExpense updated from {INSTALLED} to {NEXT}. Ledger format {ledger_format}. The server was restarted.",
            output,
        )
        self.assertIn(f"Ledger checkpoint: {self.checkpoint}", output)
        self.assert_frontend_version(NEXT)
        self.assertIn(f"## [{NEXT}] - 2026-11-05", output)
        self.assertNotIn(f"## [{FAILING}]", output)
        self.assertEqual((self.clone / "VERSION").read_text().strip(), NEXT)
        self.assertIn(f"Installed Rust core {NEXT}", output)
        self.assertEqual(self.wheel_version(), NEXT)
        self.assertEqual(self.app_commit(), state["commits"][self.remote, NEXT])
        self.assertTrue(self.clean(self.clone))
        self.assertEqual(len(self.restarts()), 1, self.service_calls())

    def check_damaged_ledger_rolls_back(self):
        """The release damages the ledger, its check notices, and the sealed checkpoint
        brings every row and receipt back."""
        code, output = self.update("--yes")
        self.assertEqual(code, 2, update_output_excerpt(output))
        self.assertIn("Injected damage: this test release must roll back.", output)
        self.assertIn("Update failed: SQLite verify failed.", output)
        self.assert_rolled_back(output, "Checking the installation")
        self.assert_ledger_unchanged()
        # Every restore gives the database a new incarnation.
        self.assertNotEqual(sqlite_identity(self.ledger), self.identity)
        self.assert_stopped_before_its_restart()
        type(self).record_ledger()

    def assert_stopped_before_its_restart(self):
        stops = [
            index
            for index, call in enumerate(self.service_calls())
            if re.search(" (stop|bootout) ", call)
        ]
        self.assertEqual(len(stops), 1, self.service_calls())
        self.assertLess(stops[0], self.service_calls().index(self.restarts()[0]))

    def check_update(self, *, prompt):
        arguments = ["--to", f"v{NEXT}"] if prompt else ["--yes", "--to", f"v{NEXT}"]
        code, output = self.update(
            *arguments, answer="y\n" if prompt else None, wheel=NEXT
        )
        self.assertEqual(code, 0, update_output_excerpt(output))
        self.assert_updated(output, prompt=prompt, ledger_format=3)
        self.assertIn("PASS · Ledger already uses format 3", output)
        self.assert_ledger_unchanged()
        self.assertEqual(sqlite_identity(self.ledger), self.identity)
        self.assert_stopped_before_its_restart()
        doctor = self.make("doctor")
        self.assertEqual(doctor.returncode, 0, doctor.stdout)
        self.assertIn(
            f"{NEXT} matches app {NEXT}. Server uses Rust format 3 store.",
            doctor.stdout,
        )
        path = re.escape(str(self.ledger.resolve()))
        self.assertRegex(
            doctor.stdout, rf"(?m)^Ledger +ok +format 3 at {path}, SQLite store$"
        )


class GitCloneUpdate(UpdateScenario):
    """A plain git clone on main and a systemd unit."""

    kind = "git"
    service = ("systemd", "agentexpense-test.service")
    shell_ledger = False

    def test_1_refuses_local_changes(self):
        self.check_refuses_local_changes()

    def test_2_prompt_shows_changes_and_no_cancels(self):
        code, output = self.update(answer="n\n")
        self.assertEqual(code, 2, update_output_excerpt(output))
        self.assertIn(f"Changes from {INSTALLED} to {FAILING}:", output)
        self.assertLess(
            output.index(f"## [{FAILING}] - 2026-11-05"),
            output.index(f"## [{NEXT}] - 2026-11-05"),
        )
        self.assertNotIn(f"## [{INSTALLED}]", output)
        self.assertNotIn(PRE, output.split("Changes from")[1])
        self.assertIn(f"Update AgentExpense {INSTALLED} to {FAILING}? [y/N]", output)
        self.assertIn("Update cancelled; nothing changed.", output)
        self.assertNotIn(
            "systemctl --user stop agentexpense-test.service", self.service_calls()
        )
        self.assert_previous_release_intact(output)
        self.assert_ledger_unchanged()

    def test_3_a_release_that_damages_the_ledger_rolls_back(self):
        self.check_damaged_ledger_rolls_back()
        self.assertIn(
            "systemctl --user restart agentexpense-test.service", self.service_calls()
        )

    def test_4_update_with_prompt(self):
        self.check_update(prompt=True)
        self.assertIn(
            "systemctl --user restart agentexpense-test.service", self.service_calls()
        )
        self.assertGreaterEqual(
            self.service_calls().count(
                "systemctl --user is-active agentexpense-test.service"
            ),
            3,
        )

    def test_5_refuses_to_downgrade(self):
        code, output = self.update("--yes", "--to", f"v{INSTALLED}")
        self.assertEqual(code, 2, update_output_excerpt(output))
        self.assertIn(
            f"v{INSTALLED} is older than the installed {NEXT}; make update never downgrades.",
            output,
        )
        self.assertEqual((self.clone / "VERSION").read_text().strip(), NEXT)
        self.assertEqual(self.app_commit(), state["commits"][self.remote, NEXT])
        self.assert_ledger_unchanged()
        self.assertEqual(self.service_calls(), [])


class JjCloneUpdate(UpdateScenario):
    """A jj clone colocated with git and a launchd agent."""

    kind = "jj"
    service = ("launchd", "org.example.agentexpense-test")

    def test_1_refuses_local_changes(self):
        self.check_refuses_local_changes()

    def test_2_a_release_that_damages_the_ledger_rolls_back(self):
        self.check_damaged_ledger_rolls_back()
        self.assertTrue(
            any(
                re.fullmatch(
                    r"launchctl kickstart -k gui/\d+/org\.example\.agentexpense-test",
                    call,
                )
                for call in self.service_calls()
            ),
            self.service_calls(),
        )

    def test_3_yes_skips_the_prompt(self):
        self.check_update(prompt=False)


class MigrationUpdate(UpdateScenario):
    """Releases that raise the format of a readable format 2 ledger in a jj repository."""

    kind = "git"
    remote = "format 2"
    service = ("systemd", "agentexpense-test.service")

    @classmethod
    def make_ledger(cls, environ):
        environ["EXPENSES_CORE"] = "0"  # The core reads only the current format.
        copy_asha(cls.clone, cls.ledger)
        (cls.ledger / ".gitignore").write_text(
            "/drafts/\n/.lock\n/expense_ledger.ledger\n"
        )
        run(
            ["jj", "git", "init", "--colocate", str(cls.ledger)],
            cls.ledger.parent,
            environ,
        )
        run(["jj", "commit", "-m", "Fictional ledger baseline"], cls.ledger, environ)
        run(["jj", "bookmark", "set", "main", "-r", "@-"], cls.ledger, environ)

    @classmethod
    def ledger_log(cls, template):
        command = ["jj", "log", "-r", "@-", "--no-graph", "-T", template]
        return run(command, cls.ledger, cls.environ)

    @classmethod
    def record_ledger(cls):
        cls.checkpoint = cls.ledger_log("commit_id")

    def assert_ledger_unchanged(self):
        self.assertEqual(self.ledger_log("commit_id"), self.checkpoint)
        self.assertTrue(self.clean(self.ledger))
        self.assertEqual(self.manifest()["format"], CURRENT_FORMAT)
        self.assertNotIn("testField", self.manifest())

    def manifest(self):
        return json.loads((self.ledger / "ledger.json").read_text())

    def test_1_failure_after_migration_rolls_back(self):
        code, output = self.update("--yes")
        self.assertEqual(code, 2, update_output_excerpt(output))
        # The failure came after the ledger migration had been committed.
        self.assertIn(f"Upgraded ledger to format {NEXT_FORMAT}.", output)
        self.assertIn("Injected failure: this test release must roll back.", output)
        self.assert_rolled_back(output, "Checking the installation")
        self.assert_ledger_unchanged()
        self.assertTrue((self.ledger / "expense_ledger.ledger").is_file())

    def test_2_update_migrates_the_ledger(self):
        code, output = self.update("--yes", "--to", f"v{NEXT}", wheel=NEXT)
        self.assertEqual(code, 0, update_output_excerpt(output))
        self.assert_updated(output, prompt=False, ledger_format=NEXT_FORMAT)
        self.assertIn("scripts/ledger/check_store.py", output)
        self.assertTrue((self.dist / "data/dashboard.json.gz").is_file())
        self.assertEqual(self.manifest()["format"], NEXT_FORMAT)
        self.assertIs(self.manifest()["testField"], True)
        self.assertTrue(self.clean(self.ledger))
        self.assertEqual(
            self.ledger_log("description").strip(),
            f"Upgrade ledger format {CURRENT_FORMAT} → {NEXT_FORMAT} (app v{NEXT})",
        )


class LedgerlessUpdate(UpdateScenario):
    kind = "git"

    def test_1_stale_frontend_fails_and_rollback_rebuilds(self):
        self.dist.mkdir()
        (self.dist / "index.html").touch()
        (self.dist / ".app-version").write_text("0.0.0\n")
        code, output = self.update("--yes")
        self.assertEqual(code, 2, update_output_excerpt(output))
        self.assertIn(
            f"Built frontend version 0.0.0 differs from application {FAILING}", output
        )
        self.assertIn(f"Nothing from {FAILING} remains installed.", output)
        self.assert_frontend_version(INSTALLED)
        self.assertEqual(self.app_commit(), self.initial)

    def test_2_builds_frontend_without_a_ledger(self):
        code, output = self.update("--yes", "--to", f"v{NEXT}", wheel=NEXT)
        self.assertEqual(code, 0, update_output_excerpt(output))
        self.assertIn("WARNING: No ledger selected", output)
        self.assertNotIn("Ledger checkpoint:", output)
        self.assertNotIn("scripts/ledger/check_store.py", output)
        self.assertFalse((self.dist / "data").exists())
        self.assert_frontend_version(NEXT)


if __name__ == "__main__":
    unittest.main()
