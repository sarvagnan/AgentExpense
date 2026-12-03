"""API measurements stay scoped to one request and contain no client data."""

import fcntl
import json
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from gzip import decompress
from secrets import token_hex
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from support import FORMAT3, Fixture, entry, external_locks, metadata, posting
from route_timing import LOG
import save_timing


class CommittedReadTests(Fixture):
    @staticmethod
    def addition(identity, at, *, draft_id=None, doubts=()):
        from audit import event

        row = event(
            "draft",
            draft_id=draft_id or token_hex(16),
            outcome="added",
            text="Fictional expense",
            saved_at=None,
            pieces=None,
            files=[],
            questions=[],
            runs=[],
            proposal=None,
            doubts=list(doubts),
            check_errors=[],
            error=None,
            entry_id=identity,
        )
        return dict(row, time=at.isoformat())

    def revise(self, *, documents=None, rows=()):
        from audit import stamp
        from format3_replay import Host
        from format3_store import connect
        from ledger_lock import ledger_lock

        operation = token_hex(16)
        with ledger_lock(self.ledger):
            store = connect(self.ledger, callbacks=Host())
            store.replay_plan(
                json.dumps(
                    dict(
                        documents=documents or {},
                        text_files={},
                        audit=list(rows),
                        evidence=[],
                        message="Fictional read transition",
                        actor="user",
                        time=stamp(),
                        versions={"ledger": store.snapshot()[0]["ledger"]},
                        receipt=dict(
                            operation_id=operation,
                            request_hash=operation * 2,
                            result={},
                        ),
                    )
                )
            )

    def seed_identity(self, at):
        from audit import append, event
        from store import dump, read_json

        cash, bank = "Assets:Cash", "Assets:Bank:Willow"
        expense = "Expenses:Food"
        account_file = self.ledger / "data/accounts.json"
        accounts = read_json(account_file)
        accounts["accounts"][bank] = metadata(bank, kind="bank", currency="INR")
        dump(account_file, accounts)
        source = "Bills/ledger-statement.csv"
        (self.ledger / source).write_text("Fictional statement\n")
        recent = entry(
            "a" * 16,
            "2026-10-29",
            "Willow lunch",
            [posting(cash, "-20.00"), posting(expense, "20.00")],
            status="pending",
        )
        archived = entry(
            "b" * 16,
            recent["date"],
            "Fictional archived entry",
            [posting(cash, "-3.00"), posting(expense, "3.00")],
        )
        removed = (at - timedelta(days=1)).isoformat()
        added = self.addition(recent["id"], at - timedelta(days=10))
        dump(
            self.ledger / "data/trash.json",
            [
                {
                    "id": "c" * 32,
                    "entry": archived,
                    "removed-at": removed,
                    "added-at": added["time"],
                    "reason": "Fixture cleanup",
                    "index": 0,
                    "files": [],
                    "kept": [],
                    "rule-changes": [],
                    "duplicate-links": {},
                }
            ],
        )
        members = []
        bank_rows = []
        for index, amount in enumerate(("3.25", "6.75"), 1):
            day, identity = f"2026-10-0{index}", f"{index:016x}"
            label = f"Willow purchase {index}"
            bank_rows.append(
                entry(
                    identity,
                    day,
                    label,
                    [
                        posting(bank, "-" + amount),
                        posting(expense, amount),
                    ],
                    evidence=[source],
                )
            )
            members.append(
                dict(
                    date=day,
                    serial=str(index),
                    description=label,
                    amount=amount,
                    direction="Debit",
                    citation=dict(page=1, line=index),
                    reference=None,
                    balance=None,
                    disposition="recorded",
                    **{"entry-id": identity, "review-candidates": []},
                )
            )
        close = entry(
            "3" * 16,
            "2026-10-28",
            "Statement closing balance",
            [
                posting(
                    bank, "0.00", **{"assert": dict(amount="-10.00", commodity="INR")}
                )
            ],
            evidence=[source],
        )
        dump(self.ledger / "data/expenses/2026.json", [*bank_rows, close, recent])
        dump(
            self.ledger / "data/card-statements.json",
            [
                dict(
                    kind="bank",
                    id="4" * 16,
                    account=bank,
                    start="2026-10-01",
                    end=close["date"],
                    source=source,
                    rows=2,
                    members=members,
                    reader="generic-csv",
                    **{
                        "assertion-id": close["id"],
                        "source-balance-style": None,
                        "opening-balance": "0.00",
                        "closing-balance": "-10.00",
                        "debits": "10.00",
                        "credits": "0.00",
                    },
                )
            ],
        )
        append(self.ledger, added)
        answered = event(
            "rule",
            rule_action="resumed",
            rule_id="d" * 16,
            request_id=token_hex(16),
            request_hash="e" * 64,
            rule_changes=[],
        )
        append(self.ledger, dict(answered, time=at.isoformat()))
        return cash, bank, recent, added

    @unittest.skipUnless(FORMAT3, "requires an activated SQLite fixture")
    def test_cold_and_warm_reads_use_no_ledger_or_export_lock_and_match_export(self):
        from app import create_app
        from audit import records
        from currency_settings import account_details
        from format3_server import retention_reader
        from format3_store import generation_lock, pinned_export
        from ledger_manifest import read_manifest
        from retention_service import limits
        from review import timed_snapshot
        from format3_review import revisions
        from review_decisions import queue_projection
        from review_followup import queue
        from statement_readers import Registry
        from store import load

        at = datetime(2026, 11, 1, tzinfo=timezone.utc)
        clock = [at]
        cash, bank, recent, added = self.seed_identity(at)
        self.activate_format3()
        app = create_app(
            self.settings,
            start_worker=False,
            review_clock=lambda: at,
            agent_clock=lambda: clock[0],
        )
        weekly = app.state.worker.weekly
        retention = app.state.retention
        draft = app.state.drafts.create("Willow lunch")
        visible_rules = [dict(id="e" * 16)]
        draft.update(
            state="added",
            receipt_reading=dict(state="ready"),
            result=dict(
                audit_id=added["id"], resume_rules=[dict(id="d" * 16), *visible_rules]
            ),
        )
        app.state.drafts.put(draft)
        public_draft = dict(
            draft,
            result=dict(draft["result"], resume_rules=visible_rules),
            agent_pause=app.state.worker.pause.status(),
        )
        account_routes = [
            "/api/accounts/details?account=" + account for account in (cash, bank)
        ]
        inspector = "/api/entries/" + recent["id"] + "/retention"
        weekly_route = "/api/review/weekly"
        with pinned_export(self.ledger) as exported:
            reader = replace(self.settings, ledger=exported)
            manifest = read_manifest(exported)
            documents = load(exported)
            rows = records(exported)
            review, _, _ = timed_snapshot(exported, at, base=self.settings.base_path)
            history = [
                dict(commit=commit, reason="No audit record at cutover")
                for commit in revisions(self.ledger, unrecorded=True)
            ]
            committed = queue_projection(
                self.settings, exported.name, exported, documents, rows, history
            )
            with (
                retention_reader(retention, self.settings, exported) as trash,
                patch("weekly_review_service.activated", return_value=False),
                patch.object(
                    weekly,
                    "published",
                    return_value=(
                        exported.name,
                        manifest["modules"],
                        rows,
                    ),
                ),
            ):
                expected = {
                    "/api/review": {
                        key: review[key] for key in ("count", "important", "items")
                    },
                    "/api/review/details": review,
                    weekly_route: weekly.status(0, 20),
                    **{
                        route: account_details(reader, account)
                        for route, account in zip(
                            account_routes, (cash, bank), strict=True
                        )
                    },
                    "/api/settings/retention": limits(manifest),
                    "/api/trash": trash.listing(),
                    inspector: trash.entry_status(documents, recent, rows),
                    "/api/review/sources/" + added["id"]: next(
                        row for row in rows if row["id"] == added["id"]
                    ),
                    "/api/statements": dict(
                        filed=documents[exported / "data/card-statements.json"],
                        accounts=list(
                            documents[exported / "data/accounts.json"]["accounts"]
                        ),
                        sessions=[],
                        recoverable=[],
                        readers=Registry(self.ledger).describe(),
                    ),
                    "/api/drafts?include_review=true": dict(
                        drafts=[public_draft],
                        review=queue(weekly, committed, None, 0, 20, rows=rows),
                    ),
                }
                before = limits(manifest)
                previews = [
                    (values, JSONResponse(trash.preview(values)).body)
                    for values in [
                        dict(before, trash_days=3),
                        dict(before, delete_days=14),
                    ]
                ]
                self.assertEqual(
                    json.loads(bytes(previews[1][1]))["deletable_again"],
                    [dict(id=recent["id"], description=recent["description"])],
                )
                self.assertTrue(expected["/api/trash"]["items"])
                self.assertEqual(
                    len(expected["/api/statements"]["filed"][0]["members"]), 2
                )
        no_lock = AssertionError(
            "Committed reads must not acquire a ledger or export lock"
        )
        with (
            TestClient(app) as client,
            external_locks(self.ledger / ".lock", self.ledger / ".format3/export.lock"),
            generation_lock(exported, fcntl.LOCK_EX),
            patch("format3_store.export_lock", side_effect=no_lock),
            patch("format3_store.generation_lock", side_effect=no_lock),
            patch("ledger_lock.ledger_lock", side_effect=no_lock),
        ):
            for route, body in expected.items():
                with self.subTest(route=route, phase="cold"):
                    response = client.get(route)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.content, JSONResponse(body).body)
            for route in (*account_routes, account_routes[0]):
                self.assertEqual(
                    client.get(route).content, JSONResponse(expected[route]).body
                )
            for values, body in previews:
                response = client.post("/api/settings/retention-preview", json=values)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.content, body)
            with patch(
                "agentexpense_core.format3_committed_read",
                side_effect=AssertionError(
                    "A cache hit must not rebuild the projection"
                ),
            ):
                for route, body in expected.items():
                    if route in (weekly_route, account_routes[1]):
                        continue
                    with self.subTest(route=route, phase="warm"):
                        self.assertEqual(
                            client.get(route).content, JSONResponse(body).body
                        )
                for values, body in previews:
                    self.assertEqual(
                        client.post(
                            "/api/settings/retention-preview", json=values
                        ).content,
                        body,
                    )
                clock[0] += timedelta(seconds=5)
                refreshed = client.get(inspector).json()
                self.assertEqual(
                    refreshed["delete_until"], expected[inspector]["delete_until"]
                )
                self.assertNotEqual(
                    refreshed["restore_until"], expected[inspector]["restore_until"]
                )
                draft_id = app.state.drafts.create("New fictional expense")["id"]
                self.assertIn(
                    draft_id,
                    [
                        row["id"]
                        for row in client.get("/api/drafts?include_review=true").json()[
                            "drafts"
                        ]
                    ],
                )

    @unittest.skipUnless(FORMAT3, "requires an activated SQLite fixture")
    def test_retention_inspector_checks_leased_receipt_after_live_file_removal(self):
        from app import create_app
        from audit import append, records
        from format3_server import retention_reader
        from format3_store import generation_lock, pinned_export
        from store import dump, load

        at = datetime(2026, 11, 1, tzinfo=timezone.utc)
        source = "Bills/willow.txt"
        live_receipt = self.ledger / source
        live_receipt.write_text("Fictional receipt\n")
        payment = entry(
            "a" * 16,
            "2026-10-29",
            "Willow lunch",
            [posting("Assets:Cash", "-20.00"), posting("Expenses:Food", "20.00")],
            evidence=[source],
        )
        dump(self.ledger / "data/expenses/2026.json", [payment])
        append(self.ledger, self.addition(payment["id"], at - timedelta(days=2)))
        self.activate_format3()
        app = create_app(self.settings, start_worker=False, agent_clock=lambda: at)
        route = "/api/entries/" + payment["id"] + "/retention"
        with TestClient(app) as client:
            with (
                pinned_export(self.ledger) as generation,
                retention_reader(app.state.retention, self.settings, generation) as old,
            ):
                expected = old.entry_status(
                    load(generation), payment, records(generation)
                )
                self.assertEqual(expected["files"], [source])
                self.assertEqual(
                    (generation / source).read_bytes(), live_receipt.read_bytes()
                )
            live_receipt.unlink()
            with patch("format3_store.generation_lock", wraps=generation_lock) as lease:
                result = client.get(route)
                self.assertEqual(result.status_code, 200, result.text)
                self.assertEqual(result.content, JSONResponse(expected).body)
                lease.assert_any_call(generation, fcntl.LOCK_SH)

    @unittest.skipUnless(FORMAT3, "requires an activated SQLite fixture")
    def test_review_pairs_audit_and_documents_and_invalidates_review_and_queue(self):
        from agentexpense_core import format3_committed_read
        from app import create_app
        from audit import append
        from review import DOUBT_WINDOW
        from store import dump

        at = datetime(2026, 11, 1, 6, tzinfo=timezone.utc)
        now = [at]
        expense = entry(
            "a" * 16,
            "2026-10-29",
            "Before document",
            [posting("Assets:Cash", "-20.00"), posting("Expenses:Food", "20.00")],
        )
        year = "data/expenses/2026.json"
        dump(self.ledger / year, [expense])
        append(
            self.ledger,
            self.addition(expense["id"], at - DOUBT_WINDOW, doubts=["Before audit"]),
        )
        self.activate_format3()
        app = create_app(self.settings, start_worker=False, review_clock=lambda: now[0])
        queue = "/api/drafts?include_review=true"
        review = "/api/review"

        def assert_pair(response, name):
            self.assertEqual(response.status_code, 200, response.text)
            (item,) = response.json()["items"]
            self.assertEqual(item["entries"][0]["description"], name + " document")
            self.assertEqual(item["doubts"], [name + " audit"])

        def commit_after_capture(*args):
            pinned = format3_committed_read(*args)
            self.revise(
                documents={year: [dict(expense, description="After document")]},
                rows=[
                    self.addition(
                        expense["id"], at - DOUBT_WINDOW, doubts=["After audit"]
                    )
                ],
            )
            return pinned

        with TestClient(app) as client:
            before = client.get(queue).json()["review"]["revision"]
            with patch(
                "agentexpense_core.format3_committed_read",
                side_effect=commit_after_capture,
            ):
                assert_pair(client.get(review), "Before")
            assert_pair(client.get(review), "After")
            self.assertNotEqual(before, self.head())
            self.assertEqual(
                client.get(queue).json()["review"]["revision"], self.head()
            )
            now[0] += timedelta(microseconds=1)
            self.assertEqual(client.get(review).json()["items"], [])

    @unittest.skipUnless(FORMAT3, "requires an activated SQLite fixture")
    def test_finishing_weekly_run_stays_visible_between_capture_and_assembly(self):
        from agentexpense_core import format3_committed_read
        from audit import event, stamp

        with self.client(worker=False) as client:
            weekly = client.app.state.worker.weekly
            run = weekly.new_run("manual", None)
            weekly.write(dict(requests={}, active=run))
            marker = event(
                "weekly-review-run",
                run_id=run["run_id"],
                trigger=run["trigger"],
                slot=run["slot"],
                started=run["started"],
                ended=stamp(),
                **weekly.reviewer,
                status="empty",
                checked=0,
                issues=0,
                period=[None, None],
            )

            def finish(*args):
                pinned = format3_committed_read(*args)
                self.revise(rows=[marker])
                weekly.write(dict(requests={}, active=None))
                return pinned

            with patch("agentexpense_core.format3_committed_read", side_effect=finish):
                before = client.get("/api/review/weekly").json()
            self.assertIsNotNone(before["active"], "The run vanished during the poll")
            self.assertEqual(before["active"]["run_id"], run["run_id"])
            self.assertEqual(before["history"], [])
            after = client.get("/api/review/weekly").json()
            self.assertIsNone(after["active"])
            self.assertEqual(after["history"][0]["run_id"], run["run_id"])

    @unittest.skipUnless(FORMAT3, "requires an activated SQLite fixture")
    def test_queue_finish_stays_visible_and_a_commit_during_live_read_retries(self):
        from agentexpense_core import format3_committed_read
        from store import dump

        expense = entry(
            "a" * 16,
            "2026-10-29",
            "Willow lunch",
            [posting("Assets:Cash", "-20.00"), posting("Expenses:Food", "20.00")],
        )
        dump(self.ledger / "data/expenses/2026.json", [expense])
        with self.client(worker=False) as client:
            drafts = client.app.state.drafts
            read_drafts = drafts.all
            draft = drafts.create("Fictional first draft")
            route = "/api/drafts?include_review=true"
            head = self.head()

            def finish(draft):
                row = self.addition(
                    expense["id"], datetime.now(timezone.utc), draft_id=draft["id"]
                )
                self.revise(rows=[row])
                drafts.completed(
                    draft, dict(entry_id=expense["id"], audit_id=row["id"])
                )

            def commit_after_capture(*args):
                pinned = format3_committed_read(*args)
                finish(draft)
                return pinned

            with patch(
                "agentexpense_core.format3_committed_read",
                side_effect=commit_after_capture,
            ):
                before = client.get(route).json()
            self.assertEqual(before["review"]["revision"], head)
            self.assertEqual([row["id"] for row in before["drafts"]], [draft["id"]])
            after = client.get(route).json()
            self.assertEqual(after["drafts"], [])
            self.assertEqual(after["review"]["revision"], self.head())
            self.assertNotEqual(head, self.head())

            second = drafts.create("Fictional second draft")

            def commit_after_live_read():
                captured = read_drafts()
                if any(
                    row["state"] != "added" and row["id"] == second["id"]
                    for row in captured
                ):
                    finish(second)
                return captured

            with (
                patch.object(drafts, "purge"),
                patch.object(drafts, "all", side_effect=commit_after_live_read) as read,
            ):
                result = client.get(route).json()
            self.assertEqual(read.call_count, 2)
            self.assertEqual(result["drafts"], [])
            self.assertEqual(result["review"]["revision"], self.head())

    def test_preview_bounds_coverage_work_and_indexes_first_additions(self):
        from retention_service import AdditionTimes, Retention, limits

        class CountedLines(list):
            passes = 0

            def __iter__(self):
                self.passes += 1
                return super().__iter__()

        at = datetime(2026, 11, 1, tzinfo=timezone.utc)
        retention = Retention(self.settings, None, clock=lambda: at)
        history = AdditionTimes(self.ledger)
        active = [
            dict(id=f"{i:016x}", date="2026-01-01", description=f"Fictional entry {i}")
            for i in range(1200)
        ]
        old = at - timedelta(days=180)
        eligible = at - timedelta(days=7)
        lines = CountedLines(self.addition(row["id"], old) for row in active[5:])
        lines.extend(
            [
                self.addition(active[0]["id"], eligible),
                self.addition(active[1]["id"], at - timedelta(days=14)),
                self.addition(active[2]["id"], eligible),
                self.addition(active[4]["id"], eligible),
                self.addition(active[5]["id"], eligible),
            ]
        )
        history.initial.add(active[2]["id"])
        history.times[active[3]["id"]] = eligible.isoformat()
        docs = {self.ledger / "data/expenses/2026.json": active}
        before = limits({})
        with patch(
            "retention_service.coverage",
            side_effect=lambda _, root, row: row == active[4],
        ) as coverage:
            report = retention.preview(
                dict(before, delete_days=14),
                documents=docs,
                lines=lines,
                before=before,
                history=history,
            )
        self.assertEqual(lines.passes, 1)
        self.assertEqual(
            [call.args[2]["id"] for call in coverage.call_args_list],
            [row["id"] for row in (active[0], active[3], active[4])],
        )
        self.assertEqual(
            [row["id"] for row in report["deletable_again"]],
            [active[0]["id"], active[3]["id"]],
        )

    @unittest.skipUnless(FORMAT3, "requires an activated SQLite fixture")
    def test_new_revision_invalidates_a_warm_retention_read(self):
        limits = "/api/settings/retention"
        with self.client() as client:
            before = client.get(limits).json()
            head = self.head()
            changed = dict(before, trash_days=14)
            response = client.post(
                "/api/retention/operations/" + "a" * 32,
                json=dict(action="settings", limits=changed),
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotEqual(self.head(), head)
            with external_locks(self.ledger / ".format3/export.lock"):
                self.assertEqual(client.get(limits).json(), changed)
                self.assertEqual(client.get("/api/trash").json()["limits"], changed)


class RouteTimingTests(Fixture):
    def test_review_details_respects_accept_encoding_on_the_wire(self):
        from store import dump

        dump(
            self.ledger / "data/expenses/2026.json",
            [
                entry(
                    f"{i:016x}",
                    "2026-10-29",
                    f"Willow lunch {i}",
                    [
                        posting("Assets:Cash", "-20.00"),
                        posting("Expenses:Food", "20.00"),
                    ],
                    status="pending",
                )
                for i in range(1, 5)
            ],
        )
        route = "/api/review/details"
        with self.client(worker=False) as client:
            identity = client.get(route, headers={"Accept-Encoding": "identity"})
            self.assertEqual(identity.status_code, 200)
            self.assertGreaterEqual(len(identity.content), 1024)
            for encoding, compressed in (
                ("gzip", True),
                ("GZIP; q=0.5", True),
                ("*;q=0, gzip", True),
                ("br;q=0, *;q=0.7", True),
                ("gzip;q=0", False),
                ("gzip; Q = 0.000", False),
                ("*;q=1, gzip;q=0", False),
                ("gzip;q=0, gzip;q=1", False),
                ("br;q=1, *;q=0", False),
                ("", False),
            ):
                with self.subTest(encoding=encoding):
                    with client.stream(
                        "GET", route, headers={"Accept-Encoding": encoding}
                    ) as response:
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(
                            response.headers.get("Content-Encoding"),
                            "gzip" if compressed else None,
                        )
                        self.assertEqual(
                            response.headers["ETag"], identity.headers["ETag"]
                        )
                        self.assertIn("Accept-Encoding", response.headers["Vary"])
                        wire = b"".join(response.iter_raw())
                        self.assertEqual(
                            decompress(wire) if compressed else wire, identity.content
                        )

    def test_small_review_details_stays_uncompressed(self):
        with self.client(worker=False) as client:
            response = client.get(
                "/api/review/details", headers={"Accept-Encoding": "gzip"}
            )
            self.assertEqual(response.status_code, 200)
            self.assertLess(len(response.content), 1024)
            self.assertNotIn("Content-Encoding", response.headers)

    def test_opt_in_records_templates_status_and_cache(self):
        identity = "abc0" * 8
        with (
            patch.dict(os.environ, {"EXPENSES_ROUTE_TIMING": "1"}),
            self.client(worker=False, dev=False) as client,
            self.assertLogs(LOG, "INFO") as logs,
        ):
            for _ in range(2):
                self.assertEqual(client.get("/expenses/api/rules").status_code, 200)
            self.assertEqual(
                client.post(f"/expenses/api/rules/operations/{identity}").status_code,
                403,
            )
            self.assertEqual(
                client.get(f"/api/data/{identity}/private-name").status_code, 404
            )
            self.assertEqual(client.get("/api/private-name").status_code, 404)
            self.assertEqual(client.get("/private-name").status_code, 404)
        rows = [
            json.loads(record.getMessage().removeprefix("route-timing "))
            for record in logs.records
        ]
        self.assertEqual(
            [(row["method"], row["route"], row["status"]) for row in rows],
            [
                ("GET", "/api/rules", 200),
                ("GET", "/api/rules", 200),
                ("POST", "/api/rules/operations/{identity}", 403),
                ("GET", "/api/data/{generation}/{name}", 404),
                ("GET", "<unmatched>", 404),
            ],
        )
        self.assertEqual(
            [row["cache_hit"] for row in rows],
            [False, True, None, None, None],
        )
        self.assertNotIn(identity, json.dumps(rows))
        self.assertNotIn("private-name", json.dumps(rows))

    def test_lock_timeout_records_wait(self):
        lock = (
            self.ledger / ".format3" / "export.lock"
            if FORMAT3
            else self.ledger / ".lock"
        )
        with (
            patch.dict(os.environ, {"EXPENSES_ROUTE_TIMING": "1"}),
            patch("app.REQUEST_LOCK_WAIT", 0.2),
            self.client(worker=False) as client,
            lock.open("a+b") as holder,
            self.assertLogs(LOG, "INFO") as logs,
        ):
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
            self.assertEqual(client.get("/api/rules").status_code, 503)
        (record,) = logs.records
        row = json.loads(record.getMessage().removeprefix("route-timing "))
        self.assertEqual(row["status"], 503)
        # The deadline also covers work before the lock, so only require a recorded wait.
        self.assertGreater(row["lock_wait_ms"], 0)
        self.assertGreaterEqual(row["duration_ms"], row["lock_wait_ms"])

    def test_default_off(self):
        with (
            patch.dict(os.environ, {"EXPENSES_ROUTE_TIMING": "0"}),
            self.client(worker=False) as client,
            self.assertNoLogs(LOG, "INFO"),
        ):
            self.assertEqual(client.get("/api/rules").status_code, 200)

    def test_checked_settings_keep_the_callers_lock_sample(self):
        def rename(_settings, name):
            save_timing._lock_wait(0.025)
            return {"name": name}

        with (
            patch.dict(os.environ, {"EXPENSES_ROUTE_TIMING": "1"}),
            self.client() as client,
            patch("currency_settings.update_name", rename),
            self.assertLogs(LOG, "INFO") as logs,
        ):
            self.assertEqual(
                client.post(
                    "/api/settings/name", json={"name": "Timing fixture"}
                ).status_code,
                200,
            )
            self.assertEqual(client.get("/api/health").status_code, 200)
        rows = [
            json.loads(record.getMessage().removeprefix("route-timing "))
            for record in logs.records
        ]
        self.assertEqual([row["lock_wait_ms"] for row in rows], [25, 0])
