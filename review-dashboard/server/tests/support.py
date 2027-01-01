from contextlib import ExitStack, contextmanager, redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image
from isolation import snapshot, assert_unchanged, forbid_application_store

SERVER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVER))
from app import create_app
from settings import Settings, APPLICATION
import agent_programs
from store import dump, load, read_json


def _no_installed_program(adapter, configured=None, *, search=None):
    raise agent_programs.missing(adapter)


# Tests never look for or start the agent programs installed on this computer.
patch.object(agent_programs, "find", _no_installed_program).start()

# Each save compares every document with the store's tables, not only those it changed.
os.environ["EXPENSES_STORE_CHECK_ALL"] = "1"

sys.path.insert(0, str(APPLICATION / "scripts/fixtures"))
from sqlite_ledger import build, ledger_files, save


def hook_route_reads(hook):
    """Send the routes' own ledger reads through `hook`. The page's monitor and the agent
    check read the ledger in the background at any moment, and must not trigger it."""
    from agentexpense_core import format3_committed_read

    def read(*args):
        on_route = threading.current_thread().name.startswith("AnyIO worker")
        return (hook if on_route else format3_committed_read)(*args)

    return patch("agentexpense_core.format3_committed_read", side_effect=read)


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
            yield stdin.close  # Call it to release them early.
        finally:
            stdin.close()
            holder.wait(timeout=5)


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


def addition(
    entry_id,
    *,
    draft_id,
    text="Fictional expense",
    pieces=None,
    files=(),
    proposal=None,
    doubts=(),
):
    from audit import event

    return event(
        "draft",
        draft_id=draft_id,
        outcome="added",
        text=text,
        saved_at=None,
        pieces=pieces,
        files=list(files),
        questions=[],
        runs=[],
        proposal=proposal,
        doubts=list(doubts),
        check_errors=[],
        error=None,
        entry_id=entry_id,
    )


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


def fake_program(path, preamble=""):
    source = (SERVER / "tests/fake_agent.py").read_text().split("\n", 1)[1]
    path.write_text(f"#!{sys.executable}\n" + preamble + source)
    path.chmod(0o755)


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


def hand_edit(root, change, message="Fictional hand edit", actor="user"):
    """Change the ledger as `make hand-edit` and `make commit` do: `change` edits the copy."""
    import hand_commit

    said = dict(EXPENSES_COMMIT_MESSAGE=message, EXPENSES_COMMIT_ACTOR=actor)
    with patch.dict(os.environ, said), redirect_stdout(io.StringIO()):
        hand_commit.main(["edit", "--root", str(root)])
        change(hand_commit.find(root))
        hand_commit.main(["commit", "--root", str(root)])


class Fixture(unittest.TestCase):
    # Tests write readable files into `self.ledger` and call `checkpoint`. The ledger
    # becomes a SQLite ledger when a test first takes `self.settings` or a client, and
    # from then on a checkpoint saves the changed files as one change of the store.
    format3_files = None

    @property
    def settings(self):
        self.activate_format3()
        return self._settings

    @settings.setter
    def settings(self, value):
        self._settings = value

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
        if self.format3_files is not None:
            return
        self.fixture_settings = (self.ledger / "ledger.json").read_bytes()
        self.cite_receipts()
        build(self.ledger, keep=True)
        self.format3_files = ledger_files(self.ledger)
        self.format3_leases = ExitStack()
        self.addCleanup(self.format3_leases.close)
        self.freeze(0)

    def fresh_ledger(self):
        """Start over with a new ledger, still to be built from the fixture files as they
        are now. For tests that try several cases, each on a ledger without the others."""
        if self.format3_files is None:
            return
        self.format3_leases.close()
        self.freeze(0o644)
        for path in self.ledger.glob("ledger.sqlite3*"):
            path.unlink()
        # Receipts the saves filed belong to the ledger that ends here.
        for path in ledger_files(self.ledger).keys() - self.format3_files.keys():
            if path.startswith("Bills/"):
                (self.ledger / path).unlink()
        for folder in (".format3", "drafts"):
            shutil.rmtree(self.ledger / folder, ignore_errors=True)
        settings = json.loads(self.fixture_settings)
        settings["id"] = str(uuid.uuid4())
        dump(self.ledger / "ledger.json", settings)
        self.format3_files = None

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
        """The committed ledger as readable files. Read assertions use this; seeding writes the root."""
        self.activate_format3()
        from format3_store import pinned_export

        self.format3_leases.close()
        return self.format3_leases.enter_context(pinned_export(self.ledger))

    @property
    def reader(self):
        """Settings that read the committed ledger, as the app's own reads do."""
        return replace(self.settings, ledger=self.view)

    def failing_save(self, error):
        """Fail each save just before the store writes, after all its preparation."""
        return patch("ledger_writer.Pins.check", side_effect=error)

    def hand_edit(self, change, message="Fictional hand edit", actor="user"):
        """Change the ledger as `make hand-edit` and `make commit` do: `change` edits the
        readable copy. Returns the saved audit line."""
        from audit import records

        self.activate_format3()
        hand_edit(self.ledger, change, message, actor)
        self.freeze(0o644)
        for path in ledger_files(self.view):
            if path.startswith(("data/", "extensions/")):
                (self.ledger / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.view / path, self.ledger / path)
        self.format3_files = ledger_files(self.ledger)
        self.freeze(0)
        return records(self.view)[-1]

    def cite_receipts(self):
        """Cite the receipts in `Bills/` that nothing in the fixture files names, in a payment
        of nothing. SQLite refuses to file a receipt without a citation."""
        documents = "".join(
            path.read_text()
            for path in (self.ledger / "data").rglob("*.json")
            if path.is_file()
        )
        paths = sorted(
            path
            for path in ledger_files(self.ledger).keys()
            - (self.format3_files or {}).keys()
            if path.startswith("Bills/") and json.dumps(path) not in documents
        )
        if self.format3_files is not None:  # A save filed these, with their entry.
            paths = [path for path in paths if not (self.view / path).is_file()]
        if not paths:
            return
        year = self.ledger / "data/expenses/2026.json"
        settings = json.loads(self.fixture_settings)
        accounts = self.stored("data/accounts.json")["accounts"]
        account = min(name for name in accounts if name.startswith("Expenses:"))
        nothing = posting(account, "0.00", settings["defaultCurrency"])
        cited = entry(
            uuid.uuid4().hex[:16],
            "2026-10-05",
            "Fictional receipts",
            [nothing, nothing],
            evidence=paths,
            extensions=dict.fromkeys(settings.get("extensions", {})),
        )
        rows = json.loads(year.read_text()) if year.exists() else []
        dump(year, sorted([*rows, cited], key=lambda row: row["date"]))

    def add_audit(self, row):
        """Append a fixture audit line, for the next checkpoint once the ledger is built."""
        from audit import append, audit_path, line_bytes

        if self.format3_files is None:
            append(self.ledger, row)
            return
        path = audit_path(self.ledger, row)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            path.chmod(0o644)
        with path.open("ab") as file:
            file.write(line_bytes(row))

    def load(self):
        """The committed documents, keyed by their paths under `self.ledger`."""
        if self.format3_files is None:
            return load(self.ledger)
        from format3_store import connect

        _, documents = connect(self.ledger).snapshot()
        return {self.ledger / path: value for path, value in documents.items()}

    def stored(self, path):
        """One committed document. Before the ledger is built, the readable file."""
        if self.format3_files is None:
            return read_json(self.ledger / path)
        return self.load()[self.ledger / path]

    def app_worker(self, drafts):
        """The app's worker for this ledger, for a test that runs its steps itself."""
        from worker import Worker

        self.activate_format3()
        worker = Worker(self.settings, drafts)
        worker.sqlite_ready = threading.Event()
        return worker

    def save_add(self, drafts, draft, answer):
        """Save an Add answer as the worker does, without its queue."""
        from ledger_writer import LedgerWriter
        from transactions import Transaction

        with LedgerWriter(self.settings.ledger).session() as session:
            return Transaction(self.settings, drafts, draft).apply(answer, session)

    def check_statements(self):
        """The filed card statements checked against the committed ledger."""
        from check_store import check_card_statements

        root = self.view
        return check_card_statements(load(root), root)

    def changes(self):
        """Every saved change, oldest first; the first is the empty ledger."""
        return json.loads((self.view / "ledger-format3.json").read_bytes())["tables"][
            "changes"
        ]

    def last_change(self):
        """The newest saved change's message."""
        from format3_store import connect

        number = int(self.head().rsplit("-", 1)[1])
        return connect(self.ledger).change(number)["message"]

    def head(self):
        """The committed ledger's revision."""
        self.activate_format3()
        from format3_store import revision

        return revision(self.ledger)

    def ledger_clean(self):
        """The store validates."""
        self.activate_format3()
        from format3_store import connect

        connect(self.ledger).validate()
        return True

    def setUp(self):
        before = snapshot(APPLICATION)
        self.addCleanup(assert_unchanged, before, APPLICATION)
        self.enterContext(forbid_application_store(APPLICATION))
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
                "DASHBOARD_DATA_DIR": str(dash),
                "TMPDIR": str(artifacts),
                "PYTHONDONTWRITEBYTECODE": "1",
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.set_answers(ready())

    def checkpoint(self, message):
        """Save fixture files changed since the last checkpoint. Before the ledger is built
        there is nothing to save: `build` takes the files as they are."""
        if self.format3_files is None:
            return
        self.freeze(0o644)
        try:
            self.cite_receipts()
            self.seed_format3(message)
        finally:
            self.freeze(0)

    def seed_format3(self, message):
        """Apply fixture files changed since activation as one format 3 change."""
        after = ledger_files(self.ledger)
        # A fixture may write the full settings here; the ledger keeps only its marker.
        marker = (self.format3_files or {})["ledger.json"]
        (self.ledger / "ledger.json").write_bytes(marker)
        # Evidence a save filed is already in the store: not new fixture setup.
        known = dict(self.format3_files or {})
        for path in after.keys() - known.keys():
            if path.startswith("Bills/") and (saved := self.view / path).is_file():
                known[path] = saved.read_bytes()
        save(self.ledger, known, after, message)
        after["ledger.json"] = marker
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
