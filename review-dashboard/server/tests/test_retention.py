"""Retention uses disposable repositories, real checks, and offline doubles only."""

from copy import deepcopy
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from itertools import product
import secrets
from threading import Event, Thread
from unittest.mock import patch

from support import (
    Fixture,
    ready,
    entry as store_entry,
    posting,
)
from audit import records
from drafts import Drafts
from retention_service import AdditionTimes, Retention, coverage
from replacements import entry_hash
from store import load, dump, entries


class RetentionTests(Fixture):
    def setUp(self):
        super().setUp()
        self.now = datetime.now(timezone.utc)
        self.drafts = Drafts(self.ledger, clock=lambda: self.now)
        self.service = Retention(self.settings, self.drafts, lambda: self.now)

    def add(self, description="Willow lunch", source=None):
        d = self.drafts.create(description)
        d.update(saved_at=self.now.isoformat(), state="working")
        a = ready(new=False)
        a["attachment-names"] = []
        a["entry"]["description"] = description

        result = self.save_add(self.drafts, d, a)
        self.drafts.completed(d, result)
        entry = next(e for e in entries(self.load()) if e["id"] == result["entry_id"])
        if source:
            entry["evidence"] = [source]
            (self.ledger / source).parent.mkdir(parents=True, exist_ok=True)
            (self.ledger / source).write_bytes(b"Fictional receipt\n")
            dump(self.ledger / f"data/expenses/{entry['date'][:4]}.json", [entry])
            self.checkpoint("File fictional evidence")
        return entry

    def op(self, action, **body):
        return self.service.operate(secrets.token_hex(16), dict(action=action, **body))

    def delete(self, entry):
        return self.op("delete", entry_id=entry["id"], version=entry_hash(entry))

    def test_pending_edit_status_follows_deletion_and_restore_by_id(self):
        from corrections import open_form

        e = self.add(source="Bills/2026-10-29/Willow.txt")
        draft = open_form(self.settings, self.drafts, e["id"])
        draft["hand_form"]["entry"]["description"] = "Unsaved change"
        self.drafts.put(draft)
        url = f"/api/drafts/{draft['id']}/edit-status"
        unchanged = dict(entry_id=e["id"], date=e["date"], changed=False)
        with self.client(worker=False) as client:
            self.assertEqual(client.get(url).json(), unchanged)
            deleted = self.delete(e)
            self.assertEqual(
                client.get(url).json(), dict(entry_id=e["id"], date=None, changed=True)
            )
            with self.assertRaisesRegex(ValueError, "Unknown entry"):
                open_form(self.settings, self.drafts, e["id"])
            self.op("restore", item_id=deleted["item_id"])
            self.assertEqual(client.get(url).json(), unchanged)
            self.assertEqual(
                self.drafts.get(draft["id"])["hand_form"], draft["hand_form"]
            )

    def test_delete_restore_exact_files_idempotent_and_commit_format(self):
        e = self.add(source="Bills/2026-10-29/Willow.txt")
        before = deepcopy(e)
        file = (self.ledger / e["evidence"][0]).read_bytes()
        expense_path = self.ledger / f"data/expenses/{e['date'][:4]}.json"
        expense_bytes = (self.view / expense_path.relative_to(self.ledger)).read_bytes()
        op = secrets.token_hex(16)
        body = dict(
            action="delete",
            entry_id=e["id"],
            version=entry_hash(e),
            reason="Duplicate thought\nkept trace",
        )
        with self.client(worker=False) as client:
            path = "/api/retention/operations/" + op
            status = client.get(f"/api/entries/{e['id']}/retention").json()
            self.assertTrue(status["offered"], status)
            self.assertEqual(status["files"], e["evidence"])
            stale = client.post(path, json={**body, "version": "stale"})
            self.assertEqual(stale.status_code, 409, stale.text)
            response = client.post(path, json=body)
            self.assertEqual(response.status_code, 200, response.text)
            out = response.json()
            self.assertEqual(entries(load(self.view)), [])
            self.assertTrue(client.get("/api/setup").json()["fresh"])
            self.assertFalse((self.ledger / e["evidence"][0]).exists())
            replay = client.post(path, json=body)
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertTrue(replay.json()["replayed"])
            self.assertEqual(
                client.get("/api/trash").json()["items"][0]["id"], out["item_id"]
            )
            restore = "/api/retention/operations/" + secrets.token_hex(16)
            response = client.post(
                restore, json=dict(action="restore", item_id=out["item_id"])
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(entries(load(self.view)), [before])
            self.assertFalse(client.get("/api/setup").json()["fresh"])
            self.assertEqual((self.ledger / e["evidence"][0]).read_bytes(), file)
            self.assertEqual(
                (self.view / expense_path.relative_to(self.ledger)).read_bytes(),
                expense_bytes,
            )
            self.assertIn("Files restored: " + e["evidence"][0], self.last_change())
            self.assertTrue(self.ledger_clean())
            self.assertEqual(
                [
                    r["retention_action"]
                    for r in records(self.view)
                    if r["kind"] == "retention"
                ],
                ["deleted", "restored"],
            )

    def test_delete_window_and_balance_status(self):
        e = self.add()
        self.assertTrue(self.service.committed_status(e["id"])["offered"])
        self.now += timedelta(days=8)
        self.assertIn("window", self.service.committed_status(e["id"])["reason"])
        preview = self.service.committed_preview(
            dict(delete_days=30, trash_days=7, saved_hours=24)
        )
        self.assertIn(e["id"], [row["id"] for row in preview["deletable_again"]])

        # An intervening balance must still block a Delete inside the original window.
        self.now -= timedelta(days=8)
        docs = self.load()
        docs[self.ledger / "data/accounts.json"]["accounts"][
            e["postings"][1]["account"]
        ]["kind"] = "bank"
        dump(
            self.ledger / "data/accounts.json", docs[self.ledger / "data/accounts.json"]
        )
        rows = docs[self.ledger / "data/expenses/2026.json"]
        assertion = store_entry(
            "e" * 16,
            "2026-10-31",
            "Confirmed monthly balance",
            [
                posting(
                    e["postings"][1]["account"],
                    "0.00",
                    e["postings"][1]["commodity"],
                    **{
                        "assert": dict(
                            amount=e["postings"][1]["amount"],
                            commodity=e["postings"][1]["commodity"],
                        )
                    },
                )
            ],
        )
        rows.append(assertion)
        dump(self.ledger / "data/expenses/2026.json", rows)
        self.checkpoint("Confirm fictional bank balance")
        self.assertIn("confirmed", self.service.committed_status(e["id"])["reason"])
        with self.assertRaisesRegex(ValueError, "confirmed"):
            self.delete(e)

    def test_history_first_commit_unknown_later_commit_fallback_and_audit(self):
        history = AdditionTimes()
        history.initial.add("a" * 16)
        history.times.update({key * 16: self.now.isoformat() for key in "cd"})
        self.assertEqual(history.get("d" * 16, []), self.now.isoformat())
        self.assertIsNone(history.get("b" * 16, []))
        self.assertIsNone(
            history.get(
                "a" * 16,
                [
                    dict(
                        kind="draft",
                        outcome="added",
                        entry_id="a" * 16,
                        time=self.now.isoformat(),
                    )
                ],
            )
        )
        stamp = (self.now - timedelta(days=2)).isoformat()
        self.assertEqual(
            history.get(
                "c" * 16,
                [
                    dict(
                        kind="draft",
                        outcome="added",
                        entry_id="c" * 16,
                        time=stamp,
                    )
                ],
            ),
            stamp,
        )

    def test_restore_edit_and_fix_preserves_the_exact_proposal_even_after_entry_change(
        self,
    ):
        from corrections import open_form

        e = self.add()
        for fix in (False, True):
            with self.subTest(fix=fix):
                draft = open_form(self.settings, self.drafts, e["id"])
                draft["hand_form"]["entry"]["description"] = "Kept owner edits"
                draft["correction"]["reason"] = "Kept reason"
                if fix:
                    draft["ledger_fix"] = dict(
                        state="ready", title="Fictional check", summary="Kept fix"
                    )
                self.drafts.put(draft)
                self.op("queue-discard", item_id=draft["id"])
                if self.format3_files is not None:
                    self.freeze(0o644)
                view = self.view
                docs = load(view)
                next(row for row in entries(docs) if row["id"] == e["id"])[
                    "description"
                ] = "Changed since discard " + str(fix)
                dump(
                    self.ledger / "data/expenses/2026.json",
                    docs[view / "data/expenses/2026.json"],
                )
                self.checkpoint("Fictional intervening edit")
                self.op("queue-restore", item_id=draft["id"])
                restored = self.drafts.get(draft["id"])
                self.assertEqual(restored["state"], "question")
                self.assertEqual(restored["correction"], draft["correction"])
                self.assertEqual(restored["hand_form"], draft["hand_form"])
                self.assertEqual(restored.get("ledger_fix"), draft.get("ledger_fix"))
                if fix:
                    from ledger_check import LedgerCheck

                    check = LedgerCheck(self.settings, hledger=False)
                    check.drafts = self.drafts
                    check.resolve_fixes()
                    resolved = self.drafts.get(draft["id"])
                    self.assertEqual(resolved["ledger_fix"]["state"], "resolved")
                    self.assertEqual(resolved["correction"], draft["correction"])
                    self.assertEqual(resolved["hand_form"], draft["hand_form"])
                self.assertNotIn("claim", restored)
                with self.client(worker=False) as client:
                    status = client.get("/api/drafts/" + draft["id"] + "/edit-status")
                    self.assertEqual(status.status_code, 200, status.text)
                    self.assertTrue(status.json()["changed"])

    def test_a_fix_discarded_while_queued_restores_with_retry_available(self):
        from corrections import open_form

        e = self.add()
        draft = open_form(self.settings, self.drafts, e["id"])
        draft.update(
            state="queued",
            ledger_fix=dict(state="queued", title="Fictional check", summary="Waiting"),
        )
        self.drafts.put(draft)
        self.op("queue-discard", item_id=draft["id"])
        self.op("queue-restore", item_id=draft["id"])
        restored = self.drafts.get(draft["id"])
        self.assertEqual(restored["state"], "failed")
        self.assertEqual(restored["ledger_fix"]["state"], "failed")
        self.assertIn("Retry", restored["ledger_fix"]["message"])

    def test_a_timed_out_fix_restores_failed_with_retry_and_no_stale_save_marker(self):
        from corrections import open_form

        e = self.add()
        draft = open_form(self.settings, self.drafts, e["id"])
        draft.update(
            state="failed",
            ledger_fix=dict(
                state="failed",
                title="Fictional fix",
                summary="Timed out",
                message="Fictional timeout details",
            ),
        )
        self.drafts.put(draft)
        self.op("queue-discard", item_id=draft["id"])
        old = self.drafts.get(draft["id"], include_discarded=True)
        old["correction_save"] = secrets.token_hex(16)
        self.drafts.put(old)
        self.op("queue-restore", item_id=draft["id"])
        restored = self.drafts.get(draft["id"])
        self.assertEqual(restored["state"], "failed")
        self.assertNotIn("correction_save", restored)
        self.assertEqual(restored["ledger_fix"]["message"], "Fictional timeout details")
        with self.client(worker=False) as client:
            retry = client.post("/api/drafts/" + draft["id"] + "/retry")
            self.assertEqual(retry.status_code, 200, retry.text)

    def test_queue_discard_get_race_restore_saved_and_expiry(self):
        with self.client(worker=False) as client:
            identity = self.create(client, upload=False)
            response = client.delete("/api/drafts/" + identity)
            self.assertEqual(response.status_code, 204, response.text)
            # An already-scheduled result read gets a tombstone, never a 404.
            late = client.get("/api/drafts/" + identity)
            self.assertEqual(late.status_code, 200)
            self.assertTrue(late.json()["trashed_at"])
            self.assertEqual(client.get("/api/drafts").json(), [])
            self.assertEqual(
                client.patch(
                    "/api/drafts/" + identity, json=dict(text="late autosave")
                ).status_code,
                404,
            )
            restored = client.post("/api/drafts/" + identity + "/restore")
            self.assertEqual(restored.status_code, 200, restored.text)
            self.assertEqual(restored.json()["state"], "editing")
        d = self.drafts.get(identity)
        d["updated_at"] = (self.now - timedelta(days=2)).isoformat()
        self.drafts.put(d)
        self.service.sweep(force=True)
        with self.client(worker=False) as client:
            self.assertTrue(client.get("/api/trash").json()["items"])
        self.now += timedelta(days=8)
        self.service.sweep(force=True)
        with self.client(worker=False) as client:
            self.assertEqual(client.get("/api/trash").json()["items"], [])
        self.assertTrue(self.ledger_clean())

    def test_queued_discard_never_runs_agent(self):
        with self.client(worker=False) as client:
            queued = self.create(client, upload=False)
            self.save(client, queued)
            worker = client.app.state.worker
            with (
                patch.object(worker.pause, "blocked", return_value=True),
                patch("agent.run", side_effect=AssertionError("Discard ran the agent")),
            ):
                worker.start()
                try:
                    response = client.delete("/api/drafts/" + queued)
                    self.assertEqual(response.status_code, 204, response.text)
                    self.assertTrue(
                        client.get("/api/drafts/" + queued).json()["trashed_at"]
                    )
                finally:
                    worker.close()

    def test_shared_file_survives_two_deletions_and_one_permanent_removal(self):
        e = self.add(source="Bills/2026-10-29/shared.txt")
        other = deepcopy(e)
        other["id"] = "c" * 16
        dump(self.ledger / "data/expenses/2026.json", [e, other])
        self.checkpoint("Share fictional evidence")
        first = self.delete(e)
        self.assertEqual(
            self.service.committed_listing()["items"][0]["files"], e["evidence"]
        )
        second = self.delete(other)
        self.assertTrue((self.ledger / e["evidence"][0]).is_file())
        self.op("remove", items=[first["item_id"]])
        self.assertTrue((self.ledger / e["evidence"][0]).is_file())
        self.op("restore", item_id=second["item_id"])
        self.assertEqual(entries(self.load()), [other])
        self.assertTrue(self.ledger_clean())

    def test_time_limits_route_saves_replays_and_leaves_other_work_alone_in_both_formats(
        self,
    ):
        values = dict(delete_days=30, trash_days=30, saved_hours=168)
        body = dict(
            action="settings",
            limits=values,
            reason="Fictional review",
            client_time="2026-11-07T10:00:00+05:30",
            client_zone="Asia/Kolkata",
        )
        self.now -= timedelta(days=2)
        saved = self.drafts.create(
            "Fictional saved words"
        )  # Two days old: shorter saved limits would move it.
        with self.client(worker=False) as client:
            path = "/api/retention/operations/" + secrets.token_hex(16)
            response = client.post(path, json=body)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["limits"], values)
            self.assertTrue(client.post(path, json=body).json()["replayed"])
            self.assertEqual(
                client.post(
                    path, json={**body, "reason": "Another reason"}
                ).status_code,
                409,
            )
            self.assertEqual(client.get("/api/settings/retention").json(), values)
            self.assertIn("Change time limits via dashboard", self.last_change())
            head = self.head()
            shorter = dict(body, limits=dict(values, saved_hours=12))
            response = client.post(
                "/api/retention/operations/" + secrets.token_hex(16), json=shorter
            )
            self.assertEqual(response.status_code, 409)
            self.assertIn("Confirm", response.json()["detail"])
            response = client.post(
                "/api/retention/operations/" + secrets.token_hex(16),
                json=dict(action="unsupported", item_id=saved["id"]),
            )
            self.assertEqual(
                response.json()["detail"],
                "Choose a known retention operation.",
            )
            self.assertEqual(
                client.post(path, json=dict(body, action=["settings"])).status_code,
                409,
            )
            self.assertEqual(self.head(), head)
            current = client.app.state.drafts.get(saved["id"])
            self.assertEqual(
                (
                    current["state"],
                    current.get("trashed_at"),
                    current.get("discard_requested"),
                ),
                ("editing", None, None),
            )

    def test_delete_preview_matches_individual_coverage_with_one_sort(self):
        day = "2026-10-15"
        bank = posting("bank", "-1")
        credit = posting("bank", "1")
        card = posting("card", "-1")
        cash = posting("cash", "-1")
        wallet = posting("wallet", "-1")
        other = posting("other", "-1")

        def payment(name, *postings, date=day, **fields):
            return store_entry(name, date, name, list(postings), **fields)

        candidates = [
            payment("after", bank, date="2026-10-16"),
            payment("direct", cash, statement={"end": day}),
            payment("member", cash),
            payment("assertion", cash),
            payment("shared", cash),
            payment("equal", bank),
            payment("two payers", other, bank),
            payment("refund", credit, posting("card", "1")),
            payment("negative category", posting("expense", "-1"), credit),
            payment("cash paid", cash, credit),
            payment("wallet paid", credit, wallet),
            payment("card paid", card, credit),
            payment("other bank", other, credit),
            payment("before", bank, date="2026-10-14"),
        ]
        statements = [
            {"assertion-id": "assertion", "members": [{"entry-id": "shared"}]},
            {"members": [{"entry-id": "member"}, {"entry-id": "shared"}, {}]},
        ]
        balance = {"assert": {"amount": "5", "commodity": "INR"}}
        rows = [
            *candidates,
            payment("latest", posting("bank", "0", **balance)),
            payment("older", posting("bank", "0", **balance), date="2026-10-01"),
            payment("card balance", posting("card", "0", **balance)),
        ]
        docs = {
            self.ledger / "data/expenses/2026.json": rows,
            self.ledger / "data/card-statements.json": statements,
            self.ledger / "data/accounts.json": {
                "accounts": {
                    name: {"kind": kind}
                    for name, kind in [
                        ("bank", "bank"),
                        ("other", "bank"),
                        ("cash", "cash"),
                        ("wallet", "wallet"),
                        ("card", "card"),
                    ]
                }
            },
        }
        added = (self.now - timedelta(days=10)).isoformat()
        self.service.history.times = {e["id"]: added for e in candidates}
        before = dict(delete_days=7, trash_days=7, saved_hours=24)

        def preview():
            with patch("retention_service.entries", wraps=entries) as sorted_rows:
                result = self.service.preview(
                    dict(before, delete_days=30),
                    documents=docs,
                    lines=[],
                    before=before,
                )
            sorted_rows.assert_called_once_with(docs)
            expected = [
                dict(id=e["id"], description=e["description"])
                for e in entries(docs)
                if e in candidates and not coverage(docs, self.ledger, e)
            ]
            self.assertEqual(result["deletable_again"], expected)
            return [e["id"] for e in expected]

        self.assertEqual(
            preview(), ["cash paid", "wallet paid", "card paid", "other bank", "after"]
        )
        # A second preview sees changed claims and balances, even for the same IDs.
        statements.clear()
        rows[:] = candidates
        self.assertEqual(len(preview()), len(candidates) - 1)

    def test_delete_preview_matches_coverage_across_payment_pairs_and_dates(self):
        accounts = {
            "first": {"kind": "bank"},
            "second": {"kind": "bank"},
            "card": {"kind": "card"},
            "cash": {"kind": "cash"},
            "wallet": {"kind": "wallet"},
            "category": {},
        }
        days = ["2025-12-30", "2025-12-31", "2026-01-01", "2026-01-02"]
        amounts = [("-1", "1"), ("0", "-0.00"), ("1", "1"), ("-1", "-0.01")]
        members = []
        statements = [{"members": members}]
        by_year = {"2025": [], "2026": []}
        history = AdditionTimes()
        added = (self.now - timedelta(days=10)).isoformat()
        for i, (day, a, b, (x, y)) in enumerate(
            product(days, accounts, accounts, amounts)
        ):
            identity = f"{i:016x}"
            row = store_entry(
                identity, day, f"{a} and {b}", [posting(a, x), posting(b, y)]
            )
            if i % 13 == 0:
                row["statement"] = {"end": day}
            if i % 17 == 0:
                members.append({"entry-id": identity})
            if i % 19 == 0:
                statements.append({"assertion-id": identity})
            by_year[day[:4]].append(row)
            history.times[identity] = added

        # Ineligible assertions cover different dates on each bank. A later card
        # assertion must not extend either bank's coverage or lock card payments.
        for account, day in zip(("first", "second", "card"), days[1:], strict=True):
            balance = posting(
                account, "0", **{"assert": {"amount": "1", "commodity": "INR"}}
            )
            by_year[day[:4]].append(store_entry(account, day, "Balance", [balance]))
        docs = {
            self.ledger / "data/accounts.json": {"accounts": accounts},
            self.ledger / "data/card-statements.json": statements,
            self.ledger / "data/expenses/2025.json": by_year["2025"],
            self.ledger / "data/expenses/2026.json": by_year["2026"],
        }
        before = dict(delete_days=7, trash_days=7, saved_hours=24)
        result = self.service.preview(
            dict(before, delete_days=30),
            documents=docs,
            lines=[],
            before=before,
            history=history,
        )
        expected = [
            row["id"]
            for row in entries(docs)
            if row["id"] in history.times and not coverage(docs, self.ledger, row)
        ]
        self.assertEqual([row["id"] for row in result["deletable_again"]], expected)

    def test_settings_preview_immediate_effects_and_permanent_removal(self):
        e = self.add()
        out = self.delete(e)
        self.now += timedelta(days=2)
        values = dict(delete_days=14, trash_days=1, saved_hours=12)
        preview = self.service.committed_preview(values)
        self.assertEqual(preview["remove_now"][0]["id"], out["item_id"])
        with self.assertRaisesRegex(ValueError, "Confirm"):
            self.op("settings", limits=values)
        self.assertEqual(
            self.service.committed_listing()["items"][0]["id"], out["item_id"]
        )
        saved = self.drafts.create("Fictional saved words")
        self.now += timedelta(hours=13)
        with self.assertRaisesRegex(ValueError, "Confirm"):
            self.op(
                "settings",
                limits=values,
                confirmation_token=preview["confirmation_token"],
            )
        preview = self.service.committed_preview(values)
        self.assertEqual(
            [item["id"] for item in preview["move_to_trash"]], [saved["id"]]
        )
        self.op(
            "settings", limits=values, confirmation_token=preview["confirmation_token"]
        )
        self.assertEqual(
            [item["id"] for item in self.service.committed_listing()["items"]],
            [saved["id"]],
        )
        self.assertEqual(read_manifest(self.view)["retention"], values)
        self.assertTrue(self.ledger_clean())

    @contextmanager
    def hold_sweep_lock(self, service, *, delay=None, after_scan=False):
        from ledger_lock import ledger_lock

        sweeping, held, release = Event(), Event(), Event()
        sweep = service.sweep

        def writer():
            if sweeping.wait(10) and not release.is_set():
                with ledger_lock(self.ledger):
                    held.set()
                    release.wait(delay)

        def acquire_writer():
            sweeping.set()
            self.assertTrue(held.wait(5), "The other writer did not acquire the lock")

        def sweep_under_contention(*args, **kwargs):
            if after_scan:
                expired_saved = service.expired_saved

                def hold_after_scan(*args, **kwargs):
                    selected = expired_saved(*args, **kwargs)
                    acquire_writer()
                    return selected

                with patch.object(
                    service, "expired_saved", side_effect=hold_after_scan
                ):
                    return sweep(*args, **kwargs)
            acquire_writer()
            return sweep(*args, **kwargs)

        thread = Thread(target=writer)
        thread.start()
        try:
            with patch.object(service, "sweep", side_effect=sweep_under_contention):
                yield
        finally:
            release.set()
            sweeping.set()
            thread.join(10)
            self.assertFalse(thread.is_alive())

    def confirmed_limits(self, client):
        values = dict(delete_days=7, trash_days=1, saved_hours=12)
        preview = client.post("/api/settings/retention-preview", json=values)
        self.assertEqual(preview.status_code, 200, preview.text)
        return (
            "/api/retention/operations/" + secrets.token_hex(16),
            dict(
                action="settings",
                limits=values,
                confirmation_token=preview.json()["confirmation_token"],
            ),
        )

    def test_confirmed_time_limits_wait_for_queue_and_trash_cleanup(self):
        removed = self.delete(self.add())["item_id"]
        self.now += timedelta(hours=30)
        draft = self.drafts.create("Fictional saved words")
        self.now += timedelta(hours=18)
        with self.client(worker=False) as client:
            service = client.app.state.retention
            service.clock = lambda: self.now
            path, body = self.confirmed_limits(client)
            self.assertIsNotNone(body["confirmation_token"])
            with self.hold_sweep_lock(service, delay=0.25):
                response = client.post(path, json=body)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["limits"], body["limits"])
            current = service.drafts.get(draft["id"], include_discarded=True)
            self.assertEqual(
                (
                    bool(current.get("trashed_at")),
                    [i["id"] for i in client.get("/api/trash").json()["items"]],
                ),
                (True, [draft["id"]]),
                f"Trash still has the expired item {removed}",
            )

    def test_confirmed_time_limits_cleanup_timeout_can_retry(self):
        self.now -= timedelta(hours=18)
        draft = self.drafts.create("Fictional saved words")
        with self.client(worker=False) as client:
            service = client.app.state.retention
            path, body = self.confirmed_limits(client)
            for after_scan in (False, True):
                with (
                    self.subTest(after_scan=after_scan),
                    self.hold_sweep_lock(service, after_scan=after_scan),
                ):
                    response = client.post(path, json=body)
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(response.json()["limits"], body["limits"])
                    self.assertFalse(service.drafts.get(draft["id"]).get("trashed_at"))
            self.assertEqual(read_manifest(self.view)["retention"], body["limits"])
            response = client.post(path, json=body)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["replayed"])
            self.assertTrue(
                service.drafts.get(draft["id"], include_discarded=True)["trashed_at"]
            )
            self.assertEqual(
                sum(
                    r.get("retention_action") == "settings-changed"
                    for r in records(self.view)
                ),
                1,
            )

    def test_expiry_sweep_keeps_a_draft_edited_after_the_scan(self):
        draft = self.drafts.create("Fictional saved words")
        self.now += timedelta(hours=25)
        operate = self.service.operate

        def edit_before_discard(op_id, body, **kwargs):
            if body["action"] == "queue-discard":
                current = self.drafts.get(draft["id"])
                current["text"] = "Fictional revised words"
                self.drafts.put(current)
            return operate(op_id, body, **kwargs)

        with patch.object(self.service, "operate", side_effect=edit_before_discard):
            self.service.sweep(force=True)
        current = self.drafts.get(draft["id"], include_discarded=True)
        self.assertEqual(
            (current["text"], current.get("trashed_at")),
            ("Fictional revised words", None),
        )

    def test_expiry_sweep_skips_a_trash_item_restored_after_the_scan(self):
        entry = self.add()
        removed = self.delete(entry)["item_id"]
        self.now += timedelta(days=8)
        operate = self.service.operate

        def restore_before_remove(op_id, body, **kwargs):
            if body["action"] == "remove":
                operate(secrets.token_hex(16), dict(action="restore", item_id=removed))
            return operate(op_id, body, **kwargs)

        with patch.object(self.service, "operate", side_effect=restore_before_remove):
            self.service.sweep(force=True)
        self.assertEqual([e["id"] for e in entries(self.load())], [entry["id"]])
        self.assertFalse(
            any(
                r.get("retention_action") == "removed-for-good"
                for r in records(self.view)
            )
        )

    def test_time_limits_replay_keeps_a_restored_draft_after_it_expires_again(self):
        draft = self.drafts.create("Fictional saved words")
        self.now += timedelta(hours=18)
        values = dict(delete_days=7, trash_days=7, saved_hours=12)
        preview = self.service.committed_preview(values)
        op_id = secrets.token_hex(16)
        body = dict(
            action="settings",
            limits=values,
            confirmation_token=preview["confirmation_token"],
        )
        self.service.operate(op_id, body)
        self.assertTrue(
            self.drafts.get(draft["id"], include_discarded=True)["trashed_at"]
        )
        self.op("queue-restore", item_id=draft["id"])
        self.now += timedelta(hours=13)

        before = records(self.view)
        result = self.service.operate(op_id, body)
        self.assertTrue(result["replayed"])
        self.assertIsNone(
            self.drafts.get(draft["id"], include_discarded=True).get("trashed_at")
        )
        self.assertEqual(records(self.view), before)

    def test_eligibility_refreshes_history_before_using_its_cached_times(self):
        entry = self.add()
        outside = deepcopy(entry)
        outside["id"] = "b" * 16
        docs = self.load()
        path = self.ledger / f"data/expenses/{entry['date'][:4]}.json"
        dump(path, [*docs[path], outside])
        self.checkpoint("Outside addition for eligibility cache")
        self.assertIsNone(self.service.history.get(outside["id"], []))
        self.assertIsNotNone(self.service.committed_status(outside["id"])["added_at"])

    def test_saved_statement_restore_uses_shared_preview_and_expiry_limits(self):
        import io
        from pypdf import PdfWriter
        from statements import Statements

        sessions = Statements(self.settings)
        self.service.statements = sessions
        data = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.write(data)
        with patch("statements.now", side_effect=lambda: self.now.isoformat()):
            s = sessions.create(data.getvalue(), "Willow saved statement.pdf")
            s.update(state="saved", cancelled=True)
            sessions.put(s)
            self.op("queue-discard", item_id=s["id"])
            self.op("queue-restore", item_id=s["id"])
            self.assertEqual(sessions.get(s["id"])["state"], "saved")
            self.now += timedelta(hours=12)
            values = dict(delete_days=7, trash_days=1, saved_hours=12)
            preview = self.service.committed_preview(values)
            (item,) = preview["move_to_trash"]
            self.assertEqual(item["id"], s["id"])
            self.assertEqual(item["description"], s["original_name"])
            self.assertRegex(item["version"], r"^[0-9a-f]{64}$")
            self.op(
                "settings",
                limits=values,
                confirmation_token=preview["confirmation_token"],
            )
            self.assertTrue(sessions.get(s["id"], include_discarded=True)["trashed_at"])
            self.now += timedelta(days=1)
            self.service.sweep(force=True)
            self.assertEqual(self.service.committed_listing()["items"], [])
            self.assertFalse(sessions.folder(s["id"]).exists())
        self.assertTrue(self.ledger_clean())

    def test_restored_queue_words_can_be_saved_without_old_payment_authority(self):
        d = self.drafts.create("Willow restored words")
        d.update(
            state="failed",
            finished_by=dict(actor="user", reason="correction"),
            account_consent={},
            usual_request={"old": True},
        )
        self.drafts.put(d)
        self.op("queue-discard", item_id=d["id"])
        self.op("queue-restore", item_id=d["id"])
        restored = self.drafts.get(d["id"])
        self.assertEqual(restored["state"], "editing")
        for key in (
            "finished_by",
            "account_consent",
            "usual_payment",
            "usual_request",
            "refusal",
            "correction",
        ):
            self.assertNotIn(key, restored)
        restored.update(state="working", saved_at=self.now.isoformat())
        self.drafts.put(restored)

        answer = ready(new=False)
        answer["attachment-names"] = []
        result = self.save_add(self.drafts, restored, answer)
        self.assertTrue(result["entry_id"])
        self.assertTrue(self.ledger_clean())

    def test_delete_queued_behind_edit_refuses_the_seen_version(self):
        from concurrent.futures import ThreadPoolExecutor
        from ledger_writer import Session

        entry = self.add()
        editing, deletion_queued, release = Event(), Event(), Event()
        plan = Session.plan

        def hold_edit(session, family, *args, **kwargs):
            apply = plan(session, family, *args, **kwargs)
            if family != "add_edit":
                return apply

            def wait_then_apply():
                editing.set()
                self.assertTrue(release.wait(30))
                return apply()

            return wait_then_apply

        class Calls(list):
            def append(self, job):
                super().append(job)
                if job["kind"] == "retention-delete":
                    deletion_queued.set()

        with self.client() as client, ThreadPoolExecutor(max_workers=2) as pool:
            url = "/api/entries/" + entry["id"]
            version = client.get(url + "/retention").json()["version"]
            opened = client.post(url + "/correction-form").json()
            proposal = opened["hand_form"]
            proposal["entry"]["description"] = "Fictional checked description"
            client.app.state.worker.calls = Calls()
            with patch.object(Session, "plan", hold_edit):
                save = pool.submit(
                    client.post,
                    url + "/corrections/" + secrets.token_hex(16),
                    json=dict(
                        version=opened["correction"]["version"],
                        proposal=proposal,
                        sources=[],
                        approved_accounts=[],
                    ),
                )
                try:
                    self.assertTrue(editing.wait(30))
                    delete = pool.submit(
                        client.post,
                        "/api/retention/operations/" + secrets.token_hex(16),
                        json=dict(
                            action="delete", entry_id=entry["id"], version=version
                        ),
                    )
                    self.assertTrue(deletion_queued.wait(30))
                finally:
                    release.set()
                edited = save.result(30)
                self.assertEqual(edited.status_code, 200, edited.text)
                refused = delete.result(30)
                self.assertEqual(refused.status_code, 409, refused.text)
                self.assertIn("changed", refused.json()["detail"].lower())
            self.assertEqual(client.get("/api/trash").json()["items"], [])
            self.assertIn("Fictional checked description", self.last_change())

    def test_delete_and_restore_queue_behind_an_inflight_checked_save(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor

        entry = self.add()
        with self.client() as client, ThreadPoolExecutor(max_workers=2) as pool:
            worker = client.app.state.worker
            for action in ("delete", "restore"):
                entered = threading.Event()
                release = threading.Event()
                queued = threading.Event()

                class Calls(list):
                    def append(self, job):
                        super().append(job)
                        queued.set()

                worker.calls = Calls()

                def save():
                    entered.set()
                    self.assertTrue(release.wait(30))
                    d = self.drafts.create("Willow concurrent payment")
                    d.update(state="working", saved_at=self.now.isoformat())
                    self.drafts.put(d)
                    answer = ready(new=False)
                    answer["attachment-names"] = []
                    result = self.save_add(self.drafts, d, answer)
                    self.drafts.completed(d, result)
                    return result

                saving = pool.submit(worker.call, save)
                try:
                    self.assertTrue(entered.wait(30))
                    queued.clear()
                    body = (
                        dict(
                            action=action,
                            entry_id=entry["id"],
                            version=entry_hash(entry),
                        )
                        if action == "delete"
                        else dict(action=action, item_id=removed)
                    )
                    acting = pool.submit(
                        client.post,
                        "/api/retention/operations/" + secrets.token_hex(16),
                        json=body,
                    )
                    self.assertTrue(queued.wait(30))
                    self.assertFalse(
                        acting.done(),
                        "The action must wait for the earlier checked save",
                    )
                    self.assertEqual(
                        any(e["id"] == entry["id"] for e in entries(self.load())),
                        action == "delete",
                    )
                finally:
                    release.set()
                saved = saving.result(30)
                response = acting.result(30)
                self.assertEqual(response.status_code, 200, response.text)
                if action == "delete":
                    removed = response.json()["item_id"]
                self.assertTrue(
                    any(e["id"] == saved["entry_id"] for e in entries(self.load()))
                )
                self.assertEqual(
                    any(e["id"] == entry["id"] for e in entries(self.load())),
                    action == "restore",
                )
        self.assertTrue(self.ledger_clean())

    def test_shared_files_stay_and_restore_refused_has_audit_commit(self):
        e = self.add(source="Bills/2026-10-29/shared.txt")
        other = deepcopy(e)
        other["id"] = "c" * 16
        other["description"] = "Another fictional meal"
        dump(self.ledger / "data/expenses/2026.json", [e, other])
        self.checkpoint("Share fictional evidence")
        out = self.delete(e)
        self.assertTrue((self.ledger / e["evidence"][0]).exists())
        metadata = self.load()[self.ledger / "data/accounts.json"]
        metadata["accounts"][e["postings"][1]["account"]]["kind"] = "bank"
        dump(self.ledger / "data/accounts.json", metadata)
        assertion = store_entry(
            "b" * 16,
            "2026-10-31",
            "Monthly confirmed balance",
            [
                posting(
                    e["postings"][1]["account"],
                    "0.00",
                    e["postings"][1]["commodity"],
                    **{
                        "assert": dict(
                            amount=other["postings"][1]["amount"],
                            commodity=e["postings"][1]["commodity"],
                        )
                    },
                )
            ],
        )
        dump(self.ledger / "data/expenses/2026.json", [other, assertion])
        self.checkpoint("Confirm remaining balance")
        with self.client(worker=False) as client:
            response = client.post(
                "/api/retention/operations/" + secrets.token_hex(16),
                json=dict(action="restore", item_id=out["item_id"]),
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()["refused"])
            self.assertEqual(
                records(self.view)[-1]["retention_action"], "restore-refused"
            )
            self.assertTrue(self.ledger_clean())

    def test_delete_replays_after_a_lost_answer(self):
        e = self.add()
        # The save lands, then the process is lost before anything follows it.
        op_id = secrets.token_hex(16)
        body = dict(action="delete", entry_id=e["id"], version=entry_hash(e))

        def lost(settings):
            def stop(result, revision):
                raise SystemExit("restart boundary")

            return stop

        with (
            patch("format3_server.after_commit", lost),
            self.assertRaisesRegex(SystemExit, "restart boundary"),
        ):
            self.service.operate(op_id, body)
        head = self.head()
        replacement = Retention(self.settings, self.drafts, lambda: self.now)
        replacement.sweep(force=True)
        self.assertTrue(replacement.operate(op_id, body)["replayed"])
        self.assertEqual(self.head(), head)
        self.assertEqual(len(replacement.committed_listing()["items"]), 1)
        self.assertTrue(self.ledger_clean())


from ledger_manifest import read_manifest


class RetentionPaymentTests(Fixture):
    from test_varying import VaryingTests as _varying

    seed = _varying.seed
    usual = _varying.usual
    rule = _varying.rule

    def test_varying_recompute_delete_restore_and_paid_bill(self):
        for bill in (False, True):
            with self.subTest(bill=bill):
                self.fresh_ledger()
                r = self.seed(bill=bill)
                if bill:
                    source = "Bills/2026-11-01/Willow-bill.txt"
                    (self.ledger / source).parent.mkdir(parents=True, exist_ok=True)
                    (self.ledger / source).write_text("Fictional unpaid bill")
                    r["bill"]["evidence"] = [source]
                    dump(self.ledger / "data/forecast.json", [r])
                    self.checkpoint("File fictional bill evidence")
                drafts, d, result = self.usual(
                    **({} if bill else dict(amount="120.00"))
                )
                after = deepcopy(self.rule())
                service = Retention(self.settings, drafts)
                entry = next(
                    e for e in entries(self.load()) if e["id"] == result["entry_id"]
                )
                if bill:
                    status = service.committed_status(entry["id"])
                    self.assertNotIn(source, status["files"])
                    self.assertIn(source, [f["path"] for f in status["kept"]])
                removed = service.operate(
                    secrets.token_hex(16),
                    dict(
                        action="delete", entry_id=entry["id"], version=entry_hash(entry)
                    ),
                )
                self.assertEqual(self.rule()["postings"][0]["amount"], "110.00")
                self.assertEqual(self.rule()["date"], entry["rule"]["occurrence"])
                if bill:
                    self.assertEqual(self.rule()["bill"], r["bill"])
                    self.assertTrue((self.ledger / source).is_file())
                service.operate(
                    secrets.token_hex(16),
                    dict(action="restore", item_id=removed["item_id"]),
                )
                self.assertEqual(self.rule(), after)
                self.assertEqual(
                    next(e for e in entries(self.load()) if e["id"] == entry["id"]),
                    entry,
                )


class ReceiptFactTests(__import__("unittest").TestCase):
    def test_unparseable_facts_become_unknown_without_losing_reading(self):
        from receipts import validate_reading

        for raw, expected in [
            ("2026-10-29", "2026-10-29"),
            ("29/10/2026", "2026-10-29"),
            ("10-29-2026", "2026-10-29"),
            ("04/05/2026", None),
            ("29 October 2026", None),
            ("garbage", None),
            ("2026-02-30", None),
        ]:
            with self.subTest(raw=raw):
                answer = dict(
                    date=raw,
                    amount="not money",
                    payment_datetime="no time",
                    notes=["Keep this detail"],
                )
                validate_reading(answer)
                self.assertEqual(answer["date"], expected)
                self.assertIsNone(answer["amount"])
                self.assertIsNone(answer["payment_datetime"])
                self.assertIn("Keep this detail", answer["notes"])
                if expected is None:
                    self.assertIn(
                        "Receipt date not understood: " + raw, answer["notes"]
                    )

    def test_a_date_with_two_readings_follows_the_ledger_locale(self):
        from receipts import validate_reading

        for raw, locale, expected in [
            ("04/05/2024", "en-IN", "2024-05-04"),
            ("04-05-2024", "en-US", "2024-04-05"),
            ("4/5/2024", "de-DE", "2024-05-04"),
            ("29/10/2024", "en-US", "2024-10-29"),
            # These say nothing about the order, and nobody has paid on a day to come.
            ("04/05/2024", "en", None),
            ("04/05/2024", "en-CA", None),
            ("04/05/2024", None, None),
            ("04/05/2999", "en-IN", None),
        ]:
            with self.subTest(raw=raw, locale=locale):
                answer = dict(date=raw, notes=None)
                validate_reading(answer, "Asia/Kolkata", locale)
                self.assertEqual(answer["date"], expected)
                # The saved answer is checked again without the locale.
                validate_reading(answer, "Asia/Kolkata")
                self.assertEqual(answer["date"], expected)
                note = f"Receipt date not understood: {raw}"
                self.assertEqual(answer["notes"], None if expected else [note])


class ReceiptCancellationTests(Fixture):
    def setUp(self):
        super().setUp()
        self.now = datetime.now(timezone.utc)
        self.drafts = Drafts(self.ledger)
        self.service = Retention(self.settings, self.drafts, lambda: self.now)

    add = RetentionTests.add
    op = RetentionTests.op
    delete = RetentionTests.delete

    def test_reading_cannot_apply_after_entry_removed(self):
        import threading
        from receipts import read

        e = self.add(source="Bills/2026-10-29/reading.txt")
        d = next(
            d
            for d in self.drafts.all()
            if d.get("result", {}).get("entry_id") == e["id"]
        )
        d["receipt_reading"] = dict(
            state="queued",
            queued_at=self.now.isoformat(),
            sources=e["evidence"],
            entry_id=e["id"],
        )
        self.drafts.put(d)
        worker = self.app_worker(self.drafts)
        entered = threading.Event()
        release = threading.Event()
        failures = []

        def fake(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(30))
            return dict(
                read_ok=True,
                date=None,
                amount=None,
                currency=None,
                paying_account=None,
                payment_datetime=None,
                payee=None,
                references=[],
                notes=["Late receipt note must not apply"],
            ), {}

        def run():
            try:
                read(worker, d)
            except Exception as exc:
                failures.append(exc)

        with patch("agent.run", side_effect=fake):
            thread = threading.Thread(target=run)
            thread.start()
            try:
                self.assertTrue(entered.wait(30))
                self.delete(e)
            finally:
                release.set()
                thread.join(30)
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(entries(self.load()), [])
        self.assertEqual(
            self.drafts.get(d["id"])["receipt_reading"]["state"], "cancelled"
        )
        self.assertFalse(any(r["kind"] == "correction" for r in records(self.view)))
