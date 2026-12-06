"""Format 3 review saves through the seam (R7): publication, replay, crash recovery and history."""

from contextlib import redirect_stdout
import io
import json
import secrets
import subprocess
import sys
from unittest.mock import patch

import audit
from store import dump, read_json
from test_ledger_writer import WriterFixture, needs_core
import test_review
import test_weekly_review_batch as batch_tests


@needs_core
class Format3ReviewTests(WriterFixture):
    add = batch_tests.WeeklyReviewBatchTests.add
    clock = batch_tests.WeeklyReviewBatchTests.clock
    answer = batch_tests.WeeklyReviewBatchTests.answer
    reviewer = batch_tests.WeeklyReviewBatchTests.reviewer
    run_batch = batch_tests.WeeklyReviewBatchTests.run_batch
    seed, body, decide = (
        test_review.ReviewTests.seed,
        test_review.ReviewTests.body,
        test_review.ReviewTests.decide,
    )

    def seed_review(self):
        """Pending entries, one open issue and one hand commit with no actor, then activation."""
        from audit_changes import identity

        manifest = read_json(self.ledger / "ledger.json")
        manifest["auditStart"] = {"after": identity(self.ledger, "main")["commit"]}
        dump(self.ledger / "ledger.json", manifest)
        self.checkpoint("Begin checking fictional history")
        rows = self.seed()
        hand = identity(self.ledger, "main")["commit"]
        issue = audit.event(
            "review",
            line_id=self.add(),
            verdict="issue",
            note="Check the fictional receipt",
            reviewer="Offline reviewer",
        )
        audit.append(self.ledger, issue)
        self.unreviewed = self.add()
        self.checkpoint("Fictional issue")
        first = rows[0]["id"]
        confirm = self.body(
            "confirm-pending",
            first,
            entry_ids=[first],
            decision=dict(
                self.decide(account="Expenses:Food"),
                label="",
                notes="",
            ),
        )
        self.activate_any()
        return rows, hand, issue["id"], confirm

    def published(self):
        seen = []

        def hook(settings):
            def committed(result, current):
                seen.append(current)
                return result

            return committed

        return seen, patch("format3_server.after_commit", hook)

    def test_each_review_save_publishes_fresh_and_replayed(self):
        rows, hand, issue, confirm = self.seed_review()
        seen, hook = self.published()
        with hook, self.client(worker=False) as client:
            draft = self.create(client, "Fictional reply attachment")
            calls = [
                ("/api/review/actions", confirm),
                (
                    f"/api/review/issues/{issue}/answer/{secrets.token_hex(16)}",
                    dict(text="The fictional receipt is attached.", draft_id=draft),
                ),
                (
                    f"/api/review/issues/{issue}/keep/{secrets.token_hex(16)}",
                    dict(note="Fictional keep"),
                ),
                (f"/api/review/unattributed/{hand}", dict(actor="agent")),
            ]
            for url, body in calls:
                saved = client.post(url, json=body)
                self.assertEqual(saved.status_code, 200, saved.text)
                head = self.head()
                self.assertEqual(seen[-1], head, url)
                count = len(seen)
                again = client.post(url, json=body)
                self.assertEqual(again.status_code, 200, again.text)
                self.assertTrue(again.json()["replayed"], url)
                self.assertEqual(seen[count:], [head], url)
                self.assertEqual(self.head(), head, url)
            self.assertEqual(client.app.state.drafts.get(draft)["state"], "added")
            queue = client.get("/api/drafts?include_review=true").json()["review"]
            self.assertNotIn(hand, [item["id"] for item in queue["items"]])
        lines = audit.records(self.view)
        message = next(r for r in lines if r["kind"] == "review-message")
        self.assertEqual(len(message["message_evidence"]), 1)
        self.assertTrue((self.view / message["message_evidence"][0]["path"]).is_file())
        self.assertEqual(
            next(e for e in read_json(self.view / "data/expenses/2026.json"))["status"],
            "confirmed",
        )
        self.assertIn("Review: " + confirm["request_id"], self.change_messages())
        info = json.loads(
            self.history(
                next(r for r in lines if r["kind"] == "change")["change_number"]
            )
        )
        self.assertEqual(
            info["message"], "Record earlier hand changes in the audit log"
        )
        from format3_review import revision_info

        change = next(r for r in lines if r["kind"] == "change")
        self.assertEqual(revision_info(self.ledger, change["id"])["commit"], hand)

    def change_messages(self):
        tables = json.loads((self.view / "ledger-format3.json").read_bytes())["tables"]
        return "\n".join(row["message"] for row in tables["changes"])

    def history(self, number):
        from format3_review import main

        output = io.StringIO()
        with redirect_stdout(output):
            main(["--root", str(self.ledger), "history", "--change", str(number)])
        return output.getvalue()

    def test_a_refused_check_saves_nothing_and_a_stale_version_is_refused(self):
        rows, _, _, confirm = self.seed_review()
        head = self.head()
        with self.client(worker=False) as client:
            with patch(
                "ledger_writer.Session.validate_documents",
                side_effect=ValueError("Injected candidate refusal"),
            ):
                refused = client.post("/api/review/actions", json=confirm)
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertIn("Injected candidate refusal", refused.text)
            self.assertEqual(self.head(), head)
            stale = dict(
                confirm,
                request_id=secrets.token_hex(16),
                versions={rows[0]["id"]: "0" * 64},
            )
            response = client.post("/api/review/actions", json=stale)
            self.assertEqual(response.status_code, 409, response.text)
            self.assertIn("changed since you loaded Review", response.text)
            self.assertEqual(self.head(), head)

    def test_an_attachment_draft_left_reserved_completes_at_startup(self):
        from format3_server import initialize
        from review_followup import owner_message

        _, _, issue, _ = self.seed_review()
        with self.client(worker=False) as client:
            drafts = client.app.state.drafts
            draft = self.create(client, "Fictional reply attachment")
            operation = secrets.token_hex(16)
            with (
                patch.object(drafts, "completed", side_effect=RuntimeError("crash")),
                self.assertRaises(RuntimeError),
            ):
                owner_message(
                    self.settings,
                    drafts,
                    issue,
                    operation,
                    "answer",
                    "Attached.",
                    draft,
                )
            self.assertEqual(drafts.get(draft)["reserved_op"], operation)
            file_id = drafts.get(draft)["files"][0]["id"]
            refused = client.delete(f"/api/drafts/{draft}/files/{file_id}")
            self.assertEqual(refused.status_code, 409, refused.text)
            head = self.head()
            initialize(self.ledger, drafts)
            saved = drafts.get(draft)
            self.assertEqual(saved["state"], "added")
            self.assertNotIn("reserved_op", saved)
            self.assertEqual(self.head(), head)
            message = next(
                r for r in audit.records(self.view) if r["kind"] == "review-message"
            )
            self.assertEqual(saved["result"]["audit_id"], message["id"])

    def test_a_flush_interrupted_after_its_commit_replays_once(self):
        from outcomes import draft_event

        self.seed_review()
        with self.client(worker=False) as client:
            drafts, worker = client.app.state.drafts, client.app.state.worker
            draft = drafts.get(self.create(client, "Fictional failed lunch"))
            record = draft_event(draft, "failed")
            draft["audit_pending"] = [record]
            drafts.put(draft)
            real_put = drafts.put

            def crash(value):
                if not value.get("audit_pending") and value["id"] == draft["id"]:
                    raise RuntimeError("crash before the pending list update")
                return real_put(value)

            with patch.object(drafts, "put", side_effect=crash):
                worker.flush_audits()
            self.assertEqual(drafts.get(draft["id"])["audit_pending"], [record])
            head = self.head()
            worker.flush_audits()
            self.assertEqual(drafts.get(draft["id"]).get("audit_pending"), [])
            self.assertEqual(self.head(), head)
        ids = [r["id"] for r in audit.records(self.view)]
        self.assertEqual(ids.count(record["id"]), 1)

    def test_weekly_batch_and_finish_replay_after_a_crash_before_state(self):
        from weekly_review_batch import freeze_run

        self.seed_review()
        plan = freeze_run(self.settings)
        adapter = self.reviewer(self.answer(self.unreviewed))
        first = self.run_batch(plan, adapter)
        self.assertEqual(first["status"], "committed", first)
        head = self.head()
        again = self.run_batch(plan, adapter)
        self.assertEqual(again["status"], "committed", again)
        self.assertEqual(again["marker"]["id"], first["marker"]["id"])
        self.assertEqual(self.head(), head)
        with self.client(worker=False) as client:
            weekly = client.app.state.worker.weekly
            run = dict(read_json(plan), index=1, closing=False)
            run.update(
                {key: weekly.reviewer[key] for key in weekly.reviewer},
                profile=weekly.profile,
            )
            revision, _, rows = weekly.published()
            self.assertTrue(weekly.finish(run, rows, revision))
            finished = self.head()
            # A crash before state.json retries with the revision it pinned.
            self.assertTrue(weekly.finish(run, rows, revision))
            self.assertEqual(self.head(), finished)
        markers = [
            r
            for r in audit.records(self.view)
            if r["kind"] == "weekly-review-run" and r["status"] != "batch"
        ]
        self.assertEqual(len(markers), 1)

    def test_old_schema_is_refused_readably_and_history_reads_a_change(self):
        from ledger_manifest import OLD_SCHEMA, sqlite_identity

        self.seed_review()
        self.assertEqual(json.loads(self.history(1))["number"], 1)
        # A separate process keeps CPython's and the native library's SQLite locks apart.
        subprocess.check_call(
            [
                sys.executable,
                "-I",
                "-c",
                "import sqlite3, sys; sqlite3.connect(sys.argv[1]).execute('PRAGMA user_version=2')",
                str(self.ledger / "ledger.sqlite3"),
            ]
        )
        for standalone in (False, True):
            with self.assertRaisesRegex(ValueError, "make upgrade-ledger"):
                sqlite_identity(self.ledger, standalone=standalone)
        self.assertIn("schema 2", OLD_SCHEMA)
