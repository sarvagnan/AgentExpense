"""Entry-scoped owner context and checked suggestion alignment, using fictional ledgers."""

from copy import deepcopy
import json
from secrets import token_hex
from unittest.mock import patch

from support import Fixture, entry, metadata, posting, rule

import audit
from corrections import wire_entry
from lookups import LookupStore
from replacements import entry_hash
from review_decisions import (
    QUESTION,
    check_suggestion,
    current_suggestion,
    queue_projection,
    save_link,
    targets,
)
from review_lookup import ReviewLookup, issue_grant, line_entry_ids
from store import dump
import test_review


class ReviewContextTests(Fixture):
    body = test_review.ReviewTests.body

    def seed(self):
        rows = [
            entry(
                f"{i:016x}",
                f"2026-10-{20 + i:02d}",
                f"Cedar session {i}",
                [posting("Expenses:Food", "10.00"), posting("Assets:Cash", "-10.00")],
                status="pending",
            )
            for i in (1, 2)
        ]
        dump(self.ledger / "data/expenses/2026.json", rows)
        self.checkpoint("Fictional review context")
        return rows

    def lookup(self, line):
        work = self.base / token_hex(8)
        work.mkdir()
        grant = issue_grant(self.ledger, work, self.head(), [line])
        return ReviewLookup(self.ledger, grant)

    def paged_entry(self, lookup, identity, *, wire=False):
        store = LookupStore(lookup.ledger, review=lookup)
        result, chunks = {}, []
        while True:
            arguments = dict(entry_id=identity)
            if result.get("next"):
                arguments["cursor"] = result["next"]
            result = store.call(
                "review_entry", arguments, wire_id="7" if wire else None
            )
            if isinstance(result, (str, bytes)):
                result = json.loads(json.loads(result)["result"]["content"][0]["text"])
            chunks.append(result["data"])
            if not result["next"]:
                return json.loads("".join(chunks))

    def test_nested_owner_resolution_context_survives_selected_older_correction(self):
        first, sibling = self.seed()
        with self.client(worker=False) as client:
            form = wire_entry(self.reader, first)
            form["entry"]["notes"] = ["Current session; owner checked the date."]
            saved = client.post(
                f"/api/entries/{first['id']}/corrections/{token_hex(16)}",
                json=dict(
                    version=entry_hash(first),
                    proposal=form,
                    reason="Owner checked the current cycle.",
                ),
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            correction = audit.records(self.view)[-1]
            confirmed = client.post(
                "/api/review/actions",
                json=self.body(
                    "confirm-pending",
                    first["id"],
                    sibling["id"],
                    entry_ids=[first["id"], sibling["id"]],
                ),
            )
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
        resolution = audit.records(self.view)[-1]
        self.assertEqual(line_entry_ids(resolution), {first["id"], sibling["id"]})
        self.assertEqual(targets(resolution), (set(), set()))
        self.assertEqual(
            line_entry_ids(dict(kind="unrelated", changes=resolution["changes"])), set()
        )
        # The normal entry lookup includes later decisions even when the selected
        # correction has already been reviewed in a previous saved batch.
        lookup = self.lookup(correction["id"])
        with patch("review_lookup.PAGE", 800):
            plain = self.paged_entry(lookup, first["id"])
            fast = self.paged_entry(
                self.lookup(correction["id"]), first["id"], wire=True
            )
        self.assertEqual(plain, fast)
        self.assertEqual(plain["entry"]["status"], "confirmed")
        decisions = plain["owner_decisions"]
        self.assertEqual(
            [r["kind"] for r in decisions], ["correction", "review-action"]
        )
        self.assertEqual(decisions[-1]["time"], resolution["time"])
        self.assertEqual(decisions[-1]["changes"], [resolution["changes"][0]])
        self.assertNotIn(sibling["id"], json.dumps(decisions))
        self.assertEqual(lookup.entry(sibling["id"]), {"status": "outside_grant"})
        nested = self.lookup(resolution["id"])
        self.assertEqual(nested.entry_changes(first["id"]), [resolution["changes"][0]])
        self.assertEqual(
            check_suggestion(
                self.settings,
                nested,
                dict(
                    line=resolution["id"],
                    decide="Should the session date change?",
                    suggestion=dict(kind="entry", target=first["id"], answer=form),
                ),
            )["kind"],
            "question-only",
        )

    def test_legacy_receipt_hint_requires_provenance_and_stops_after_owner_edit(self):
        from review_decisions import legacy_receipt_references

        def change(before, after):
            return dict(
                kind="correction",
                entry_id="sample",
                before={"references": {"reference": before}},
                after={"references": {"reference": after}},
                receipt={"answer": {"references": ["ORDER-7"]}},
            )

        older = change(None, "ORDER-7")
        self.assertEqual(
            legacy_receipt_references([older, change("ORDER-7", "ORDER-7")]),
            {"sample": "ORDER-7"},
        )
        self.assertEqual(legacy_receipt_references([change("PAY-1", "ORDER-7")]), {})
        self.assertEqual(
            legacy_receipt_references(
                [dict(older, receipt={"answer": {"payment_references": ["ORDER-7"]}})]
            ),
            {},
        )
        self.assertEqual(
            legacy_receipt_references([older, change("ORDER-7", "PAY-1")]), {}
        )
        for answer in ["legacy text", {"references": "ORDER-77"}, {"references": 7}]:
            self.assertEqual(
                legacy_receipt_references([dict(older, receipt={"answer": answer})]), {}
            )

    def test_action_target_is_read_only(self):
        from review_decisions import issue_target, entry_issues

        first, second = self.seed()
        row = dict(
            kind="review-action", id=token_hex(16), changes=[dict(entry_id=first["id"])]
        )
        issue = dict(
            kind="review", id=token_hex(16), line_id=row["id"], verdict="issue"
        )
        self.assertEqual(issue_target(row, QUESTION), ("entry", first["id"]))
        self.assertEqual(entry_issues([row, issue]), {first["id"]: {issue["id"]}})
        self.assertFalse(targets(row)[0])
        row["changes"] = [dict(entry_id=first["id"]), dict(entry_id=second["id"])]
        self.assertIsNone(issue_target(row, QUESTION))
        self.assertEqual(entry_issues([row, issue]), {})

    def test_confirmation_offers_manual_edit_without_spending_a_retry(self):
        from unittest.mock import Mock
        from adapters.base import Result

        first, _ = self.seed()
        source = audit.event(
            "review-action",
            action="confirm-pending",
            request_id=token_hex(16),
            request_hash=token_hex(32),
            changes=[dict(entry_id=first["id"], before_version="a", after_version="b")],
        )
        issue = audit.event(
            "review",
            line_id=source["id"],
            verdict="issue",
            reviewer="Offline reviewer",
            note="Check the saved date.",
            decide="Does the date match the receipt?",
            suggestion=dict(QUESTION, reason="The proposed edit failed."),
        )
        for row in (source, issue):
            audit.append(self.ledger, row)
        self.checkpoint("Fictional confirmation and rejected edit")
        base = f"/api/review/issues/{issue['id']}"
        adapter = Mock()
        adapter.run.return_value = Result(
            dict(text="The dates match.", suggestion=None)
        )
        with (
            self.client(worker=False) as client,
            patch("adapters.get_adapter", return_value=adapter),
        ):

            def card():
                return client.get("/api/drafts?include_review=true").json()["review"][
                    "items"
                ][0]

            self.assertTrue(card()["manual_edit_only"])
            self.assertEqual(card()["heading"]["id"], first["id"])
            before = self.head()
            refused = client.post(f"{base}/refresh/{token_hex(16)}", json={})
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertIn("Edit the entry directly", refused.text)
            self.assertEqual(self.head(), before)
            self.assertFalse(card().get("followup"))
            adapter.run.assert_not_called()
            answer = client.post(
                f"{base}/answer/{token_hex(16)}", json={"text": "I checked the date."}
            )
            self.assertEqual(answer.status_code, 200, answer.text)
            weekly = client.app.state.worker.weekly
            weekly.gate = Mock()
            for _ in range(4):
                weekly.tick()
                if not card().get("followup"):
                    break
            self.assertEqual(adapter.run.call_count, 1)
            task = adapter.run.call_args.args[0]
            self.assertEqual(task.schema["properties"]["suggestion"], {"type": "null"})
            self.assertIn("read-only", task.prompt)
            self.assertTrue(card()["manual_edit_only"])
            self.assertEqual(card()["latest_reply"], "The dates match.")
            self.assertEqual(card()["owner_answer"], "I checked the date.")

    def test_resolve_decision_is_visible_from_an_older_issue(self):
        first, _ = self.seed()
        source = audit.event(
            "review",
            line_id="a" * 32,
            verdict="issue",
            entry_id=first["id"],
            note="Check session",
            reviewer="Offline reviewer",
        )
        audit.append(self.ledger, source)
        self.checkpoint("Fictional earlier question")
        with self.client(worker=False) as client:
            response = client.post(
                "/api/review/actions",
                json=self.body(
                    "resolve",
                    first["id"],
                    decision=dict(
                        status="resolved",
                        account="Expenses:Food",
                        label="",
                        notes="Owner checked this cycle.",
                        updatedAt="2026-11-01T12:00:00+00:00",
                    ),
                ),
            )
            self.assertEqual(response.status_code, 200, response.text)
        lookup = self.lookup(source["id"])
        context = self.paged_entry(lookup, first["id"], wire=True)
        self.assertEqual(context["entry"]["status"], "confirmed")
        self.assertEqual(
            context["owner_decisions"][-1]["changes"][0]["decision"]["status"],
            "resolved",
        )
        self.assertEqual(context["owner_decisions"][-1]["action"], "resolve")

    def test_short_answer_keeps_its_question_without_borrowing_other_turns(self):
        from review_lookup import ReviewGrant

        grant = ReviewGrant(str(self.ledger), "revision", (), (), {}, 0, "")
        lookup = ReviewLookup(self.ledger, grant)
        issue = dict(
            kind="review",
            id="issue",
            verdict="issue",
            entry_id="one",
            decide="Was this a shared cost?",
        )
        reply = dict(
            kind="review-message", review_issue_id="issue", actor="user", text="Yes"
        )
        prompt = dict(
            reply, id="prompt", actor="reviewer", text="Was 12.50 your share?"
        )
        lookup.audit_rows = [
            issue,
            dict(reply, id="first", reply_to="issue"),
            prompt,
            dict(
                prompt, id="other", review_issue_id="unrelated", text="Other purchase"
            ),
            dict(reply, id="second", reply_to="prompt"),
            dict(reply, id="wrong", reply_to="other"),
            dict(reply, id="missing", reply_to="unknown"),
            dict(reply, id="third", reply_to="second"),
        ]
        first, second, *detached = lookup.owner_decisions("one")
        self.assertEqual(first["in_reply_to"], issue["decide"])
        self.assertEqual(second["in_reply_to"], prompt["text"])
        self.assertEqual(second["text"], "Yes")
        self.assertTrue(all("in_reply_to" not in row for row in detached))
        self.assertEqual(lookup.owner_decisions("two"), [])

    def test_owner_context_invalidates_entry_version_without_changing_entry(self):
        first, _ = self.seed()
        source = audit.event(
            "review",
            line_id="a" * 32,
            verdict="issue",
            entry_id=first["id"],
            note="Check session",
            reviewer="Offline reviewer",
        )
        audit.append(self.ledger, source)
        self.checkpoint("Fictional issue source")
        before = self.lookup(source["id"])
        self.paged_entry(before, first["id"])
        version = before.version
        with self.client(worker=False) as client:
            saved = client.post(
                f"/api/review/issues/{source['id']}/keep/{token_hex(16)}",
                json=dict(note="Owner confirms this session."),
            )
            self.assertEqual(saved.status_code, 200, saved.text)
        after = self.lookup(source["id"])
        context = self.paged_entry(after, first["id"])
        self.assertNotEqual(version, after.version)
        self.assertEqual(
            context["owner_decisions"][-1]["note"], "Owner confirms this session."
        )

    def test_current_cycle_and_closing_day_are_explicit_readonly_context(self):
        first, _ = self.seed()
        first.update(
            date="2026-10-28",
            status="confirmed",
            description="Cedar monthly renewal",
            rule={"id": "b" * 16, "occurrence": "2026-10-28"},
        )
        previous: dict = {
            **deepcopy(first),
            "id": "c" * 16,
            "date": "2026-09-28",
            "rule": None,
        }
        accounts = self.load()[self.ledger / "data/accounts.json"]
        accounts["accounts"]["Liabilities:Card"] = metadata(
            "Liabilities:Card", kind="card", currency="INR"
        )
        dump(self.ledger / "data/accounts.json", accounts)
        for payment in (first, previous):
            payment["postings"][1]["account"] = "Liabilities:Card"
        dump(self.ledger / "data/expenses/2026.json", [previous, first])
        renewal = rule(
            "b" * 16, "2026-11-28", "Cedar monthly renewal", first["postings"]
        )
        dump(self.ledger / "data/forecast.json", [renewal])
        # A cutoff summary is read context, not evidence that this payment was filed.
        source = audit.event(
            "review",
            line_id="a" * 32,
            verdict="issue",
            entry_id=first["id"],
            note="Check cycle",
            reviewer="Offline reviewer",
        )
        audit.append(self.ledger, source)
        self.checkpoint("Fictional current recurring cycle")
        lookup = self.lookup(source["id"])
        summary = dict(
            id="d" * 16,
            kind="bank",
            account="Liabilities:Card",
            start="2026-09-28",
            end="2026-10-28",
            source="Bills/cutoff.pdf",
            members=[{"entry-id": previous["id"]}],
        )
        lookup.documents[lookup.ledger / "data/card-statements.json"] = [summary]
        context = json.loads(lookup.entry(first["id"])["data"])
        self.assertEqual(context["cycle"]["recurring"][0]["period"], "2026-10-28")
        self.assertEqual(
            context["cycle"]["recurring"][0]["payments"][0]["period"], "2026-09-28"
        )
        self.assertFalse(context["cycle"]["recurring"][0]["payments"][0]["linked"])
        self.assertEqual(
            context["cycle"]["recurring"][0]["payments"][0]["statement_ids"],
            [summary["id"]],
        )
        cutoff = context["cycle"]["statement_cutoffs"][0]
        self.assertTrue(cutoff["on_closing_date"])
        self.assertFalse(cutoff["member"])
        self.assertEqual(cutoff["membership_conclusion"], "inconclusive_at_cutoff")
        self.assertEqual(lookup.entry(previous["id"]), {"status": "outside_grant"})

    def proposal(self):
        first, _ = self.seed()
        first["status"] = "confirmed"
        dump(self.ledger / "data/expenses/2026.json", [first])
        source = audit.event(
            "review",
            line_id="a" * 32,
            verdict="issue",
            entry_id=first["id"],
            note="Check date",
            reviewer="Offline reviewer",
        )
        audit.append(self.ledger, source)
        self.checkpoint("Fictional confirmed source")
        lookup = self.lookup(source["id"])
        form = wire_entry(self.reader, first)
        form["entry"]["status"] = "pending"
        item = dict(
            line=source["id"],
            decide="Keep the current date or move to the statement date?",
            choices=[
                "Keep the current date and find the row",
                "Move to the statement date",
            ],
            suggestion=dict(kind="entry", target=first["id"], answer=form),
        )
        return first, source, lookup, form, item

    def test_date_choice_cannot_offer_unrelated_status_only_reopening(self):
        _, _, lookup, _, item = self.proposal()
        checked = check_suggestion(self.settings, lookup, item)
        self.assertEqual(checked["kind"], "question-only")
        self.assertIn("question", checked["reason"])
        self.assertEqual(
            item["choices"],
            ["Keep the current date and find the row", "Move to the statement date"],
        )
        followup = dict(
            item, text="Keep the current date or move to the statement date?"
        )
        followup.pop("decide")
        self.assertEqual(
            check_suggestion(self.settings, lookup, followup)["kind"], "question-only"
        )

    def test_valid_date_edit_and_explicit_pending_question_remain_available(self):
        _, _, lookup, form, item = self.proposal()
        form["entry"]["date"] = "2026-10-22"
        self.assertEqual(check_suggestion(self.settings, lookup, item)["kind"], "entry")
        form["entry"]["date"] = "2026-10-21"
        item.update(
            decide="Mark this payment pending until the date is checked?",
            choices=["Mark pending", "Keep confirmed"],
        )
        self.assertEqual(check_suggestion(self.settings, lookup, item)["kind"], "entry")
        item.update(decide="Was this the 21 Oct session?", choices=None)
        form["entry"]["description"] = "Cedar corrected session"
        self.assertEqual(check_suggestion(self.settings, lookup, item)["kind"], "entry")

    def test_saved_conflicting_card_cannot_be_opened_or_applied(self):
        first, source, lookup, form, item = self.proposal()
        # Simulate a legacy suggestion that predates the alignment guard.
        suggestion = dict(
            kind="entry",
            target=first["id"],
            form=form,
            version=entry_hash(first),
            id="e" * 32,
        )
        issue = dict(
            source,
            decide=item["decide"],
            choices=item["choices"],
            suggestion=suggestion,
        )
        link = dict(review_issue_id=issue["id"], review_suggestion_id=suggestion["id"])
        with self.assertRaisesRegex(ValueError, "out of date"):
            current_suggestion([issue], link, baseline=wire_entry(self.reader, first))
        with self.assertRaisesRegex(ValueError, "out of date"):
            save_link(
                [issue],
                dict(link, version=suggestion["version"]),
                "entry",
                first["id"],
                suggestion["version"],
                form,
                baseline=wire_entry(self.reader, first),
            )
        result = queue_projection(
            self.settings,
            self.head(),
            lookup.ledger,
            lookup.documents,
            [source, issue],
            [],
        )
        self.assertEqual(result["items"][0]["suggestion"]["kind"], "question-only")
        self.assertEqual(result["items"][0]["decide"], item["decide"])

    def test_legacy_saved_card_routes_refuse_without_changing_ledger(self):
        first, source, lookup, form, item = self.proposal()
        suggestion = dict(
            kind="entry",
            target=first["id"],
            form=form,
            version=entry_hash(first),
            id="e" * 32,
        )
        issue = audit.event(
            "review",
            line_id=source["id"],
            verdict="issue",
            entry_id=first["id"],
            reviewer="Offline reviewer",
            note="Check the session date",
            decide=item["decide"],
            choices=item["choices"],
            suggestion=suggestion,
        )
        self.add_audit(issue)
        self.checkpoint("Fictional legacy conflicting card")
        with self.client(worker=False) as client:
            before = self.head()
            opened = client.get(
                f"/api/review/issues/{issue['id']}/suggestion/{suggestion['id']}"
            )
            self.assertEqual(opened.status_code, 409, opened.text)
            link = dict(
                review_issue_id=issue["id"], review_suggestion_id=suggestion["id"]
            )
            body = dict(
                link, version=entry_hash(first), proposal=form, review_direct=True
            )
            response = client.post(
                f"/api/entries/{first['id']}/corrections/{token_hex(16)}", json=body
            )
            self.assertEqual(response.status_code, 409, response.text)
            self.assertEqual(self.head(), before)
            # An ordinary owner edit continues through the same locked save path.
            response = client.post(
                f"/api/entries/{first['id']}/corrections/{token_hex(16)}",
                json=dict(version=entry_hash(first), proposal=form),
            )
            self.assertEqual(response.status_code, 200, response.text)

    def test_pending_status_with_date_choices_and_saved_valid_edits(self):
        first, source, lookup, form, item = self.proposal()
        item["decide"] = "Mark this payment pending until we find its statement date?"
        self.assertEqual(
            check_suggestion(self.settings, lookup, item)["kind"], "question-only"
        )
        baseline = wire_entry(self.reader, first)
        # A genuine date change remains available when saved, including on a
        # pending entry. A status-only pending question remains available too.
        for change, question, choices in (
            ({"date": "2026-10-22"}, item["decide"], item["choices"]),
            ({}, "Mark this payment pending?", ["Mark pending", "Keep confirmed"]),
        ):
            proposal = deepcopy(form)
            proposal["entry"].update(change)
            suggestion = dict(
                kind="entry",
                target=first["id"],
                form=proposal,
                version=entry_hash(first),
                id="e" * 32,
            )
            issue = dict(
                source, decide=question, choices=choices, suggestion=suggestion
            )
            link = dict(
                review_issue_id=issue["id"], review_suggestion_id=suggestion["id"]
            )
            self.assertEqual(
                current_suggestion([issue], link, baseline=baseline), suggestion
            )
            self.assertFalse(
                save_link(
                    [issue],
                    dict(link, version=entry_hash(first)),
                    "entry",
                    first["id"],
                    entry_hash(first),
                    proposal,
                    baseline=baseline,
                )["review_suggestion_edited"]
            )
        form["entry"]["description"] = "Cedar corrected session"
        item["suggestion"]["answer"] = form
        self.assertEqual(check_suggestion(self.settings, lookup, item)["kind"], "entry")

    def test_edit_keeps_the_saved_punctuation(self):
        first, source, _, _, item = self.proposal()
        first.update(
            description="Cedar session \u2014 card",
            notes=["Owner\u2019s words", "Session 5\u20136"],
        )
        dump(self.ledger / "data/expenses/2026.json", [first])
        self.checkpoint("Fictional long dash")
        form = wire_entry(self.reader, first)
        form["entry"].update(
            date="2026-10-22",
            description="Cedar session - card",
            notes=["Owner's words", "Session 5-7", "Moved to the statement date"],
        )
        item["suggestion"]["answer"] = form
        checked = check_suggestion(self.settings, self.lookup(source["id"]), item)
        self.assertEqual(checked["kind"], "entry", checked)
        entry = checked["form"]["entry"]
        self.assertEqual(entry["date"], "2026-10-22")
        self.assertEqual(entry["description"], "Cedar session \u2014 card")
        self.assertEqual(
            entry["notes"],
            ["Owner\u2019s words", "Session 5-7", "Moved to the statement date"],
        )

    def test_existing_followup_reads_resolution_and_checks_proposal_alignment(self):
        from adapters.base import Result
        from datetime import datetime
        from threading import Event
        import time
        from types import SimpleNamespace
        from unittest.mock import Mock
        from review_followup import prepare

        first, source, lookup, form, item = self.proposal()
        with self.client(worker=False) as client:
            response = client.post(
                f"/api/entries/{first['id']}/corrections/{token_hex(16)}",
                json=dict(version=entry_hash(first), proposal=form),
            )
            self.assertEqual(response.status_code, 200, response.text)
            response = client.post(
                "/api/review/actions",
                json=self.body(
                    "resolve",
                    first["id"],
                    decision=dict(
                        status="resolved",
                        account="Expenses:Food",
                        label="",
                        notes="",
                        updatedAt="2026-11-01T12:00:00+00:00",
                    ),
                ),
            )
            self.assertEqual(response.status_code, 200, response.text)
        question = dict(
            source,
            line_id=source["id"],
            suggestion=QUESTION,
            decide=item["decide"],
            choices=item["choices"],
        )
        owner = dict(
            id="f" * 32,
            actor="user",
            time=datetime.now().astimezone().isoformat(),
            text="This is the current monthly session.",
        )
        weekly = SimpleNamespace(
            root=self.ledger,
            folder=self.ledger / "drafts/followup",
            settings=self.settings,
            stop=Event(),
        )
        seen = []

        def reply(task):
            context = json.loads(
                task.lookups.call("review_entry", {"entry_id": first["id"]})["data"]
            )
            seen.append(context)
            return Result(
                dict(
                    text="Keep the current date or move to the statement date?",
                    suggestion=dict(
                        item["suggestion"], answer={**form, "billing-period": None}
                    ),
                )
            )

        adapter = Mock(run=Mock(side_effect=reply))
        adapter.describe.return_value.isolation = True
        with patch("adapters.get_adapter", return_value=adapter):
            answer = prepare(
                weekly, self.head(), question, [owner], time.monotonic() + 15
            )
        self.assertEqual(answer["suggestion"]["kind"], "question-only")
        self.assertEqual(seen[0]["owner_decisions"][-1]["action"], "resolve")
        self.assertEqual(
            answer["text"], "Keep the current date or move to the statement date?"
        )
