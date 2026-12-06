"""Fix-round lifecycle contracts; all writes go to disposable ledgers."""

from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import io
import threading
from unittest.mock import patch
from pypdf import PdfWriter
from support import Fixture, meta, external_locks, format2_only
from statement_fixtures import TEXT
from statements import Statements


class StatementFixTests(Fixture):
    def session(self, sessions=None):
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        output = io.BytesIO()
        writer.write(output)
        sessions = sessions if sessions is not None else Statements(self.settings)
        with sessions.mutex:
            s = sessions.create(output.getvalue(), "fixture.pdf")
            s.update(state="review", plan={"items": []}, fingerprint="stale")
            sessions.put(s)
        return sessions, s

    @format2_only("r6-statements")
    def test_cancel_reading_waits_for_free_fifo_and_preserves_read_on_lock_refusal(
        self,
    ):
        for held in (False, True):
            with (
                self.subTest(held=held),
                self.client() as client,
                ThreadPoolExecutor(1) as pool,
            ):
                statements = client.app.state.statements
                _, session = self.session(statements)
                entered, release = threading.Event(), threading.Event()

                def read(
                    s,
                    *,
                    entered=entered,
                    release=release,
                    held=held,
                    statements=statements,
                    **_,
                ):
                    entered.set()
                    self.assertTrue(release.wait(5))
                    if held:
                        statements.put({**s, "state": "wrong_file"})

                with (
                    patch.object(statements, "read", side_effect=read) as reading,
                    patch("app.REQUEST_LOCK_WAIT", 0.2),
                    patch("worker.REQUEST_LOCK_WAIT", 0.2, create=True),
                ):
                    session.update(state="reading", queued_at=session["created_at"])
                    statements.put(session, force=True)
                    client.app.state.worker.wake.set()
                    self.assertTrue(entered.wait(5))
                    try:
                        with (
                            external_locks(self.ledger / ".lock")
                            if held
                            else nullcontext()
                        ):
                            cancelling = pool.submit(
                                client.delete, "/api/statements/" + session["id"]
                            )
                            if held:
                                self.assertEqual(
                                    cancelling.result(timeout=2).status_code, 409
                                )
                                self.assertTrue(statements.current_generation(session))
                            else:
                                with self.assertRaises(TimeoutError):
                                    cancelling.result(timeout=0.5)
                    finally:
                        release.set()
                    if not held:
                        self.assertEqual(cancelling.result(timeout=5).status_code, 204)
                    self.assertEqual(reading.call_count, 1)

    def test_discard_uses_shared_trash_and_restores_as_saved_with_pdf(self):
        sessions, s = self.session()
        with self.client() as client:
            self.assertEqual(
                client.delete("/api/statements/" + s["id"]).status_code, 204
            )
            data = client.get("/api/statements").json()
            self.assertEqual(data["sessions"], [])
            self.assertEqual(data["recoverable"], [])
            recovered = client.get("/api/trash").json()["items"][0]
            self.assertEqual(recovered["id"], s["id"])
            self.assertGreater(
                datetime.fromisoformat(recovered["expires_at"]),
                datetime.now(timezone.utc) + timedelta(days=6),
            )
            self.assertTrue((sessions.folder(s["id"]) / "read.pdf").exists())
            self.assertEqual(
                client.post("/api/statements/" + s["id"] + "/keep").status_code, 409
            )
            self.assertEqual(
                client.post("/api/statements/" + s["id"] + "/restore").status_code, 200
            )
            restored = sessions.get(s["id"])
            self.assertEqual(restored["state"], "saved")
            self.assertFalse(restored.get("trashed_at"))

    def test_completed_sessions_leave_work_list_but_direct_result_remains(self):
        sessions, s = self.session()
        s["state"] = "applied"
        sessions.put(s)
        with self.client() as client:
            self.assertEqual(client.get("/api/statements").json()["sessions"], [])
            self.assertEqual(
                client.get("/api/statements/" + s["id"]).json()["state"], "applied"
            )

    @format2_only("r6-statements")
    def test_read_cancel_cannot_resurrect_and_restore_restarts_reader(self):
        sessions, s = self.session()
        s["state"] = "reading"
        sessions.put(s)
        stale = dict(s)
        # Install the pause before startup can launch the reader, and retain it
        # until the client has stopped its worker.
        with (
            patch("statements.Statements.work", return_value=False),
            self.client() as client,
        ):
            self.assertEqual(
                client.delete("/api/statements/" + s["id"]).status_code, 204
            )
            stale["state"] = "found"
            sessions.put(stale)
            self.assertTrue(
                sessions.get(s["id"], include_discarded=True)["discarded_until"]
            )
            self.assertEqual(
                client.post("/api/statements/" + s["id"] + "/restore").status_code, 200
            )
            sessions.put(stale)
            self.assertEqual(sessions.get(s["id"])["state"], "saved")

    @format2_only("r6-statements")
    def test_queued_apply_cancel_does_not_write_and_atomic_apply_refuses_cancel(self):
        sessions, s = self.session()
        with (
            patch("statements.Statements.work", return_value=False),
            self.client() as client,
        ):
            self.assertEqual(
                client.post(
                    "/api/statements/" + s["id"] + "/apply",
                    json={
                        "checklist_revision": sessions.get(s["id"])[
                            "checklist_revision"
                        ]
                    },
                ).status_code,
                202,
            )
            self.assertEqual(
                client.post("/api/statements/" + s["id"] + "/cancel").status_code, 200
            )
            self.assertEqual(sessions.get(s["id"])["state"], "review")
            s = sessions.get(s["id"])
            s.update(state="applying", apply_started=True)
            sessions.put(s)
            self.assertEqual(
                client.post("/api/statements/" + s["id"] + "/cancel").status_code, 409
            )
            self.assertEqual(
                client.delete("/api/statements/" + s["id"]).status_code, 409
            )

    @format2_only("r6-statements")
    def test_upload_cancel_token_covers_early_and_late_arrival(self):
        sessions, s = self.session()
        pdf = (sessions.folder(s["id"]) / "read.pdf").read_bytes()
        with self.client() as client:
            token = "a" * 32
            self.assertEqual(
                client.delete("/api/statements/uploads/" + token).status_code, 204
            )
            self.assertEqual(
                client.post(
                    "/api/statements",
                    files={"file": ("late.pdf", pdf)},
                    data={"upload_id": token},
                ).status_code,
                409,
            )
            token = "b" * 32
            uploaded = client.post(
                "/api/statements",
                files={"file": ("arrived.pdf", pdf)},
                data={"upload_id": token},
            ).json()
            self.assertEqual(
                client.delete("/api/statements/uploads/" + token).status_code, 204
            )
            self.assertTrue(
                client.get("/api/statements/" + uploaded["id"]).json()[
                    "discarded_until"
                ]
            )

    def test_stale_failure_is_structured_and_cannot_retry(self):
        sessions, s = self.session()
        sessions.queue_apply(s["id"])
        sessions.work(threading.Event())
        failed = sessions.get(s["id"])
        self.assertEqual(failed["failure_reason"], "stale_checklist")
        with self.assertRaisesRegex(ValueError, "Upload"):
            sessions.queue_apply(s["id"])

    def test_restart_keeps_interrupted_mutation_uncancellable(self):
        sessions, s = self.session()
        s.update(state="applying", apply_started=True)
        sessions.put(s)
        sessions.recover_work()
        with self.assertRaisesRegex(ValueError, "started"):
            sessions.cancel_apply(s["id"])
        with self.assertRaisesRegex(ValueError, "started"):
            sessions.discard(s["id"])

    def test_late_reader_preserves_handover_identity_and_extended_recovery(self):
        sessions, s = self.session()
        stale = dict(s)
        s.update(handover_draft="c" * 32, handover_until="2099-01-01T00:00:00+00:00")
        sessions.put(s)
        stale["state"] = "found"
        sessions.put(stale)
        recovered = sessions.get(s["id"])
        self.assertEqual(recovered["handover_draft"], "c" * 32)
        self.assertEqual(recovered["handover_until"], "2099-01-01T00:00:00+00:00")

    def test_cancelled_reader_does_not_start_fallback_agent(self):
        sessions, s = self.session()
        s["state"] = "reading"
        sessions.put(s)

        def cancel_during_extraction(path):
            sessions.discard(s["id"])
            return TEXT.replace("Purchases: 120.00", "Purchases: unreadable")

        with (
            patch("statements.extract_text", side_effect=cancel_during_extraction),
            patch("agent.run") as run,
        ):
            sessions.read(s)
            run.assert_not_called()
        self.assertTrue(
            sessions.get(s["id"], include_discarded=True)["discarded_until"]
        )

    def test_resume_suggestion_excludes_stale_checklists(self):
        from store import dump, read_json

        path = self.ledger / "data/accounts.json"
        declarations = read_json(path)
        declarations["accounts"]["Liabilities:Plastic:Main"] = meta(
            kind="card",
            currency="INR",
            statement=dict(reader="example-card-pdf", identifier="5678"),
        )
        dump(path, declarations)
        sessions, old = self.session()
        statement = dict(
            periodStart="2026-09-29",
            periodEnd="2026-10-28",
            previousBalance="0.00",
            rows=[],
        )
        old.update(
            state="failed",
            statement=statement,
            fingerprint="old-store",
            failure_reason="stale_checklist",
        )
        sessions.put(old)
        pdf = (sessions.folder(old["id"]) / "read.pdf").read_bytes()
        with (
            patch("statements.extract_text", return_value=TEXT),
            patch("statement_readers.Reader.read", return_value=statement),
            patch(
                "statements.check_statement",
                return_value=[dict(ok=True, text="Fixture")],
            ),
            patch(
                "statements.plan", return_value=dict(items=[], counts={}, unmatched=[])
            ),
            patch("statements.fingerprint", return_value="current-store"),
        ):
            fresh = sessions.create(pdf, "new.pdf")
            sessions.read(fresh)
            self.assertNotIn("duplicate_of", fresh)
            old.update(state="review", fingerprint="current-store", failure_reason=None)
            sessions.put(old)
            another = sessions.create(pdf, "another.pdf")
            sessions.read(another)
            self.assertEqual(another["duplicate_of"], old["id"])
