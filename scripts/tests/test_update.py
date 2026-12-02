"""make update between tagged releases of a local bare repository; no network.

`make test-update` runs this module. It exports the files a commit of this working copy
would contain into a disposable source repository under the test root and tags:

- the installed version (VERSION): the export as it is (main stays here, as if cloned when it was the latest);
- the next minor: a real test migration, raising the current ledger format by one and adding `testField` to
  ledger.json, with the format, schema and fixture changes a release makes, plus its
  changelog entry;
- the minor after it: an injected ledger verification failure after the ledger migration
  has been committed;
- the third minor's rc.1: a pre-release, which make update ignores without --pre.

It pushes them to a bare repository, clones it (plain git and jj-colocated), gives each
clone a separate server environment, makes a fictional ledger from the asha fixture and
runs the real `make update` with locally built wheels. A fake systemctl or launchctl
stands in for the service manager; no real service is touched.
The test migration lives only in the disposable repository, never in migrations/.
"""

from base64 import urlsafe_b64encode
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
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
from ledger_manifest import CURRENT_FORMAT  # noqa: E402
from check_version import CORE_PACKAGES  # noqa: E402
from core_wheel import SUMS, digest, wheel_name  # noqa: E402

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
        root / "CHANGELOG.md",
        "## [Unreleased]\n",
        f"## [Unreleased]\n\n## [{new}] - 2026-11-05\n\n{changes}\n",
    )


def make_fixture_wheel(directory, version):
    """Build a minimal wheel using the release's platform tag and real checksums."""
    directory.mkdir()
    wheel = directory / wheel_name(version)
    metadata = f"agentexpense_core-{version}.dist-info"
    files = {
        "agentexpense_core/__init__.py": (
            f"RELEASE = {version!r}\n"
            'def load_snapshot(*args):\n    raise AssertionError("fictional wheel must never read")\n'
            'def plan_write(*args):\n    raise AssertionError("fictional wheel must never write")\n'
        ),
        f"{metadata}/METADATA": f"Metadata-Version: 2.1\nName: agentexpense-core\nVersion: {version}\n",
        f"{metadata}/WHEEL": f"Wheel-Version: 1.0\nRoot-Is-Purelib: false\nTag: {wheel.stem.split('-', 2)[2]}\n",
    }
    with ZipFile(wheel, "w") as archive:
        records = []
        for name, source in files.items():
            data = source.encode()
            archive.writestr(name, data)
            encoded = urlsafe_b64encode(sha256(data).digest()).decode().rstrip("=")
            records.append(f"{name},sha256={encoded},{len(data)}\n")
        archive.writestr(
            f"{metadata}/RECORD", "".join(records) + f"{metadata}/RECORD,,\n"
        )
    (directory / SUMS).write_text(f"{digest(wheel)}  {wheel.name}\n")
    return wheel


def release_020(root):
    """A release that bumps the ledger format, as a real one would."""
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


def release_030(root):
    replace_once(
        root / "Makefile",
        "verify-data: ledger\n",
        "verify-data: ledger\n\t@echo 'Injected failure: this test release must roll back.' >&2\n\t@exit 1\n",
    )
    # With no ledger to verify, simulate a build returning success but leaving dist stale.
    package = root / "review-dashboard/package.json"
    value = json.loads(package.read_text())
    value["scripts"]["build"] = "node --version"
    package.write_text(json.dumps(value, indent=2) + "\n")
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
        EXPENSES_CORE="0",
    )
    source, remote = base / "source", base / "remote.git"
    for name in committed_files():
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(APPLICATION / name, target, follow_symlinks=False)
    run(["git", "init", "--quiet"], source, environ)
    run(["git", "init", "--quiet", "--bare", str(remote)], base, environ)
    commits = {}

    def release(version, message):
        run(["python3", "scripts/check_version.py"], source, environ)
        run(["git", "add", "--all"], source, environ)
        run(["git", "commit", "--quiet", "-m", message], source, environ)
        run(
            ["git", "tag", "-a", "v" + version, "-m", "AgentExpense " + version],
            source,
            environ,
        )
        commits[version] = run(["git", "rev-parse", "HEAD"], source, environ)

    release(INSTALLED, f"AgentExpense {INSTALLED}")
    run(
        ["git", "push", "--quiet", str(remote), "main", f"v{INSTALLED}"],
        source,
        environ,
    )
    release_020(source)
    release(NEXT, f"AgentExpense {NEXT}: test ledger format {NEXT_FORMAT}")
    release_030(source)
    release(FAILING, f"AgentExpense {FAILING}: injected failure")
    run(["git", "tag", "-a", f"v{PRE}-rc.1", "-m", "Pre-release"], source, environ)
    run(["git", "push", "--quiet", str(remote), "--tags"], source, environ)
    wheels = {
        version: str(make_fixture_wheel(base / version, version)) for version in commits
    }
    state.update(
        base=base,
        environ=environ,
        remote=remote,
        commits=commits,
        wheels=wheels,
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


def make_ledger(clone, target, kind, environ):
    shutil.copytree(
        clone / "fixtures/ledgers/asha",
        target,
        ignore=shutil.ignore_patterns("expense_ledger.ledger", "drafts", ".lock"),
    )
    (target / ".gitignore").write_text("/drafts/\n/.lock\n/expense_ledger.ledger\n")
    if kind == "jj":
        run(["jj", "git", "init", "--colocate", str(target)], target.parent, environ)
        run(["jj", "commit", "-m", "Fictional ledger baseline"], target, environ)
        run(["jj", "bookmark", "set", "main", "-r", "@-"], target, environ)
    else:
        # Ledger branches need not share the application's main branch name.
        run(["git", "init", "--quiet", "-b", "master"], target, environ)
        run(["git", "add", "--all"], target, environ)
        run(
            ["git", "commit", "--quiet", "-m", "Fictional ledger baseline"],
            target,
            environ,
        )


@unittest.skipUnless(ENABLED, REASON)
class UpdateScenario(unittest.TestCase):
    kind = None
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
                    str(state["remote"]),
                    str(cls.clone),
                ],
                base,
                environ,
            )
        else:
            run(
                ["git", "clone", "--quiet", str(state["remote"]), str(cls.clone)],
                base,
                environ,
            )
        install(cls.clone)
        environ["FAKE_SERVICE_LOG"] = str(state["fake_log"])
        if cls.service:
            (cls.clone / "local.json").write_text(
                json.dumps({"service": dict([cls.service])})
            )
            make_ledger(cls.clone, cls.ledger, cls.kind, environ)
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
        cls.checkpoint = cls.ledger_commit() if cls.service else None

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
    def ledger_commit(cls):
        if cls.kind == "jj":
            return run(
                ["jj", "log", "-r", "@-", "--no-graph", "-T", "commit_id"],
                cls.ledger,
                cls.environ,
            )
        return run(["git", "rev-parse", "HEAD"], cls.ledger, cls.environ)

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

    def manifest(self):
        return json.loads((self.ledger / "ledger.json").read_text())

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
        self.assertEqual(self.ledger_commit(), self.checkpoint, output[-4000:])
        self.assertTrue(self.clean(self.ledger))
        self.assertEqual(self.manifest()["format"], CURRENT_FORMAT)
        self.assertNotIn("testField", self.manifest())

    def check_failure_rolls_back(self):
        code, output = self.update("--yes")
        self.assertEqual(code, 2, update_output_excerpt(output))
        self.assertNotIn("[y/N]", output)
        # The failure came after the ledger migration had been committed.
        self.assertIn("Upgrading the ledger: make upgrade-ledger", output)
        self.assertIn(f"Installed Rust core {FAILING}", output)
        self.assertIn(f"Upgraded ledger to format {NEXT_FORMAT}.", output)
        self.assertIn("Injected failure: this test release must roll back.", output)
        self.assertIn(
            f'Update to {FAILING} failed during "Checking the installation"', output
        )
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
        # The previous release still works against the restored ledger and its rebuilt outputs.
        self.assertTrue((self.ledger / "expense_ledger.ledger").is_file())
        self.assertTrue(
            (self.clone / "review-dashboard/public/data/dashboard.json.gz").is_file()
        )
        self.assert_frontend_version(INSTALLED)
        verify = self.make("verify-data")
        self.assertEqual(verify.returncode, 0, verify.stdout[-4000:])
        # Only the rollback restarts the service: the release failed before its restart.
        calls = self.service_calls()
        self.assertEqual(
            sum(
                " restart " in f" {call} " or " kickstart " in f" {call} "
                for call in calls
            ),
            1,
            calls,
        )

    def check_update_to_020(self, *, prompt):
        arguments = ["--to", f"v{NEXT}"] if prompt else ["--yes", "--to", f"v{NEXT}"]
        code, output = self.update(
            *arguments, answer="y\n" if prompt else None, wheel=NEXT
        )
        self.assertEqual(code, 0, update_output_excerpt(output))
        self.assertEqual(
            f"Update AgentExpense {INSTALLED} to {NEXT}? [y/N]" in output, prompt
        )
        self.assertIn(
            f"AgentExpense updated from {INSTALLED} to {NEXT}. Ledger format {NEXT_FORMAT}. The server was restarted.",
            output,
        )
        self.assertIn(f"Ledger checkpoint: {self.checkpoint}", output)
        self.assertIn("scripts/ledger/check_store.py", output)
        self.assertTrue((self.dist / "data/dashboard.json.gz").is_file())
        self.assert_frontend_version(NEXT)
        self.assertIn(f"## [{NEXT}] - 2026-11-05", output)
        self.assertNotIn(f"## [{FAILING}]", output)
        self.assertEqual((self.clone / "VERSION").read_text().strip(), NEXT)
        self.assertIn(f"Installed Rust core {NEXT}", output)
        self.assertEqual(self.wheel_version(), NEXT)
        self.assertEqual(self.app_commit(), state["commits"][NEXT])
        self.assertTrue(self.clean(self.clone))
        self.assertEqual(self.manifest()["format"], NEXT_FORMAT)
        self.assertIs(self.manifest()["testField"], True)
        self.assertTrue(self.clean(self.ledger))
        template = "description" if self.kind == "jj" else None
        message = (
            run(
                ["jj", "log", "-r", "@-", "--no-graph", "-T", template],
                self.ledger,
                self.environ,
            )
            if template
            else run(["git", "log", "-1", "--format=%s"], self.ledger, self.environ)
        )
        self.assertEqual(
            message.strip(),
            f"Upgrade ledger format {CURRENT_FORMAT} → {NEXT_FORMAT} (app v{NEXT})",
        )
        self.assertTrue(self.service_calls(), "the configured service is restarted")
        doctor = self.make("doctor")
        self.assertEqual(doctor.returncode, 0, doctor.stdout)
        self.assertIn(
            f"{NEXT} matches app {NEXT}. Server uses Python (EXPENSES_CORE=0).",
            doctor.stdout,
        )
        # The upgraded format reads as current. A git-only ledger also gets doctor's
        # non-blocking warning that saves need jj, which is true of this fixture.
        ledger_path = re.escape(str(self.ledger.resolve()))
        expected = (
            rf"(?m)^Ledger +ok +format {NEXT_FORMAT} at {ledger_path}, jj repository$"
            if self.kind == "jj"
            else rf"(?m)^Ledger +warn +format {NEXT_FORMAT} at {ledger_path}, git repository without jj; saves need jj$"
        )
        self.assertRegex(doctor.stdout, expected)


class GitCloneUpdate(UpdateScenario):
    """A plain git clone on main, a git ledger and a systemd unit."""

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
        self.assert_previous_release_intact(output)

    def test_3_failure_after_migration_rolls_back(self):
        self.check_failure_rolls_back()
        self.assertIn(
            "systemctl --user restart agentexpense-test.service", self.service_calls()
        )

    def test_4_update_with_prompt(self):
        self.check_update_to_020(prompt=True)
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
        self.assertEqual(self.app_commit(), state["commits"][NEXT])
        self.assertEqual(self.service_calls(), [])


class JjCloneUpdate(UpdateScenario):
    """A jj clone colocated with git, a jj ledger and a launchd agent."""

    kind = "jj"
    service = ("launchd", "org.example.agentexpense-test")

    def test_1_refuses_local_changes(self):
        self.check_refuses_local_changes()

    def test_2_failure_after_migration_rolls_back(self):
        self.check_failure_rolls_back()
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
        self.check_update_to_020(prompt=False)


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

    def test_3_update_checks_accepts_the_default_from_older_updaters(self):
        checked = self.make("update-checks", f"LEDGER_DIR={self.clone}/ledger")
        self.assertEqual(checked.returncode, 0, update_output_excerpt(checked.stdout))
        self.assertIn("WARNING: No ledger selected", checked.stdout)
        self.assert_frontend_version(NEXT)


if __name__ == "__main__":
    unittest.main()
