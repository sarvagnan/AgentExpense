from datetime import datetime, timedelta, timezone
import secrets
import time
import unittest
from unittest.mock import patch
from support import FORMAT3, Fixture, format2_only, png, ready


class RecoveryTests(Fixture):
    def discard_after_intent(self, client, identity, during, submit):
        from ledger_writer import Session
        from read_cache import committed_inputs

        service = client.app.state.retention
        plan = Session.plan

        def intercept(session, *args, checks=(), **kwargs):
            def after_intent(_plan):
                self.assertTrue(list(service.settle_folder.glob("*.json")))
                during()

            return plan(session, *args, checks=(*checks, after_intent), **kwargs)

        with patch.object(Session, "plan", intercept):
            submit()
        _, _, lines, _, _ = committed_inputs(self.ledger, paths=[], audit=True)
        self.assertTrue(
            any(
                row.get("retention_action") == "queue-trashed"
                and row["selected"] == [identity]
                for row in lines
            )
        )
        current = service.drafts.get(identity, include_discarded=True)
        self.assertTrue(current.get("trashed_at"), current)

    @unittest.skipUnless(FORMAT3, "format 3 retention intents")
    def test_expiry_blocks_autosave_after_the_intent(self):
        with self.client(worker=False) as client:
            identity = self.create(client, upload=False)
            service = client.app.state.retention
            service.clock = lambda: datetime.now(timezone.utc) + timedelta(days=2)
            statuses = []
            self.discard_after_intent(
                client,
                identity,
                lambda: statuses.append(
                    client.patch(
                        "/api/drafts/" + identity, json={"text": "Late words"}
                    ).status_code
                ),
                lambda: service.sweep(force=True),
            )
            self.assertEqual(statuses, [409])
            another = self.create(client, upload=False)
            revision = self.head()
            with (
                patch(
                    "format3_activation.atomic_write",
                    side_effect=ValueError("Intent refused"),
                ),
                self.assertRaisesRegex(ValueError, "Intent refused"),
            ):
                service.sweep(force=True)
            self.assertNotIn("discard_requested", service.drafts.get(another))
            self.assertEqual(self.head(), revision)

    @unittest.skipUnless(FORMAT3, "format 3 retention intents")
    def test_claim_expiry_during_discard_does_not_undo_the_receipt(self):
        with self.client(worker=False) as client:
            identity = self.create(client, upload=False)
            service = client.app.state.retention
            draft = service.drafts.get(identity)
            draft["state"] = "queued"
            token = service.drafts.claim(draft)
            service.drafts.put(draft)
            path = "/api/drafts/" + identity

            def expire_claim():
                service.drafts.clock = lambda: (
                    datetime.now(timezone.utc) + timedelta(hours=2)
                )
                self.assertEqual(client.get("/api/drafts").status_code, 200)
                self.assertNotIn(
                    "claim", service.drafts.get(identity, release_expired_claim=False)
                )

            self.discard_after_intent(
                client,
                identity,
                expire_claim,
                lambda: self.assertEqual(
                    client.request(
                        "DELETE", path, json={"claim_token": token}
                    ).status_code,
                    204,
                ),
            )

    @unittest.skipUnless(FORMAT3, "format 3 startup retention")
    def test_first_queue_read_finishes_cleanup_after_a_saved_time_limit(self):
        with self.client(worker=False) as client:
            identity = self.create(client, upload=False)
            service = client.app.state.retention
            draft = service.drafts.get(identity)
            draft["updated_at"] = (
                datetime.now(timezone.utc) - timedelta(hours=18)
            ).isoformat()
            service.drafts.put(draft)
            values = dict(delete_days=7, trash_days=7, saved_hours=12)
            preview = client.post("/api/settings/retention-preview", json=values).json()
            with patch.object(service, "sweep") as missed_cleanup:
                response = client.post(
                    "/api/retention/operations/" + secrets.token_hex(16),
                    json=dict(
                        action="settings",
                        limits=values,
                        confirmation_token=preview["confirmation_token"],
                    ),
                )
            self.assertEqual(response.status_code, 200, response.text)
            missed_cleanup.assert_called_once()
            self.assertFalse(service.drafts.get(identity).get("trashed_at"))
        with self.client() as client:
            self.assertEqual(client.get("/api/drafts").json(), [])
            self.assertEqual(
                client.get("/api/trash").json()["items"][0]["id"], identity
            )

    @unittest.skipUnless(FORMAT3, "format 3 retention receipt lookup")
    def test_statement_discard_refuses_while_the_store_is_in_maintenance(self):
        with self.client(worker=False) as client:
            with patch(
                "ledger_writer.store", side_effect=ValueError("Ledger in maintenance")
            ):
                response = client.delete("/api/statements/" + secrets.token_hex(16))
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(response.json()["detail"], "Ledger in maintenance")

    @unittest.skipUnless(FORMAT3, "format 3 retention intents")
    def test_retention_restart_clears_uncommitted_marker_and_intent(self):
        from format3_activation import atomic_write

        class Interrupted(BaseException):
            pass

        with self.client(worker=False) as client:
            service = client.app.state.retention
            for after_intent in (False, True):
                identity = self.create(client, upload=False)
                operation = secrets.token_hex(16)
                draft = service.drafts.get(identity)
                draft["discard_requested"] = operation
                service.drafts.put(draft)
                if after_intent:

                    def write_then_stop(path, data):
                        atomic_write(path, data)
                        raise Interrupted

                    with (
                        patch(
                            "format3_activation.atomic_write",
                            side_effect=write_then_stop,
                        ),
                        self.assertRaises(Interrupted),
                    ):
                        service.operate(
                            operation, dict(action="queue-discard", item_id=identity)
                        )
                self.assertEqual(
                    (service.settle_folder / (operation + ".json")).exists(),
                    after_intent,
                )
            before = self.head()
        with self.client() as client:
            service = client.app.state.retention
            self.assertFalse(list(service.settle_folder.glob("*.json")))
            self.assertEqual(self.head(), before)
            self.assertEqual(len(service.drafts.all()), 2)
            for draft in service.drafts.all():
                self.assertNotIn("discard_requested", draft)
                self.assertEqual(draft["state"], "editing")

    @unittest.skipUnless(FORMAT3, "format 3 retention intents")
    def test_retention_receipt_replays_even_when_runtime_fails_after_commit(self):
        from format3_activation import sync

        with self.client(worker=False) as client:
            identity = self.create(client, upload=False)
            service = client.app.state.retention
            operation = secrets.token_hex(16)
            headers = {"X-Retention-Operation": operation}
            path = "/api/drafts/" + identity
            with patch.object(service, "runtime", side_effect=OSError("after commit")):
                self.assertEqual(client.delete(path, headers=headers).status_code, 204)
            self.assertTrue((service.settle_folder / (operation + ".json")).exists())
            self.assertEqual(
                service.drafts.get(identity)["discard_requested"], operation
            )
            revision = self.head()
            folder = service.drafts.folder(identity)

            def stop_before_cleanup(target):
                sync(target)
                if target == folder:
                    raise OSError("before intent cleanup")

            with patch("format3_activation.sync", side_effect=stop_before_cleanup):
                self.assertEqual(client.delete(path, headers=headers).status_code, 204)
            self.assertTrue((service.settle_folder / (operation + ".json")).exists())
            self.assertEqual(client.delete(path, headers=headers).status_code, 204)
            self.assertEqual(self.head(), revision)
            self.assertFalse(list(service.settle_folder.glob("*.json")))
            self.assertTrue(
                service.drafts.get(identity, include_discarded=True)["trashed_at"]
            )
            self.assertEqual(client.post(path + "/restore").status_code, 200)
            replay = client.delete(path, headers=headers)
            self.assertEqual(replay.status_code, 200, replay.text)
            self.assertEqual(replay.json(), {"trashed": False})
            self.assertFalse(service.drafts.get(identity).get("trashed_at"))
            self.assertEqual(
                client.delete(
                    path, headers={"X-Retention-Operation": secrets.token_hex(16)}
                ).status_code,
                204,
            )
            self.assertTrue(
                service.drafts.get(identity, include_discarded=True)["trashed_at"]
            )

    @unittest.skipUnless(FORMAT3, "format 3 Trash versions")
    def test_replaced_queue_trash_item_refuses_old_restore_and_remove(self):
        with self.client(worker=False) as client:
            identity = self.create(client, upload=False)
            path = "/api/drafts/" + identity
            self.assertEqual(client.delete(path).status_code, 204)
            version = client.get("/api/trash").json()["items"][0]["version"]
            self.assertEqual(client.post(path + "/restore").status_code, 200)
            self.assertEqual(client.delete(path).status_code, 204)
            revision = self.head()
            for body in (
                dict(action="queue-restore", item_id=identity, version=version),
                dict(action="remove", items=[identity], versions={identity: version}),
            ):
                response = client.post(
                    "/api/retention/operations/" + secrets.token_hex(16), json=body
                )
                self.assertEqual(response.status_code, 409, response.text)
                self.assertIn("Trash item changed", response.json()["detail"])
            self.assertEqual(self.head(), revision)
            self.assertEqual(
                client.get("/api/trash").json()["items"][0]["id"], identity
            )

    @unittest.skipUnless(FORMAT3, "format 3 retention intents")
    def test_retention_restart_between_two_receipt_cancellations(self):
        class Interrupted(BaseException):
            pass

        self.set_answers({**ready(new=False), "attachment-names": []})
        with self.client() as client:
            identity = self.create(client, upload=False)
            self.save(client, identity)
            added = self.wait(client, identity, "added")["result"]["entry_id"]
        with self.client(worker=False) as client:
            service = client.app.state.retention
            extra = self.create(client, upload=False)
            ids = sorted((identity, extra))
            for item in ids:
                record = service.drafts.get(item)
                record["receipt_reading"] = dict(entry_id=added, state="question")
                service.drafts.put(record)
            version = client.get(f"/api/entries/{added}/retention").json()["version"]
            operation = secrets.token_hex(16)
            runtime = service.runtime

            def apply_one(changes):
                if changes[0]["id"] == ids[1]:
                    raise Interrupted
                runtime(changes)

            with (
                patch.object(service, "runtime", side_effect=apply_one),
                self.assertRaises(Interrupted),
            ):
                service.operate(
                    operation, dict(action="delete", entry_id=added, version=version)
                )
            self.assertEqual(
                service.drafts.get(ids[0])["receipt_reading"]["state"], "cancelled"
            )
            self.assertEqual(
                service.drafts.get(ids[1])["receipt_reading"]["state"], "question"
            )
            revision = self.head()
        with self.client() as client:
            service = client.app.state.retention
            self.assertEqual(self.head(), revision)
            self.assertEqual(service.drafts.get(identity)["state"], "added")
            for item in ids:
                self.assertEqual(
                    service.drafts.get(item)["receipt_reading"]["state"], "cancelled"
                )
            self.assertFalse(list(service.settle_folder.glob("*.json")))

    @unittest.skipUnless(FORMAT3, "format 3 retention intents")
    def test_retention_restart_finishes_removing_parked_uploads(self):
        from shutil import rmtree

        with self.client(worker=False) as client:
            identity = self.create(client)
            service = client.app.state.retention
            operation = secrets.token_hex(16)
            intent = service.settle_folder / (operation + ".json")
            parked = intent.with_suffix(f".{identity}.removed")
            self.assertEqual(client.delete("/api/drafts/" + identity).status_code, 204)

            def interrupt_removal(
                path, ignore_errors=False, *, onexc=None, dir_fd=None
            ):
                if path == parked:
                    raise OSError("interrupted upload cleanup")
                return rmtree(
                    path, ignore_errors=ignore_errors, onexc=onexc, dir_fd=dir_fd
                )

            with patch("shutil.rmtree", side_effect=interrupt_removal):
                response = client.post(
                    "/api/retention/operations/" + operation,
                    json=dict(action="remove", items=[identity]),
                )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(intent.exists())
            self.assertTrue(list((parked / "files").iterdir()))
            self.assertFalse(service.drafts.folder(identity).exists())
            revision = self.head()
        with self.client() as client:
            self.assertEqual(self.head(), revision)
            self.assertEqual(client.get("/api/trash").json()["items"], [])
            self.assertFalse(parked.exists())
            self.assertFalse(intent.exists())

    def test_discard_restore_words_answers_files_and_purge(self):
        with self.client(worker=False) as client:
            identity = self.create(client, "Words to keep")
            records = client.app.state.drafts
            draft = records.get(identity)
            draft.update(
                state="question",
                questions=[
                    dict(
                        question="Which bank?",
                        answer=None,
                        asked_at=datetime.now(timezone.utc).isoformat(),
                    )
                ],
            )
            records.put(draft)
            response = client.patch(
                f"/api/drafts/{identity}/unsent-answer",
                json={"question_index": 0, "answer": "Savings Account still typing"},
            )
            self.assertEqual(response.status_code, 200)
            before = records.get(identity)
            file = before["files"][0]
            path = records.folder(identity) / "files" / file["name"]
            self.assertEqual(client.delete(f"/api/drafts/{identity}").status_code, 204)
            self.assertTrue(client.get(f"/api/drafts/{identity}").json()["trashed_at"])
            self.assertEqual(client.get("/api/drafts?include_added=true").json(), [])
            self.assertTrue(path.exists())
            restored = client.post(f"/api/drafts/{identity}/restore").json()
            for key in ("id", "text", "pieces", "files", "questions", "unsent_answer"):
                self.assertEqual(restored[key], before[key])
            self.assertEqual(restored["state"], "editing")
            self.assertEqual(
                restored["unsent_answer"]["answer"], "Savings Account still typing"
            )
            self.assertEqual(
                client.get(f"/api/drafts/{identity}/files/{file['id']}").content, png()
            )
            client.delete(f"/api/drafts/{identity}")
            from audit import records as audit_records

            line = audit_records(self.view)[-1]
            self.assertEqual(
                (line["retention_action"], line["selected"], line["details"]["text"]),
                ("queue-trashed", [identity], "Words to keep"),
            )
            retention = client.app.state.retention
            retention.clock = lambda: datetime.now(timezone.utc) + timedelta(days=8)
            # A concurrent ledger reader can defer the nonblocking sweep.
            deadline = time.monotonic() + 10
            while True:
                retention.sweep(force=True)
                if (
                    not records.folder(identity).exists()
                    or time.monotonic() >= deadline
                ):
                    break
                time.sleep(0.05)
            self.assertFalse(records.folder(identity).exists())
            self.assertEqual(
                client.post(f"/api/drafts/{identity}/restore").status_code, 409
            )

    def test_discard_working_rejected_added_never_changes_ledger_and_restart_hides(
        self,
    ):
        with self.client(worker=False) as client:
            identity = self.create(client)
            records = client.app.state.drafts
            draft = records.get(identity)
            draft["state"] = "working"
            records.put(draft)
            self.assertEqual(client.delete(f"/api/drafts/{identity}").status_code, 409)
            draft.update(
                state="added",
                completed_at=datetime.now(timezone.utc).isoformat(),
                result={"entry_id": "existing"},
            )
            records.put(draft)
            before = self.bytes()
            self.assertEqual(client.delete(f"/api/drafts/{identity}").status_code, 409)
            self.assertEqual(len(records.all()), 1)
            self.assertEqual(self.bytes(), before)
            draft = records.get(identity)
            draft["state"] = "queued"
            records.put(draft)
            client.delete(f"/api/drafts/{identity}")
        with self.client(worker=False) as client:
            self.assertEqual(client.app.state.drafts.all(), [])
            self.assertEqual(
                client.post(f"/api/drafts/{identity}/restore").json()["state"],
                "editing",
            )

    def test_unsent_answer_identity_and_send_cleanup(self):
        with self.client(worker=False) as client:
            identity = self.create(client, upload=False)
            path = f"/api/drafts/{identity}"
            self.assertEqual(
                client.patch(
                    path + "/unsent-answer",
                    json={"question_index": 0, "answer": "Savings Account"},
                ).status_code,
                409,
            )
            draft = client.app.state.drafts.get(identity)
            draft.update(
                state="question",
                questions=[
                    dict(
                        question="Which bank?",
                        answer=None,
                        asked_at=datetime.now(timezone.utc).isoformat(),
                    )
                ],
            )
            client.app.state.drafts.put(draft)
            self.assertEqual(
                client.patch(
                    path + "/unsent-answer",
                    json={"question_index": 1, "answer": "wrong question"},
                ).status_code,
                409,
            )
            self.assertEqual(
                client.patch(
                    path + "/unsent-answer", json={"question_index": 0, "answer": ""}
                ).status_code,
                200,
            )
            client.patch(
                path + "/unsent-answer",
                json={"question_index": 0, "answer": "Savings Account"},
            )
            self.assertEqual(
                client.get(path).json()["unsent_answer"]["answer"], "Savings Account"
            )
            response = client.post(path + "/answer", json={"answer": "Savings Account"})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("unsent_answer", response.json())
            self.assertEqual(
                response.json()["questions"][0]["answer"], "Savings Account"
            )

    def test_cancel_upload_before_and_after_arrival_and_duplicate_request(self):
        with self.client(worker=False) as client:
            identity = self.create(client, upload=False)
            path = f"/api/drafts/{identity}"
            first, second = "a" * 32, "b" * 32
            upload = lambda token: client.post(
                path + "/files",
                files=[("files", ("receipt.png", png(), "image/png"))],
                data={"upload_id": token},
            )
            self.assertEqual(client.delete(path + "/uploads/" + first).status_code, 200)
            self.assertEqual(upload(first).json()["files"], [])
            response = upload(second)
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json()["files"][0]["id"], second)
            self.assertEqual(len(upload(second).json()["files"]), 1)
            self.assertEqual(
                client.delete(path + "/uploads/" + second).json()["files"], []
            )
            self.assertEqual(upload(second).json()["files"], [])
            self.assertEqual(
                list((client.app.state.drafts.folder(identity) / "files").iterdir()), []
            )
            self.assertEqual(
                client.delete(path + "/uploads/not-a-token").status_code, 422
            )

    def test_text_only_autosave_retains_revision_for_storage_denial_recovery(self):
        with self.client(worker=False) as client:
            response = client.post(
                "/api/drafts",
                json={"text": "petrol 300", "pieces": None, "client_updated_at": 100},
            )
            self.assertEqual(response.status_code, 201)
            identity = response.json()["id"]
            self.assertEqual(response.json()["client_updated_at"], 100)
            self.assertEqual(response.json()["files"], [])
            response = client.patch(
                f"/api/drafts/{identity}",
                json={"text": "petrol 350", "client_updated_at": 200},
            )
            self.assertEqual(response.status_code, 200)
            recovered = client.get("/api/drafts?include_added=true").json()[0]
            self.assertEqual(
                (recovered["text"], recovered["client_updated_at"]), ("petrol 350", 200)
            )

    def test_record_only_commit_keeps_autosave_responsive(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        from outcomes import OutcomeTransaction
        from support import ready

        answer = ready()
        answer.update(
            status="not_expense", entry=None, explanation="A note, not an expense"
        )
        self.set_answers(answer)
        entered, release = threading.Event(), threading.Event()
        apply = "apply_sqlite" if FORMAT3 else "apply_record"
        original = getattr(OutcomeTransaction, apply)

        def held(transaction, writer):
            entered.set()
            release.wait()
            return original(transaction, writer)

        with (
            patch.object(OutcomeTransaction, apply, held),
            self.client() as client,
        ):
            with ThreadPoolExecutor(max_workers=1) as requests:
                try:
                    identity = self.create(client, "A note", upload=False)
                    self.save(client, identity)
                    self.assertTrue(entered.wait(180))

                    def autosave():
                        self.assertEqual(
                            client.get("/api/drafts/" + identity).json()["state"],
                            "added",
                        )
                        response = client.post(
                            "/api/drafts",
                            json={"text": "New words during audit commit"},
                        )
                        self.assertEqual(response.status_code, 201, response.text)
                        editing = response.json()["id"]
                        response = client.patch(
                            "/api/drafts/" + editing,
                            json={"text": "Newer words during audit commit"},
                        )
                        self.assertEqual(response.status_code, 200, response.text)
                        self.assertEqual(
                            client.get("/api/drafts/" + editing).json()["text"],
                            "Newer words during audit commit",
                        )

                    # The timeout only guards a deadlock. Completion before release
                    # proves audit verification does not hold the draft mutex.
                    requests.submit(autosave).result(timeout=180)
                    self.assertFalse(release.is_set())
                finally:
                    release.set()

    @format2_only("format2-transaction")
    def test_committed_outcome_recovery_cleans_up_sidecar_backups(self):
        import json
        from audit import append, audit_path, records
        from drafts import Drafts
        from ledger_lock import ledger_lock
        from outcomes import OutcomeTransaction, draft_event
        from transactions import _SIDECAR_MIN_BYTES

        drafts = Drafts(self.ledger)
        draft = drafts.create("Large audit outcome recovery test")
        record = draft_event(draft, "not_expense")
        # Grow the audit file beyond _SIDECAR_MIN_BYTES so snapshot() writes a sidecar backup.
        audit_file = audit_path(self.ledger, record)
        seed_draft = drafts.create("Seed audit padding " + ("x" * 2048))
        while not audit_file.exists() or audit_file.stat().st_size < _SIDECAR_MIN_BYTES:
            append(self.ledger, draft_event(seed_draft, "not_expense"))
        self.checkpoint("Seed large audit file for sidecar backup test")

        tx = OutcomeTransaction(self.settings, drafts, draft, record)
        message = (
            f"Record dashboard draft outcome: not_expense\n\n"
            f"{tx.marker}\nDraft: {draft['id']}\nAdded-by: dashboard audit recorder"
        )

        # Simulate an abrupt crash after make_commit succeeds, leaving journal + sidecar behind.
        with (
            patch.object(
                tx, "finish_commit", side_effect=RuntimeError("crash after commit")
            ),
            patch.object(tx, "rollback") as skipped_rollback,
            ledger_lock(self.ledger) as fd,
            self.assertRaisesRegex(RuntimeError, "crash after commit"),
        ):
            tx.commit_record(fd, record, message)
        skipped_rollback.assert_called_once()

        draft_dir = drafts.folder(draft["id"])
        self.assertTrue(tx.journal.exists())
        saved_journal = json.loads(tx.journal.read_text())
        backups = [
            info["backup"]
            for info in saved_journal["files"].values()
            if isinstance(info, dict) and "backup" in info
        ]
        self.assertTrue(backups, "expected >= 16 KiB rollback sidecar backup")
        for backup_name in backups:
            self.assertTrue((draft_dir / backup_name).exists())

        # Unrelated sibling files in the draft directory must never be deleted even if named in a malformed journal.
        sibling = draft_dir / "keep-sibling.txt"
        sibling.write_text("preserve me", encoding="utf-8")
        saved_journal["files"]["malformed"] = {"backup": sibling.name}
        tx.journal.write_text(json.dumps(saved_journal), encoding="utf-8")

        # Recovery sees the outcome is already committed and removes both sidecar(s) and journal.
        OutcomeTransaction(self.settings, drafts, draft, record).recover_record()
        self.assertFalse(tx.journal.exists())
        for backup_name in backups:
            self.assertFalse((draft_dir / backup_name).exists())
        self.assertFalse(list(draft_dir.glob(f"{tx.journal.stem}.bak.*")))
        self.assertTrue(sibling.exists(), "unrelated sibling file must be preserved")
        self.assertTrue(any(row["id"] == record["id"] for row in records(self.ledger)))
