"""Dual-run plans through real format 2 commits and the isolated SQLite adapter."""

from contextlib import closing
from functools import partial
from hashlib import file_digest
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest
from unittest.mock import patch

from test_store_parity import APPLICATION, FIXTURES, generate_large, rust_module

sys.path.append(str(APPLICATION / "review-dashboard/server/tests"))

import audit
from compare_outputs import dashboard_outputs, normalize
from currency_settings import update_name
from draft_time import client_context
from drafts import Drafts
from format3_candidate import create_candidate, find_hledger, inventory, reports
from generate_ledger import forecast_templates, period, render
from retention_service import Retention
from settings import Settings
from store import dump, empty_entry, load_parsed, posting, read_json
from datetime import datetime, timezone

NOW = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)


def require_tools(case):
    """hledger and jj are needed for report parity and history import. CI's Linux
    job installs both and sets AGENTEXPENSE_REQUIRE_TOOLS=1; elsewhere a missing
    tool skips the test instead of failing it."""
    import shutil

    missing = [
        name
        for name, found in (("hledger", find_hledger()), ("jj", shutil.which("jj")))
        if not found
    ]
    if missing:
        if os.environ.get("AGENTEXPENSE_REQUIRE_TOOLS") == "1":
            case.fail("Missing required tools: " + ", ".join(missing))
        case.skipTest("Needs " + ", ".join(missing))


MANIFEST = "ledger.json"


class Compatibility:
    def __init__(self, fault=None):
        self.stop = fault
        self.validator = audit.Draft202012Validator(
            read_json(audit.SCHEMA), format_checker=audit.FORMATS
        )

    def forecast(self, rule):
        return [
            (period(t["schedule"]), t["postings"]) for t in forecast_templates(rule)
        ]

    def audit_line(self, row):
        audit.validate_event(self.validator, row)
        return audit.line_bytes(row)

    def file_sha256(self, path):
        with path.open("rb") as stream:
            return file_digest(stream, "sha256").hexdigest()

    def render(self, path):
        return render(load_parsed(path)[0], path).encode()

    def fault(self, point):
        if point == self.stop:
            os._exit(91)


def seed(source, workspace):
    f2, f3 = (workspace / name for name in ("format2", "format3"))
    for target in (f2, f3):
        shutil.copytree(
            source,
            target,
            ignore=shutil.ignore_patterns(".git", ".jj", ".lock", "drafts"),
        )
    db = f3 / "ledger.sqlite3"
    documents = {p.relative_to(f3).as_posix(): v for p, v in load_parsed(f3)[0].items()}
    create_candidate(
        db,
        f3,
        f3,
        inventory(f3),
        documents,
        read_json(f3 / MANIFEST),
        None,
        audit.records(f3),
    )
    return f2, f3, db


def request_for(root, versions, sequence=1):
    return (
        dict(
            family="setup",
            command=dict(action="change_name", name=f"Fictional ledger {sequence}"),
        ),
        dict(
            versions={"ledger": versions["ledger"]},
            documents={MANIFEST: read_json(root / MANIFEST)},
            setup=dict(change_id=chr(107 + sequence) * 32, canonical_manifest=True),
        ),
        dict(
            time=NOW.isoformat(),
            actor="user",
            operation_id=f"{sequence:032x}",
            audit_id=f"{sequence + 100:032x}",
        ),
    )


class DualRun:
    """Capture the existing family entry point's plan and replay it with SQLite versions."""

    def __init__(self, case, core, source, workspace):
        self.case, self.core = case, core
        self.f2, self.f3, self.db = seed(source, workspace)
        self.output = workspace / "exports"
        self.native_audit = {}
        self.candidate = core.SqliteCandidate(
            self.db, self.f3, APPLICATION, Compatibility()
        )
        self.settings = Settings(
            ledger=self.f2,
            dashboard_data=workspace / "views",
            state_dir=workspace / "state",
            ledger_check=False,
        )
        self.config = workspace / "jj.toml"
        self.config.write_text(
            '[user]\nname="Offline Test"\nemail="test@example.invalid"\n'
        )
        with patch.dict(os.environ, JJ_CONFIG=str(self.config)):
            (self.f2 / ".gitignore").write_text(
                "/drafts/\n/.lock\n/expense_ledger.ledger\n"
            )
            for command in (
                ("git", "init", "--colocate"),
                ("commit", "-m", "Fixture baseline"),
                ("bookmark", "set", "main", "-r", "@-"),
            ):
                subprocess.run(
                    ["jj", *command], cwd=self.f2, capture_output=True, check=True
                )

    def prepare(self, run):
        captured = []
        planner = self.core.plan_write

        def capture(command, snapshot, context):
            captured.append((command, snapshot, context))
            return planner(command, snapshot, context)

        with (
            patch.dict(os.environ, EXPENSES_CORE="1", JJ_CONFIG=str(self.config)),
            patch("audit.stamp", return_value=NOW.isoformat()),
            patch("currency_settings.refresh", side_effect=lambda _, result: result),
            patch("retention_service.refresh", side_effect=lambda _, result: result),
            patch("review.refresh", side_effect=lambda _, result: result),
            patch("statements.refresh", side_effect=lambda _, result: result),
            patch(
                "retention_service.client_context",
                side_effect=partial(client_context, at=NOW),
            ),
            patch.object(self.core, "plan_write", side_effect=capture),
        ):
            start = perf_counter()
            f2_result = run(self.settings)
            f2_elapsed = perf_counter() - start

        command, snapshot, context = captured[0]
        self.case.assertEqual(len(captured), 1)
        versions, documents = self.candidate.snapshot()
        for path, value in snapshot["documents"].items():
            self.case.assertEqual(value, documents[path], path)
        plan, refusal = planner(command, snapshot, context)
        self.case.assertIsNone(refusal)
        wire = plan.apply_format2(lambda _: snapshot["versions"], lambda plan: plan)
        snapshot["versions"] = {"ledger": versions["ledger"]}
        for intent in wire["evidence"]:
            if "upload" in intent:
                upload = self.f3 / intent["upload"]
                upload.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.f2 / intent["target"], upload)
        return (command, snapshot, context), wire, f2_result, f2_elapsed

    def compare(self, run):
        request, wire, f2_result, f2_elapsed = self.prepare(run)
        start = perf_counter()
        f3_result = self.candidate.apply(*request)
        f3_elapsed = perf_counter() - start
        self.case.assertEqual(
            audit.line_bytes(wire["receipt"]["result"]), audit.line_bytes(f3_result)
        )
        self.case.assertEqual({key: f2_result[key] for key in f3_result}, f3_result)
        export = Path(self.candidate.publish(self.output))
        self.case.assertEqual(export, Path(self.candidate.publish(self.output)))
        state = json.loads((export / "ledger-format3.json").read_bytes())["tables"]
        # Each layout keeps the bytes defined by its own audit identity.
        active = state["ledger_state"][0]
        for row in wire["audit"]:
            expected = dict(row)
            expected.pop("change_id", None)
            expected.pop("commit", None)
            expected.update(
                incarnation=active["incarnation"], change_number=active["change_number"]
            )
            self.native_audit[row["id"]] = audit.line_bytes(expected)
        for name in sorted(inventory(self.f2)):
            f2, f3 = (self.f2 / name).read_bytes(), (export / name).read_bytes()
            if name.startswith("data/additions/"):
                f2 = b"".join(
                    self.native_audit.get(json.loads(line)["id"], line)
                    for line in f2.splitlines(keepends=True)
                )
            self.case.assertEqual(f2, f3, name)
        self.case.assertEqual(set(inventory(self.f2)), set(inventory(export)))
        journal = "expense_ledger.ledger"
        self.case.assertEqual(
            (self.f2 / journal).read_bytes(), (export / journal).read_bytes()
        )
        hledger = find_hledger()
        self.case.assertIsNotNone(hledger)
        self.case.assertEqual(reports(hledger, self.f2), reports(hledger, export))
        if request[0]["family"] == "statements":
            environment = {"DASHBOARD_TODAY": NOW.date().isoformat()}
            old = dashboard_outputs(
                self.f2, self.output.parent / "old-dashboard", environment=environment
            )
            new = dashboard_outputs(
                export, self.output.parent / "new-dashboard", environment=environment
            )
            self.case.assertTrue(old)
            self.case.assertEqual(normalize(old, ()), normalize(new, ()))
        self.case.assertEqual(state["changes"][-1]["message"], wire["message"])
        self.case.assertEqual(
            state["changes"][-1]["operation_id"], request[2]["operation_id"]
        )
        self.case.assertEqual(self.candidate.apply(*request), f3_result)
        return f2_elapsed, f3_elapsed


class Format3Writer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.core = rust_module()

    def setUp(self):
        require_tools(self)

    def test_review_actions_dual_run(self):
        from account_metadata import complete
        from review import apply, import_preview, link_pair, snapshot

        with TemporaryDirectory(prefix="agentexpense-format3-review-") as tmp:
            work = Path(tmp).resolve()
            source = work / "source"
            shutil.copytree(FIXTURES / "empty", source)
            account, category = "Assets:Cash:Juniper", "Expenses:Workshop"
            declarations = source / "data/accounts.json"
            accounts = read_json(declarations)
            accounts["accounts"].update(
                {
                    account: complete(account, dict(kind="cash", currency="USD")),
                    category: {"category": None},
                }
            )
            dump(declarations, accounts)
            one, two = "a1" * 8, "a2" * 8
            rows = {}
            for identity in (one, two):
                evidence = "Bills/Fictional-" + identity[:2] + ".txt"
                (source / evidence).parent.mkdir(exist_ok=True)
                (source / evidence).write_text("Fictional workshop evidence\n")
                rows[identity] = empty_entry(
                    source,
                    id=identity,
                    date=NOW.date().isoformat(),
                    description="Atelier Érable",
                    status="pending",
                    evidence=[evidence],
                    postings=[
                        posting(category, "10.00", "USD"),
                        posting(account, "-10.00", "USD"),
                    ],
                )
            link_pair(rows, one, two, "amount-date-gap")
            dump(source / "data/expenses/2026.json", list(rows.values()))
            decision = dict(
                status="resolved",
                account=category,
                label="Fictional workshop",
                notes="Checked receipt.",
                updatedAt=NOW.isoformat(),
            )

            for action in ("resolve", "followup", "import", "separate", "merge"):
                with self.subTest(action=action):
                    workspace = work / action
                    workspace.mkdir()
                    dual = DualRun(self, self.core, source, workspace)

                    def run(settings):
                        state = snapshot(settings.ledger, clock=lambda: NOW)
                        request = dict(
                            action=action,
                            request_id="c" * 32,
                            versions={i: state["entries"][i]["version"] for i in rows},
                        )
                        if action in ("resolve", "followup"):
                            request.update(entry_id=one, decision=decision)
                        elif action == "import":
                            payload = dict(
                                reviewVersion=2,
                                transactions=[
                                    dict(id=i, decision=decision) for i in rows
                                ],
                            )
                            preview = import_preview(
                                settings.ledger, payload, clock=lambda: NOW
                            )
                            request.update(
                                payload=payload, preview_token=preview["token"]
                            )
                        else:
                            request.update(entry_id=one, other_id=two)
                        return apply(settings, request, clock=lambda: NOW)

                    dual.compare(run)

    def statement_case(self, base, work, family, *, first_run=False, bill=False):
        from account_metadata import complete
        from statement_fixtures import statement_pdf
        from statements import Statements
        from support import rule
        from test_early_card_rows import PERSONAL_READER, card_text
        from threading import Event

        work.mkdir()
        source = work / "source"
        shutil.copytree(base, source)
        currency = read_json(source / MANIFEST)["defaultCurrency"]
        account = (
            "Assets:Bank:" if family == "bank" else "Liabilities:Cards:"
        ) + "Juniper S4"
        category = "Expenses:Juniper Supplies"
        if family == "bank":
            folder = (
                APPLICATION
                / "fixtures/statements"
                / (base.name if base.name != "generated" else "empty")
            )
            options = {
                **read_json(folder / "account.json")["metadata"]["statement"][
                    "options"
                ],
                "sheet": "Activity",
            }
            config = dict(reader="generic-sheet", options=options)
            data, filename = (folder / "bank.xls").read_bytes(), "Juniper.xls"
        else:
            reader = "personal-card" if family == "debt" else "example-card-pdf"
            if family == "debt":
                (source / "readers").mkdir(exist_ok=True)
                (source / "readers/personal.py").write_text(PERSONAL_READER)
            config = dict(reader=reader, identifier="5678")
            text = card_text(
                "2027-01-01",
                "2027-01-28",
                [("2027-01-02", "S4-1", "Juniper Supply", "10.00", "Debit")],
            )
            data, filename = statement_pdf(text), "Juniper.pdf"
        declarations = source / "data/accounts.json"
        accounts = read_json(declarations)
        accounts["accounts"].update(
            {
                account: complete(
                    account,
                    dict(
                        kind="bank" if family == "bank" else "card",
                        currency=currency,
                        label="Juniper S4",
                        statement=config,
                    ),
                ),
                category: {"category": None},
            }
        )
        dump(declarations, accounts)
        # Seed one historical reconciliation with deliberately noncanonical spacing.
        legacy = source / "data/statements/earlier-reconciliation.json"
        legacy.parent.mkdir(exist_ok=True)
        legacy.write_bytes(b'{ "rows" : [] }\n')
        if bill:
            path = source / "data/forecast.json"
            rules = read_json(path)
            rules.append(
                {
                    **rule(
                        "b3" * 8,
                        "2027-01-02",
                        "Juniper Supply",
                        [
                            posting(category, "10.00", currency),
                            posting(account, "-10.00", currency),
                        ],
                    ),
                    "amount": "varies",
                    "bill": {
                        "amount": "10.00",
                        "received": "2027-01-01",
                        "pay-by": None,
                        "occurrence": "2027-01-02",
                        "evidence": [],
                    },
                }
            )
            dump(path, rules)

        def run(settings):
            sessions = Statements(settings)
            session = sessions.create(data, filename)
            session["assigned_account"] = account
            sessions.put(session)
            sessions.read(session)
            identity = session["id"]
            session = sessions.get(identity)
            self.assertEqual(session["state"], "found", session.get("error"))
            if first_run:
                sessions.first_run_import([identity])
            else:
                for item in session["plan"]["items"]:
                    if item["needs_user"]:
                        sessions.decide(
                            identity,
                            item["row"]["serial"],
                            dict(action="account", account=category),
                        )
                sessions.queue_apply(identity)
            sessions.work(Event())
            saved = sessions.get(identity)
            self.assertEqual(saved["state"], "applied", saved.get("error"))
            return saved["result"]

        return DualRun(self, self.core, source, work), run

    def test_statements_dual_run(self):
        with TemporaryDirectory(prefix="agentexpense-format3-statement-") as tmp:
            work = Path(tmp).resolve()
            generated = generate_large(
                [
                    "--dir",
                    str(work / "generated"),
                    "--entries",
                    "2000",
                    "--no-repository",
                ]
            )
            for source in (*sorted(FIXTURES.iterdir()), generated):
                if not (source / MANIFEST).is_file():
                    continue
                for family, first_run in (
                    ("card", False),
                    ("bank", False),
                    ("card", True),
                    ("bank", True),
                ):
                    with self.subTest(
                        source=source.name, family=family, first_run=first_run
                    ):
                        folder = work / f"{source.name}-{family}-{first_run}"
                        dual, run = self.statement_case(
                            source,
                            folder,
                            family,
                            first_run=first_run,
                            bill=source.name == "empty"
                            and family == "card"
                            and not first_run,
                        )
                        dual.compare(run)
            dual, run = self.statement_case(generated, work / "debt", "debt")
            dual.compare(run)

    def test_statement_overlap_keeps_ordered_review_candidates(self):
        from copy import deepcopy
        from statements import Statements
        from test_readers import BANK, CSV, OPTIONS, BankApply

        prior = BankApply()
        self.addCleanup(prior.doCleanups)
        prior.setUp()
        options = deepcopy(OPTIONS)
        for column in ("reference", "balance"):
            options["columns"].pop(column)
        with patch.dict(os.environ, EXPENSES_CORE="0"):
            sessions = prior.setup_bank(options=options)
            prior.apply_bank(sessions, prior.read_bank(sessions))
        path = prior.ledger / "data/accounts.json"
        declarations = read_json(path)
        declarations["accounts"][BANK]["statement"]["options"]["period"]["end"] = (
            "2026-02-28"
        )
        dump(path, declarations)
        workspace = prior.base / "dual-overlap"
        workspace.mkdir()
        dual = DualRun(self, self.core, prior.ledger, workspace)

        def run(settings):
            sessions = Statements(settings)
            rows = CSV + b"2026-02-02,Lantern Printworks,-5.00,87.00,REF-003\n"
            statement = prior.read_bank(sessions, rows, "Overlap.csv")
            # The shared test helper checks the repository after the write.
            with patch.object(prior, "ledger", settings.ledger):
                return prior.apply_bank(sessions, statement)["result"]

        dual.compare(run)
        with closing(sqlite3.connect(dual.db)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM statement_review_candidates"
                ).fetchone(),
                (2,),
            )

    def test_statement_refusals_and_process_death(self):
        with TemporaryDirectory(prefix="agentexpense-format3-statement-crash-") as tmp:
            work = Path(tmp).resolve()
            dual, run = self.statement_case(
                FIXTURES / "empty", work / "seed", "bank", first_run=True
            )
            request, wire, _, _ = dual.prepare(run)
            target = wire["receipt"]["result"]["source"]
            payload = work / "request.json"
            payload.write_text(json.dumps(request))
            before = dual.candidate.snapshot()
            stale = {**request[1], "versions": {"ledger": "stale"}}
            with self.assertRaises(self.core.WriteConflict):
                dual.candidate.apply(request[0], stale, request[2])
            self.assertEqual(dual.candidate.snapshot(), before)
            self.assertFalse((dual.f3 / target).exists())

            existing = "data/statements/earlier-reconciliation.json"
            collision = {
                **request[1],
                "statements": {**request[1]["statements"], "reconciliation": existing},
            }
            with self.assertRaisesRegex(
                ValueError, "This reconciliation file already exists"
            ):
                dual.candidate.apply(request[0], collision, request[2])
            self.assertEqual(dual.candidate.snapshot(), before)
            self.assertFalse((dual.f3 / target).exists())

            (dual.f3 / target).write_bytes(b"Fictional collision")
            with self.assertRaisesRegex(
                ValueError, "Evidence destination already exists"
            ):
                dual.candidate.apply(*request)
            self.assertEqual((dual.f3 / target).read_bytes(), b"Fictional collision")
            self.assertEqual(dual.candidate.snapshot(), before)
            (dual.f3 / target).unlink()
            for point in (
                "evidence_intent",
                "evidence_staged",
                "evidence_installed",
                "rows",
                "audit",
                "receipt",
                "committed",
            ):
                with self.subTest(point=point):
                    root = work / point
                    shutil.copytree(
                        dual.f3, root, ignore=shutil.ignore_patterns("ledger.sqlite3-*")
                    )
                    db = root / "ledger.sqlite3"
                    child = subprocess.run(
                        [
                            sys.executable,
                            __file__,
                            str(db),
                            str(root),
                            str(payload),
                            point,
                        ],
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    self.assertEqual(child.returncode, 91, child.stderr)
                    store = self.core.SqliteCandidate(
                        db, root, APPLICATION, Compatibility()
                    )
                    store.recover_evidence()
                    if point != "committed":
                        self.assertEqual(store.snapshot(), before)
                        self.assertFalse((root / target).exists())
                    receipt = store.apply(*request)
                    self.assertEqual(receipt, wire["receipt"]["result"])
                    self.assertEqual(store.apply(*request), receipt)
                    self.assertEqual(
                        (root / target).read_bytes(), (dual.f2 / target).read_bytes()
                    )
                    altered = {
                        **request[1],
                        "statements": {**request[1]["statements"], "decisions": {}},
                    }
                    with self.assertRaisesRegex(ValueError, "different request"):
                        store.apply(request[0], altered, request[2])
                    with closing(sqlite3.connect(db)) as read:
                        self.assertEqual(
                            read.execute("SELECT count(*) FROM changes").fetchone(),
                            (2,),
                        )
                        self.assertEqual(
                            read.execute(
                                "SELECT count(*) FROM operation_receipts"
                            ).fetchone(),
                            (1,),
                        )
                        self.assertEqual(
                            read.execute(
                                "SELECT count(*) FROM auxiliary WHERE path LIKE ?",
                                ("data/statements/%",),
                            ).fetchone(),
                            (2,),
                        )
                        self.assertEqual(
                            read.execute(
                                "SELECT filed_audit_id FROM statements"
                            ).fetchone(),
                            (receipt["audit_id"],),
                        )
                        self.assertEqual(
                            read.execute("PRAGMA foreign_key_check").fetchall(), []
                        )

    def test_settings_on_asha_and_generated(self):
        with TemporaryDirectory(prefix="agentexpense-format3-settings-") as tmp:
            root = Path(tmp).resolve()
            volume = int(os.environ.get("AGENTEXPENSE_FORMAT3_BENCH_ENTRIES", "2000"))
            large = generate_large(
                [
                    "--dir",
                    str(root / "generated"),
                    "--entries",
                    str(volume),
                    "--no-repository",
                ]
            )
            for source in (FIXTURES / "asha", large):
                with self.subTest(source=source.name):
                    folder = root / ("compare-" + source.name)
                    folder.mkdir()
                    rehearsal = DualRun(self, self.core, source, folder)
                    name = rehearsal.compare(
                        lambda settings: update_name(settings, "Île Ledger")
                    )

                    def set_limits(settings):
                        service = Retention(
                            settings,
                            Drafts(settings.ledger, clock=lambda: NOW),
                            lambda: NOW,
                        )
                        values = dict(saved_hours=168, trash_days=30, delete_days=30)
                        return service.operate(
                            "f" * 32,
                            dict(
                                action="settings",
                                limits=values,
                                reason='Review "limits"\nnow',
                                client_time=NOW.isoformat(),
                                client_zone="UTC",
                            ),
                        )

                    retention = rehearsal.compare(set_limits)
                    print(
                        f"{source.name}: rename f2/f3 {name[0]:.4f}/{name[1]:.4f}s, "
                        f"limits f2/f3 {retention[0]:.4f}/{retention[1]:.4f}s",
                        flush=True,
                    )

    def test_process_death_rolls_back_or_returns_receipt(self):
        with TemporaryDirectory(prefix="agentexpense-format3-crash-") as tmp:
            root = Path(tmp).resolve()
            for point in ("rows", "audit", "receipt", "committed"):
                with self.subTest(point=point):
                    folder = root / point
                    folder.mkdir()
                    _, f3, db = seed(FIXTURES / "empty", folder)
                    candidate = self.core.SqliteCandidate(
                        db, f3, APPLICATION, Compatibility()
                    )
                    versions, docs = candidate.snapshot()
                    request = request_for(f3, versions)
                    payload = folder / "request.json"
                    payload.write_text(json.dumps(request))
                    result = subprocess.run(
                        [
                            sys.executable,
                            __file__,
                            str(db),
                            str(f3),
                            str(payload),
                            point,
                        ],
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(result.returncode, 91, result.stderr)
                    after, state = candidate.snapshot()
                    if point == "committed":
                        self.assertNotEqual(after["ledger"], versions["ledger"])
                    else:
                        self.assertEqual((after, state), (versions, docs))
                    expected = {"name": "Fictional ledger 1"}
                    self.assertEqual(candidate.apply(*request), expected)
                    self.assertEqual(candidate.apply(*request), expected)
                    with self.assertRaisesRegex(ValueError, "different request"):
                        candidate.apply(
                            {
                                **request[0],
                                "command": dict(
                                    action="change_name", name="Other Ledger"
                                ),
                            },
                            *request[1:],
                        )
                    with self.assertRaises(self.core.WriteConflict):
                        candidate.apply(*request_for(f3, versions, 2))
                    with closing(sqlite3.connect(db)) as read:
                        self.assertEqual(
                            read.execute("SELECT count(*) FROM changes").fetchone(),
                            (2,),
                        )
                        self.assertEqual(
                            read.execute(
                                "SELECT count(*) FROM operation_receipts"
                            ).fetchone(),
                            (1,),
                        )
                        self.assertEqual(
                            read.execute("PRAGMA foreign_key_check").fetchall(), []
                        )
                        self.assertEqual(
                            dict(read.execute("SELECT * FROM domain_versions"))[
                                "entries"
                            ],
                            1,
                        )


if __name__ == "__main__":
    database, ledger, payload, point = sys.argv[1:]
    writer = rust_module().SqliteCandidate(
        Path(database), Path(ledger), APPLICATION, Compatibility(point)
    )
    writer.apply(*json.loads(Path(payload).read_text()))
