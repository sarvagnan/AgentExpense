"""make update between tagged releases of a local bare repository; no network.

`make test-update` runs this module; it needs `make core`. It exports the files a commit of
this working copy would contain into a disposable source repository under the test root and tags:

- the installed version (VERSION): the export as it is (main stays here, as if cloned when it was the latest);
- the next minor: a release that changes only the version files and the changelog;
- the minor after it: a release whose ledger step damages the database and a receipt, so
  its own checks fail;
- the third minor's rc.1: a pre-release, which make update ignores without --pre.

It pushes them to a bare repository, clones it (plain git and jj-colocated), gives each
clone a separate server environment, builds a fictional SQLite ledger from the asha fixture
and runs the real `make update`. The releases' wheels hold the installed Rust core, and
their pages only name their release: no release here runs npm. A fake systemctl or
launchctl stands in for the service manager; no real service is touched.

The updater that runs is always the installed release's own code. To test an update from
a published release, set AGENTEXPENSE_UPDATE_FROM to its tag, which this repository must
have, and AGENTEXPENSE_UPDATE_FROM_WHEEL to its wheel (PublishedUpdate).

A second bare repository has the same two releases, but the first also changes the database's
schema, with a Rust core built for it. Its step lives only in the disposable repository,
never in migrations/.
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

sys.path.insert(0, str(APPLICATION / "scripts"))
from ledger_manifest import SQLITE_SCHEMA_VERSION, sqlite_identity  # noqa: E402
from check_version import CORE_PACKAGES  # noqa: E402
from core_wheel import SUMS, digest, wheel_name  # noqa: E402
from release_page import DIST, MARKER, pack  # noqa: E402

SERVER_PYTHON = APPLICATION / "review-dashboard/server/.venv/bin/python"
NEXT_SCHEMA = SQLITE_SCHEMA_VERSION + 1
# The export is the installed release; the test releases are the next minors after it.
INSTALLED = (APPLICATION / "VERSION").read_text().strip()
_major, _minor = map(int, INSTALLED.split(".")[:2])
NEXT, FAILING, PRE = (f"{_major}.{_minor + step}.0" for step in (1, 2, 3))
PUBLISHED = os.environ.get("AGENTEXPENSE_UPDATE_FROM", "")
STEP = """ALTER TABLE changes ADD COLUMN app_version TEXT;
UPDATE changes SET app_version = 'before';
"""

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


def page_text(version):
    return f"<!doctype html><title>The page of {version}</title>"


def make_page(directory, version):
    """This release's page, packed as the release workflow does, beside its wheel."""
    built = directory / "built"
    (built / DIST).mkdir(parents=True)
    (built / "VERSION").write_text(version + "\n")
    (built / DIST / ".app-version").write_text(version + "\n")
    (built / DIST / "index.html").write_text(page_text(version))
    page = pack(directory, built)
    with (directory / SUMS).open("a") as sums:
        sums.write(f"{digest(page)}  {page.name}\n")
    return page


def plain_release(root):
    # Its npm packages differ from the installed ones, and no update may notice.
    lock = root / "review-dashboard/package-lock.json"
    value = json.loads(lock.read_text())
    value["packages"]["node_modules/new-in-this-release"] = {"version": "1.0.0"}
    lock.write_text(json.dumps(value, indent=2) + "\n")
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
    bump_version(
        root,
        NEXT,
        FAILING,
        "### Changed\n\n- A release that damages the ledger (test release).\n\n"
        "### Upgrade notes\n\n1. Run `make update`.",
    )


def schema_release(root):
    """A release that changes the database's schema, as a real one would."""
    schema = root / "core/agentexpense-store/src/sqlite/schema.sql"
    for path, text in (
        (schema, "PRAGMA user_version = {}"),
        (schema, "CHECK (schema_version = {})"),
        (
            root / "core/agentexpense-store/src/sqlite/format3.rs",
            "SCHEMA_VERSION: i64 = {};",
        ),
        (root / "scripts/ledger_manifest.py", "SQLITE_SCHEMA_VERSION = {}\n"),
    ):
        replace_once(path, text.format(SQLITE_SCHEMA_VERSION), text.format(NEXT_SCHEMA))
    replace_once(
        schema,
        "kind TEXT NOT NULL, message TEXT NOT NULL,\n",
        "kind TEXT NOT NULL, message TEXT NOT NULL, app_version TEXT,\n",
    )
    (root / f"migrations/{NEXT_SCHEMA:04}_app_version.sql").write_text(STEP)
    plain_release(root)


def build_core(root, folder, environ):
    """The Rust core of a release, compiled from its own source."""
    run(
        [
            *("maturin", "build", "--release", "--locked", "--offline"),
            *("--manifest-path", "core/agentexpense-py/Cargo.toml"),
            *("--interpreter", SERVER_PYTHON, "--out", folder),
        ],
        root,
        dict(
            environ,
            PYO3_USE_ABI3_FORWARD_COMPATIBILITY="1",
            CARGO_TARGET_DIR=str(APPLICATION / "core/target"),
        ),
    )
    with ZipFile(next(folder.glob("*.whl"))) as wheel:
        return {
            Path(name).name: wheel.read(name)
            for name in wheel.namelist()
            if name.startswith("agentexpense_core/") and name.endswith((".py", ".so"))
        }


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
    # make doctor still blocks without Node (ae-tl9g.7 changes that); the rest of an
    # update must not need it.
    replace_once(
        source / "scripts/doctor.py", "        *check_node(application, environ),\n", ""
    )
    run(["git", "init", "--quiet"], source, environ)

    def release(remote, version, message):
        """Commit the source as a release, and publish its tag in one bare repository."""
        run(["python3", "scripts/check_version.py"], source, environ)
        run(["git", "add", "--all"], source, environ)
        run(["git", "commit", "--quiet", "-m", message], source, environ)
        publish(remote, version)
        return run(["git", "rev-parse", "HEAD"], source, environ)

    def publish(remote, version, commit="HEAD"):
        tag = f"v{version}"
        run(["git", "tag", "-f", "-a", tag, "-m", tag, commit], source, environ)
        run(["git", "push", "--quiet", str(remote), tag], source, environ)

    remotes, commits = {}, {}
    cores = {"sqlite": core}
    for name, releases in (
        ("sqlite", ((NEXT, plain_release), (FAILING, damaging_release))),
        ("schema", ((NEXT, schema_release), (FAILING, damaging_release))),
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
            if change is schema_release:
                cores[name] = build_core(source, base / "schema-core", environ)
        publish(remote, f"{PRE}-rc.1")
    versions = (INSTALLED, NEXT, FAILING)
    wheels = {
        (name, version): str(
            make_wheel(
                base / f"{name} {version}",
                version,
                core if version == INSTALLED else cores[name],
            )
        )
        for name in remotes
        for version in versions
    }
    pages = {version: str(make_page(base / version, version)) for version in versions}
    if PUBLISHED:
        # The published tree, then the test releases above as its successors.
        remote = remotes["published"] = base / "published.git"
        run(["git", "init", "--quiet", "--bare", str(remote)], base, environ)
        fetched = f"refs/tags/{PUBLISHED}:refs/published"
        run(["git", "fetch", "--quiet", str(APPLICATION), fetched], source, environ)
        tree, parent = "refs/published", []
        for version in (PUBLISHED.removeprefix("v"), NEXT, FAILING):
            commit = run(
                ["git", "commit-tree", f"{tree}^{{tree}}", *parent, "-m", version],
                source,
                environ,
            )
            if not parent:
                main = f"{commit}:refs/heads/main"
                run(["git", "push", "--quiet", str(remote), main], source, environ)
            publish(remote, version, commit)
            commits["published", version] = commit
            tree = commits["sqlite", NEXT if not parent else FAILING]
            parent = ["-p", commit]
        with ZipFile(os.environ["AGENTEXPENSE_UPDATE_FROM_WHEEL"]) as archive:
            files = {
                Path(name).name: archive.read(name)
                for name in archive.namelist()
                if name.startswith("agentexpense_core/")
            }
        for version in (NEXT, FAILING):
            wheels["published", version] = wheels["sqlite", version]
        version = PUBLISHED.removeprefix("v")
        wheels["published", version] = str(
            make_wheel(base / "published", version, files)
        )
    state.update(
        base=base,
        environ=environ,
        remotes=remotes,
        commits=commits,
        wheels=wheels,
        pages=pages,
        fake_log=base / "service.log",
    )


def tearDownModule():
    if state.get("base"):
        shutil.rmtree(state["base"], ignore_errors=True)


def install(clone):
    """Keep each fixture wheel installation separate from the host and other clones."""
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


def ledger_contents(root, without=None):
    """Every row and receipt that must survive an update or its rollback."""
    skipped = ("ledger_state", "backup_pins", "evidence_operations")
    database = (root / "ledger.sqlite3").resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(database, uri=True)) as db:
        names = db.execute(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        rows = {}
        for (name,) in names:
            columns = ",".join(
                f'"{row[1]}"'
                for row in db.execute(f'PRAGMA table_xinfo("{name}")')
                if row[1] != without
            )
            if name not in skipped:
                rows[name] = sorted(
                    map(repr, db.execute(f'SELECT {columns} FROM "{name}"'))
                )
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
    schema = f"schema {SQLITE_SCHEMA_VERSION}"
    service = None
    shell_ledger = True
    installed = INSTALLED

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
        cls.prepare_clone(environ)
        environ["FAKE_SERVICE_LOG"] = str(state["fake_log"])
        # The ledger commands use the clone's own core, as an installation's do.
        environ["LEDGER_PYTHON"] = str(
            cls.clone / "review-dashboard/server/.venv/bin/python"
        )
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
            dict(
                environ,
                CORE_WHEEL=state["wheels"][cls.remote, cls.installed],
                RELEASE_PAGE=state["pages"][INSTALLED],
            ),
        )
        if f"Installed Rust core {cls.installed}" not in installed:
            raise AssertionError(installed)
        cls.initial = cls.app_commit()
        if cls.service:
            cls.record_ledger()

    @classmethod
    def prepare_clone(cls, environ):
        """What this scenario's machine has or lacks, before its first make install."""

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
    def ledger_identity(cls):
        return sqlite_identity(cls.ledger, standalone=True, any_schema=True)

    @classmethod
    def record_ledger(cls):
        """What the ledger holds before any update."""
        cls.identity = cls.ledger_identity()
        cls.checkpoint = f"{cls.identity[1]}-{cls.identity[2]:020}"
        cls.contents = ledger_contents(cls.ledger)

    def assert_ledger_unchanged(self):
        """The same saves, rows and receipts, with no fence or checkpoint left behind."""
        self.assertEqual(self.ledger_identity()[::2], self.identity[::2])
        self.assertEqual(ledger_contents(self.ledger), self.contents)
        self.assertFalse((self.ledger / ".format3/update").exists())
        self.assertEqual(list(self.ledger.glob("drafts/.release-checkpoint-*")), [])

    def update(self, *arguments, answer=None, release=FAILING, page=None):
        # make reports any failing recipe as status 2; the output says which outcome it was.
        state["fake_log"].unlink(missing_ok=True)
        command = ["make", "--no-print-directory", "update"] + (
            ["ARGS=" + " ".join(arguments)] if arguments else []
        )
        environ = dict(
            self.environ,
            CORE_WHEEL=state["wheels"][self.remote, release],
            RELEASE_PAGE=page or state["pages"][release],
        )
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
        """The page that this release shipped is served."""
        self.assertEqual((self.dist / "index.html").read_text(), page_text(version))
        self.assertEqual((self.dist / ".app-version").read_text().strip(), version)
        self.assertEqual((self.dist / MARKER).read_text().strip(), self.app_commit())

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
            (self.clone / "VERSION").read_text().strip(), self.installed, output[-4000:]
        )
        self.assertEqual(self.app_commit(), self.initial)
        self.assertEqual(self.wheel_version(), self.installed)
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
            f"restored: Rust core installation restored for {self.installed}", output
        )
        self.assertIn(f"restored: dashboard page restored for {self.installed}", output)
        self.assertNotIn("NOT restored", output)
        self.assert_previous_release_intact(output)
        self.assert_frontend_version(self.installed)
        # The previous release still works with the restored ledger.
        verify = self.make("verify-data")
        self.assertEqual(verify.returncode, 0, verify.stdout[-4000:])
        # Only the rollback restarts the service: the release failed before its restart.
        self.assertEqual(len(self.restarts()), 1, self.service_calls())

    def assert_updated(self, output, *, prompt):
        self.assertEqual(
            f"Update AgentExpense {self.installed} to {NEXT}? [y/N]" in output, prompt
        )
        self.assertRegex(  # The updater of 0.3.17 names the ledger format in between.
            output,
            re.escape(f"AgentExpense updated from {self.installed} to {NEXT}.")
            + r"( Ledger format 3\.)? The server was restarted\.",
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
        self.assertNotEqual(self.ledger_identity(), self.identity)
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
            *arguments, answer="y\n" if prompt else None, release=NEXT
        )
        self.assertEqual(code, 0, update_output_excerpt(output))
        self.assert_updated(output, prompt=prompt)
        self.assertIn(
            f"PASS · The ledger's database is current ({self.schema})", output
        )
        self.assert_ledger_unchanged()
        self.assertEqual(self.ledger_identity(), self.identity)
        self.assert_stopped_before_its_restart()
        doctor = self.make("doctor")
        self.assertEqual(doctor.returncode, 0, doctor.stdout)
        self.assertIn(
            f"{NEXT} matches app {NEXT}. Server uses Rust format 3 store.",
            doctor.stdout,
        )
        path = re.escape(str(self.ledger.resolve()))
        self.assertRegex(doctor.stdout, rf"(?m)^Ledger +ok +SQLite ledger at {path}$")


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


class SchemaUpdate(UpdateScenario):
    """A release that changes the database's schema, and one after it that fails."""

    kind = "git"
    remote = "schema"
    schema = f"schema {NEXT_SCHEMA}, from {SQLITE_SCHEMA_VERSION}"
    service = ("systemd", "agentexpense-test.service")

    def assert_ledger_unchanged(self):
        with closing(sqlite3.connect(self.ledger / "ledger.sqlite3")) as db:
            self.stored = db.execute("PRAGMA user_version").fetchone()[0]
        if self.stored == NEXT_SCHEMA:  # Only the step's own column is new.
            rows, receipts = ledger_contents(self.ledger, without="app_version")
            self.assertEqual((rows, receipts), self.contents)
        else:
            super().assert_ledger_unchanged()

    def test_1_a_failure_after_the_step_brings_the_old_schema_back(self):
        self.check_damaged_ledger_rolls_back()
        self.assertEqual(self.stored, SQLITE_SCHEMA_VERSION)

    def test_2_update_changes_the_schema(self):
        self.check_update(prompt=False)
        self.assertEqual(self.stored, NEXT_SCHEMA)
        with closing(sqlite3.connect(self.ledger / "ledger.sqlite3")) as db:
            self.assertEqual(
                db.execute("SELECT DISTINCT app_version FROM changes").fetchall(),
                [("before",)],
            )


class LedgerlessUpdate(UpdateScenario):
    """A machine without Node or npm, on which every make install and make update must work."""

    kind = "git"

    @classmethod
    def prepare_clone(cls, environ):
        tools = state["base"] / "tools"
        tools.mkdir()
        for name in ("git", "make", "python3", "uv"):
            (tools / name).symlink_to(shutil.which(name, path=environ["PATH"]))
        environ["PATH"] = os.pathsep.join((str(tools), "/usr/bin", "/bin"))
        for name in ("node", "npm", "fnm"):
            assert not shutil.which(name, path=environ["PATH"]), name

    def refuse_page(self, page, reason):
        code, output = self.update("--yes", page=str(page))
        self.assertEqual(code, 2, update_output_excerpt(output))
        self.assertIn(
            f"Could not install the dashboard page of v{FAILING}: {reason}", output
        )
        self.assertIn("Nothing was replaced.", output)
        self.assertIn('failed during "Installing dependencies"', output)
        self.assertIn(f"Nothing from {FAILING} remains installed.", output)
        self.assertNotIn("NOT restored", output)
        self.assert_frontend_version(INSTALLED)
        self.assert_previous_release_intact(output)

    def test_1_a_page_with_a_wrong_checksum_is_refused(self):
        self.assert_frontend_version(INSTALLED)
        folder = state["base"] / "changed page"
        shutil.copytree(state["base"] / FAILING, folder)
        page = folder / Path(state["pages"][FAILING]).name
        page.write_bytes(page.read_bytes() + b"changed")
        self.refuse_page(page, f"SHA-256 mismatch for {page.name}")

    def test_2_a_release_without_a_page_is_refused(self):
        folder = state["base"] / "no page"
        folder.mkdir()
        wheel = Path(state["wheels"][self.remote, FAILING])
        (folder / SUMS).write_text(f"{digest(wheel)}  {wheel.name}\n")
        page = Path(state["pages"][FAILING])
        shutil.copy2(page, folder)
        self.refuse_page(
            folder / page.name, f"{SUMS} needs exactly one SHA-256 for {page.name}"
        )

    def test_3_updates_without_a_ledger(self):
        code, output = self.update("--yes", "--to", f"v{NEXT}", release=NEXT)
        self.assertEqual(code, 0, update_output_excerpt(output))
        self.assertIn("WARNING: No ledger selected", output)
        self.assertNotIn("Ledger checkpoint:", output)
        self.assertNotIn("second_check.py", output)
        self.assert_frontend_version(NEXT)


@unittest.skipUnless(PUBLISHED, "set AGENTEXPENSE_UPDATE_FROM to a published release")
class PublishedUpdate(UpdateScenario):
    """A published release updates with its own updater, and returns to its own page."""

    kind = "git"
    remote = "published"
    service = ("systemd", "agentexpense-test.service")
    installed = PUBLISHED.removeprefix("v")

    @classmethod
    def prepare_clone(cls, environ):
        """A release before the shipped page builds its own, with its npm packages."""
        dashboard = cls.clone / "review-dashboard"
        modules = dashboard / "node_modules"
        modules.mkdir()
        for entry in (APPLICATION / "review-dashboard/node_modules").iterdir():
            if not entry.name.startswith("."):
                (modules / entry.name).symlink_to(entry)
        (modules / ".bin").symlink_to(
            APPLICATION / "review-dashboard/node_modules/.bin"
        )
        packages = json.loads((dashboard / "package-lock.json").read_text())["packages"]
        del packages[""]
        cls.packages = modules / ".package-lock.json"
        cls.packages.write_text(json.dumps({"packages": packages}))
        cls.packages_before = cls.packages.read_bytes()

    def assert_frontend_version(self, version):
        if version != self.installed or (self.dist / MARKER).exists():
            return super().assert_frontend_version(version)
        self.assertEqual((self.dist / ".app-version").read_text().strip(), version)
        self.assertTrue(list(self.dist.glob("assets/*.js")))

    def test_1_returns_to_the_published_release(self):
        code, output = self.update("--yes")
        self.assertEqual(code, 2, update_output_excerpt(output))
        self.assertIn("Injected damage: this test release must roll back.", output)
        self.assertIn(
            f"Installed the dashboard page from agentexpense-page-{FAILING}", output
        )
        self.assertIn(f"Nothing from {FAILING} remains installed.", output)
        self.assertNotIn("NOT restored", output)
        self.assert_previous_release_intact(output)
        self.assert_frontend_version(self.installed)
        self.assert_ledger_unchanged()
        self.assertEqual(self.packages.read_bytes(), self.packages_before)
        type(self).record_ledger()

    def test_2_updates_to_the_shipped_page(self):
        code, output = self.update("--yes", "--to", f"v{NEXT}", release=NEXT)
        self.assertEqual(code, 0, update_output_excerpt(output))
        self.assert_updated(output, prompt=False)
        self.assert_ledger_unchanged()
        self.assertNotIn("npm ci", output)
        self.assertEqual(self.packages.read_bytes(), self.packages_before)


if __name__ == "__main__":
    unittest.main()
