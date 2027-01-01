"""Verified replacements, receipt follow-ups and draft declines in fictional ledgers."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import secrets
import shutil
import subprocess
from unittest.mock import patch

from fastapi.testclient import TestClient
from app import create_app
from support import (
    Fixture,
    png,
    entry as store_entry,
    posting,
    rule as store_rule,
)
from store import load, entries, dump
from drafts import Drafts
from corrections import apply, open_form, wire_entry
from replacements import entry_hash, enforce_statement, move_evidence, safe_evidence
from retention_service import Retention
from transactions import Transaction, payment
from rules_service import addition_effects, queue_usual, released_schedule
from ledger_lock import ledger_lock
from audit import records
from receipts import digest, read, choose, validate_reading
import agent
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from ledger_writer import StoreBusy
from settings import parse_profile, profile_ids


class CorrectionTests(Fixture):
    def seed(
        self,
        *,
        day="2026-10-29",
        evidence=True,
        rule=False,
        reference="original-ref",
        order_ids=(),
    ):
        self.currency = self.stored("ledger.json")["defaultCurrency"]
        e = store_entry(
            "a" * 16,
            day,
            "Cafe — lunch — cash",
            [posting("Expenses:Food", "100.00"), posting("Assets:Cash", "-100.00")],
            classification="owner classification",
            references={"reference": reference, "order-id": list(order_ids)}
            if reference or order_ids
            else None,
            notes=["User confirmed payment"],
        )
        if evidence:
            source = f"Bills/{day}/Willow.png"
            path = self.ledger / source
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(png())
            e["evidence"] = [source]
        if rule:
            r = store_rule(
                "f" * 16,
                "2026-11-29",
                e["description"],
                deepcopy(e["postings"]),
                schedule={
                    "every": "month",
                    "from": "2026-11-29",
                    "interval": 1,
                    "anchor-day": 29,
                },
            )
            e["rule"] = dict(id=r["id"], occurrence=day)
            dump(self.ledger / "data/forecast.json", [r])
        dump(self.ledger / f"data/expenses/{day[:4]}.json", [e])
        self.checkpoint("Fictional correction baseline")
        return e

    def body(self, e):
        return dict(
            version=entry_hash(e),
            proposal=wire_entry(self.reader, e),
            sources=e["evidence"],
            approved_accounts=[],
            reason="Corrected from the receipt",
        )

    def save(self, e, body=None, op=None):
        return apply(
            self.settings, e["id"], op or secrets.token_hex(16), body or self.body(e)
        )

    def test_reload_can_reclaim_with_the_token_kept_before_a_lost_claim_reply(self):
        e = self.seed()
        with self.client(worker=False) as client:
            draft = client.post("/api/entries/" + e["id"] + "/correction-form").json()
            token = "f" * 64
            first = client.post(
                "/api/drafts/" + draft["id"] + "/claim", json={"claim_token": token}
            )
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.json()["claim_token"], token)
            second = client.post(
                "/api/drafts/" + draft["id"] + "/claim", json={"claim_token": token}
            )
            self.assertEqual(second.status_code, 200, second.text)
            self.assertEqual(second.json()["claim_token"], token)

    def test_new_editor_rotates_claim_and_obsolete_or_foreign_writes_are_refused(self):
        e = self.seed()
        with self.client(worker=False) as client:
            draft = client.post("/api/entries/" + e["id"] + "/correction-form").json()
            url = "/api/drafts/" + draft["id"]
            first = client.post(url + "/claim", json={"claim_token": "a" * 64}).json()
            second = client.post(
                url + "/claim",
                json={"claim_token": "b" * 64, "previous_token": first["claim_token"]},
            )
            self.assertEqual(second.status_code, 200, second.text)
            for token in [
                first["claim_token"],
                "c" * 64,
                "bad",
                "🍃",
                None,
                1,
                {"malformed": True},
            ]:
                response = client.post(
                    url + "/release",
                    json={"claim_token": token, "proposal": first["form"]},
                )
                self.assertEqual(response.status_code, 409, response.text)
            duplicate = client.post(
                url + "/claim",
                json={"claim_token": "d" * 64, "previous_token": first["claim_token"]},
            )
            self.assertEqual(duplicate.status_code, 409, duplicate.text)
            kept = Drafts(self.ledger).get(draft["id"])
            self.assertEqual(kept["claim"]["token"], "b" * 64)
            # Reordered reopen: D arrives before its predecessor C can transfer B.
            self.assertEqual(
                client.post(
                    url + "/claim",
                    json={"claim_token": "d" * 64, "previous_token": "c" * 64},
                ).status_code,
                409,
            )
            self.assertEqual(
                client.post(
                    url + "/claim",
                    json={"claim_token": "c" * 64, "previous_token": "b" * 64},
                ).status_code,
                200,
            )
            self.assertEqual(
                client.post(
                    url + "/release", json={"claim_token": "c" * 64}
                ).status_code,
                200,
            )
            self.assertEqual(
                client.post(
                    url + "/claim",
                    json={"claim_token": "e" * 64, "previous_token": "d" * 64},
                ).status_code,
                200,
            )

    def test_cancel_refuses_a_save_already_accepted_by_the_fifo(self):
        e = self.seed()
        with self.client(worker=False) as client:
            d = client.post("/api/entries/" + e["id"] + "/correction-form").json()
            url = "/api/drafts/" + d["id"]
            claim = client.post(url + "/claim", json={}).json()
            body = {**self.body(e), "draft_id": d["id"]}
            body["proposal"]["entry"]["description"] = "Save held in FIFO"
            started = threading.Event()
            release = threading.Event()

            def held(*args, **kwargs):
                started.set()
                self.assertTrue(release.wait(10))
                raise ValueError("Known refusal")

            with (
                patch.object(client.app.state.worker, "call", side_effect=held),
                ThreadPoolExecutor() as pool,
            ):
                saving = pool.submit(
                    client.post,
                    "/api/entries/" + e["id"] + "/corrections/" + secrets.token_hex(16),
                    json=body,
                )
                try:
                    self.assertTrue(started.wait(5))
                    cancel = client.post(
                        url + "/cancel-edit", json={"claim_token": claim["claim_token"]}
                    )
                    self.assertEqual(cancel.status_code, 409, cancel.text)
                    self.assertTrue((self.ledger / "drafts" / d["id"]).exists())
                finally:
                    release.set()
                self.assertEqual(saving.result().status_code, 409)

    def test_correction_retry_settles_after_the_first_refusal_clears_the_marker(self):
        entry = self.seed()
        with self.client(worker=False) as client:
            url = f"/api/entries/{entry['id']}"
            draft_id = client.post(url + "/correction-form").json()["id"]
            url += f"/corrections/{draft_id}"
            body = {**self.body(entry), "draft_id": draft_id}
            body["proposal"]["entry"]["description"] = "Saved on retry"
            drafts = client.app.state.drafts
            worker = client.app.state.worker
            call = worker.call
            started, enqueued, release = (threading.Event() for _ in range(3))

            def held(*args, **kwargs):
                if not started.is_set():
                    started.set()
                    self.assertTrue(enqueued.wait(10))
                    raise StoreBusy("Evidence is temporarily busy")
                enqueued.set()
                self.assertTrue(release.wait(10))
                return call(*args, **kwargs)

            with (
                patch.object(worker, "call", side_effect=held),
                ThreadPoolExecutor() as pool,
            ):
                try:
                    first = pool.submit(client.post, url, json=body)
                    self.assertTrue(started.wait(10))
                    retry = pool.submit(client.post, url, json=body)
                    refused = first.result(timeout=10)
                    self.assertEqual(refused.status_code, 409, refused.text)
                    self.assertIn("temporarily busy", refused.text)
                    self.assertNotIn("correction_save", drafts.get(draft_id))
                finally:
                    release.set()
                saved = retry.result(timeout=30)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["description"], "Saved on retry")
            self.assertEqual(drafts.get(draft_id)["state"], "added")
            self.assertEqual(len(records(self.view)), 1)

    def test_native_correction_failure_leaves_the_form_ready_for_retry(self):
        entry = self.seed(rule=True)
        with self.client(worker=False) as client:
            url = "/api/entries/" + entry["id"]
            draft_id = client.post(url + "/correction-form").json()["id"]
            url += f"/corrections/{draft_id}"
            body = dict(self.body(entry), draft_id=draft_id)
            body["proposal"]["entry"]["description"] = "Saved on retry"
            before = self.bytes()
            with (
                self.assertLogs("write_commands", "WARNING") as log,
                patch(
                    "agentexpense_core.rule_effect",
                    side_effect=RuntimeError("Fictional private clinic"),
                ),
            ):
                failed = client.post(url, json=body)
                self.assertEqual(failed.status_code, 409, failed.text)
                self.assertIn("This was not saved. You can try again.", failed.text)
            self.assertIn(
                "Rust rule effect correction failed (RuntimeError)", log.output[0]
            )
            self.assertNotIn("Fictional private clinic", "\n".join(log.output))
            self.assertNotIn("Traceback", "\n".join(log.output))
            self.assertEqual(self.bytes(), before)
            draft = client.app.state.drafts.get(draft_id)
            self.assertNotIn("correction_save", draft)
            self.assertEqual(draft["state"], "question")
            retried = client.post(url, json=body)
            self.assertEqual(retried.status_code, 200, retried.text)
            self.assertEqual(retried.json()["description"], "Saved on retry")
            self.assertTrue(client.post(url, json=body).json()["replayed"])
            self.assertEqual(len(records(self.view)), 1)

    def test_correction_after_cancel_reports_a_plain_conflict(self):
        e = self.seed()
        with self.client(worker=False) as client:
            d = client.post("/api/entries/" + e["id"] + "/correction-form").json()
            url = "/api/drafts/" + d["id"]
            claim = client.post(url + "/claim", json={}).json()
            self.assertEqual(
                client.post(
                    url + "/cancel-edit", json={"claim_token": claim["claim_token"]}
                ).status_code,
                200,
            )
            body = {**self.body(e), "draft_id": d["id"]}
            body["proposal"]["entry"]["description"] = "Cancelled words"
            response = client.post(
                "/api/entries/" + e["id"] + "/corrections/" + secrets.token_hex(16),
                json=body,
            )
            self.assertEqual(response.status_code, 409, response.text)
            self.assertIn("cancelled", response.text)

    def test_fix_discard_restore_keeps_agent_proposal_separate_from_owner_edits(self):
        e = self.seed()
        drafts = Drafts(self.ledger)
        d = open_form(self.settings, drafts, e["id"])
        d["ledger_fix"] = dict(
            state="ready", title="Fictional check", summary="Proposed correction"
        )
        d["hand_form"]["entry"]["description"] = "Agent baseline"
        drafts.put(d)
        with self.client(worker=False) as client:
            url = "/api/drafts/" + d["id"]
            claim = client.post(url + "/claim", json={}).json()
            changed = deepcopy(claim["form"])
            changed["entry"]["description"] = "Owner discarded edits"
            client.post(
                url + "/hand-form",
                json={
                    "claim_token": claim["claim_token"],
                    "proposal": changed,
                    "sources": [],
                    "reason": "Owner reason",
                },
            )
            client.post(url + "/release", json={"claim_token": claim["claim_token"]})
            self.assertEqual(client.delete(url).status_code, 204)
            self.assertEqual(client.post(url + "/restore").status_code, 200)
            restored = Drafts(self.ledger).get(d["id"])
            self.assertEqual(
                restored["hand_form"]["entry"]["description"], "Owner discarded edits"
            )
            self.assertEqual(restored["correction"]["reason"], "Owner reason")
            again = client.post(url + "/claim", json={}).json()
            self.assertEqual(
                again["original_form"]["entry"]["description"], "Agent baseline"
            )
            self.assertEqual(
                client.post(
                    url + "/cancel-edit", json={"claim_token": again["claim_token"]}
                ).status_code,
                200,
            )
            kept = Drafts(self.ledger).get(d["id"])
            self.assertEqual(
                kept["hand_form"]["entry"]["description"], "Agent baseline"
            )
            self.assertEqual(kept["correction"]["sources"], e["evidence"])

    def test_queue_poll_never_rebuilds_forms_and_an_old_malformed_edit_cannot_fail_the_list(
        self,
    ):
        e = self.seed()
        drafts = Drafts(self.ledger)
        d = open_form(self.settings, drafts, e["id"])
        old = open_form(self.settings, drafts, e["id"])
        old["correction"]["before"] = {"description": "Older entry"}
        drafts.put(old)
        with (
            self.client(worker=False) as client,
            patch(
                "corrections.wire_entry",
                side_effect=AssertionError("List rebuilt a form"),
            ),
        ):
            for _ in range(2):
                response = client.get("/api/drafts")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertTrue(
                    {d["id"], old["id"]} <= {r["id"] for r in response.json()}
                )

    def test_cancel_reclaims_an_expired_edit_and_actually_discards_its_changes(self):
        e = self.seed()
        drafts = Drafts(self.ledger)
        with self.client(worker=False) as client:
            for fix in (True, False):
                with self.subTest(fix=fix):
                    d = open_form(self.settings, drafts, e["id"])
                    if fix:
                        d["ledger_fix"] = dict(state="ready", title="Fictional fix")
                        drafts.put(d)
                    url = "/api/drafts/" + d["id"]
                    claim = client.post(url + "/claim", json={}).json()
                    typed = deepcopy(claim["form"])
                    typed["entry"]["description"] = "Owner edit to discard"
                    client.post(
                        url + "/hand-form",
                        json={"claim_token": claim["claim_token"], "proposal": typed},
                    )
                    old = drafts.get(d["id"])
                    old["claim"]["expires_at"] = "2000-01-01T00:00:00+00:00"
                    drafts.put(old)
                    response = client.post(
                        url + "/cancel-edit", json={"claim_token": claim["claim_token"]}
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    if fix:
                        kept = drafts.get(d["id"])
                        self.assertEqual(kept["hand_form"], claim["form"])
                        self.assertNotIn("claim", kept)
                    else:
                        self.assertFalse(drafts.folder(d["id"]).exists())

    def test_cancel_refuses_another_live_editor_without_touching_its_form(self):
        e = self.seed()
        with self.client(worker=False) as client:
            d = client.post("/api/entries/" + e["id"] + "/correction-form").json()
            url = "/api/drafts/" + d["id"]
            first = client.post(url + "/claim", json={"claim_token": "a" * 64}).json()
            client.post(
                url + "/claim",
                json={"claim_token": "b" * 64, "previous_token": first["claim_token"]},
            )
            response = client.post(
                url + "/cancel-edit", json={"claim_token": first["claim_token"]}
            )
            self.assertEqual(response.status_code, 409, response.text)
            self.assertIn("Another editor", response.text)
            self.assertEqual(
                Drafts(self.ledger).get(d["id"])["claim"]["token"], "b" * 64
            )

    def test_startup_clears_uncommitted_save_marker_and_completes_a_committed_one(self):
        class Interrupted(BaseException):
            pass

        e = self.seed()
        self.activate_format3()
        drafts = Drafts(self.ledger)
        added = drafts.create("Previously added")
        drafts.completed(
            added, dict(outcome="ready", entry_id=e["id"], description=e["description"])
        )
        pending = open_form(self.settings, drafts, e["id"])
        pending["correction_save"] = secrets.token_hex(16)
        drafts.put(pending)
        saved = open_form(self.settings, drafts, e["id"])
        op = secrets.token_hex(16)
        saved["correction_save"] = op
        drafts.put(saved)
        body = {**self.body(e), "draft_id": saved["id"]}
        body["proposal"]["entry"]["description"] = "Committed before restart"
        with (
            patch("format3_server.settle_correction", side_effect=Interrupted),
            self.assertRaises(Interrupted),
        ):
            apply(self.settings, e["id"], op, body, drafts=drafts)
        commit = self.head()
        audit = records(self.view)
        with self.client(worker=False) as client:
            current = drafts.get(pending["id"])
            self.assertNotIn("correction_save", current)
            completed = drafts.get(saved["id"])
            self.assertEqual(completed["state"], "added")
            self.assertNotIn("correction_save", completed)
            self.assertEqual(completed["result"]["entry_id"], e["id"])
            self.assertEqual(
                drafts.get(added["id"])["result"]["description"],
                "Committed before restart",
            )
            token = client.post(
                "/api/drafts/" + pending["id"] + "/claim", json={}
            ).json()["claim_token"]
            self.assertEqual(
                client.post(
                    "/api/drafts/" + pending["id"] + "/cancel-edit",
                    json={"claim_token": token},
                ).status_code,
                200,
            )
            self.assertEqual(records(self.view), audit)
            self.assertEqual(self.head(), commit)

    def test_a_timed_out_fix_can_be_checked_saved_once_and_replayed(self):
        e = self.seed()
        drafts = Drafts(self.ledger)
        draft = open_form(self.settings, drafts, e["id"])
        draft.update(
            state="failed",
            ledger_fix=dict(
                state="failed",
                entry_id=e["id"],
                title="Fictional fix",
                message="The agent timed out",
            ),
        )
        drafts.put(draft)
        with self.client(worker=False) as client:
            url = "/api/drafts/" + draft["id"]
            claim = client.post(url + "/claim", json={"claim_token": "a" * 64})
            self.assertEqual(claim.status_code, 200, claim.text)
            proposal = deepcopy(claim.json()["form"])
            proposal["entry"]["description"] = "Owner finished the timed-out fix"
            checked = client.post(
                url + "/hand-form",
                json=dict(
                    claim_token=claim.json()["claim_token"],
                    proposal=proposal,
                    sources=e["evidence"],
                    reason="Checked by the owner",
                ),
            )
            self.assertEqual(checked.status_code, 200, checked.text)
            self.assertTrue(checked.json()["ok"])
            before = len(records(self.view))
            op = secrets.token_hex(16)
            body = dict(
                version=draft["correction"]["version"],
                proposal=proposal,
                sources=e["evidence"],
                approved_accounts=[],
                reason="Checked by the owner",
                draft_id=draft["id"],
            )
            saved = client.post(
                "/api/entries/" + e["id"] + "/corrections/" + op, json=body
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(drafts.get(draft["id"])["state"], "added")
            self.assertNotIn("correction_save", drafts.get(draft["id"]))
            self.assertEqual(
                next(row for row in entries(load(self.view)) if row["id"] == e["id"])[
                    "description"
                ],
                "Owner finished the timed-out fix",
            )
            committed = self.head()
            replay = client.post(
                "/api/entries/" + e["id"] + "/corrections/" + op, json=body
            )
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertTrue(replay.json()["replayed"])
            self.assertEqual(len(records(self.view)), before + 1)
            self.assertEqual(self.head(), committed)
            current = next(
                row for row in entries(load(self.view)) if row["id"] == e["id"]
            )
            ordinary = open_form(self.settings, drafts, e["id"])
            ordinary["state"] = "failed"
            drafts.put(ordinary)
            forbidden = {**self.body(current), "draft_id": ordinary["id"]}
            forbidden["proposal"]["entry"]["description"] = "Ordinary failed correction"
            refused = client.post(
                "/api/entries/" + e["id"] + "/corrections/" + secrets.token_hex(16),
                json=forbidden,
            )
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertIn("This correction draft cannot be used", refused.text)

    def test_retry_requires_confirmation_before_replacing_kept_fix_edits(self):
        e = self.seed()
        drafts = Drafts(self.ledger)
        d = open_form(self.settings, drafts, e["id"])
        d.update(state="failed", ledger_fix=dict(state="failed", title="Fictional fix"))
        drafts.put(d)
        with self.client(worker=False) as client:
            url = "/api/drafts/" + d["id"]
            claim = client.post(url + "/claim", json={}).json()
            typed = deepcopy(claim["form"])
            typed["entry"]["description"] = "Kept owner edits"
            client.post(
                url + "/hand-form",
                json={
                    "claim_token": claim["claim_token"],
                    "proposal": typed,
                    "sources": [],
                    "reason": "Kept owner reason",
                },
            )
            client.post(url + "/release", json={"claim_token": claim["claim_token"]})
            refused = client.post(url + "/retry")
            self.assertEqual(refused.status_code, 409, refused.text)
            kept = drafts.get(d["id"])
            self.assertEqual(kept["hand_form"], typed)
            self.assertEqual(kept["state"], "failed")
            check = client.get(url + "/retry-check")
            self.assertEqual(check.status_code, 200, check.text)
            self.assertTrue(check.json()["replace_edits"])
            newer = drafts.get(d["id"])
            newer["correction"]["reason"] = "Newer kept reason"
            drafts.put(newer)
            self.assertEqual(
                client.post(
                    url + "/retry", json={"replace_edits": check.json()["version"]}
                ).status_code,
                409,
            )
            self.assertEqual(
                drafts.get(d["id"])["correction"]["reason"], "Newer kept reason"
            )
            check = client.get(url + "/retry-check")
            accepted = client.post(
                url + "/retry", json={"replace_edits": check.json()["version"]}
            )
            self.assertEqual(accepted.status_code, 200, accepted.text)
            queued = drafts.get(d["id"])
            self.assertEqual(queued["state"], "queued")
            self.assertEqual(queued["hand_form"], claim["form"])
            self.assertEqual(queued["correction"]["sources"], e["evidence"])
            self.assertEqual(queued["correction"]["reason"], "")

    def test_queue_discard_and_claim_refuse_a_save_in_progress(self):
        e = self.seed()
        drafts = Drafts(self.ledger)
        with self.client(worker=False) as client:
            d = open_form(self.settings, drafts, e["id"])
            d["correction_save"] = secrets.token_hex(16)
            drafts.put(d)
            url = "/api/drafts/" + d["id"]
            with patch.object(
                client.app.state.worker,
                "call",
                side_effect=AssertionError("Discard entered FIFO during Save"),
            ):
                for method, path, body in [
                    ("DELETE", url, None),
                    (
                        "POST",
                        "/api/retention/operations/" + secrets.token_hex(16),
                        dict(action="queue-discard", item_id=d["id"]),
                    ),
                ]:
                    with self.subTest(method=method):
                        refused = client.request(method, path, json=body)
                        self.assertEqual(refused.status_code, 409, refused.text)
                        self.assertIn("Save", refused.text)
            claim = client.post(url + "/claim", json={})
            self.assertEqual(claim.status_code, 409, claim.text)
            self.assertIn("Save", claim.text)

    def test_cancel_removes_temporary_edit_without_commit_trash_or_audit(self):
        e = self.seed()
        with self.client(worker=False) as client:
            draft = client.post("/api/entries/" + e["id"] + "/correction-form").json()
            claim = client.post("/api/drafts/" + draft["id"] + "/claim", json={}).json()
            before = self.head()
            audit = records(self.view)
            response = client.post(
                "/api/drafts/" + draft["id"] + "/cancel-edit",
                json={"claim_token": claim["claim_token"]},
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertFalse((self.ledger / "drafts" / draft["id"]).exists())
            self.assertEqual(
                client.post(
                    "/api/drafts/" + draft["id"] + "/cancel-edit",
                    json={"claim_token": claim["claim_token"]},
                ).status_code,
                200,
            )
            self.assertEqual(client.get("/api/trash").json()["items"], [])
            self.assertEqual(records(self.view), audit)
            self.assertEqual(self.head(), before)

    def test_cancel_fix_preserves_proposal_and_releases_claim(self):
        e = self.seed()
        draft = open_form(self.settings, Drafts(self.ledger), e["id"])
        draft["ledger_fix"] = dict(
            state="ready", title="Fictional check", summary="Proposed correction"
        )
        draft["hand_form"]["entry"]["description"] = "Agent proposal"
        Drafts(self.ledger).put(draft)
        with self.client(worker=False) as client:
            claim = client.post("/api/drafts/" + draft["id"] + "/claim", json={}).json()
            changed = deepcopy(claim["form"])
            changed["entry"]["description"] = "Unsaved owner edit"
            client.post(
                "/api/drafts/" + draft["id"] + "/hand-form",
                json={"claim_token": claim["claim_token"], "proposal": changed},
            )
            response = client.post(
                "/api/drafts/" + draft["id"] + "/cancel-edit",
                json={"claim_token": claim["claim_token"]},
            )
            self.assertEqual(response.status_code, 200, response.text)
            kept = Drafts(self.ledger).get(draft["id"])
            self.assertNotIn("claim", kept)
            self.assertEqual(kept["hand_form"], draft["hand_form"])
            self.assertEqual(kept["ledger_fix"], draft["ledger_fix"])
            self.assertEqual(
                client.post(
                    "/api/drafts/" + draft["id"] + "/cancel-edit",
                    json={"claim_token": claim["claim_token"]},
                ).status_code,
                200,
            )

    def test_identity_year_metadata_evidence_commit_and_audit_replay(self):
        before = self.seed(rule=True)
        body = self.body(before)
        pending = open_form(self.settings, Drafts(self.ledger), before["id"])
        body["proposal"]["entry"].update(
            date="2027-01-02", description="Willow corrected"
        )
        op = secrets.token_hex(16)
        result = self.save(before, body, op)
        current = entries(self.load())[0]
        with self.client(worker=False) as client:
            status = client.get(f"/api/drafts/{pending['id']}/edit-status")
            self.assertEqual(
                status.json(),
                dict(entry_id=before["id"], changed=True, date="2027-01-02"),
            )
        self.assertEqual(current["id"], before["id"])
        self.assertEqual(current["references"], before["references"])
        self.assertEqual(current["classification"], before["classification"])
        self.assertEqual(current["postings"], before["postings"])
        self.assertEqual(current["evidence"], ["Bills/2027-01-02/Willow.png"])
        self.assertFalse((self.ledger / before["evidence"][0]).exists())
        self.assertTrue((self.ledger / current["evidence"][0]).is_file())
        self.assertEqual(self.load()[self.ledger / "data/expenses/2026.json"], [])
        line = records(self.view)[-1]
        self.assertEqual(line["kind"], "correction")
        self.assertEqual(line["before"], before)
        self.assertEqual(line["after"], current)
        message = self.last_change()
        for field in [
            "Edit Willow corrected via dashboard",
            "Entry: " + before["id"],
            "Changed: ",
            'Reason: "',
            "Rule: kept",
            "Evidence: Bills/2027-01-02/Willow.png",
            "Draft: " + op,
            "Added-by: user (correction)",
        ]:
            self.assertIn(field, message)
        self.assertTrue(self.save(before, body, op)["replayed"])
        self.assertTrue(self.ledger_clean())
        with self.assertRaisesRegex(ValueError, "Open the saved entry and compare"):
            self.save(before, {**body, "reason": "different"}, op)

    def test_stale_and_untouched_forms_are_refused(self):
        e = self.seed()
        body = self.body(e)
        with self.assertRaisesRegex(ValueError, "No changes yet"):
            self.save(e, body)
        first = deepcopy(body)
        first["proposal"]["entry"]["description"] = "First change"
        self.save(e, first)
        body["proposal"]["entry"]["description"] = "Stale change"
        with self.assertRaisesRegex(ValueError, "changed since"):
            self.save(e, body)

    def test_rollback_restores_both_evidence_ends_and_year_files(self):
        e = self.seed()
        body = self.body(e)
        body["proposal"]["entry"]["date"] = "2027-01-02"
        before = self.bytes()
        with self.failing_save(RuntimeError("injected verification failure")):
            with self.assertRaisesRegex(RuntimeError, "injected"):
                self.save(e, body)
        self.assertEqual(before, self.bytes())
        self.assertTrue(self.ledger_clean())

    def test_exclusive_moves_shared_citations_and_collision(self):
        e = self.seed()
        docs = self.load()
        after = deepcopy(e)
        after["date"] = "2027-01-02"
        target = self.ledger / "Bills/2027-01-02/Willow.png"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"collision")
        self.assertEqual(
            move_evidence(docs, self.ledger, e, after)[0][1].name, "Willow-2.png"
        )
        for value in [dict(evidence=e["evidence"]), dict(notes=e["evidence"])]:
            docs[self.ledger / "data/forecast.json"] = [value]
            candidate = deepcopy(e)
            candidate["date"] = "2027-01-02"
            self.assertEqual(move_evidence(docs, self.ledger, e, candidate), [])
        docs[self.ledger / "data/forecast.json"] = []
        docs[self.ledger / "data/card-statements.json"] = [
            dict(source=e["evidence"][0])
        ]
        self.assertEqual(move_evidence(docs, self.ledger, e, deepcopy(after)), [])

    def test_date_change_files_both_receipts_when_their_names_match(self):
        for name in ("Willow", "willow"):
            with self.subTest(name=name):
                self.fresh_ledger()
                entry = self.seed()
                old_path = self.ledger / entry["evidence"][0]
                original = old_path.read_bytes()
                upload = original + b"Fictional second receipt"
                with (
                    self.client(worker=False) as client,
                    patch("transactions.compress"),
                ):
                    url = f"/api/entries/{entry['id']}"
                    draft = client.post(url + "/correction-form").json()
                    draft_url = f"/api/drafts/{draft['id']}"
                    claimed = client.post(draft_url + "/claim", json={}).json()
                    response = client.post(
                        draft_url + "/files",
                        data=dict(claim_token=claimed["claim_token"]),
                        files=[("files", (f"{name}.png", upload, "image/png"))],
                    )
                    self.assertEqual(response.status_code, 201, response.text)
                    form = claimed["form"]
                    form["entry"]["date"] = "2027-01-02"
                    form["attachment-names"] = [name]
                    body = dict(self.body(entry), proposal=form, draft_id=draft["id"])
                    result = client.post(
                        f"{url}/corrections/{secrets.token_hex(16)}", json=body
                    )
                    self.assertEqual(result.status_code, 200, result.text)
                saved = entries(self.load())[0]["evidence"]
                self.assertEqual(
                    saved,
                    [
                        f"Bills/2027-01-02/{part}.png"
                        for part in ("Willow", name + "-2")
                    ],
                )
                self.assertFalse(old_path.exists())
                self.assertEqual(
                    [(self.ledger / path).read_bytes() for path in saved],
                    [original, upload],
                )

    def test_statement_financial_fields_lock_and_metadata_retention(self):
        e = self.seed()
        docs = self.load()
        docs[self.ledger / "data/card-statements.json"] = [
            dict(members=[{"entry-id": e["id"]}])
        ]
        after = deepcopy(e)
        after.update(
            date="2027-01-02", description="Corrected description", notes=["New note"]
        )
        enforce_statement(e, after, docs, self.ledger)
        for mutate in [
            lambda x: x["postings"].append(deepcopy(x["postings"][0])),
            lambda x: x["postings"][0].update(amount="200.00"),
            lambda x: x["postings"][1].update(account="Assets:Other"),
            lambda x: x["postings"][0].update(commodity="OTHER"),
            lambda x: x["postings"][0].update(
                cost=dict(amount="1.00", commodity=self.currency, per="total")
            ),
        ]:
            after = deepcopy(e)
            mutate(after)
            with self.assertRaisesRegex(ValueError, "filed statement"):
                enforce_statement(e, after, docs, self.ledger)

    def test_preview_warns_before_unlinking_and_keeps_metadata_edits_linked(self):
        before = self.seed(rule=True, reference="INVOICE-42", order_ids=("ORDER-1",))
        with self.client(worker=False) as client:
            draft = client.post(f"/api/entries/{before['id']}/correction-form").json()
            url = f"/api/drafts/{draft['id']}"
            claimed = client.post(url + "/claim", json={}).json()
            form = claimed["form"]

            def preview():
                result = client.post(
                    url + "/hand-form",
                    json=dict(claim_token=claimed["claim_token"], proposal=form),
                ).json()
                self.assertTrue(result["ok"], result)
                return result

            form["entry"]["references"] = {
                "reference": None,
                "order-id": ["ORDER-1", "INVOICE-42"],
            }
            self.assertNotIn("forecast_warning", preview())
            for p in form["entry"]["postings"]:
                p["amount"] = p["amount"].replace("100", "90")
            notice = preview()["forecast_warning"]
            self.assertEqual(notice["status"], "dropped")
            self.assertEqual(notice["previous"], "2026-11-29")
            self.assertEqual(entries(load(self.view))[0], before)
            form["entry"]["postings"] = wire_entry(self.reader, before)["entry"][
                "postings"
            ]
            self.assertNotIn("forecast_warning", preview())
            body = self.body(before)
            body["proposal"] = form
            self.assertEqual(self.save(before, body)["rule"]["status"], "kept")
            saved = entries(load(self.view))[0]
            self.assertEqual(
                saved, {**before, "references": form["entry"]["references"]}
            )

    def test_rule_kept_dropped_and_older_payment_does_not_move_it(self):
        e = self.seed(rule=True)
        body = self.body(e)
        body["proposal"]["entry"]["notes"].append("A corrected note")
        result = self.save(e, body)
        self.assertEqual(result["rule"]["status"], "kept")
        self.assertEqual(result["rule"]["next_due"], "2026-11-29")
        e = entries(self.load())[0]
        body = self.body(e)
        body["proposal"]["entry"]["postings"][0]["amount"] = "90.00"
        body["proposal"]["entry"]["postings"][1]["amount"] = "-90.00"
        result = self.save(e, body)
        self.assertEqual(result["rule"]["status"], "dropped")
        self.assertIsNone(entries(self.load())[0]["rule"])

    def test_removed_payment_reopens_the_due_date_the_rule_held_before_it(self):
        for every, interval, previous, due, paid, advanced, anchor in (
            ("year", 1, "2026-06-15", "2027-06-15", "2027-05-20", "2028-05-20", 15),
            ("year", 1, "2026-10-15", "2027-10-15", "2027-10-25", "2028-10-25", 15),
            ("month", 3, "2026-08-05", "2026-11-05", "2026-11-28", "2027-02-28", 5),
            ("month", 3, "2026-07-05", "2026-10-05", "2026-09-30", "2026-12-30", 5),
            ("month", 1, "2026-10-15", "2026-11-15", "2026-11-25", "2026-12-25", 15),
            ("month", 1, "2026-01-05", "2026-02-05", "2026-01-31", "2026-02-28", 5),
            ("year", 1, "2026-02-28", "2027-02-28", "2027-01-31", "2028-01-31", 31),
            # Nothing was paid in October: that date stays skipped.
            ("month", 1, "2026-09-15", "2026-11-15", "2026-11-16", "2026-12-15", 15),
            # November is still unpaid when December is paid.
            ("month", 1, "2026-10-15", "2026-11-15", "2026-12-15", "2027-01-15", 15),
        ):
            with self.subTest(every=every, interval=interval, due=due):
                self.fresh_ledger()
                earlier = self.seed(day=previous, evidence=False, rule=True)
                path = self.ledger / "data/forecast.json"
                rule = self.stored("data/forecast.json")[0]
                original = dict(
                    every=every,
                    interval=interval,
                    **{"from": due, "anchor-day": anchor},
                )
                rule.update(date=due, schedule=original)
                dump(path, [rule])
                self.activate_format3()
                drafts = Drafts(self.ledger)
                draft = drafts.create("Usual payment")
                queue_usual(
                    self.settings,
                    drafts,
                    draft,
                    dict(rule_id=rule["id"], date=paid, amount="125", update_rule=True),
                )
                result = self.save_add(drafts, draft, draft["proposal"])
                target = next(
                    e for e in entries(self.load()) if e["id"] == result["entry_id"]
                )
                moved = self.load()[path][0]
                self.assertEqual(moved["date"], advanced)

                retention = Retention(self.settings, drafts)
                deleted = retention.operate(
                    secrets.token_hex(16),
                    dict(
                        action="delete",
                        entry_id=target["id"],
                        version=entry_hash(target),
                    ),
                )
                reopened = self.load()[path][0]["schedule"]
                retention.operate(
                    secrets.token_hex(16),
                    dict(action="restore", item_id=deleted["item_id"]),
                )
                with self.subTest(action="delete and restore"):
                    self.assertEqual(reopened, original)
                    self.assertEqual(self.load()[path][0], moved)
                    self.assertIn(target, entries(self.load()))

                with self.client(worker=False) as client:
                    opened = client.post(
                        f"/api/entries/{target['id']}/correction-form"
                    ).json()
                    url = f"/api/drafts/{opened['id']}"
                    claimed = client.post(url + "/claim", json={}).json()
                    form = claimed["form"]
                    for item, amount in zip(
                        form["entry"]["postings"], ("90.00", "-90.00"), strict=True
                    ):
                        item["amount"] = amount
                    preview = client.post(
                        url + "/hand-form",
                        json=dict(claim_token=claimed["claim_token"], proposal=form),
                    ).json()
                    notice = preview["forecast_warning"]
                    self.assertEqual(notice["previous"], advanced)
                    self.assertEqual(notice["next_due"], due)
                    saved = self.save(target, dict(self.body(target), proposal=form))
                self.assertEqual(saved["rule"]["status"], "dropped")
                self.assertEqual(saved["rule"]["next_due"], notice["next_due"])
                self.assertEqual(self.load()[path][0]["schedule"], original)
                self.assertIn(earlier, entries(self.load()))

    def test_released_schedule_follows_the_saves_that_moved_the_rule(self):
        def schedule(due):
            return {"every": "month", "from": due, "interval": 1, "anchor-day": 6}

        def line(kind, *moved):
            changes = [
                dict(
                    id="rule",
                    before=dict(schedule=schedule(before)),
                    after=dict(schedule=schedule(after)),
                )
                for before, after in moved
            ]
            return dict(
                kind=kind, outcome="added", entry_id="payment", rule_changes=changes
            )

        def due_after(current, lines, *paid):
            result = released_schedule(
                dict(id="payment"),
                dict(id="rule", schedule=schedule(current)),
                lines,
                [dict(rule=dict(id="rule", occurrence=day)) for day in paid],
            )
            return result and result["from"]

        october, november = "2026-10-06", "2026-11-06"
        december, january = "2026-12-06", "2027-01-06"
        added = line("draft", (november, december))
        self.assertEqual(due_after(december, [added]), november)
        # A date correction moved the rule again.
        later = line("correction", (december, january))
        self.assertEqual(due_after(january, [added, later]), november)
        # It paid a date the rule had already passed.
        self.assertEqual(due_after(december, [line("draft")]), december)
        # The payment's own due date is used when its save is unknown, when the rule
        # changed since, or when the date the rule held has been paid.
        self.assertIsNone(due_after(december, []))
        self.assertIsNone(due_after(january, [added]))
        self.assertIsNone(due_after(december, [added], october, november))

    def test_new_account_consent_and_cli_same_service(self):
        e = self.seed()
        body = self.body(e)
        body["proposal"]["entry"]["postings"][0]["account"] = "Expenses:Learning"
        body["proposal"]["new-accounts"] = ["Expenses:Learning"]
        with self.assertRaisesRegex(ValueError, "Tick every"):
            self.save(e, body)
        body["approved_accounts"] = ["Expenses:Learning"]
        self.save(e, body)
        path = self.base / "correction.json"
        command = [
            __import__("sys").executable,
            str(Path(__file__).resolve().parents[3] / "scripts/ledger/correct.py"),
            "--root",
            str(self.ledger),
            e["id"],
        ]

        def correct(*args):
            run = subprocess.run(
                [*command, *args],
                text=True,
                capture_output=True,
                env={**__import__("os").environ, "LEDGER_DIR": str(self.ledger)},
            )
            self.assertEqual(run.returncode, 0, run.stderr)
            return json.loads(run.stdout)

        body = correct()
        body["proposal"]["entry"]["notes"].append("Operator correction")
        path.write_text(json.dumps(body))
        correct("--file", str(path))
        self.assertEqual(records(self.view)[-1]["actor"], "user")

    def test_http_form_claim_checks_attachments_and_save(self):
        e = self.seed()
        with self.client(worker=False) as client:
            url = f"/api/entries/{e['id']}"
            opened = client.post(url + "/correction-form")
            self.assertEqual(opened.status_code, 200, opened.text)
            draft = opened.json()
            stale = client.post(url + "/correction-form").json()
            claimed = client.post(f"/api/drafts/{draft['id']}/claim", json={}).json()
            form = claimed["form"]
            token = claimed["claim_token"]
            response = client.post(
                f"/api/drafts/{draft['id']}/hand-form",
                json=dict(claim_token=token, proposal=form),
            )
            self.assertTrue(response.json()["unchanged"])
            form["entry"]["description"] = "Corrected by hand"
            upload = client.post(
                f"/api/drafts/{draft['id']}/files",
                data=dict(claim_token=token),
                files=[("files", ("More.png", png(), "image/png"))],
            )
            self.assertEqual(upload.status_code, 201, upload.text)
            form["attachment-names"] = ["More"]
            response = client.post(
                f"/api/drafts/{draft['id']}/hand-form",
                json=dict(claim_token=token, proposal=form),
            )
            self.assertTrue(response.json()["ok"], response.text)
            refused = client.post(
                f"/api/drafts/{draft['id']}/hand-add",
                json=dict(
                    claim_token=token,
                    proposal_hash=response.json()["proposal_hash"],
                    approved_accounts=[],
                ),
            )
            self.assertEqual(refused.status_code, 409)
            with ledger_lock(self.ledger) as fd:
                with self.assertRaisesRegex(ValueError, "correction service"):
                    Transaction(
                        self.settings,
                        drafts=client.app.state.drafts,
                        draft=client.app.state.drafts.get(draft["id"]),
                    ).apply(form, fd)
            body = dict(
                version=draft["correction"]["version"],
                proposal=form,
                sources=e["evidence"],
                approved_accounts=[],
                draft_id=draft["id"],
            )
            operation = f"{url}/corrections/{secrets.token_hex(16)}"
            result = client.post(operation, json=body)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(len(entries(load(self.view))[0]["evidence"]), 2)
            committed = self.head()
            replay = client.post(operation, json=body)
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertTrue(replay.json()["replayed"])
            refusal = client.post(operation, json={**body, "reason": "Changed retry"})
            self.assertEqual(refusal.status_code, 409, refusal.text)
            self.assertIn("Open the saved entry", refusal.text)
            self.assertTrue(
                client.get(f"/api/drafts/{stale['id']}/edit-status").json()["changed"]
            )
            old = self.body(e)
            old["proposal"]["entry"]["description"] = "Unseen version"
            refusal = client.post(
                f"{url}/corrections/{secrets.token_hex(16)}", json=old
            )
            self.assertEqual(refusal.status_code, 409, refusal.text)
            self.assertIn("changed since the form opened", refusal.text)
            shutil.rmtree(self.ledger / "drafts" / draft["id"])
            replay = client.post(operation, json=body)
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertTrue(replay.json()["replayed"])
            self.assertEqual(self.head(), committed)

    def test_typed_date_declines_monotonic_and_no_rule_effects(self):
        e = self.seed(rule=True, evidence=False)
        rule = self.load()[self.ledger / "data/forecast.json"][0]
        with self.client(worker=False) as client:
            draft = client.post(
                "/api/drafts",
                json=dict(
                    text="Willow yesterday",
                    pieces={
                        "fields": {"date": {"value": "2026-10-28", "source": "typed"}}
                    },
                ),
            ).json()
            for declines in [[rule["id"]], []]:
                result = client.patch(
                    "/api/drafts/" + draft["id"],
                    json=dict(text="Changed words", declined_rules=declines),
                )
                self.assertEqual(result.json()["declined_rules"], [rule["id"]])
            self.assertEqual(
                client.get("/api/drafts/" + draft["id"]).json()["state"], "editing"
            )
            response = client.post(
                "/api/drafts/" + draft["id"] + "/usual",
                json=self.rule_card(client, rule["id"]),
            )
            self.assertEqual(response.status_code, 409)
        drafts = Drafts(self.ledger)
        d = drafts.create(
            "Willow monthly membership",
            pieces={"fields": {"date": {"value": "2026-09-29"}}},
        )
        queue_usual(self.settings, drafts, d, dict(rule_id=rule["id"]))
        self.assertEqual(d["proposal"]["entry"]["date"], "2026-09-29")
        d = drafts.create("Willow monthly membership")
        d["declined_rules"] = [rule["id"]]
        d["finished_by"] = dict(actor="user", reason="hand")
        d["hand_form"] = wire_entry(self.reader, e)
        d["hand_form"]["entry"]["date"] = "2026-12-29"
        d["hand_form"]["attachment-names"] = []
        drafts.save_time(d)
        result = self.save_add(drafts, d, d["hand_form"])
        self.assertIsNone(result.get("rule"))
        self.assertEqual(result.get("resume_rules", []), [])
        self.assertIsNone(
            next(e for e in entries(self.load()) if e["id"] == result["entry_id"])[
                "rule"
            ]
        )
        self.assertEqual(len(self.load()[self.ledger / "data/forecast.json"]), 1)

    def test_statement_correction_preserves_membership_and_refuses_money_changes(self):
        from test_review import ReviewTests

        rows = ReviewTests.seed(self, statement=True)
        e = next(r for r in rows if (r["statement"] or {}).get("end"))
        body = self.body(e)
        opened = open_form(self.settings, Drafts(self.ledger), e["id"])
        self.assertTrue(opened["correction"]["locked"])
        self.assertEqual(opened["correction"]["before"], e)
        self.assertEqual(opened["hand_form"], body["proposal"])
        body["proposal"]["entry"].update(
            description="Corrected statement workshop", date="2027-01-02"
        )
        result = self.save(e, body)
        after = next(r for r in entries(self.load()) if r["id"] == e["id"])
        for key in ("statement", "evidence", "postings"):
            self.assertEqual(after[key], e[key])
        body = self.body(after)
        body["proposal"]["entry"]["postings"][0]["amount"] = "99.00"
        body["proposal"]["entry"]["postings"][1]["amount"] = "-99.00"
        before, changes = self.bytes(), self.changes()
        with self.assertRaisesRegex(ValueError, "filed statement"):
            self.save(after, body)
        self.assertEqual(self.bytes(), before)
        self.assertEqual(self.changes(), changes)

    def test_unit_cost_hidden_fields_and_account_metadata_survive(self):
        e = self.seed()
        declarations = self.load()[self.ledger / "data/accounts.json"]
        foreign = next(c for c in declarations["commodities"] if c != self.currency)
        e["postings"][0].update(
            amount="20.00",
            commodity=foreign,
            cost=dict(amount="5.00", commodity=self.currency, per="unit"),
        )
        e["original-amount"] = dict(amount="20.00", commodity=foreign)
        e["references"] = {"reference": "original-ref", "order-id": ["original-order"]}
        e["statement"] = {
            "end": None,
            "serial": None,
            "page": None,
            "source-page": 2,
            "source-row": 7,
        }
        dump(self.ledger / "data/expenses/2026.json", [e])
        self.checkpoint("Fictional unit conversion baseline")
        body = self.body(e)
        opened = open_form(self.settings, Drafts(self.ledger), e["id"])
        self.assertEqual(opened["correction"]["before"], e)
        self.assertEqual(opened["correction"]["sources"], e["evidence"])
        self.assertEqual(opened["hand_form"], body["proposal"])
        body["proposal"]["entry"]["notes"].append("A receipt note")
        self.save(e, body)
        after = entries(self.load())[0]
        for key in ("postings", "original-amount", "references", "statement"):
            self.assertEqual(after[key], e[key])
        self.assertEqual(self.load()[self.ledger / "data/accounts.json"], declarations)
        after["extensions"] = {"fuel": {"litres": "5.00", "trip-km": "50.00"}}
        dump(self.ledger / "data/expenses/2026.json", [after])
        manifest = self.stored("ledger.json")
        manifest["extensions"]["fuel"]["ask"] = False
        dump(self.ledger / "ledger.json", manifest)
        self.checkpoint("An extension the agent is no longer asked for")
        body = self.body(after)
        body["proposal"]["entry"]["description"] = "Corrected history label"
        self.save(after, body)
        updated = entries(self.load())[0]
        self.assertEqual(updated["extensions"], after["extensions"])

    def test_edit_entry_sets_and_clears_every_extension_type(self):
        work = {
            "name": "work",
            "description": "Fictional client work.",
            "fields": {
                "rate": {
                    "type": "decimal",
                    "filled-by": "agent",
                    "description": "Hourly rate.",
                    "journal-tag": "work-rate",
                },
                "client": {
                    "type": "text",
                    "filled-by": "agent",
                    "description": "The client.",
                    "journal-tag": "work-client",
                },
                "hours": {
                    "type": "whole-number",
                    "filled-by": "person",
                    "description": "Hours worked.",
                    "journal-tag": "work-hours",
                },
                "billed-on": {
                    "type": "date",
                    "filled-by": "person",
                    "description": "When it was billed.",
                    "journal-tag": "work-billed-on",
                },
                "billable": {
                    "type": "yes-no",
                    "filled-by": "person",
                    "description": "Whether it is billed.",
                    "journal-tag": "work-billable",
                },
                "stage": {
                    "type": "choice",
                    "values": ["draft", "sent"],
                    "filled-by": "person",
                    "description": "Billing stage.",
                    "journal-tag": "work-stage",
                },
            },
        }
        e = self.seed()
        (self.ledger / "extensions").mkdir(exist_ok=True)
        (self.ledger / "extensions/work.json").write_text(json.dumps(work) + "\n")
        manifest = self.stored("ledger.json")
        manifest["extensions"]["work"] = {"ask": False}
        dump(self.ledger / "ledger.json", manifest)
        e["extensions"] = {"fuel": None, "work": None}
        dump(self.ledger / "data/expenses/2026.json", [e])
        self.checkpoint("A fictional custom extension")
        body = self.body(e)
        self.assertEqual(
            body["proposal"]["entry"]["extensions"], {"fuel": None, "work": None}
        )
        values = {
            "rate": "12.50",
            "client": "Fictional Studio",
            "hours": 3,
            "billed-on": "2026-11-02",
            "billable": True,
            "stage": "sent",
        }
        body["proposal"]["entry"]["extensions"]["work"] = values
        self.save(e, body)
        after = entries(self.load())[0]
        self.assertEqual(after["extensions"], {"fuel": None, "work": values})
        journal = (self.view / "expense_ledger.ledger").read_text()
        for line in (
            "; work-rate: 12.50",
            "; work-client: Fictional Studio",
            "; work-hours: 3",
            "; work-billed-on: 2026-11-02",
            "; work-billable: yes",
            "; work-stage: sent",
        ):
            self.assertIn(line, journal)
        body = self.body(after)
        self.assertEqual(body["proposal"]["entry"]["extensions"]["work"], values)
        all_empty = self.body(after)
        all_empty["proposal"]["entry"]["extensions"]["work"] = dict.fromkeys(values)
        with self.assertRaisesRegex(ValueError, "must be null"):
            self.save(after, all_empty)
        body["proposal"]["entry"]["extensions"]["work"] = None
        self.save(after, body)
        self.assertEqual(
            entries(self.load())[0]["extensions"], {"fuel": None, "work": None}
        )
        for invalid in (
            {"hours": "3"},
            {"billable": "yes"},
            {"stage": "paid"},
            {"billed-on": "2026-02-30"},
            {"rate": "12.5.0"},
        ):
            with self.subTest(invalid=invalid):
                body = self.body(after)
                body["proposal"]["entry"]["extensions"]["work"] = {**values, **invalid}
                with self.assertRaises(ValueError):
                    self.save(after, body)

    def test_old_addition_and_old_correction_never_advance_latest_rule(self):
        e = self.seed(rule=True)
        drafts = Drafts(self.ledger)
        d = drafts.create("Usual payment")
        queue_usual(self.settings, drafts, d, dict(rule_id="f" * 16, date="2026-11-29"))
        self.save_add(drafts, d, d["proposal"])
        current_rule = deepcopy(self.load()[self.ledger / "data/forecast.json"][0])
        self.assertEqual(current_rule["date"], "2026-12-29")
        d = drafts.create("Older payment")
        queue_usual(self.settings, drafts, d, dict(rule_id="f" * 16, date="2026-09-29"))
        self.save_add(drafts, d, d["proposal"])
        self.assertEqual(
            self.load()[self.ledger / "data/forecast.json"][0], current_rule
        )
        body = self.body(e)
        body["proposal"]["entry"]["date"] = "2026-08-29"
        result = self.save(e, body)
        self.assertEqual(result["rule"]["status"], "kept")
        self.assertEqual(
            self.load()[self.ledger / "data/forecast.json"][0], current_rule
        )

    def test_declined_removed_rule_still_covers_its_payment(self):
        e = self.seed(rule=True)
        docs = self.load()
        rule = docs[self.ledger / "data/forecast.json"][0]
        rule.update(
            lifecycle="removed", removal={"date": "2026-10-01", "entry-ids": []}
        )
        entry = deepcopy(e)
        entry.update(id="b" * 16, date="2026-11-29")
        entry["rule"] = None
        docs[self.ledger / "data/expenses/2026.json"].append(entry)
        drafts = Drafts(self.ledger)
        draft = drafts.create("Willow monthly membership")
        draft["declined_rules"] = [rule["id"]]
        draft["client_time"] = "2026-11-30T12:00:00+00:00"
        result = addition_effects(
            self.ledger, entry["id"], draft, documents=docs, lines=[]
        )
        self.assertEqual(result["made_rules"], [])
        self.assertEqual(result["resume_rules"], [])
        self.assertEqual(len(docs[self.ledger / "data/forecast.json"]), 1)

    def test_total_outgoing_split_refund_and_incoming_repayment(self):
        code = self.stored("ledger.json")["defaultCurrency"]
        p = lambda a, n: dict(account=a, amount=n, commodity=code)
        result = payment(
            dict(
                postings=[
                    p("Expenses:Food", "100"),
                    p("Expenses:Discount", "-10"),
                    p("Assets:Cash", "-40"),
                    p("Assets:Cash", "-50"),
                ]
            )
        )
        self.assertEqual(
            result, dict(total="90 " + code, payment_account="Assets:Cash")
        )
        self.assertEqual(
            payment(
                dict(postings=[p("Expenses:Food", "-100"), p("Assets:Cash", "100")])
            )["payment_account"],
            "Assets:Cash",
        )
        accounts = {"Assets:Cash": {"kind": "cash"}, "Assets:Owed": {"kind": "person"}}
        self.assertEqual(
            payment(
                dict(postings=[p("Assets:Owed", "-100"), p("Assets:Cash", "100")]),
                accounts,
            )["payment_account"],
            "Assets:Cash",
        )


class ReceiptTests(Fixture):
    currency: str

    seed = CorrectionTests.seed
    body = CorrectionTests.body
    save = CorrectionTests.save

    def receipt(self, e, *, before_read=None, **values):
        answer = dict(
            read_ok=True,
            payment_references=["receipt-reference"],
            merchant_order_ids=None,
            payment_datetime=None,
            payee="Willow recipient",
            date=e["date"],
            amount="100.00",
            currency=self.currency,
            paying_account="Assets:Cash",
            notes=["Printed receipt detail"],
        )
        answer.update(values)
        self.set_answers(answer)
        drafts = Drafts(self.ledger)
        draft = drafts.create(
            "Usual payment",
            client_time="2026-03-02T11:00:00+05:30",
            client_zone="Asia/Kolkata",
        )
        draft.update(
            state="added",
            completed_at=agent.now(),
            result=dict(outcome="ready", entry_id=e["id"], sources=e["evidence"]),
            receipt_reading=dict(
                state="queued",
                queued_at=agent.now(),
                entry_id=e["id"],
                sources=e["evidence"],
                digests=[digest(self.ledger / source) for source in e["evidence"]],
            ),
        )
        drafts.put(draft)
        worker = self.app_worker(drafts)
        if before_read:
            before_read(drafts, draft)
        read(worker, draft)
        return drafts, drafts.get(draft["id"]), worker

    def test_receipt_fallback_records_actual_reader_once(self):
        profiles = tuple(
            tuple(parse_profile(dict(model=m)).items())
            for m in (self.settings.model, "reserve")
        )
        ids = profile_ids(profiles)
        self.settings = replace(self.settings, available_profiles=profiles, timeout=15)
        e = self.seed()
        (self.ledger / "drafts").mkdir(exist_ok=True)
        (self.ledger / "drafts/agent-selection.json").write_text(
            json.dumps(dict(add=ids[0], review=ids[0], addFallbacks=[ids[1]]))
        )
        failure = agent.AgentFailure(
            "Quota", dict(failure_kind="usage_limit", model=self.settings.model)
        )
        with patch("agent.run", side_effect=failure):
            drafts, d, worker = self.receipt(e)
        read(worker, d)
        reading = drafts.get(d["id"])["receipt_reading"]
        self.assertEqual(reading["state"], "done")
        self.assertEqual(
            [r["model"] for r in reading["runs"]], [self.settings.model, "reserve"]
        )
        self.assertEqual(len(records(self.view)), 1)

    def test_agreement_adds_details_through_correction_and_reads_filed_files(self):
        e = self.seed(order_ids=("owner-order",))
        drafts, d, worker = self.receipt(
            e, merchant_order_ids=["receipt-invoice", "owner-order", "receipt-invoice"]
        )
        self.assertEqual(d["receipt_reading"]["state"], "done")
        self.assertEqual(
            d["receipt_reading"]["result"]["changed"], ["notes", "references"]
        )
        after = entries(self.load())[0]
        self.assertEqual(after["postings"], e["postings"])
        self.assertEqual(
            after["references"],
            {
                "reference": "original-ref",
                "order-id": ["owner-order", "receipt-invoice"],
            },
        )
        self.assertIn("Receipt reference: receipt-reference", after["notes"])
        self.assertIn("Willow recipient", " ".join(after["notes"]))
        self.assertEqual(records(self.view)[-1]["receipt"]["choice"], "agree")
        self.assertIn(
            "(receipt details for " + e["id"] + ")",
            self.last_change(),
        )
        self.assertTrue(self.calls())
        self.assertFalse(
            (drafts.folder(d["id"]) / "files").exists()
            and list((drafts.folder(d["id"]) / "files").iterdir())
        )

    def test_merchant_numbers_do_not_become_payment_references(self):
        entry = self.seed(reference=None)
        _, draft, _ = self.receipt(
            entry,
            payment_references=["", " "],
            merchant_order_ids=[
                "fictional-invoice",
                "fictional-order",
                "fictional-invoice",
            ],
        )
        self.assertEqual(draft["receipt_reading"]["state"], "done")
        after = entries(self.load())[0]
        self.assertEqual(
            after["references"],
            {"reference": None, "order-id": ["fictional-invoice", "fictional-order"]},
        )

    def test_receipt_keeps_payment_and_merchant_identifiers_distinct(self):
        entry = self.seed(reference=None, order_ids=("owner-order",))
        _, draft, _ = self.receipt(
            entry,
            payment_references=["fictional-payment", "secondary-payment"],
            merchant_order_ids=["fictional-order"],
            notes=["Printed identifier with unclear purpose: fictional-detail"],
        )
        self.assertEqual(draft["receipt_reading"]["state"], "done")
        after = entries(self.load())[0]
        self.assertEqual(
            after["references"],
            {
                "reference": "fictional-payment",
                "order-id": ["owner-order", "fictional-order"],
            },
        )
        self.assertIn("Receipt reference: secondary-payment", after["notes"])
        self.assertIn(
            "Printed identifier with unclear purpose: fictional-detail", after["notes"]
        )

    def test_receipt_with_empty_identifier_groups_keeps_null_references(self):
        entry = self.seed(reference=None)
        _, draft, _ = self.receipt(
            entry, payment_references=None, merchant_order_ids=["", " "]
        )
        self.assertEqual(draft["receipt_reading"]["state"], "done")
        self.assertIsNone(entries(self.load())[0]["references"])

    def test_pending_legacy_receipt_preserves_unclassified_identifiers_as_notes(self):
        entry = self.seed(reference=None)
        drafts, draft, _ = self.receipt(entry, amount="120.00", payment_references=None)
        reading = draft["receipt_reading"]
        self.assertEqual(reading["state"], "question")
        answer = reading["answer"]
        del answer["payment_references"], answer["merchant_order_ids"]
        answer["references"] = [
            "fictional-identifier",
            "other-identifier",
            "fictional-identifier",
        ]
        drafts.put(draft)
        result = choose(self.settings, drafts, draft, "keep")
        self.assertEqual(result["receipt_reading"]["state"], "done")
        after = entries(self.load())[0]
        self.assertIsNone(after["references"])
        self.assertEqual(
            after["notes"].count("Receipt identifier: fictional-identifier"), 1
        )
        self.assertIn("Receipt identifier: other-identifier", after["notes"])
        self.assertEqual(after["postings"], entry["postings"])

    def test_receipt_note_paragraphs_are_filed_as_journal_comments(self):
        e = self.seed()
        _, draft, _ = self.receipt(
            e, notes=["First receipt detail.\n\nSecond receipt detail."]
        )
        self.assertEqual(draft["receipt_reading"]["state"], "done")
        after = entries(self.load())[0]
        self.assertIn(
            "First receipt detail.\n\nSecond receipt detail.", "\n".join(after["notes"])
        )
        journal = (self.view / "expense_ledger.ledger").read_text()
        self.assertIn(
            "    ; First receipt detail.\n    ; \n    ; Second receipt detail.", journal
        )
        _, repeated, _ = self.receipt(
            after, notes=["First receipt detail.\n\nSecond receipt detail."]
        )
        self.assertEqual(repeated["receipt_reading"]["state"], "done")
        self.assertEqual(entries(self.load())[0]["notes"], after["notes"])
        for field, value in [
            ("notes", ["Hidden\u200b detail"]),
            ("payee", "Fictional\nrecipient"),
            ("payment_references", ["Hidden\u200b payment"]),
            ("merchant_order_ids", ["Fictional\u2028order"]),
        ]:
            with (
                self.subTest(field=field),
                self.assertRaisesRegex(ValueError, "invisible or control"),
            ):
                validate_reading({field: value})

    def test_disagreement_use_or_keep_audits_choice_and_keeps_pending_after_expiry(
        self,
    ):
        self.seed()
        for choice in ("keep", "use"):
            with self.subTest(choice=choice):
                e = entries(self.load())[0]
                drafts, d, worker = self.receipt(e, date="2026-10-28", amount="120.00")
                self.assertEqual(d["receipt_reading"]["state"], "question")
                self.assertEqual(entries(self.load())[0], e)
                drafts.purge(datetime.now(timezone.utc) + timedelta(days=2))
                self.assertTrue(drafts.folder(d["id"]).exists())
                result = choose(self.settings, drafts, d, choice)
                self.assertEqual(result["receipt_reading"]["state"], "done")
                after = entries(self.load())[0]
                self.assertEqual(
                    after["date"], "2026-10-28" if choice == "use" else e["date"]
                )
                self.assertEqual(
                    after["postings"][0]["amount"],
                    "120.00" if choice == "use" else e["postings"][0]["amount"],
                )
                self.assertEqual(records(self.view)[-1]["receipt"]["choice"], choice)
                self.assertEqual(
                    choose(self.settings, drafts, result, choice)["receipt_reading"][
                        "state"
                    ],
                    "done",
                )

    def test_a_receipt_with_a_whole_amount_is_used_as_a_decimal(self):
        # The reader returns the printed amount as typed; "Use the receipt" writes it as the store's decimal.
        e = self.seed()
        drafts, d, worker = self.receipt(e, amount="500")
        self.assertEqual(d["receipt_reading"]["state"], "question")
        result = choose(self.settings, drafts, d, "use")
        self.assertEqual(result["receipt_reading"]["state"], "done")
        after = entries(self.load())[0]
        self.assertEqual(
            [p["amount"] for p in after["postings"]], ["500.00", "-500.00"]
        )

    def test_receipt_uses_the_saved_zone_before_comparing_the_printed_date(self):
        entry = self.seed(day="2026-03-02")
        printed_time = "2026-03-01 21:30 PST"
        _, unzoned, _ = self.receipt(
            entry, date="2026-03-01", payment_datetime="2026-03-01T21:30"
        )
        self.assertEqual(unzoned["receipt_reading"]["state"], "question")
        self.assertEqual(unzoned["receipt_reading"]["answer"]["date"], "2026-03-01")
        _, zoned, _ = self.receipt(
            entry, date="2026-03-01", payment_datetime=printed_time
        )
        self.assertEqual(zoned["receipt_reading"]["state"], "done")
        self.assertEqual(zoned["receipt_reading"]["answer"]["date"], "2026-03-02")
        self.assertIn(
            f"Receipt payment time: {printed_time}",
            entries(self.load())[0]["notes"],
        )

    def test_receipt_date_with_two_readings_follows_the_ledger(self):
        # The same day, as this ledger's country prints it and as another one does.
        for locale, printed in (("en-IN", "02/03/2026"), ("en-US", "03/02/2026")):
            with self.subTest(locale=locale):
                self.fresh_ledger()
                entry = self.seed(day="2026-03-02")
                manifest = self.stored("ledger.json")
                dump(self.ledger / "ledger.json", {**manifest, "locale": locale})
                _, draft, _ = self.receipt(entry, date=printed)
                reading = draft["receipt_reading"]
                self.assertEqual(reading["answer"]["date"], "2026-03-02")
                self.assertEqual(reading["state"], "done")

    def test_receipt_payment_uses_the_offsets_at_the_payment_instant(self):
        for timestamp in (
            "2026-03-08T06:30:00Z",
            "2026-03-08T07:30+01:00",
            "2026-03-08 07:30 Europe/Paris",
        ):
            with self.subTest(timestamp=timestamp):
                answer = {"date": "2026-03-08", "payment_datetime": timestamp}
                validate_reading(answer, client_zone="America/Denver")
                self.assertEqual(answer["date"], "2026-03-07")
                self.assertEqual(answer["payment_datetime"], timestamp)

    def test_receipt_choice_asks_again_after_edit_and_corrects_the_current_entry(self):
        entry = self.seed()
        self.activate_format3()
        _, draft, _ = self.receipt(entry, amount="120.00")
        version = draft["receipt_reading"]["version"]
        body = self.body(entry)
        edited = body["proposal"]["entry"]
        edited["notes"].append("Owner checked the payment")
        for row, amount in zip(edited["postings"], ("110.00", "-110.00")):
            row["amount"] = amount
        self.save(entry, body)
        current = entries(load(self.view))[0]
        self.assertEqual(draft["receipt_reading"]["state"], "question")
        self.assertEqual(
            draft["receipt_reading"]["entry_totals"], {self.currency: "100.00"}
        )

        with self.client(worker=False) as client:
            url = f"/api/drafts/{draft['id']}/receipt-choice"
            old_choice = {"choice": "use", "version": version}
            response = client.post(url, json=old_choice)
            self.assertEqual(response.status_code, 200, response.text)
            reading = response.json()["receipt_reading"]
            self.assertEqual(reading["state"], "question")
            self.assertEqual(reading["version"], entry_hash(current))
            self.assertEqual(reading["entry_totals"], {self.currency: "110.00"})
            self.assertEqual(reading["answer"]["amount"], "120.00")
            self.assertEqual(
                reading["reask"], "The entry changed. Check the updated details."
            )
            self.assertEqual(entries(load(self.view))[0], current)
            self.assertTrue((self.ledger / entry["evidence"][0]).is_file())
            self.assertEqual(len(records(self.view)), 1)

            repeated = client.post(url, json=old_choice)
            self.assertEqual(repeated.status_code, 200, repeated.text)
            self.assertEqual(repeated.json()["receipt_reading"]["state"], "question")
            response = client.post(
                url, json={"choice": "use", "version": reading["version"]}
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["receipt_reading"]["state"], "done")

        owner_edit, receipt_edit = records(self.view)
        self.assertEqual(owner_edit["after"], current)
        self.assertEqual(receipt_edit["before"], current)
        self.assertEqual(
            receipt_edit["receipt"]["entry_totals"], {self.currency: "110.00"}
        )
        self.assertEqual(receipt_edit["after"]["postings"][0]["amount"], "120.00")
        self.assertIn("Owner checked the payment", receipt_edit["after"]["notes"])
        self.assertIn("Printed receipt detail", receipt_edit["after"]["notes"])
        self.assertEqual(receipt_edit["after"]["evidence"], entry["evidence"])

    def test_restart_after_receipt_commit_recovers_the_choice_without_saving_twice(
        self,
    ):
        class Interrupted(BaseException):
            pass

        entry = self.seed()
        self.activate_format3()
        drafts, draft, _ = self.receipt(entry, amount="120.00")
        with (
            patch("receipts.finish_reading", side_effect=Interrupted),
            self.assertRaises(Interrupted),
        ):
            choose(self.settings, drafts, draft, "use")
        self.assertEqual(
            drafts.get(draft["id"])["receipt_reading"]["state"], "question"
        )
        head = self.head()
        with self.client(worker=False):
            self.assertEqual(
                drafts.get(draft["id"])["receipt_reading"]["state"], "done"
            )
        done = choose(self.settings, drafts, draft, "use")
        self.assertEqual(done["receipt_reading"]["state"], "done")
        with self.assertRaisesRegex(ValueError, "already answered"):
            choose(self.settings, drafts, draft, "keep")
        self.assertEqual(self.head(), head)
        self.assertEqual(len(records(self.view)), 1)
        self.assertEqual(entries(load(self.view))[0]["postings"][0]["amount"], "120.00")

    def test_receipt_choice_finishes_if_the_edit_settled_the_disagreement(self):
        entry = self.seed()
        drafts, draft, _ = self.receipt(entry, date="2026-10-28")
        body = self.body(entry)
        body["proposal"]["entry"]["date"] = "2026-10-28"
        self.save(entry, body)
        current = entries(self.load())[0]

        done = choose(self.settings, drafts, draft, "keep")
        self.assertEqual(done["receipt_reading"]["state"], "done")
        _, receipt_edit = records(self.view)
        self.assertEqual(receipt_edit["before"], current)
        self.assertEqual(receipt_edit["receipt"]["choice"], "agree")
        self.assertIn("Printed receipt detail", receipt_edit["after"]["notes"])
        self.assertEqual(receipt_edit["after"]["evidence"], current["evidence"])
        self.assertTrue((self.ledger / current["evidence"][0]).is_file())

    def test_a_queued_reading_follows_its_receipt_to_the_new_date(self):
        entry = self.seed()
        body = self.body(entry)
        body["proposal"]["entry"]["date"] = "2026-10-28"
        moved = "Bills/2026-10-28/Willow.png"

        def move(drafts, draft):
            self.save(entry, body)
            self.assertFalse((self.ledger / entry["evidence"][0]).exists())

        _, draft, _ = self.receipt(entry, before_read=move, date="2026-10-28")
        self.assertEqual(draft["receipt_reading"]["state"], "done")
        self.assertEqual(draft["receipt_reading"]["sources"], [moved])
        after = entries(self.load())[0]
        self.assertEqual(after["evidence"], [moved])
        self.assertIn("Printed receipt detail", after["notes"])

    def test_a_queued_reading_ends_when_its_receipt_was_removed(self):
        entry = self.seed()

        def remove(drafts, draft):
            self.save(entry, dict(self.body(entry), sources=[]))

        with patch("agent.run", side_effect=AssertionError("Nothing to read")):
            _, draft, _ = self.receipt(entry, before_read=remove)
        self.assertEqual(draft["receipt_reading"]["state"], "dismissed")
        self.assertEqual(
            draft["receipt_reading"]["message"],
            "The receipt is no longer attached to this entry.",
        )

    def test_a_waiting_question_ends_when_an_edit_settles_it(self):
        entry = self.seed()
        self.activate_format3()
        _, draft, _ = self.receipt(entry, amount="120.00")
        self.assertEqual(draft["receipt_reading"]["state"], "question")
        with (
            patch("daily_refresh.DailyRefresh.tick"),
            patch("agent.run", side_effect=AssertionError("Receipt was read twice")),
            self.client() as client,
        ):
            drafts = client.app.state.drafts

            def correct(entry, amount):
                body = self.body(entry)
                rows = body["proposal"]["entry"]["postings"]
                rows[0]["amount"], rows[1]["amount"] = amount, "-" + amount
                response = client.post(
                    f"/api/entries/{entry['id']}/corrections/{secrets.token_hex(16)}",
                    json=body,
                )
                self.assertEqual(response.status_code, 200, response.text)
                return entries(load(self.view))[0]

            def settled(ready):
                with drafts.changed:
                    self.assertTrue(
                        drafts.changed.wait_for(
                            lambda: ready(drafts.get(draft["id"])["receipt_reading"]),
                            timeout=30,
                        )
                    )
                return drafts.get(draft["id"])["receipt_reading"]

            current = correct(entry, "110.00")
            reading = settled(lambda r: r["version"] == entry_hash(current))
            self.assertEqual(reading["state"], "question")
            self.assertEqual(reading["entry_totals"], {self.currency: "110.00"})
            self.assertEqual(
                reading["reask"], "The entry changed. Check the updated details."
            )
            correct(current, "120.00")
            settled(lambda r: r["state"] == "done")
        after = entries(load(self.view))[0]
        self.assertEqual(after["postings"][0]["amount"], "120.00")
        self.assertIn("Printed receipt detail", after["notes"])
        self.assertEqual(records(self.view)[-1]["receipt"]["choice"], "agree")

    def test_files_cannot_change_while_their_correction_is_saving(self):
        entry = self.seed()
        with self.client(worker=False) as client:
            drafts = client.app.state.drafts
            identity = client.post(
                "/api/entries/" + entry["id"] + "/correction-form"
            ).json()["id"]
            url = "/api/drafts/" + identity
            token = client.post(url + "/claim", json={}).json()["claim_token"]

            def upload():
                return client.post(
                    url + "/files",
                    files={"files": ("Receipt.png", png(), "image/png")},
                    data={"claim_token": token},
                )

            first = upload()
            self.assertEqual(first.status_code, 201, first.text)
            file = first.json()["files"][0]["id"]
            draft = drafts.get(identity)
            draft["correction_save"] = "e" * 32
            drafts.put(draft)
            remove = f"{url}/files/{file}?claim_token={token}"
            for response in (upload(), client.delete(remove)):
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn("Save has started", response.json()["detail"])
            self.assertEqual([f["id"] for f in drafts.get(identity)["files"]], [file])
            draft = drafts.get(identity)
            del draft["correction_save"]
            drafts.put(draft)
            self.assertEqual(client.delete(remove).status_code, 200)

    def test_unreadable_and_unsafe_evidence_change_nothing(self):
        e = self.seed()
        drafts, d, worker = self.receipt(e, read_ok=False)
        self.assertEqual(d["receipt_reading"]["state"], "unreadable")
        self.assertEqual(records(self.view), [])
        for source in ["../outside.png", "Bills/../outside.png", "/tmp/outside.png"]:
            with self.assertRaises(ValueError):
                safe_evidence(self.ledger, source)
        (self.ledger / "Bills/link.png").symlink_to(self.ledger / e["evidence"][0])
        with self.assertRaisesRegex(ValueError, "symlink"):
            safe_evidence(self.ledger, "Bills/link.png")
        (self.ledger / "Bills/link.png").unlink()
        outside = self.base / "outside"
        outside.mkdir()
        (self.ledger / "Bills/linked").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            safe_evidence(self.ledger, "Bills/linked/file.png")

    def test_split_refusal_and_statement_locks(self):
        e = self.seed()
        e["postings"][0]["amount"] = "50.00"
        e["postings"].insert(1, deepcopy(e["postings"][0]))
        dump(self.ledger / "data/expenses/2026.json", [e])
        self.checkpoint("Split fixture")
        drafts, d, worker = self.receipt(e, amount="120.00")
        before, changes = self.bytes(), self.changes()
        with self.assertRaisesRegex(ValueError, "split payment"):
            choose(self.settings, drafts, d, "use")
        self.assertEqual(self.bytes(), before)
        self.assertEqual(self.changes(), changes)
        choose(self.settings, drafts, d, "keep")
        self.assertEqual(entries(self.load())[0]["postings"], e["postings"])

    def test_conversion_refusal_and_agreement_resume_without_another_read(self):
        e = self.seed()
        declarations = self.load()[self.ledger / "data/accounts.json"]
        foreign = next(c for c in declarations["commodities"] if c != self.currency)
        e["postings"][0].update(
            amount="20.00",
            commodity=foreign,
            cost=dict(amount="100.00", commodity=self.currency, per="total"),
        )
        dump(self.ledger / "data/expenses/2026.json", [e])
        self.checkpoint("Fictional conversion")
        drafts, d, worker = self.receipt(e, amount="120.00")
        client = TestClient(create_app(self.settings, start_worker=False))
        self.addCleanup(client.close)
        refusal = client.post(
            f"/api/drafts/{d['id']}/receipt-choice", json={"choice": "use"}
        )
        self.assertEqual(refusal.status_code, 409, refusal.text)
        self.assertEqual(refusal.json()["detail"]["kind"], "receipt_edit_required")
        self.assertIn(
            "Use Edit entry to allocate it, or Keep the entry.",
            refusal.json()["detail"]["message"],
        )
        choose(self.settings, drafts, d, "keep")
        e = entries(self.load())[0]
        with patch(
            "receipts.choose", side_effect=RuntimeError("interrupted before correction")
        ):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.receipt(e, amount="100.00")
        queued = next(
            x for x in drafts.all() if x["receipt_reading"]["state"] == "ready"
        )
        with patch("agent.run", side_effect=AssertionError("Receipt was read twice")):
            read(worker, queued)
        self.assertEqual(drafts.get(queued["id"])["receipt_reading"]["state"], "done")

    def test_foreign_receipt_agrees_with_the_expense_at_a_planned_conversion(self):
        entry = self.seed()
        entry["postings"][0].update(
            amount="10.00",
            commodity="USD",
            cost=dict(amount="1000.00", commodity="INR", per="total"),
        )
        entry["postings"][1]["amount"] = "-1000.00"
        dump(self.ledger / "data/expenses/2026.json", [entry])
        self.checkpoint("Fictional planned conversion")
        _, draft, _ = self.receipt(entry, amount="10.00", currency="USD")
        self.assertEqual(draft["receipt_reading"]["state"], "done")
        self.assertEqual(entries(self.load())[0]["postings"], entry["postings"])
        self.assertEqual(records(self.view)[-1]["receipt"]["choice"], "agree")

        current = entries(self.load())[0]
        drafts, draft, _ = self.receipt(
            current, amount="10.00", currency="USD", date="2026-10-28"
        )
        self.assertEqual(draft["receipt_reading"]["state"], "question")
        self.assertEqual(
            choose(self.settings, drafts, draft, "use")["receipt_reading"]["state"],
            "done",
        )
        self.assertEqual(entries(self.load())[0]["postings"], entry["postings"])

    def test_active_receipt_cannot_be_discarded_and_missing_record_keeps_worker_alive(
        self,
    ):
        e = self.seed()
        with self.client(worker=False) as client:
            drafts = client.app.state.drafts
            d = drafts.create("Receipt lifecycle")
            d.update(
                state="added",
                completed_at=agent.now(),
                result=dict(outcome="ready", entry_id=e["id"]),
                receipt_reading=dict(
                    state="reading",
                    queued_at=agent.now(),
                    entry_id=e["id"],
                    sources=e["evidence"],
                ),
            )
            drafts.put(d)
            response = client.delete("/api/drafts/" + d["id"])
            self.assertEqual(response.status_code, 409)
            d["receipt_reading"]["state"] = "question"
            drafts.put(d)
            # Financial entries leave the Queue, including receipt follow-ups.
            self.assertEqual(client.delete("/api/drafts/" + d["id"]).status_code, 409)
            self.assertFalse(drafts.get(d["id"]).get("trashed_at"))
        vanished = threading.Event()

        def missing(worker, draft):
            shutil.rmtree(worker.drafts.folder(draft["id"]))
            vanished.set()
            raise FileNotFoundError("removed temporary receipt record")

        with patch("receipts.read", side_effect=missing), self.client() as client:
            drafts = client.app.state.drafts
            d = drafts.create("Receipt recovery")
            d.update(
                state="added",
                completed_at=agent.now(),
                result=dict(outcome="ready", entry_id=e["id"]),
                receipt_reading=dict(
                    state="queued",
                    queued_at=agent.now(),
                    entry_id=e["id"],
                    sources=e["evidence"],
                ),
            )
            drafts.put(d)
            client.app.state.worker.wake.set()
            self.assertTrue(vanished.wait(5))
            client.app.state.worker.thread.join(0.2)
            self.assertTrue(client.app.state.worker.thread.is_alive())

    def test_usual_saves_without_agent_then_queues_reading_and_pause_blocks_it(self):
        e = self.seed(rule=True)
        drafts = Drafts(self.ledger)
        d = drafts.create("Usual payment")
        folder = drafts.folder(d["id"]) / "files"
        file = folder / "receipt.png"
        file.write_bytes(png())
        d["files"] = [
            dict(
                id="b" * 32,
                name=file.name,
                extension=".png",
                original_name="Receipt.png",
                media_type="image/png",
                size=file.stat().st_size,
            )
        ]
        queue_usual(self.settings, drafts, d, dict(rule_id="f" * 16, date="2026-11-29"))
        with patch("agent.run", side_effect=AssertionError("Addition called agent")):
            result = self.save_add(drafts, d, d["proposal"])
            drafts.completed(d, result)
        self.assertEqual(d["receipt_reading"]["state"], "queued")
        self.assertTrue(
            all((self.ledger / p).is_file() for p in d["receipt_reading"]["sources"])
        )
        worker = self.app_worker(drafts)
        worker.pause.fail("auth")
        self.assertTrue(worker.pause.blocked())
        self.assertEqual(drafts.get(d["id"])["receipt_reading"]["state"], "queued")
        worker.pause.success()
        worker.retry_interval = 0.01
        answer = dict(
            read_ok=True,
            payment_references=["saved-reference"],
            merchant_order_ids=None,
            payment_datetime=None,
            payee=None,
            date="2026-11-29",
            amount="100.00",
            currency=self.currency,
            paying_account="Assets:Cash",
            notes=None,
        )
        with (
            patch("agent.run", return_value=(answer, {})) as run,
            patch.object(worker.daily_refresh, "tick"),
        ):
            worker.start()
            try:
                with drafts.changed:
                    done = drafts.changed.wait_for(
                        lambda: (
                            drafts.get(d["id"])["receipt_reading"]["state"] == "done"
                        ),
                        timeout=180,
                    )
                self.assertTrue(done)
                self.assertEqual(run.call_count, 1)
                self.assertIsNone(drafts.get(d["id"])["waiting"])
            finally:
                worker.close()
