from datetime import datetime, timedelta, timezone
import secrets
import time
from unittest.mock import patch
from support import external_locks, Fixture, png


class RecoveryTests(Fixture):
    def test_startup_answers_while_another_program_holds_the_ledger(self):
        with self.client(worker=False) as client:
            identity = self.create(client, upload=False)
        recovered = []
        with (
            external_locks(self.ledger / ".lock") as release,
            patch("format3_server.finish_drafts", lambda *_: recovered.append(True)),
        ):
            with self.client() as client:
                health = client.get("/api/health")
                self.assertEqual(health.status_code, 503, health.text)
                self.assertIn("The ledger is busy", health.json()["detail"])
                self.assertEqual(client.get("/api/data-status").status_code, 200)
                self.assertEqual(client.get("/api/drafts").status_code, 503)
                refused = client.post("/api/drafts", json={"text": "tea"})
                self.assertEqual(refused.status_code, 409, refused.text)
                self.assertEqual(recovered, [])
                release()
                deadline = time.monotonic() + 30
                while client.get("/api/health").status_code != 200:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.02)
                self.assertEqual(recovered, [True])
                self.assertEqual(
                    [d["id"] for d in client.get("/api/drafts").json()], [identity]
                )
                self.create(client, "tea", upload=False)

    def test_failed_recovery_after_a_wait_stops_the_server(self):
        self.activate_format3()
        failures = []

        def damaged(*_):
            raise ValueError("Damaged item")

        with (
            external_locks(self.ledger / ".lock") as release,
            patch("format3_server.finish_drafts", damaged),
            self.client() as client,
        ):
            client.app.state.start_failed = failures.append
            release()
            deadline = time.monotonic() + 30
            while not failures:
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            self.assertEqual(str(failures[0]), "Damaged item")
            self.assertEqual(client.get("/api/drafts").status_code, 503)
            self.assertEqual(client.get("/api/health").status_code, 503)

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

    def test_statement_discard_refuses_while_the_store_is_in_maintenance(self):
        with self.client(worker=False) as client:
            with patch(
                "ledger_writer.store", side_effect=ValueError("Ledger in maintenance")
            ):
                response = client.delete("/api/statements/" + secrets.token_hex(16))
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(response.json()["detail"], "Ledger in maintenance")

    def test_retention_restart_clears_uncommitted_marker_and_intent(self):
        from format3_store import atomic_write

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
                            "format3_store.atomic_write",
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
        original = OutcomeTransaction.apply_sqlite

        def held(transaction, writer):
            entered.set()
            release.wait()
            return original(transaction, writer)

        with (
            patch.object(OutcomeTransaction, "apply_sqlite", held),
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
