"""Format 3 review saves through the seam (R7, R8): publication, replay, crash recovery and history."""

from contextlib import redirect_stdout
import io
import json
import secrets
import sqlite3
from unittest.mock import patch

import audit
from ledger_manifest import SQLITE_DATABASE
from store import dump, read_json
from test_ledger_writer import WriterFixture, needs_core
import test_review
import test_weekly_review_batch as batch_tests
import test_weekly_review_decisions as decision_tests


class Crash(BaseException):
    """A stop right after the commit; the seam's hooks swallow only ordinary errors."""


def stop(_settings):
    def committed(result, current):
        raise Crash()

    return committed


@needs_core
class Format3ReviewTests(WriterFixture):
    add = batch_tests.WeeklyReviewBatchTests.add
    clock = batch_tests.WeeklyReviewBatchTests.clock
    answer = batch_tests.WeeklyReviewBatchTests.answer
    reviewer = batch_tests.WeeklyReviewBatchTests.reviewer
    run_batch = batch_tests.WeeklyReviewBatchTests.run_batch
    review_suggestions = decision_tests.WeeklyReviewDecisionTests.review_suggestions
    seed, body, decide = (
        test_review.ReviewTests.seed,
        test_review.ReviewTests.body,
        test_review.ReviewTests.decide,
    )

    def seed_review(self):
        """Pending entries, one open issue and an imported hand commit with no actor."""
        rows = self.seed()
        issue = audit.event(
            "review",
            line_id=self.add(),
            verdict="issue",
            note="Check the fictional receipt",
            reviewer="Offline reviewer",
        )
        audit.append(self.ledger, issue)
        self.unreviewed = self.add()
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
        self.activate_format3()
        hand = "a" * 40
        db = sqlite3.connect(self.ledger / SQLITE_DATABASE)
        with db:
            db.execute(
                "INSERT INTO legacy_revisions VALUES (?,0,?,?,'Hand change',0)",
                (hand, "k" * 32, "2026-10-01T00:00:00Z"),
            )
            db.execute("INSERT INTO unrecorded_revisions VALUES (?)", (hand,))
        db.close()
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

    def test_who_made_an_imported_change_is_recorded_without_its_diff(self):
        from format3_review import parent_diff, revision_info
        from review_decisions import WITHOUT_DIFF

        _, hand, _, _ = self.seed_review()
        with self.client(worker=False) as client:
            queue = client.get("/api/drafts?include_review=true").json()["review"]
            self.assertIn(hand, [item["id"] for item in queue["items"]])
            for commit, actor, status in (
                (hand, "reviewer", 422),
                ("b" * 40, "user", 409),
            ):
                refused = client.post(
                    f"/api/review/unattributed/{commit}", json=dict(actor=actor)
                )
                self.assertEqual(refused.status_code, status, refused.text)
            saved = client.post(
                f"/api/review/unattributed/{hand}", json=dict(actor="user")
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            again = client.post(
                f"/api/review/unattributed/{hand}", json=dict(actor="agent")
            )
            self.assertEqual(
                (again.json()["actor"], again.json()["audit_id"]),
                ("user", saved.json()["audit_id"]),
            )
            queue = client.get("/api/drafts?include_review=true").json()["review"]
            self.assertNotIn(hand, [item["id"] for item in queue["items"]])
        change = next(r for r in audit.records(self.view) if r["kind"] == "change")
        self.assertEqual(
            (change["actor"], change["note"], change["paths"]),
            ("user", WITHOUT_DIFF, []),
        )
        self.assertEqual(revision_info(self.ledger, change["id"])["commit"], hand)
        self.assertIsNone(parent_diff(self.ledger, change["id"], 0))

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

    def test_history_reads_a_change(self):
        self.seed_review()
        self.assertEqual(json.loads(self.history(1))["number"], 1)

    def test_entry_history_reads_only_committed_audit_and_pages_the_same_events(self):
        from format3_store import Compatibility
        from read_cache import committed_inputs
        from review_decisions import issue_history, keep, latest_published

        first, second, _ = self.seed()
        issue = audit.event(
            "review",
            line_id=self.add(entry_id=first["id"]),
            verdict="issue",
            note="Check the receipt",
            reviewer="Offline reviewer",
        )
        audit.append(self.ledger, issue)
        message = audit.event(
            "review-message",
            actor="user",
            review_issue_id=issue["id"],
            operation_id=secrets.token_hex(16),
            reply_to=issue["id"],
            text="It includes delivery.",
            request_hash="f" * 64,
        )
        audit.append(self.ledger, message)
        url = f"/api/entries/{first['id']}/review-history"
        pending = []

        def during_save(point):
            # Audit and receipt inserted, transaction still open.
            if point == "receipt":
                pending.append(client.get(url).json())

        with self.client(worker=False) as client:
            with patch.object(
                Compatibility, "fault", staticmethod(during_save), create=True
            ):
                keep(self.settings, issue["id"], secrets.token_hex(16), "Keep it")
            (before,) = pending
            self.assertEqual([r["id"] for r in before["items"]], [message["id"]])
            with (
                patch("review_lookup.committed_snapshot", side_effect=AssertionError),
                patch("read_cache.committed_inputs", wraps=committed_inputs) as read,
            ):
                pages = [
                    client.get(url, params=dict(offset=i, limit=1)).json()
                    for i in range(3)
                ]
                self.assertEqual(
                    client.get(f"/api/entries/{second['id']}/review-history").json(),
                    dict(items=[], next_offset=None),
                )
                read.assert_called_once_with(self.ledger, paths=[], audit=True)
            _, rows = latest_published(self.ledger)
            self.assertEqual(
                pages,
                [
                    issue_history(
                        rows, {issue["id"]}, i, 1, base=self.settings.base_path
                    )
                    for i in range(3)
                ],
            )
            self.assertEqual([p["next_offset"] for p in pages], [1, None, None])
            self.assertEqual(pages[1]["items"][0]["kind"], "review-resolution")

        with (
            self.client(worker=False, base_path="/other/") as other,
            patch("read_cache.committed_inputs", wraps=committed_inputs) as read,
        ):
            self.assertEqual(
                other.get(url).json(),
                issue_history(rows, {issue["id"]}, base="/other/"),
            )
            read.assert_called_once_with(self.ledger, paths=[], audit=True)

    def test_entry_history_rejects_bad_audit_before_caching(self):
        self.add()
        url = "/api/entries/0000000000000001/review-history"
        with self.client(worker=False) as client:
            row = audit.records(self.view)[0]
            change = audit.event(
                "change",
                actor="user",
                message="Earlier edit",
                entries=[],
                rules=[],
                paths=[],
                change_id="k" * 32,
                commit="a" * 40,
            )
            other = dict(change, id=secrets.token_hex(16))
            for rows, error in (
                ([dict(row, unexpected=True)], "Invalid audit event"),
                ([row, row], "Duplicate audit ID"),
                ([change, dict(other, commit=None)], "Duplicate recorded change"),
                (
                    [change, dict(other, change_id="m" * 32)],
                    "Duplicate recorded change",
                ),
            ):
                with (
                    self.subTest(rows=rows),
                    patch(
                        "read_cache.committed_inputs",
                        return_value=(self.head(), {}, rows, [], []),
                    ),
                    self.assertRaisesRegex(ValueError, error),
                ):
                    client.get(url)
            self.assertEqual(client.get(url).json(), dict(items=[], next_offset=None))

    def stopped_edit(self, drafts, url, body):
        """Save an Edit as its route does, stopping after the commit and before the draft update."""
        from corrections import apply

        entry_id, operation = url.split("/")[-3], url[-32:]
        draft = drafts.get(body["draft_id"])
        draft["correction_save"] = operation
        drafts.put(draft)
        with (
            patch("format3_server.settle_correction", side_effect=Crash),
            self.assertRaises(Crash),
        ):
            apply(self.settings, entry_id, operation, body, drafts=drafts)

    def suggestions(self):
        """A pending entry, a rule and reviewer suggestions for both, then activation."""
        from copy import deepcopy

        from corrections import wire_entry
        from rules_service import EDIT_FIELDS
        from support import posting, rule

        entry = self.seed()[0]
        recurring = rule(
            "a" * 16,
            "2026-12-01",
            "Fictional membership",
            [posting("Expenses:Food", "10.00"), posting("Assets:Cash", "-10.00")],
        )
        dump(self.ledger / "data/forecast.json", [recurring])
        answer = wire_entry(self.reader, entry)
        answer["entry"]["description"] = "Willow Workshop admission"
        form = {key: deepcopy(recurring[key]) for key in EDIT_FIELDS}
        form["description"] = "Willow membership"
        entry_line = self.add(entry_id=entry["id"])
        rule_line = self.add(rule_id=recurring["id"])
        findings = self.review_suggestions(
            (entry_line, dict(kind="entry", target=entry["id"], answer=answer)),
            (rule_line, dict(kind="rule", target=recurring["id"], form=form)),
            rules=[
                dict(
                    rule=recurring["id"],
                    verdict="propose-removal",
                    reason="Check the renewal",
                )
            ],
        )
        self.activate_format3()
        return entry, recurring, findings[entry_line], findings[rule_line]

    def test_a_ledger_fix_publishes_replays_and_completes_after_a_stop(self):
        from corrections import open_form
        from format3_server import initialize

        rows = self.seed()
        self.activate_format3()
        seen, hook = self.published()
        with hook, self.client(worker=False) as client:
            drafts = client.app.state.drafts

            def fix(row, words):
                draft = open_form(self.settings, drafts, row["id"])
                draft.update(
                    state="question",
                    ledger_fix=dict(state="ready", title="Fictional check"),
                )
                draft["correction"]["reason"] = "Ledger check: Fictional check"
                drafts.put(draft)
                claim = client.post(f"/api/drafts/{draft['id']}/claim", json={})
                proposal = claim.json()["form"]
                proposal["entry"]["description"] = words
                url = f"/api/entries/{row['id']}/corrections/{secrets.token_hex(16)}"
                body = dict(
                    version=draft["correction"]["version"],
                    proposal=proposal,
                    sources=row["evidence"],
                    approved_accounts=[],
                    reason=draft["correction"]["reason"],
                    draft_id=draft["id"],
                )
                return url, body, draft["id"]

            url, body, identity = fix(rows[0], "Fixed for the fictional check")
            saved = client.post(url, json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
            head = self.head()
            self.assertEqual(seen[-1], head)
            count = len(seen)
            again = client.post(url, json=body)
            self.assertEqual(again.status_code, 200, again.text)
            self.assertTrue(again.json()["replayed"])
            self.assertEqual((seen[count:], self.head()), ([head], head))
            self.assertEqual(drafts.get(identity)["state"], "added")

            # A stop after the commit and before the draft update: startup completes it.
            url, body, identity = fix(rows[1], "Fixed before a stop")
            self.stopped_edit(drafts, url, body)
            head = self.head()
            self.assertEqual(drafts.get(identity)["correction_save"], url[-32:])
            initialize(self.ledger, drafts)
            saved = drafts.get(identity)
            self.assertEqual(saved["state"], "added")
            self.assertNotIn("correction_save", saved)
            self.assertEqual(self.head(), head)
        corrections = [r for r in audit.records(self.view) if r["kind"] == "correction"]
        self.assertEqual(len(corrections), 2)
        self.assertEqual(saved["result"]["audit_id"], corrections[-1]["id"])
        self.assertIn('Reason: "Ledger check: Fictional check"', self.change_messages())

    def test_suggestions_save_through_edit_and_rules_and_replay_after_a_stop(self):
        from format3_server import initialize
        from rules_service import operate

        entry, recurring, entry_issue, rule_issue = self.suggestions()
        seen, hook = self.published()
        with hook, self.client(worker=False) as client:
            drafts = client.app.state.drafts

            def opened(issue):
                suggestion = issue["suggestion"]
                response = client.get(
                    f"/api/review/issues/{issue['id']}/suggestion/{suggestion['id']}"
                )
                self.assertEqual(response.status_code, 200, response.text)
                link = dict(
                    review_issue_id=issue["id"], review_suggestion_id=suggestion["id"]
                )
                return link, response.json()

            link, suggestion = opened(entry_issue)
            draft = client.post(
                f"/api/entries/{entry['id']}/correction-form", json=link
            ).json()
            claim = client.post(f"/api/drafts/{draft['id']}/claim", json={}).json()
            url = f"/api/entries/{entry['id']}/corrections/{secrets.token_hex(16)}"
            body = dict(
                link,
                version=suggestion["version"],
                proposal=claim["form"],
                sources=entry["evidence"],
                approved_accounts=[],
                draft_id=draft["id"],
            )
            self.stopped_edit(drafts, url, body)
            head = self.head()
            initialize(self.ledger, drafts)
            self.assertEqual(drafts.get(draft["id"])["state"], "added")
            count = len(seen)
            again = client.post(url, json=body)
            self.assertEqual(again.status_code, 200, again.text)
            self.assertTrue(again.json()["replayed"])
            self.assertEqual((seen[count:], self.head()), ([head], head))
            stale = client.post(url[:-32] + secrets.token_hex(16), json=body)
            self.assertEqual(stale.status_code, 409, stale.text)
            self.assertIn("Suggestion is out of date", stale.text)

            link, suggestion = opened(rule_issue)
            url = f"/api/rules/operations/{secrets.token_hex(16)}"
            body = dict(
                link,
                action="edited",
                rule_id=recurring["id"],
                version=suggestion["version"],
                rule=suggestion["form"],
            )
            with patch("format3_server.after_commit", stop), self.assertRaises(Crash):
                operate(self.settings, url[-32:], body)
            head = self.head()
            count = len(seen)
            again = client.post(url, json=body)
            self.assertEqual(again.status_code, 200, again.text)
            self.assertTrue(again.json()["replayed"])
            self.assertEqual((seen[count:], self.head()), ([head], head))
            queue = client.get("/api/drafts?include_review=true").json()["review"]
            listed = {item["id"] for item in queue["items"]}
            self.assertFalse({entry_issue["id"], rule_issue["id"]} & listed)
        linked = {
            row["kind"]: row
            for row in audit.records(self.view)
            if row.get("review_issue_id") in (entry_issue["id"], rule_issue["id"])
        }
        self.assertEqual(set(linked), {"correction", "rule"})
        self.assertFalse(linked["correction"]["review_suggestion_edited"])
