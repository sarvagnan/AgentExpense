"""API measurements stay scoped to one request and contain no client data."""

import fcntl
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from gzip import decompress
from secrets import token_hex
from threading import Event
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from support import (
    FORMAT3,
    Fixture,
    entry,
    external_locks,
    format2_only,
    metadata,
    posting,
)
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

    @format2_only("format2-transaction")
    def test_format2_reads_keep_the_complete_last_answer_during_a_write(self):
        from ledger_lock import acquire_flock
        from ledger_manifest import read_manifest
        from store import dump

        at = datetime(2026, 11, 1, tzinfo=timezone.utc)
        self.seed_identity(at)
        self.checkpoint("Seed read projections")
        queue = "/api/drafts?include_review=true&include_added=true"
        limits = "/api/settings/retention"
        routes = (
            queue,
            "/api/statements",
            "/api/review",
            "/api/review?summary=true",
            "/api/review/details",
            "/api/trash",
        )
        with self.client(worker=False) as client:
            drafts = client.app.state.drafts
            self.assertEqual(client.get(queue).json()["drafts"], [])
            draft = drafts.create("Fictional pending draft")
            answers = {}
            for route in routes:
                response = client.get(route)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("fresh", response.json())
                answers[route] = response
            self.assertEqual(
                [value["id"] for value in answers[queue].json()["drafts"]],
                [draft["id"]],
            )

            manifest = read_manifest(self.ledger)
            path = self.ledger / "ledger.json"
            changed = dict(client.get(limits).json(), trash_days=14)
            flock = fcntl.flock
            probes = []

            def probe(handle, mode):
                probes.append(mode)
                self.assertEqual(mode, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return flock(handle, mode)

            def acquire(handle, mode, *, blocking=True):
                self.assertFalse(blocking)
                return acquire_flock(handle, mode, blocking=blocking)

            with (
                external_locks(self.ledger / ".lock"),
                patch("fcntl.flock", side_effect=probe),
                patch("ledger_lock.acquire_flock", side_effect=acquire),
            ):
                dump(path, dict(manifest, retention=changed))
                dump(self.ledger / "data/trash.json", [])
                draft.update(state="added", completed_at=draft["created_at"])
                drafts.put(draft)
                unseen = drafts.create("Fictional completion after the last poll")
                drafts.completed(unseen, {"entry_id": "a" * 16})
                for route, previous in answers.items():
                    with self.subTest(route=route):
                        response = client.get(
                            route,
                            headers={"If-None-Match": previous.headers.get("etag", "")},
                        )
                        self.assertEqual(response.status_code, 200)
                        expected = dict(previous.json(), fresh=False)
                        if route == queue:
                            self.assertEqual(
                                {
                                    d["id"]: d["state"]
                                    for d in response.json()["drafts"]
                                },
                                {draft["id"]: "added", unseen["id"]: "added"},
                            )
                            self.assertEqual(
                                response.json()["review"], expected["review"]
                            )
                            self.assertFalse(response.json()["fresh"])
                        else:
                            self.assertEqual(response.json(), expected)
                self.assertGreaterEqual(len(probes), len(routes))
                path.write_text("{")
                self.assertEqual(
                    client.get("/api/trash").json(),
                    dict(answers["/api/trash"].json(), fresh=False),
                )
                dump(path, dict(manifest, retention=changed))

            self.assertEqual(client.get(limits).json(), changed)
            self.assertEqual(client.get("/api/trash").json()["items"], [])
            self.assertEqual(client.get(queue).json()["drafts"][0]["state"], "added")

            # An explicit export must follow the current-read path even when a
            # screen poll has a complete older answer to reuse.
            with (
                external_locks(self.ledger / ".lock"),
                patch("app.REQUEST_LOCK_WAIT", 0.3),
            ):
                os.utime(self.ledger / "data/expenses/2026.json", None)
                self.assertFalse(client.get("/api/review/details").json()["fresh"])
                exported = client.get("/api/review/details?fresh=true")
                self.assertEqual(exported.status_code, 503, exported.text)

    @format2_only("format2-transaction")
    def test_cold_queue_projection_does_not_block_delete_eligibility(self):
        from review_decisions import queue

        _, _, entry, _ = self.seed_identity(datetime(2026, 11, 1, tzinfo=timezone.utc))
        self.checkpoint("Seed Queue and Delete")
        started, release = Event(), Event()

        def paused(*args):
            started.set()
            self.assertTrue(release.wait(8))
            return queue(*args)

        with self.client(worker=False) as client, ThreadPoolExecutor() as executor:
            eligibility = "/api/entries/" + entry["id"] + "/retention"
            self.assertEqual(client.get(eligibility).status_code, 200)
            with patch("review_decisions.queue", side_effect=paused):
                future = executor.submit(client.get, "/api/drafts?include_review=true")
                try:
                    self.assertTrue(started.wait(5))
                    with patch("app.REQUEST_LOCK_WAIT", 0.3):
                        self.assertEqual(client.get(eligibility).status_code, 200)
                    self.assertFalse(future.done())
                finally:
                    release.set()
                self.assertEqual(future.result(8).status_code, 200)

    @format2_only("format2-transaction")
    def test_warm_queue_enumeration_does_not_block_delete_eligibility(self):
        _, _, entry, _ = self.seed_identity(datetime(2026, 11, 1, tzinfo=timezone.utc))
        self.checkpoint("Seed warm Queue")
        started, release = Event(), Event()
        route = "/api/drafts?include_review=true"
        eligibility = "/api/entries/" + entry["id"] + "/retention"
        with self.client(worker=False) as client, ThreadPoolExecutor() as executor:
            self.assertEqual(client.get(route).status_code, 200)
            self.assertEqual(client.get(eligibility).status_code, 200)
            drafts = client.app.state.drafts
            read = drafts.all

            def paused(**options):
                if not options:
                    started.set()
                    self.assertTrue(release.wait(8))
                return read(**options)

            with patch.object(drafts, "all", side_effect=paused):
                future = executor.submit(client.get, route)
                try:
                    self.assertTrue(started.wait(5))
                    with patch("app.REQUEST_LOCK_WAIT", 0.3):
                        self.assertEqual(client.get(eligibility).status_code, 200)
                    self.assertFalse(future.done())
                finally:
                    release.set()
                self.assertEqual(future.result(8).status_code, 200)

    def complete_receipt_draft(self, client, entry, addition):
        drafts = client.app.state.drafts
        drafts.completed(
            drafts.create("Fictional receipt"),
            {
                "entry_id": entry["id"],
                "audit_id": addition["id"],
                "resume_rules": [{"id": "e" * 16}],
            },
        )

    def resume_receipt_rule(self):
        from audit import append, event

        append(
            self.ledger,
            event(
                "rule",
                rule_action="resumed",
                rule_id="e" * 16,
                request_id=token_hex(16),
                request_hash="e" * 64,
                rule_changes=[],
            ),
        )

    @format2_only("format2-transaction")
    def test_queue_capture_order_follows_revision_resolution_and_keeps_current_main(
        self,
    ):
        from audit_changes import identity

        _, _, entry, addition = self.seed_identity(
            datetime(2026, 11, 1, tzinfo=timezone.utc)
        )
        self.checkpoint("Seed receipt in Queue")
        started, release = Event(), Event()
        route = "/api/drafts?include_review=true&include_added=true"

        def paused(*args):
            if not started.is_set():
                started.set()
                self.assertTrue(release.wait(30))
            return identity(*args)

        with self.client(worker=False) as client, ThreadPoolExecutor() as executor:
            self.complete_receipt_draft(client, entry, addition)
            with patch("audit_changes.identity", side_effect=paused):
                delayed = executor.submit(client.get, route)
                try:
                    self.assertTrue(started.wait(5))
                    first = client.get(route).json()
                    self.assertEqual(
                        first["drafts"][0]["result"]["resume_rules"], [{"id": "e" * 16}]
                    )
                    self.resume_receipt_rule()
                    self.checkpoint("Publish receipt decision")
                finally:
                    release.set()
                reply = delayed.result(8).json()
                self.assertNotIn("fresh", reply)
                self.assertNotEqual(
                    reply["review"]["revision"], first["review"]["revision"]
                )
            # Publish once more without a fresh Queue poll. The projection follows
            # main, while the receipt lines come from the newer validated capture.
            (self.ledger / "fictional-note.txt").write_text("Published after the poll")
            self.checkpoint("Advance main between Queue polls")
            current = self.head()
            with external_locks(self.ledger / ".lock"):
                reply = client.get(route).json()
                self.assertFalse(reply["fresh"])
                self.assertEqual(reply["review"]["revision"], current)
                self.assertEqual(reply["drafts"][0]["result"]["resume_rules"], [])

    @format2_only("format2-transaction")
    def test_older_queue_projection_cannot_replace_a_newer_capture(self):
        from review_decisions import queue

        _, _, entry, addition = self.seed_identity(
            datetime(2026, 11, 1, tzinfo=timezone.utc)
        )
        self.checkpoint("Seed old Queue")
        old = self.head()
        started, release = Event(), Event()
        route = "/api/drafts?include_review=true&include_added=true"

        def paused(settings, revision):
            if revision == old:
                started.set()
                self.assertTrue(release.wait(30))
            return queue(settings, revision)

        with self.client(worker=False) as client, ThreadPoolExecutor() as executor:
            self.complete_receipt_draft(client, entry, addition)
            with patch("review_decisions.queue", side_effect=paused):
                older = executor.submit(client.get, route)
                try:
                    self.assertTrue(started.wait(5))
                    (self.ledger / "fictional-note.txt").write_text(
                        "New Queue revision"
                    )
                    self.checkpoint("Publish newer Queue")
                    current = client.get(route).json()
                    new = current["review"]["revision"]
                    self.assertNotEqual(new, old)
                    self.resume_receipt_rule()
                finally:
                    release.set()
                delayed = older.result(8).json()
                self.assertEqual(delayed["review"]["revision"], old)
                self.assertIs(delayed.get("fresh"), False)
                self.assertEqual(delayed["drafts"][0]["result"]["resume_rules"], [])
            with external_locks(self.ledger / ".lock"):
                reply = client.get(route).json()
                self.assertFalse(reply["fresh"])
                self.assertEqual(reply["review"]["revision"], new)
                self.assertEqual(reply["drafts"], current["drafts"])

    @format2_only("format2-transaction")
    def test_format2_read_expiry_falls_back_to_the_original_path(self):
        with self.client(worker=False) as client:
            route = "/api/trash"
            before = client.get(route)
            self.assertIn("etag", before.headers)
            monotonic = time.monotonic
            with (
                external_locks(self.ledger / ".lock"),
                patch("app.time", wraps=time) as clock,
            ):
                clock.monotonic.side_effect = lambda: monotonic() + 61
                self.assertEqual(client.get(route).content, before.content)

    @format2_only("format2-tooling")
    def test_format2_hand_commit_and_settings_save_invalidate_warm_projections(self):
        import subprocess

        from store import dump, read_json

        _, _, recent, _ = self.seed_identity(datetime(2026, 11, 1, tzinfo=timezone.utc))
        self.checkpoint("Seed review and statements")
        with self.client(worker=False) as client:
            queue = "/api/drafts?include_review=true"
            review = "/api/review/details"
            prefs = "/api/settings/retention"
            prior_revision = client.get(queue).json()["review"]["revision"]
            self.assertEqual(
                client.get(review).json()["entries"][recent["id"]]["description"],
                recent["description"],
            )
            before = client.get(prefs).json()
            self.assertTrue(client.get("/api/trash").json()["items"])
            filed = client.get("/api/statements").json()["filed"]
            year = self.ledger / "data/expenses/2026.json"
            rows = read_json(year)
            rows[-1]["description"] = "Fictional changed expense"
            dump(year, rows)
            statement_path = self.ledger / "data/card-statements.json"
            updated = read_json(statement_path)
            updated[0]["reader"] = "custom-csv"
            dump(statement_path, updated)
            result = subprocess.run(
                ["make", "commit", "m=Fictional hand edit", "by=user"],
                cwd=self.settings.application,
                env=dict(
                    os.environ,
                    LEDGER_DIR=str(self.ledger),
                    LEDGER_PYTHON=sys.executable,
                ),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotEqual(
                client.get(queue).json()["review"]["revision"], prior_revision
            )
            self.assertEqual(
                client.get(review).json()["entries"][recent["id"]]["description"],
                rows[-1]["description"],
            )
            expected_filed = [
                {k: v for k, v in s.items() if k != "members"} for s in updated
            ]
            self.assertNotEqual(filed, expected_filed)
            self.assertEqual(
                client.get("/api/statements").json()["filed"], expected_filed
            )
            changed = dict(before, trash_days=14)
            saved = client.post(
                "/api/retention/operations/" + "a" * 32,
                json=dict(action="settings", limits=changed),
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(client.get(prefs).json(), changed)
            self.assertEqual(client.get("/api/trash").json()["limits"], changed)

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
        from format3_review import unattributed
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
                dict(commit=commit, message=message)
                for commit, _, message in unattributed(self.ledger)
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
                        filed=[
                            {k: v for k, v in s.items() if k != "members"}
                            for s in documents[exported / "data/card-statements.json"]
                        ],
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
                    len(
                        documents[exported / "data/card-statements.json"][0]["members"]
                    ),
                    2,
                )
                self.assertNotIn("members", expected["/api/statements"]["filed"][0])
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
    def test_format3_delete_limit_saves_while_export_is_locked(self):
        with self.client(worker=False, ledger_check=False) as client:
            path = "/api/settings/retention"
            before = client.get(path).json()
            head = self.head()
            delete_days = 14 if before["delete_days"] == 30 else 30
            changed = dict(before, delete_days=delete_days)
            with external_locks(self.ledger / ".format3/export.lock"):
                preview = client.post(path + "-preview", json=changed)
                self.assertEqual(preview.status_code, 200, preview.text)
                effects = preview.json()
                self.assertEqual(
                    (
                        effects["move_to_trash"],
                        effects["remove_now"],
                        effects["confirmation_token"],
                    ),
                    ([], [], None),
                )
                saved = client.post(
                    "/api/retention/operations/" + token_hex(16),
                    json=dict(
                        action="settings", limits=changed, confirmation_token=None
                    ),
                )
                self.assertEqual(saved.status_code, 200, saved.text)
                self.assertEqual(saved.json()["limits"], changed)
                self.assertEqual(client.get(path).json(), changed)
            self.assertNotEqual(self.head(), head)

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

    def test_live_get_endpoints_emit_etag_and_return_304(self):
        at = datetime(2026, 11, 1, tzinfo=timezone.utc)
        cash, _, _, _ = self.seed_identity(at)
        self.checkpoint("Seed live ETag routes")
        routes = (
            "/api/health",
            "/api/agent-status",
            "/api/ledger-check",
            "/api/trash",
            "/api/update",
            "/api/review/weekly",
            "/api/settings/retention",
            f"/api/accounts/details?account={cash}",
        )
        with self.client(worker=False) as client:
            for route in routes:
                with self.subTest(route=route):
                    first = client.get(route)
                    self.assertEqual(first.status_code, 200, first.text)
                    etag = first.headers.get("etag")
                    self.assertTrue(etag, f"missing ETag on {route}")
                    self.assertEqual(
                        first.headers.get("cache-control"), "private, no-store"
                    )
                    unchanged = client.get(route, headers={"If-None-Match": etag})
                    self.assertEqual(
                        (unchanged.status_code, unchanged.content), (304, b"")
                    )
                    self.assertEqual(unchanged.headers.get("etag"), etag)
                    mismatched = client.get(
                        route, headers={"If-None-Match": '"different-tag"'}
                    )
                    self.assertEqual(mismatched.status_code, 200)
                    self.assertEqual(mismatched.content, first.content)

            # Mutating retention settings updates ETag for both /api/settings/retention and /api/trash.
            prefs_before = client.get("/api/settings/retention")
            trash_before = client.get("/api/trash")
            changed = dict(prefs_before.json(), trash_days=14)
            saved = client.post(
                "/api/retention/operations/" + token_hex(16),
                json=dict(action="settings", limits=changed),
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            prefs_after = client.get(
                "/api/settings/retention",
                headers={"If-None-Match": prefs_before.headers["etag"]},
            )
            self.assertEqual(prefs_after.status_code, 200)
            self.assertNotEqual(
                prefs_after.headers["etag"], prefs_before.headers["etag"]
            )
            self.assertEqual(prefs_after.json(), changed)
            trash_after = client.get(
                "/api/trash",
                headers={"If-None-Match": trash_before.headers["etag"]},
            )
            self.assertEqual(trash_after.status_code, 200)
            self.assertNotEqual(
                trash_after.headers["etag"], trash_before.headers["etag"]
            )
            self.assertEqual(trash_after.json()["limits"], changed)

    def test_statements_list_omits_members_while_filed_detail_retains_them(self):
        from reconcile_statement import reconciliation_path
        from store import dump, load

        at = datetime(2026, 11, 1, tzinfo=timezone.utc)
        _, bank, _, _ = self.seed_identity(at)
        docs = load(self.ledger)
        stored = docs[self.ledger / "data/card-statements.json"][0]
        rec_path = reconciliation_path(
            self.ledger,
            stored["end"],
            bank,
            docs[self.ledger / "data/accounts.json"]["accounts"][bank],
        )
        rec_path.parent.mkdir(parents=True, exist_ok=True)
        dump(
            rec_path,
            dict(
                rows=[
                    dict(
                        serial=m["serial"],
                        date=m["date"],
                        description=m["description"],
                        amount=m["amount"],
                        direction=m["direction"],
                    )
                    for m in stored["members"]
                ]
            ),
        )
        self.checkpoint("Seed statement reconciliation rows")
        with self.client(worker=False) as client:
            listing = client.get("/api/statements")
            self.assertEqual(listing.status_code, 200, listing.text)
            filed = listing.json()["filed"]
            self.assertEqual(len(filed), 1)
            self.assertNotIn("members", filed[0])
            self.assertEqual(
                filed[0],
                {k: v for k, v in stored.items() if k != "members"},
            )
            unchanged = client.get(
                "/api/statements",
                headers={"If-None-Match": listing.headers["etag"]},
            )
            self.assertEqual((unchanged.status_code, unchanged.content), (304, b""))

            detail = client.get(
                f"/api/statements/filed/{stored['end']}",
                params={"account": bank},
            )
            self.assertEqual(detail.status_code, 200, detail.text)
            payload = detail.json()
            self.assertEqual(payload["summary"], stored)
            self.assertEqual(len(payload["summary"]["members"]), 2)
            self.assertEqual(len(payload["rows"]), 2)
            self.assertTrue(all(r["entry_id"] for r in payload["rows"]))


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
        from app import create_app
        from ledger_lock import ledger_read
        from read_cache import committed_inputs

        self.activate_format3()
        at = datetime(2026, 11, 15, 12, tzinfo=timezone.utc)
        path, lock = "/api/rules", self.ledger / ".lock"

        def blocked_capture(root, **options):
            # The SQLite read bypasses export.lock. Inject contention at the capture
            # boundary to exercise a real deadline and lock timing in format 3 too.
            with ledger_read(root):
                return committed_inputs(root, **options)

        with (
            patch.dict(os.environ, {"EXPENSES_ROUTE_TIMING": "1"}),
            patch("read_cache.committed_inputs", side_effect=blocked_capture),
            TestClient(
                create_app(self.settings, start_worker=False, agent_clock=lambda: at)
            ) as client,
        ):
            with self.assertLogs(LOG, "INFO") as logs:
                with external_locks(lock), patch("app.REQUEST_LOCK_WAIT", 0.2):
                    cold = client.get(path)
                self.assertEqual(cold.status_code, 503, cold.text)
                warm = client.get(path)
                self.assertEqual(warm.status_code, 200, warm.text)
                with external_locks(lock):
                    at += timedelta(days=1)
                    fallback = client.get(path)
                self.assertEqual(fallback.status_code, 200, fallback.text)
                self.assertEqual(fallback.json(), {**warm.json(), "fresh": False})
        cold_row, _, stale_row = [
            json.loads(record.getMessage().removeprefix("route-timing "))
            for record in logs.records
        ]
        self.assertEqual(cold_row["status"], 503)
        # The deadline also covers work before the lock, so only require a recorded wait.
        self.assertGreater(cold_row["lock_wait_ms"], 0)
        self.assertGreaterEqual(cold_row["duration_ms"], cold_row["lock_wait_ms"])
        self.assertEqual(stale_row["status"], 200)
        self.assertEqual(stale_row["lock_wait_ms"], 0)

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


class HttpCachingAndCompressionTests(Fixture):
    def test_static_caching_precompressed_negotiation_and_conditional_304(self):
        from gzip import compress as gzip_compress

        dash = self.application / "review-dashboard"
        dist = dash / "dist"
        assets = dist / "assets"
        assets.mkdir(parents=True)
        (dist / "statements").mkdir()
        (self.ledger / "Bills").mkdir(exist_ok=True)
        (dist / "bills").symlink_to(self.ledger / "Bills")
        receipt = self.ledger / "Bills/receipt.png"
        receipt.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
        workbook = self.ledger / "Bank.xlsx"
        workbook.write_bytes(b"PK\x03\x04workbook")
        (dist / "statements/Bank.xlsx").symlink_to(workbook)

        js_plain = ("export const value = " + repr("x" * 2048) + ";\n").encode()
        js_br = b"FAKE_BROTLI_ASSET_PAYLOAD"
        js_gz = gzip_compress(js_plain, compresslevel=6)
        js_path = assets / "app-abc12345.js"
        js_path.write_bytes(js_plain)
        (assets / "app-abc12345.js.br").write_bytes(js_br)
        (assets / "app-abc12345.js.gz").write_bytes(js_gz)
        # Ensure sidecar mtime >= source mtime.
        base_ns = js_path.stat().st_mtime_ns
        os.utime(assets / "app-abc12345.js.br", ns=(base_ns, base_ns))
        os.utime(assets / "app-abc12345.js.gz", ns=(base_ns, base_ns))

        html_plain = b"<!doctype html><html><body>dashboard</body></html>"
        html_br = b"FAKE_BROTLI_INDEX"
        index_path = dist / "index.html"
        index_path.write_bytes(html_plain)
        (dist / "index.html.br").write_bytes(html_br)
        idx_ns = index_path.stat().st_mtime_ns
        os.utime(dist / "index.html.br", ns=(idx_ns, idx_ns))

        (dist / "favicon.svg").write_bytes(b"<svg/>")

        with self.client(worker=False) as client:
            # 1. Content-hashed asset: prefers .br, immutable, Vary, no double-compression.
            with client.stream(
                "GET",
                "/assets/app-abc12345.js",
                headers={"Accept-Encoding": "gzip, deflate, br, zstd"},
            ) as br_resp:
                self.assertEqual(br_resp.status_code, 200)
                self.assertEqual(
                    br_resp.headers["cache-control"],
                    "public, max-age=31536000, immutable",
                )
                self.assertEqual(br_resp.headers["content-encoding"], "br")
                self.assertIn("Accept-Encoding", br_resp.headers["vary"])
                self.assertIn("javascript", br_resp.headers["content-type"])
                self.assertTrue(br_resp.headers["etag"].endswith('-br"'))
                self.assertIn("last-modified", br_resp.headers)
                self.assertEqual(b"".join(br_resp.iter_raw()), js_br)
                br_etag = br_resp.headers["etag"]
                last_modified = br_resp.headers["last-modified"]

            # 2. If-None-Match (strong, weak, *) returns 304 without body or Content-Encoding.
            for inm in (br_etag, f"W/{br_etag}", "*"):
                with self.subTest(if_none_match=inm):
                    not_mod = client.get(
                        "/assets/app-abc12345.js",
                        headers={
                            "Accept-Encoding": "br, gzip",
                            "If-None-Match": inm,
                        },
                    )
                    self.assertEqual(not_mod.status_code, 304)
                    self.assertEqual(not_mod.content, b"")
                    self.assertEqual(not_mod.headers["etag"], br_etag)
                    self.assertEqual(
                        not_mod.headers["cache-control"],
                        "public, max-age=31536000, immutable",
                    )
                    self.assertIn("Accept-Encoding", not_mod.headers["vary"])
                    self.assertNotIn("content-encoding", not_mod.headers)

            # 3. If-Modified-Since without If-None-Match returns 304; mismatched ETag beats IMS.
            ims = client.get(
                "/assets/app-abc12345.js",
                headers={
                    "Accept-Encoding": "br",
                    "If-Modified-Since": last_modified,
                },
            )
            self.assertEqual(ims.status_code, 304)
            with client.stream(
                "GET",
                "/assets/app-abc12345.js",
                headers={
                    "Accept-Encoding": "br",
                    "If-None-Match": '"different-tag"',
                    "If-Modified-Since": last_modified,
                },
            ) as superseded:
                self.assertEqual(superseded.status_code, 200)
                self.assertEqual(b"".join(superseded.iter_raw()), js_br)

            # 4. Higher q-value selects gzip over br, and gzip-only selects .gz.
            for ae in ("gzip", "br;q=0.4, gzip;q=0.9"):
                with self.subTest(accept_encoding=ae):
                    with client.stream(
                        "GET",
                        "/assets/app-abc12345.js",
                        headers={"Accept-Encoding": ae},
                    ) as gz_resp:
                        self.assertEqual(gz_resp.status_code, 200)
                        self.assertEqual(gz_resp.headers["content-encoding"], "gzip")
                        self.assertTrue(gz_resp.headers["etag"].endswith('-gz"'))
                        self.assertEqual(b"".join(gz_resp.iter_raw()), js_gz)

            # 5. Identity gets plain bytes with Vary and unsuffixed ETag.
            with client.stream(
                "GET",
                "/assets/app-abc12345.js",
                headers={"Accept-Encoding": "identity"},
            ) as plain_resp:
                self.assertEqual(plain_resp.status_code, 200)
                self.assertNotIn("content-encoding", plain_resp.headers)
                self.assertIn("Accept-Encoding", plain_resp.headers["vary"])
                self.assertFalse(plain_resp.headers["etag"].endswith(('-br"', '-gz"')))
                self.assertEqual(b"".join(plain_resp.iter_raw()), js_plain)

            # 6. Stale .br sidecar is skipped in favor of fresh .gz.
            os.utime(
                assets / "app-abc12345.js.br",
                ns=(base_ns - 5_000_000_000, base_ns - 5_000_000_000),
            )
            with client.stream(
                "GET",
                "/assets/app-abc12345.js",
                headers={"Accept-Encoding": "br, gzip"},
            ) as fallback:
                self.assertEqual(fallback.status_code, 200)
                self.assertEqual(fallback.headers["content-encoding"], "gzip")
                self.assertEqual(b"".join(fallback.iter_raw()), js_gz)

            # 7. Root HTML and favicon use no-cache and support precompressed .br.
            with client.stream(
                "GET", "/", headers={"Accept-Encoding": "br, gzip"}
            ) as html_resp:
                self.assertEqual(html_resp.status_code, 200)
                self.assertEqual(html_resp.headers["cache-control"], "no-cache")
                self.assertEqual(html_resp.headers["content-encoding"], "br")
                self.assertIn("text/html", html_resp.headers["content-type"])
                self.assertEqual(b"".join(html_resp.iter_raw()), html_br)

            fav = client.get("/favicon.svg", headers={"Accept-Encoding": "identity"})
            self.assertEqual(fav.status_code, 200)
            self.assertEqual(fav.headers["cache-control"], "no-cache")
            self.assertIn("Accept-Encoding", fav.headers["vary"])

            # 8. Evidence files under /bills/* and /statements/* use private, no-cache + 304, no precompression.
            for evidence_path in ("/bills/receipt.png", "/statements/Bank.xlsx"):
                with self.subTest(evidence=evidence_path):
                    first = client.get(
                        evidence_path, headers={"Accept-Encoding": "br, gzip"}
                    )
                    self.assertEqual(first.status_code, 200)
                    self.assertEqual(
                        first.headers["cache-control"], "private, no-cache"
                    )
                    self.assertNotIn("content-encoding", first.headers)
                    again = client.get(
                        evidence_path,
                        headers={"If-None-Match": first.headers["etag"]},
                    )
                    self.assertEqual(again.status_code, 304)

    def test_generation_data_immutable_caching_brotli_negotiation_and_304(self):
        from gzip import compress as gzip_compress

        generation = "a" * 32
        payload = json.dumps({"meta": {"ok": True}}).encode()
        gz_bytes = gzip_compress(payload, compresslevel=6)
        br_bytes = b"FAKE_BROTLI_DASHBOARD_JSON"

        with self.client(worker=False) as client:
            folder = client.app.state.data_refresh.folder / generation / "public/data"
            folder.mkdir(parents=True)
            (folder / "dashboard.json.gz").write_bytes(gz_bytes)
            (folder / "dashboard.json.br").write_bytes(br_bytes)
            url = f"/api/data/{generation}/dashboard.json.gz"

            # Client accepting br gets .json.br with JSON content-type, Content-Encoding: br, immutable.
            with client.stream(
                "GET", url, headers={"Accept-Encoding": "gzip, deflate, br, zstd"}
            ) as br_resp:
                self.assertEqual(br_resp.status_code, 200)
                self.assertEqual(
                    br_resp.headers["content-type"], "application/json; charset=utf-8"
                )
                self.assertEqual(br_resp.headers["content-encoding"], "br")
                self.assertEqual(
                    br_resp.headers["cache-control"],
                    "private, max-age=31536000, immutable",
                )
                self.assertIn("Accept-Encoding", br_resp.headers["vary"])
                self.assertEqual(b"".join(br_resp.iter_raw()), br_bytes)
                br_etag = br_resp.headers["etag"]

            # Matching If-None-Match returns 304.
            br_304 = client.get(
                url,
                headers={"Accept-Encoding": "br", "If-None-Match": br_etag},
            )
            self.assertEqual(br_304.status_code, 304)
            self.assertEqual(br_304.content, b"")
            self.assertEqual(
                br_304.headers["cache-control"],
                "private, max-age=31536000, immutable",
            )
            self.assertNotIn("content-encoding", br_304.headers)

            # Client sending gzip only (or br;q=0) gets raw .json.gz with NO Content-Encoding.
            for ae in ("gzip, deflate", "br;q=0, gzip"):
                with self.subTest(accept_encoding=ae):
                    gz_resp = client.get(url, headers={"Accept-Encoding": ae})
                    self.assertEqual(gz_resp.status_code, 200)
                    self.assertEqual(
                        gz_resp.headers["content-type"], "application/gzip"
                    )
                    self.assertNotIn("content-encoding", gz_resp.headers)
                    self.assertEqual(
                        gz_resp.headers["cache-control"],
                        "private, max-age=31536000, immutable",
                    )
                    self.assertIn("Accept-Encoding", gz_resp.headers["vary"])
                    self.assertEqual(decompress(gz_resp.content), payload)
                    gz_etag = gz_resp.headers["etag"]
                    self.assertNotEqual(gz_etag, br_etag)
                    gz_304 = client.get(
                        url,
                        headers={"Accept-Encoding": ae, "If-None-Match": gz_etag},
                    )
                    self.assertEqual(gz_304.status_code, 304)

            # Without sibling .json.br, even br client gets raw .json.gz cleanly.
            (folder / "dashboard.json.br").unlink()
            fallback = client.get(url, headers={"Accept-Encoding": "br, gzip"})
            self.assertEqual(fallback.status_code, 200)
            self.assertEqual(fallback.headers["content-type"], "application/gzip")
            self.assertNotIn("content-encoding", fallback.headers)
            self.assertEqual(decompress(fallback.content), payload)

    def test_dynamic_api_zstd_negotiation_and_gzip_fallback(self):
        from compression import zstd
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
                for i in range(1, 6)
            ],
        )
        # Test both pre-encoded snapshot route and middleware-compressed route.
        with self.client(worker=False) as client:
            for route in ("/api/review/details", "/api/review"):
                identity = client.get(route, headers={"Accept-Encoding": "identity"})
                self.assertEqual(identity.status_code, 200)
                self.assertGreaterEqual(len(identity.content), 1024)
                for header, expected_enc in (
                    ("gzip, deflate, br, zstd", "zstd"),
                    ("zstd", "zstd"),
                    ("zstd;q=0.9, gzip;q=0.4", "zstd"),
                    ("zstd;q=0.4, gzip;q=0.9", "gzip"),
                    ("zstd;q=0, gzip", "gzip"),
                    ("zstd;q=0, *", "gzip"),
                    ("zstd;q=0, gzip;q=0", None),
                    ("zstd;q=0, zstd;q=1", None),
                ):
                    with self.subTest(route=route, accept_encoding=header):
                        with client.stream(
                            "GET", route, headers={"Accept-Encoding": header}
                        ) as resp:
                            self.assertEqual(resp.status_code, 200)
                            self.assertEqual(
                                resp.headers.get("content-encoding"), expected_enc
                            )
                            self.assertIn("Accept-Encoding", resp.headers["vary"])
                            wire = b"".join(resp.iter_raw())
                            if expected_enc == "zstd":
                                self.assertEqual(
                                    zstd.decompress(wire), identity.content
                                )
                            elif expected_enc == "gzip":
                                self.assertEqual(decompress(wire), identity.content)
                            else:
                                self.assertEqual(wire, identity.content)

            # Small response stays uncompressed even when zstd is accepted.
            small = client.get("/api/health", headers={"Accept-Encoding": "zstd, gzip"})
            self.assertEqual(small.status_code, 200)
            self.assertLess(len(small.content), 1024)
            self.assertNotIn("content-encoding", small.headers)

    def test_receipt_thumbnails_for_draft_files_and_bills(self):
        import io
        from PIL import Image, ImageDraw

        def make_receipt_jpeg(width=1200, height=1600):
            img = Image.new("RGB", (width, height), (248, 246, 240))
            draw = ImageDraw.Draw(img)
            for y in range(40, height - 40, 28):
                tone = (y * 13) % 180
                draw.rectangle(
                    (60, y, width - 60 - (y % 240), y + 12),
                    fill=(tone, (tone + 40) % 200, (tone + 90) % 220),
                )
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=92)
            return buf.getvalue()

        def make_rgba_png(width=600, height=800):
            import random

            rng = random.Random(42)
            # Transparent border around a textured center so PNG stays realistic in size.
            img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
            center = Image.frombytes(
                "RGBA",
                (width - 120, height - 120),
                rng.randbytes((width - 120) * (height - 120) * 4),
            )
            img.paste(center, (60, 60))
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue()

        def make_tiny_png():
            buf = io.BytesIO()
            Image.new("RGB", (1, 1), "white").save(buf, format="PNG")
            return buf.getvalue()

        def make_pdf():
            buf = io.BytesIO()
            Image.new("RGB", (200, 200), "white").save(buf, format="PDF")
            return buf.getvalue()

        receipt_jpg = make_receipt_jpeg()
        rgba_png = make_rgba_png()
        tiny_png = make_tiny_png()
        sample_pdf = make_pdf()

        dash = self.application / "review-dashboard"
        dist = dash / "dist"
        dist.mkdir(parents=True, exist_ok=True)
        (self.ledger / "Bills").mkdir(exist_ok=True)
        (dist / "bills").symlink_to(self.ledger / "Bills")
        (self.ledger / "Bills/receipt.jpg").write_bytes(receipt_jpg)
        (self.ledger / "Bills/statement.pdf").write_bytes(sample_pdf)
        (self.ledger / "Bills/broken.jpg").write_bytes(b"not-a-real-jpeg-image")

        with self.client(worker=False) as client:
            draft = client.post("/api/drafts", json={"text": "Thumbnail test"}).json()
            draft_id = draft["id"]

            def upload(name, payload):
                resp = client.post(
                    f"/api/drafts/{draft_id}/files",
                    files={"files": (name, payload)},
                )
                self.assertEqual(resp.status_code, 201, resp.text)
                return resp.json()["files"][-1]["id"]

            jpg_id = upload("receipt.jpg", receipt_jpg)
            rgba_id = upload("alpha.png", rgba_png)
            tiny_id = upload("tiny.png", tiny_png)
            pdf_id = upload("statement.pdf", sample_pdf)

            # 1. Draft receipt thumbnail: WebP negotiation, caching headers, byte savings, 304 before Pillow.
            jpg_url = f"/api/drafts/{draft_id}/files/{jpg_id}"
            webp = client.get(
                f"{jpg_url}?thumb=1",
                headers={"Accept": "image/avif,image/webp,image/apng,*/*;q=0.8"},
            )
            self.assertEqual(webp.status_code, 200)
            self.assertEqual(webp.headers["content-type"], "image/webp")
            self.assertEqual(webp.headers["vary"], "Accept")
            self.assertEqual(webp.headers["cache-control"], "private, max-age=3600")
            self.assertIn("etag", webp.headers)
            self.assertLess(len(webp.content), len(receipt_jpg) // 4)
            with Image.open(io.BytesIO(webp.content)) as thumb_img:
                self.assertEqual(thumb_img.format, "WEBP")
                self.assertLessEqual(max(thumb_img.size), 320)

            with patch("app.Image.open", side_effect=AssertionError("opened Pillow")):
                webp_304 = client.get(
                    f"{jpg_url}?thumb=1",
                    headers={
                        "Accept": "image/webp",
                        "If-None-Match": webp.headers["etag"],
                    },
                )
            self.assertEqual(webp_304.status_code, 304)
            self.assertEqual(webp_304.content, b"")
            self.assertEqual(webp_304.headers["etag"], webp.headers["etag"])
            self.assertEqual(webp_304.headers["cache-control"], "private, max-age=3600")
            self.assertEqual(webp_304.headers["vary"], "Accept")

            # 2. JPEG fallback when WebP is not accepted, plus white-background alpha flattening.
            jpeg = client.get(
                f"{jpg_url}?thumb=1",
                headers={"Accept": "image/png, image/jpeg;q=0.9"},
            )
            self.assertEqual(jpeg.status_code, 200)
            self.assertEqual(jpeg.headers["content-type"], "image/jpeg")
            self.assertEqual(jpeg.headers["vary"], "Accept")
            self.assertEqual(jpeg.headers["cache-control"], "private, max-age=3600")
            self.assertNotEqual(jpeg.headers["etag"], webp.headers["etag"])
            self.assertLess(len(jpeg.content), len(receipt_jpg) // 4)
            with Image.open(io.BytesIO(jpeg.content)) as thumb_img:
                self.assertEqual(thumb_img.format, "JPEG")
                self.assertLessEqual(max(thumb_img.size), 320)

            alpha_jpeg = client.get(
                f"/api/drafts/{draft_id}/files/{rgba_id}?thumb=1",
                headers={"Accept": "image/jpeg"},
            )
            self.assertEqual(alpha_jpeg.status_code, 200)
            self.assertEqual(alpha_jpeg.headers["content-type"], "image/jpeg")
            with Image.open(io.BytesIO(alpha_jpeg.content)) as flattened:
                self.assertEqual(flattened.mode, "RGB")
                pixel = flattened.getpixel((0, 0))
                self.assertIsInstance(pixel, tuple)
                assert isinstance(pixel, tuple)
                self.assertGreaterEqual(min(pixel), 250)

            # 3. Without ?thumb=1, exact lossless original bytes and no-store remain unchanged.
            original = client.get(jpg_url, headers={"Accept": "image/webp"})
            self.assertEqual(original.status_code, 200)
            self.assertEqual(original.headers["cache-control"], "no-store")
            self.assertEqual(original.content, receipt_jpg)

            # 4. Tiny images (smaller than thumbnail) and non-image PDFs fall back cleanly to original bytes.
            tiny_resp = client.get(
                f"/api/drafts/{draft_id}/files/{tiny_id}?thumb=1",
                headers={"Accept": "image/jpeg"},
            )
            self.assertEqual(tiny_resp.status_code, 200)
            self.assertEqual(tiny_resp.headers["content-type"], "image/png")
            self.assertEqual(tiny_resp.content, tiny_png)

            tiny_webp_buf = io.BytesIO()
            Image.new("RGB", (1, 1), "white").save(
                tiny_webp_buf, format="WEBP", quality=75, method=4
            )
            tiny_webp = tiny_webp_buf.getvalue()
            tiny_webp_id = upload("tiny.webp", tiny_webp)
            tiny_webp_resp = client.get(
                f"/api/drafts/{draft_id}/files/{tiny_webp_id}?thumb=1",
                headers={"Accept": "image/webp"},
            )
            self.assertEqual(tiny_webp_resp.status_code, 200)
            self.assertEqual(tiny_webp_resp.headers["content-type"], "image/webp")
            self.assertEqual(tiny_webp_resp.headers["cache-control"], "no-store")
            self.assertEqual(tiny_webp_resp.content, tiny_webp)

            pdf_resp = client.get(
                f"/api/drafts/{draft_id}/files/{pdf_id}?thumb=1",
                headers={"Accept": "image/webp"},
            )
            self.assertEqual(pdf_resp.status_code, 200)
            self.assertEqual(pdf_resp.headers["content-type"], "application/pdf")
            self.assertEqual(pdf_resp.content, sample_pdf)

            # 5. /bills/* supports ?thumb=1 with private, no-cache + 304 and clean fallbacks.
            bill_thumb = client.get(
                "/bills/receipt.jpg?thumb=1",
                headers={"Accept": "image/webp"},
            )
            self.assertEqual(bill_thumb.status_code, 200)
            self.assertEqual(bill_thumb.headers["content-type"], "image/webp")
            self.assertEqual(bill_thumb.headers["cache-control"], "private, no-cache")
            self.assertEqual(bill_thumb.headers["vary"], "Accept")
            self.assertLess(len(bill_thumb.content), len(receipt_jpg) // 4)

            with patch("app.Image.open", side_effect=AssertionError("opened Pillow")):
                bill_304 = client.get(
                    "/bills/receipt.jpg?thumb=1",
                    headers={
                        "Accept": "image/webp",
                        "If-None-Match": bill_thumb.headers["etag"],
                    },
                )
            self.assertEqual(bill_304.status_code, 304)
            self.assertEqual(bill_304.content, b"")
            self.assertEqual(bill_304.headers["vary"], "Accept")
            self.assertEqual(bill_304.headers["cache-control"], "private, no-cache")

            bill_orig = client.get(
                "/bills/receipt.jpg", headers={"Accept": "image/webp"}
            )
            self.assertEqual(bill_orig.status_code, 200)
            self.assertEqual(bill_orig.content, receipt_jpg)

            bill_pdf = client.get(
                "/bills/statement.pdf?thumb=1", headers={"Accept": "image/webp"}
            )
            self.assertEqual(bill_pdf.status_code, 200)
            self.assertEqual(bill_pdf.headers["content-type"], "application/pdf")
            self.assertEqual(bill_pdf.content, sample_pdf)

            bill_broken = client.get(
                "/bills/broken.jpg?thumb=1", headers={"Accept": "image/webp"}
            )
            self.assertEqual(bill_broken.status_code, 200)
            self.assertEqual(bill_broken.content, b"not-a-real-jpeg-image")

    def test_equal_length_same_mtime_overwrite_invalidates_etag_and_thumbnail(self):
        import io
        from PIL import Image, ImageDraw

        def make_striped_jpeg(tint):
            img = Image.new("RGB", (800, 1000), tint)
            draw = ImageDraw.Draw(img)
            for y in range(20, 980, 24):
                shade = (y * 17) % 180
                color = (
                    (tint[0] + shade) % 256,
                    (tint[1] + shade) % 256,
                    (tint[2] + shade) % 256,
                )
                draw.rectangle((40, y, 760 - (y % 180), y + 10), fill=color)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=92)
            return buf.getvalue()

        def pad_jpeg(raw, target_len):
            assert raw.endswith(b"\xff\xd9")
            # Insert a valid JPEG COM segment (FF FE + 2-byte length + payload) before EOI.
            pad_bytes = target_len - len(raw) - 4
            assert pad_bytes >= 0
            com = b"\xff\xfe" + (pad_bytes + 2).to_bytes(2, "big") + (b"x" * pad_bytes)
            return raw[:-2] + com + b"\xff\xd9"

        raw_red = make_striped_jpeg((220, 30, 30))
        raw_blue = make_striped_jpeg((30, 30, 220))
        target_len = max(len(raw_red), len(raw_blue)) + 64
        jpg_red = pad_jpeg(raw_red, target_len)
        jpg_blue = pad_jpeg(raw_blue, target_len)
        self.assertEqual(len(jpg_red), len(jpg_blue))
        self.assertNotEqual(jpg_red, jpg_blue)

        dash = self.application / "review-dashboard"
        dist = dash / "dist"
        dist.mkdir(parents=True, exist_ok=True)
        (self.ledger / "Bills").mkdir(exist_ok=True)
        (dist / "bills").symlink_to(self.ledger / "Bills")
        receipt = self.ledger / "Bills/same-size.jpg"
        receipt.write_bytes(jpg_red)

        with self.client(worker=False) as client:
            first_static = client.get("/bills/same-size.jpg")
            self.assertEqual(first_static.status_code, 200)
            self.assertEqual(first_static.content, jpg_red)
            static_etag1 = first_static.headers["etag"]

            first_thumb = client.get(
                "/bills/same-size.jpg?thumb=1", headers={"Accept": "image/webp"}
            )
            self.assertEqual(first_thumb.status_code, 200)
            self.assertEqual(first_thumb.headers["content-type"], "image/webp")
            thumb_etag1 = first_thumb.headers["etag"]
            thumb_bytes1 = first_thumb.content

            before = receipt.stat()
            time.sleep(0.005)
            # Overwrite in place (same inode, same size) and restore exact mtime/atime.
            with receipt.open("r+b") as handle:
                handle.write(jpg_blue)
            os.utime(receipt, ns=(before.st_atime_ns, before.st_mtime_ns))
            after = receipt.stat()
            self.assertEqual(after.st_ino, before.st_ino)
            self.assertEqual(after.st_size, before.st_size)
            self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)
            self.assertNotEqual(after.st_ctime_ns, before.st_ctime_ns)

            # Static response produces a new ETag and returns 200 (not 304) with updated bytes.
            second_static = client.get(
                "/bills/same-size.jpg", headers={"If-None-Match": static_etag1}
            )
            self.assertEqual(second_static.status_code, 200)
            self.assertNotEqual(second_static.headers["etag"], static_etag1)
            self.assertEqual(second_static.content, jpg_blue)

            # Thumbnail response produces a new ETag, returns 200 (not 304), and renders fresh bytes.
            second_thumb = client.get(
                "/bills/same-size.jpg?thumb=1",
                headers={"Accept": "image/webp", "If-None-Match": thumb_etag1},
            )
            self.assertEqual(second_thumb.status_code, 200)
            self.assertEqual(second_thumb.headers["content-type"], "image/webp")
            self.assertNotEqual(second_thumb.headers["etag"], thumb_etag1)
            self.assertNotEqual(second_thumb.content, thumb_bytes1)
            with (
                Image.open(io.BytesIO(thumb_bytes1)) as img1,
                Image.open(io.BytesIO(second_thumb.content)) as img2,
            ):
                p1 = img1.convert("RGB").getpixel((5, 5))
                p2 = img2.convert("RGB").getpixel((5, 5))
                assert isinstance(p1, tuple) and isinstance(p2, tuple)
                self.assertGreater(p1[0], p1[2])
                self.assertGreater(p2[2], p2[0])

    def test_dashboard_wire_version_negotiation_for_pre_upgrade_tabs(self):
        from gzip import compress as gzip_compress

        generation = "b" * 32
        v1_payload = {
            "meta": {"wire": 1},
            "months": [{"month": "2026-10", "total": 100}],
        }
        v2_payload = {"wire": 2, "meta": {"wire": 2}}
        v1_bytes = json.dumps(v1_payload).encode()
        v2_gz_bytes = gzip_compress(json.dumps(v2_payload).encode(), compresslevel=6)
        v2_br_bytes = b"FAKE_BROTLI_V2_DASHBOARD"

        with self.client(worker=False) as client:
            gen_root = client.app.state.data_refresh.folder / generation
            (gen_root / "app/data").mkdir(parents=True)
            (gen_root / "public/data").mkdir(parents=True)
            (gen_root / "app/data/dashboard.json").write_bytes(v1_bytes)
            (gen_root / "public/data/dashboard.json.gz").write_bytes(v2_gz_bytes)
            (gen_root / "public/data/dashboard.json.br").write_bytes(v2_br_bytes)
            url = f"/api/data/{generation}/dashboard.json.gz"

            # (a) Upgraded client with X-Dashboard-Wire: 2 gets precompressed v2 .br / .gz.
            with client.stream(
                "GET",
                url,
                headers={"Accept-Encoding": "gzip, br", "X-Dashboard-Wire": "2"},
            ) as v2_br_resp:
                self.assertEqual(v2_br_resp.status_code, 200)
                self.assertEqual(v2_br_resp.headers["content-encoding"], "br")
                self.assertEqual(
                    v2_br_resp.headers["vary"], "Accept-Encoding, X-Dashboard-Wire"
                )
                self.assertEqual(b"".join(v2_br_resp.iter_raw()), v2_br_bytes)
                v2_br_etag = v2_br_resp.headers["etag"]

            v2_gz_resp = client.get(
                url, headers={"Accept-Encoding": "gzip", "X-Dashboard-Wire": "2"}
            )
            self.assertEqual(v2_gz_resp.status_code, 200)
            self.assertEqual(v2_gz_resp.headers["content-type"], "application/gzip")
            self.assertNotIn("content-encoding", v2_gz_resp.headers)
            self.assertEqual(
                v2_gz_resp.headers["vary"], "Accept-Encoding, X-Dashboard-Wire"
            )
            self.assertEqual(json.loads(decompress(v2_gz_resp.content)), v2_payload)
            v2_gz_etag = v2_gz_resp.headers["etag"]

            # (b) Pre-upgrade client without X-Dashboard-Wire: 2 gets canonical v1 JSON (with months).
            for ae in ("gzip, deflate, br, zstd", "gzip"):
                with self.subTest(accept_encoding=ae):
                    v1_resp = client.get(url, headers={"Accept-Encoding": ae})
                    self.assertEqual(v1_resp.status_code, 200)
                    self.assertEqual(
                        v1_resp.headers["content-type"], "application/gzip"
                    )
                    self.assertNotIn("content-encoding", v1_resp.headers)
                    self.assertEqual(
                        v1_resp.headers["vary"], "Accept-Encoding, X-Dashboard-Wire"
                    )
                    self.assertEqual(
                        json.loads(decompress(v1_resp.content)), v1_payload
                    )
                    v1_etag = v1_resp.headers["etag"]
                    self.assertNotIn(v1_etag, (v2_br_etag, v2_gz_etag))
                    v1_304 = client.get(
                        url, headers={"Accept-Encoding": ae, "If-None-Match": v1_etag}
                    )
                    self.assertEqual(v1_304.status_code, 304)
                    self.assertEqual(
                        v1_304.headers["vary"], "Accept-Encoding, X-Dashboard-Wire"
                    )

            # Static /data/dashboard.json.gz also negotiates wire version when canonical v1 exists.
            static_root = self.settings.dashboard_data
            assert static_root is not None
            (static_root / "app/data").mkdir(parents=True, exist_ok=True)
            (static_root / "public/data").mkdir(parents=True, exist_ok=True)
            (static_root / "app/data/dashboard.json").write_bytes(v1_bytes)
            (static_root / "public/data/dashboard.json.gz").write_bytes(v2_gz_bytes)

            static_v1 = client.get("/data/dashboard.json.gz")
            self.assertEqual(static_v1.status_code, 200)
            self.assertEqual(
                static_v1.headers["vary"], "Accept-Encoding, X-Dashboard-Wire"
            )
            self.assertEqual(json.loads(decompress(static_v1.content)), v1_payload)

            static_v2 = client.get(
                "/data/dashboard.json.gz", headers={"X-Dashboard-Wire": "2"}
            )
            self.assertEqual(static_v2.status_code, 200)
            self.assertEqual(
                static_v2.headers["vary"], "Accept-Encoding, X-Dashboard-Wire"
            )
            self.assertEqual(json.loads(decompress(static_v2.content)), v2_payload)
