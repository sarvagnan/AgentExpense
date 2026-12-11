from contextlib import ExitStack, contextmanager, redirect_stdout
import atexit
from dataclasses import replace
from functools import wraps
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image
from isolation import snapshot, assert_unchanged

SERVER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVER))
from app import create_app
from settings import Settings, APPLICATION
from store import dump


# EXPENSES_TEST_FORMAT=3 activates every Fixture ledger as format 3 (SQLite is the
# store) with the app's own activation, as make upgrade-ledger ARGS="--to 3" does.
# Unset or 2 keeps format 2.
TEST_FORMAT = os.environ.get("EXPENSES_TEST_FORMAT") or "2"
if TEST_FORMAT not in ("2", "3"):
    raise ValueError("EXPENSES_TEST_FORMAT must be 2 or 3")
FORMAT3 = TEST_FORMAT == "3"
if FORMAT3:
    import agentexpense_core  # noqa: F401  Format 3 test mode needs the native wheel: run make core.

# Why a test runs only on format 2. Anything a user can do in the app runs in both modes.
FORMAT2_ONLY = {
    "format2-direct-writer": "calls the format 2 transaction without a SQLite writer session",
    "format2-working-copy": "checks which jj working-copy states a format 2 save accepts; format 3 saves never read jj",
    "format2-live-files": "checks raw format 2 working-copy files or file-based cache invalidation",
    "format2-legacy-correction": "checks historical format 2 correction audit without a saved result",
    "format2-reseed": "resets the same test ledger between scenarios by overwriting its format 2 working-copy files",
    "format2-tooling": "make commit, verify-data, the price job, backups or the Mac sync on format 2",
    "format2-transaction": "injects faults into format 2's save transaction (files, journal, jj commit, clean working copy)",
    "format2-worker-loop": "runs the worker loop directly with a controlled clock and event, bypassing SQLite startup",
    "migration": "format markers, migrations or upgrades of a format 2 ledger",
    "parity": "compares format 2 writers on format 2 copies (format 3 writer parity is in core/tests)",
    "format2-reader-modes": "compares format 2 reader modes (Python, Rust snapshot, SQLite shadow) on its own format 2 copies",
}


@contextmanager
def external_locks(*paths):
    command = 'import fcntl, sys; files = [open(p, "ab") for p in sys.argv[1:]]; [fcntl.flock(f, fcntl.LOCK_EX) for f in files]; print("ready", flush=True); sys.stdin.read()'
    with subprocess.Popen(
        [sys.executable, "-c", command, *map(str, paths)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        stdin, stdout = holder.stdin, holder.stdout
        assert stdin is not None and stdout is not None
        try:
            if stdout.readline().strip() != "ready":
                raise RuntimeError("External lock holder did not start")
            yield
        finally:
            stdin.close()
            holder.wait(timeout=5)


def format2_only(reason):
    """Skip a test, or each test of a class, in format 3 test mode for a fixed reason."""
    if reason not in FORMAT2_ONLY:
        raise ValueError(f"Unknown format 2 reason: {reason}")
    message = f"format 2 only ({reason}): {FORMAT2_ONLY[reason]}"

    def decorate(target):
        if not isinstance(target, type):
            return unittest.skipIf(FORMAT3, message)(target)
        # Skip in setUp, which subclasses inherit, not per class: the runner counts
        # executed tests against discovery, and a class-level skip leaves them uncounted.
        setup = target.setUp

        @wraps(setup)
        def skipping(self, *args, **kwargs):
            if FORMAT3:
                self.skipTest(message)
            return setup(self, *args, **kwargs)

        target.setUp = skipping
        return target

    return decorate


def ledger_files(root):
    """Files format 3 could hold, relative to a format 2 tree."""
    skip = (".jj", ".git", ".format3", "drafts")
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file()
        and p.relative_to(root).parts[0] not in skip
        and p.name not in (".lock", "expense_ledger.ledger")
        and not p.name.startswith("ledger.sqlite3")
    }


def seed_plan(root, before, after, message):
    """A raw writer plan carrying fixture files changed after activation into SQLite."""
    from format3_replay import role

    documents, text_files, rows, evidence, added, removed = {}, {}, [], [], {}, {}
    for path in sorted(before.keys() | after.keys()):
        old, new = before.get(path), after.get(path)
        if old == new:
            continue
        if path == "ledger.json":
            raise AssertionError(
                "Seed ledger.json before the first client or settings use in format 3 test mode"
            )
        match role(path):
            case "evidence" if old is not None and new is not None:
                raise AssertionError(
                    f"Format 3 has no plan form for changing evidence {path} in place"
                )
            case "evidence":
                (added if new is not None else removed)[path] = (
                    new if new is not None else old
                )
            case "audit":
                if new is None or not new.startswith(old or b""):
                    raise AssertionError(
                        f"Fixture audit log {path} may only grow after format 3 activation"
                    )
                rows.extend(
                    json.loads(line) for line in new[len(old or b"") :].splitlines()
                )
            case "text" if new is not None:
                text_files[path] = new.decode()
            case "document" if new is not None:
                documents[path] = json.loads(new)
            case None:
                pass  # Readers, checks and notes stay working files in format 3.
            case _:
                raise AssertionError(f"Format 3 has no plan form for removing {path}")
    moved = {content: path for path, content in removed.items()}
    staging = root / "drafts" / f"seed-{secrets.token_hex(8)}"
    for position, (path, content) in enumerate(sorted(added.items())):
        if source := moved.pop(content, None):
            evidence.append(dict(action="move", source=source, target=path))
            continue
        upload = staging / f"{position:04}"
        upload.parent.mkdir(parents=True, exist_ok=True)
        upload.write_bytes(content)
        evidence.append(
            dict(action="copy", upload=upload.relative_to(root).as_posix(), target=path)
        )
    evidence.extend(dict(action="remove", path=path) for path in moved.values())
    # Filed evidence is live in format 3: put the root back as it was, so the writer
    # performs these copies, moves and removals itself.
    for path in added:
        (root / path).unlink()
    for path, content in removed.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(content)
    if not (documents or text_files or rows or evidence):
        return None
    from audit import stamp

    return dict(
        documents=documents,
        text_files=text_files,
        audit=rows,
        message=message,
        evidence=evidence,
        receipt=dict(
            operation_id=secrets.token_hex(16),
            request_hash=sha256(message.encode()).hexdigest(),
            result={},
        ),
        actor="user",
        time=rows[0]["time"] if rows else stamp(),
    )


# Every test retains its own writable repository. Only exact hledger oracle
# results are shared across the many nested make verify calls in this process.
_oracle_cache = None


def oracle_cache():
    global _oracle_cache
    if _oracle_cache is None:
        _oracle_cache = tempfile.TemporaryDirectory(
            prefix="expense-hledger-oracles-",
            dir=os.environ.get(
                "AGENTEXPENSE_TEST_ROOT", os.environ.get("EXPENSES_TEST_TMP", "/tmp")
            ),
        )
        atexit.register(_oracle_cache.cleanup)
    if os.environ.get("AGENTEXPENSE_TEST_ROOT") and not Path(
        _oracle_cache.name
    ).resolve().is_relative_to(Path(os.environ["AGENTEXPENSE_TEST_ROOT"]).resolve()):
        raise AssertionError("Worker oracle cache escaped the owned test root")
    return _oracle_cache.name


def ready(*, new=True):
    """A format 2 answer (kebab-case); the fixture ledger asks for the fuel extension."""
    return {
        "status": "ready",
        "question": None,
        "entry": {
            "date": "2026-10-29",
            "status": "confirmed",
            "description": "Cafe — lunch — cash",
            "references": None,
            "classification": None,
            "original-amount": None,
            "extensions": {"fuel": None},
            "notes": ["User confirmed payment"],
            "postings": [
                dict(
                    account="Expenses:Food:Cafe" if new else "Expenses:Food",
                    amount="100.00",
                    commodity="INR",
                    cost=None,
                ),
                dict(
                    account="Assets:Cash", amount="-100.00", commodity="INR", cost=None
                ),
            ],
        },
        "new-accounts": ["Expenses:Food:Cafe"] if new else [],
        "doubts": ["No bank reference supplied"],
        "attachment-names": ["Cafe-Receipt"],
        "explanation": None,
    }


def entry(identity, day, description, postings, **fields):
    """A format 2 entry for the fixture ledger (which lists the fuel extension)."""
    value = {
        "id": identity,
        "date": day,
        "status": "confirmed",
        "description": description,
        "evidence": [],
        "statement": None,
        "references": None,
        "classification": None,
        "original-amount": None,
        "reimbursement": None,
        "excluded-from-estimate": None,
        "extensions": {"fuel": None},
        "rule": None,
        "possible-duplicate-of": [],
        "notes": [],
        "postings": postings,
    }
    value.update(fields)
    return value


def posting(account, amount, commodity="INR", **extra):
    value = {
        "account": account,
        "amount": amount,
        "commodity": commodity,
        "cost": None,
        "assert": None,
        "notes": [],
    }
    value.update(extra)
    return value


def rule(identity, day, description, postings, **fields):
    """A format 2 recurring rule."""
    value = {
        "id": identity,
        "date": day,
        "status": "confirmed",
        "description": description,
        "schedule": {"every": "month", "from": day, "interval": 1, "anchor-day": None},
        "amount": "fixed",
        "lifecycle": "active",
        "origin": None,
        "created": None,
        "removal": None,
        "bill": None,
        "evidence": [],
        "references": None,
        "classification": None,
        "original-amount": None,
        "reimbursement": None,
        "excluded-from-estimate": None,
        "notes": [],
        "postings": postings,
    }
    value.update(fields)
    return value


SEEN_VERSIONS = {}


def operate(settings, op_id, body, **options):
    """rules_service.operate, sending the version the owner sees of an existing rule
    when a test leaves it out; a repeated request repeats its first version."""
    import rules_service

    if body.get("rule_id") and body.get("action") != "made" and "version" not in body:
        key = (str(settings.ledger), op_id, json.dumps(body, sort_keys=True))
        if key not in SEEN_VERSIONS:
            documents, _ = rules_service.snapshot_inputs(settings)
            rules = documents[settings.ledger / "data/forecast.json"]
            current = [r for r in rules if r["id"] == body["rule_id"]]
            SEEN_VERSIONS[key] = current and rules_service.digest(current[0])
        if SEEN_VERSIONS[key]:
            body = {**body, "version": SEEN_VERSIONS[key]}
    return rules_service.operate(settings, op_id, body, **options)


def metadata(account, **values):
    """Account metadata written in full."""
    from account_metadata import complete

    return complete(account, values)


def meta(**values):
    """Balance-sheet account metadata written in full."""
    return metadata("Assets", **values)


def png():
    image = Image.new("RGB", (64, 64), "orange")
    out = io.BytesIO()
    image.save(out, format="PNG", compress_level=0)
    return out.getvalue()


def fake_oxipng(directory, output):
    """Install a fixture compressor that checks the CLI options and emits the supplied PNG."""
    tool = directory / "oxipng"
    tool.with_suffix(".png").write_bytes(output)
    tool.write_text(
        f"#!{sys.executable}\n"
        + """\
from pathlib import Path
from shutil import copyfile
import sys

assert sys.argv[1:5] == ['--quiet', '-o', '4', '--out']
assert sys.argv[6] == '--'
assert Path(sys.argv[7]).is_file()
copyfile(Path(__file__).with_suffix('.png'), sys.argv[5])
"""
    )
    tool.chmod(0o755)


class Fixture(unittest.TestCase):
    # In format 3 test mode the ledger is activated when the first app opens on it
    # (self.client()), so setup seeding goes through the activation import. Later
    # checkpoints carry seeded files into SQLite with a raw writer plan; seed the
    # manifest and extension-checked documents before the first client.
    format3_files = None

    def fresh_rules(self, client, path="/api/rules", **options):
        deadline = time.monotonic() + 10
        while True:
            response = client.get(path, **options)
            self.assertEqual(response.status_code, 200, response.text)
            body = response.json()
            if body.get("fresh") is not False:
                return body
            self.assertLess(time.monotonic(), deadline, "Rules did not become fresh")
            time.sleep(0.01)

    def rule_card(self, client, identity):
        snapshot = self.fresh_rules(client)
        rule = next(rule for rule in snapshot["rules"] if rule["id"] == identity)
        return dict(rule_id=identity, stamp=snapshot["stamp"], version=rule["version"])

    def activate_format3(self):
        if not FORMAT3 or self.format3_files is not None:
            return
        from format3_activation import activate

        if self.jj("diff", "--summary"):
            self.checkpoint("Fixture setup before format 3 activation")
        with redirect_stdout(io.StringIO()):
            activate(self.ledger)
        self.format3_files = ledger_files(self.ledger)
        self.format3_leases = ExitStack()
        self.addCleanup(self.format3_leases.close)
        self.freeze(0)

    def freeze(self, mode):
        """Tripwire: format 3 keeps data/ (except Trash files) and extensions/ in SQLite, so after
        activation their root copies are unreadable (mode 000), except while checkpoint() seeds."""
        for folder in ("data", "extensions"):
            for path in (self.ledger / folder).rglob("*"):
                if (
                    path.is_file()
                    and not path.is_symlink()
                    and path.relative_to(self.ledger).parts[:2]
                    != ("data", "trash-files")
                ):
                    path.chmod(mode)

    @property
    def view(self):
        """The ledger as format 2 files: the root, or format 3's current projection.

        Read assertions use this; fixture seeding writes the root."""
        if self.format3_files is None:
            return self.ledger
        from format3_store import pinned_export

        self.format3_leases.close()
        return self.format3_leases.enter_context(pinned_export(self.ledger))

    def last_change(self):
        """The newest saved change's message: jj's @- in format 2, the newest numbered change in format 3."""
        if self.format3_files is None:
            return self.jj("log", "-r", "@-", "--no-graph", "-T", "description")
        return json.loads((self.view / "ledger-format3.json").read_bytes())["tables"][
            "changes"
        ][-1]["message"]

    def head(self):
        """The committed ledger: jj's main in format 2, the store revision in format 3."""
        if self.format3_files is None:
            return self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
        from format3_store import revision

        return revision(self.ledger)

    def ledger_clean(self):
        """Format 2: nothing left uncommitted. Format 3: the store validates."""
        if self.format3_files is None:
            from transactions import clean

            return clean(self.ledger)
        from format3_store import connect

        connect(self.ledger).validate()
        return True

    def setUp(self):
        before = snapshot(APPLICATION)
        self.addCleanup(assert_unchanged, before, APPLICATION)
        artifacts = Path(
            os.environ.get("EXPENSES_TEST_TMP", "/tmp/expense-dashboard-tests")
        ).resolve()
        if not str(artifacts).startswith(("/tmp/", "/private/tmp/")):
            raise ValueError("Test artifacts must stay under /tmp")
        artifacts.mkdir(parents=True, exist_ok=True)
        self.temporary = tempfile.TemporaryDirectory(
            prefix="expense-server-test-", dir=artifacts
        )
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.application = self.base / "app"
        self.application.mkdir()
        shutil.copytree(
            APPLICATION / "scripts",
            self.application / "scripts",
            ignore=shutil.ignore_patterns(
                "__pycache__", ".fixture-*", ".app-fixture-*"
            ),
        )
        shutil.copytree(APPLICATION / "schema", self.application / "schema")
        shutil.copytree(APPLICATION / "extensions", self.application / "extensions")
        shutil.copytree(APPLICATION / "migrations", self.application / "migrations")
        shutil.copytree(APPLICATION / "policy", self.application / "policy")
        shutil.copytree(APPLICATION / "templates", self.application / "templates")
        shutil.copyfile(APPLICATION / "Makefile", self.application / "Makefile")
        shutil.copyfile(
            APPLICATION / ".node-version", self.application / ".node-version"
        )
        shutil.copyfile(APPLICATION / "VERSION", self.application / "VERSION")
        dash = self.application / "review-dashboard"
        shutil.copytree(APPLICATION / "review-dashboard/scripts", dash / "scripts")
        package = json.loads(
            (APPLICATION / "review-dashboard/package.json").read_text()
        )
        (dash / "package.json").write_text(json.dumps(package))
        self.ledger = self.application / "ledger"
        (self.ledger / "data/expenses").mkdir(parents=True)
        from ledger_manifest import CURRENT_FORMAT

        dump(
            self.ledger / "ledger.json",
            dict(
                format=CURRENT_FORMAT,
                id="00000000-0000-4000-8000-000000000001",
                name="Offline fixture",
                defaultCurrency="INR",
                extensions={"fuel": {"ask": True}},
            ),
        )
        dump(
            self.ledger / "data/accounts.json",
            {
                "commodities": ["INR", "USD"],
                "accounts": {
                    "Assets:Cash": metadata("Assets:Cash", kind="cash", currency="INR"),
                    "Expenses:Food": {"category": None},
                },
            },
        )
        dump(self.ledger / "data/expenses/2026.json", [])
        dump(self.ledger / "data/forecast.json", [])
        dump(self.ledger / "data/card-statements.json", [])
        (self.ledger / "data/prices").mkdir()
        (self.ledger / "data/prices/mutual-funds.prices").write_text("; test prices\n")
        (self.ledger / "data/fuel-log.json").write_text('{"meta":{},"entries":[]}\n')
        (self.ledger / "Bills").mkdir()
        (self.ledger / "AGENTS.md").write_text(
            (APPLICATION / "fixtures/ledgers/asha/AGENTS.md").read_text()
        )
        (self.ledger / ".gitignore").write_text(
            "/drafts/\n/.lock\n/expense_ledger.ledger\n"
        )
        self.jj("git", "init", "--colocate", str(self.ledger), at=self.base)
        self.jj("commit", "-m", "Fixture baseline")
        self.jj("bookmark", "set", "main", "-r", "@-")
        self.old = self.base / "old.ledger"
        self.old.write_text(
            "2020-01-01 * Cafe\n    Expenses:Food  100 INR\n    Assets:Cash  -100 INR\n"
        )
        self.config = self.base / "fake.json"
        self.fake = self.base / "fake-codex"
        self.fake.write_text(
            f"#!{sys.executable}\n"
            + (SERVER / "tests/fake_agent.py").read_text().split("\n", 1)[1]
        )
        self.fake.chmod(0o755)
        self.settings = Settings(
            application=self.application,
            ledger=self.ledger,
            codex=str(self.fake),
            dashboard_data=dash,
            state_dir=self.base / "state",
            dev=True,
            timeout=2,
            old_ledger=self.old,
            # hledger's background check runs only in the tests about it (test_ledger_check.py).
            ledger_check=False,
        )
        self.environment = patch.dict(
            os.environ,
            {
                "EXPENSES_FAKE_CONFIG": str(self.config),
                "npm_config_cache": str(self.base / ".npm-cache"),
                "npm_config_update_notifier": "false",
                "DASHBOARD_DATA_DIR": str(dash),
                "TMPDIR": str(artifacts),
                "PYTHONDONTWRITEBYTECODE": "1",
                "EXPENSES_TEST_ORACLE_CACHE": oracle_cache(),
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.set_answers(ready())

    def jj(self, *args, at=None):
        return subprocess.check_output(
            [
                "jj",
                "--config",
                "snapshot.max-new-file-size=0",
                "--config",
                'user.name="Offline Test"',
                "--config",
                'user.email="test@example.invalid"',
                *(["-R", str(self.ledger)] if at is None else []),
                *args,
            ],
            cwd=at or self.ledger,
            stderr=subprocess.PIPE,
            text=True,
        ).strip()

    def checkpoint(self, message, *, at=None):
        """Publish deliberate fixture setup; raw jj remains available for history tests."""
        frozen = self.format3_files is not None and at is None
        if frozen:
            self.freeze(0o644)
        try:
            if frozen:
                self.seed_format3(message)
            result = self.jj("commit", "-m", message, at=at)
            self.jj("bookmark", "set", "main", "-r", "@-", at=at)
        finally:
            if frozen:
                self.freeze(0)
        return result

    def seed_format3(self, message):
        """Apply fixture files changed since activation as one format 3 change."""
        from format3_replay import Host
        from format3_store import connect
        from ledger_lock import ledger_lock

        after = ledger_files(self.ledger)
        # Evidence a format 3 save filed is already in the store: not new fixture setup.
        known = dict(self.format3_files or {})
        for path in after.keys() - known.keys():
            if path.startswith("Bills/") and (saved := self.view / path).is_file():
                known[path] = saved.read_bytes()
        with ledger_lock(self.ledger):
            plan = seed_plan(self.ledger, known, after, message)
            if plan:
                store = connect(self.ledger, maintenance=True, callbacks=Host())
                plan["versions"] = {"ledger": store.snapshot()[0]["ledger"]}
                try:
                    store.replay_plan(
                        json.dumps(plan, ensure_ascii=False, allow_nan=False)
                    )
                finally:
                    for folder in (self.ledger / "drafts").glob("seed-*"):
                        shutil.rmtree(folder)
        self.format3_files = after

    def set_answers(self, *answers):
        self.config.write_text(
            json.dumps(
                {"steps": [a if "kind" in a else {"answer": a} for a in answers]}
            )
        )
        self.config.with_suffix(".count").unlink(missing_ok=True)
        self.config.with_suffix(".calls").unlink(missing_ok=True)

    def calls(self):
        path = self.config.with_suffix(".calls")
        return (
            [json.loads(line) for line in path.read_text().splitlines()]
            if path.exists()
            else []
        )

    @contextmanager
    def held_agent(self):
        """The first agent run blocks on an event (no sleeps); later runs answer at once.
        A server stop during the hold ends that run as interrupted, as a real adapter does."""
        import threading
        import agent

        original, runs = agent.run, []
        started, release = threading.Event(), threading.Event()

        def held(settings, draft, folder, *, cancel=None):
            runs.append(draft["id"])
            if len(runs) == 1:
                started.set()
                assert release.wait(120), "the test never released the first agent"
                if cancel is not None and cancel.is_set():
                    at = agent.now()
                    raise agent.AgentFailure(
                        "Agent cancelled",
                        dict(
                            failure_kind="bad_answer",  # What a cancelled adapter reports.
                            model=settings.model,
                            effort=settings.effort,
                            question=None,
                            start=at,
                            end=at,
                            outcome="failed",
                            error="Agent cancelled",
                            usage={},
                            lookups=[],
                            doubts=[],
                        ),
                    )
            return original(settings, draft, folder, cancel=cancel)

        with patch("agent.run", side_effect=held):
            try:
                yield started, release, runs
            finally:
                release.set()

    @contextmanager
    def client(self, *, worker=True, **overrides):
        self.activate_format3()
        app = create_app(replace(self.settings, **overrides), start_worker=worker)
        app.state.worker.retry_interval = 0.05
        with TestClient(app) as client:
            yield client

    def create(self, client, text="lunch", *, upload=True):
        response = client.post(
            "/api/drafts", json={"text": text, "pieces": {"category": "food"}}
        )
        self.assertEqual(response.status_code, 201, response.text)
        identity = response.json()["id"]
        if upload:
            response = client.post(
                f"/api/drafts/{identity}/files",
                files=[("files", ("../../outside.exe", png(), "text/plain"))],
            )
            self.assertEqual(response.status_code, 201, response.text)
        return identity

    def wait_condition(self, client, identity, predicate):
        # Notifications come after the durable write, so slow verification and
        # refresh cannot outrun a short polling window. Timeout is a deadlock guard.
        drafts = client.app.state.drafts
        with drafts.changed:
            reached = drafts.changed.wait_for(
                lambda: predicate(drafts.get(identity)), timeout=180
            )
            last = drafts.get(identity)
        self.assertTrue(reached, f"Draft condition was never reached: {last}")
        return last

    def wait(self, client, identity, state):
        last = self.wait_condition(
            client,
            identity,
            lambda d: (
                d["state"] == state or d["state"] == "failed" and state != "failed"
            ),
        )
        self.assertEqual(last["state"], state, last)
        # Exercise the HTTP representation too, after synchronizing with the writer.
        return client.get(f"/api/drafts/{identity}").json()

    def save(self, client, identity):
        response = client.post(f"/api/drafts/{identity}/save")
        self.assertEqual(response.status_code, 200, response.text)

    def bytes(self):
        root = self.view
        return {
            str(p.relative_to(root)): p.read_bytes()
            for p in root.rglob("*")
            if p.is_file()
            and p.relative_to(root).parts[0] not in (".jj", ".git", "drafts")
            and p.name != ".lock"
        }
