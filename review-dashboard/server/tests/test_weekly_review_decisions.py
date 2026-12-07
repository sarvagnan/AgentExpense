"""Weekly review decisions through the fake batch adapter and normal save routes."""

from copy import deepcopy
import json
from secrets import token_hex

from support import FORMAT3, Fixture, posting, rule

import audit
from adapters.base import Result
from corrections import wire_entry
from store import dump
import test_review
import test_weekly_review_batch as batch_tests


class WeeklyReviewDecisionTests(Fixture):
    add = batch_tests.WeeklyReviewBatchTests.add
    clock = batch_tests.WeeklyReviewBatchTests.clock
    reviewer = batch_tests.WeeklyReviewBatchTests.reviewer
    run_batch = batch_tests.WeeklyReviewBatchTests.run_batch

    def review_suggestions(self, *items, rules=()):
        from weekly_review_batch import freeze_run

        def review(task):
            evidence = {}
            for item in task.lookups.call("review_pending", {})["items"]:
                line = item["id"]
                source = json.loads(
                    task.lookups.call("review_audit_line", {"line_id": line})["data"]
                )
                evidence[line] = list(source["evidence"])
            return Result(
                dict(
                    lines=[
                        dict(
                            line=line,
                            verdict="issue",
                            title="Check the saved details",
                            points=["Check the saved details"],
                            decide="Should the saved details change?",
                            evidence=evidence[line],
                            suggestion=suggestion,
                        )
                        for line, suggestion in items
                    ],
                    rules=list(rules),
                )
            )

        self.checkpoint("Fictional sources for checked suggestions")
        adapter = self.reviewer(None)
        adapter.run.side_effect = review
        result = self.run_batch(freeze_run(self.settings), adapter)
        self.assertEqual(result["status"], "committed", result)
        return {
            row["line_id"]: row
            for row in audit.records(self.view)
            if row["kind"] == "review"
        }

    def test_review_suggestion_reuses_entry_and_rule_checks(self):
        rows = test_review.ReviewTests.seed(self, statement=True)
        locked, ordinary = rows[2:4]
        recurring = rule(
            "a" * 16,
            "2026-12-01",
            "Fictional renewal",
            [posting("Expenses:Food", "10.00"), posting("Assets:Cash", "-10.00")],
        )
        dump(self.ledger / "data/forecast.json", [recurring])
        locked_form = wire_entry(self.settings, locked)
        locked_form["entry"]["postings"][0]["amount"] = "13.50"
        locked_form["entry"]["postings"][1]["amount"] = "-13.50"
        entry_form = wire_entry(self.settings, ordinary)
        entry_form["entry"]["description"] = "Willow Workshop admission"
        rule_form = {
            key: deepcopy(recurring[key])
            for key in (
                "description",
                "date",
                "status",
                "postings",
                "schedule",
                "amount",
                "notes",
            )
        }
        rule_form["postings"][0]["amount"] = "20.00"
        locked_id = self.add(entry_id=locked["id"])
        rule_id = self.add(rule_id=recurring["id"])
        entry_id = self.add(entry_id=ordinary["id"])
        rows = self.review_suggestions(
            (locked_id, dict(kind="entry", target=locked["id"], answer=locked_form)),
            (rule_id, dict(kind="rule", target=recurring["id"], form=rule_form)),
            (entry_id, dict(kind="entry", target=ordinary["id"], answer=entry_form)),
            rules=[
                dict(
                    rule=recurring["id"],
                    verdict="propose-removal",
                    reason="Check the schedule",
                )
            ],
        )
        findings = {identity: row["suggestion"] for identity, row in rows.items()}
        self.assertEqual(findings[locked_id]["kind"], "question-only")
        self.assertIn("statement", findings[locked_id]["reason"])
        self.assertEqual(findings[rule_id]["kind"], "question-only")
        self.assertIn("forecast", findings[rule_id]["reason"])
        self.assertEqual(findings[entry_id]["form"], entry_form)
        self.assertRegex(findings[entry_id]["id"], "^[0-9a-f]{32}$")

    def test_review_suggestion_stale_at_open_or_save(self):
        entry = test_review.ReviewTests.seed(self)[0]
        original = wire_entry(self.settings, entry)
        suggested = deepcopy(original)
        suggested["entry"]["description"] = "Willow Workshop admission"
        source = self.add(entry_id=entry["id"])
        issue = self.review_suggestions(
            (source, dict(kind="entry", target=entry["id"], answer=suggested))
        )[source]
        link = dict(
            review_issue_id=issue["id"], review_suggestion_id=issue["suggestion"]["id"]
        )
        url = f"/api/review/issues/{issue['id']}/suggestion/{issue['suggestion']['id']}"
        editor = f"/api/entries/{entry['id']}"
        with self.client(worker=False) as client:
            opened = client.get(url)
            self.assertEqual(opened.status_code, 200, opened.text)
            self.assertEqual(opened.json()["form"], suggested)

            self.assertEqual(opened.json()["baseline"], original)
            draft = client.post(editor + "/correction-form", json=link).json()
            draft_url = f"/api/drafts/{draft['id']}"
            claim = client.post(draft_url + "/claim", json={}).json()
            edited = deepcopy(suggested)
            edited["entry"]["notes"].append("Retain my draft edit")
            staged = client.post(
                draft_url + "/hand-form",
                json=dict(proposal=edited, claim_token=claim["claim_token"]),
            )
            self.assertEqual(staged.status_code, 200, staged.text)
            version = opened.json()["version"]
            concurrent = deepcopy(original)
            concurrent["entry"]["description"] = "Saved by the owner elsewhere"
            updated = client.post(
                editor + "/corrections/" + token_hex(16),
                json=dict(version=version, proposal=concurrent),
            )
            self.assertEqual(updated.status_code, 200, updated.text)
            for route in (url, url.rsplit("/", 1)[0] + "/" + "b" * 32):
                result = client.get(route)
                self.assertEqual(
                    (result.status_code, result.json()["detail"]),
                    (409, "Suggestion is out of date"),
                )
            save = client.post(
                editor + "/corrections/" + token_hex(16),
                json=dict(link, version=version, proposal=edited, draft_id=draft["id"]),
            )
            self.assertEqual(
                (save.status_code, save.json()["detail"]),
                (409, "Suggestion is out of date"),
            )
            self.assertEqual(client.get(draft_url).json()["hand_form"], edited)
            self.assertFalse(
                any(
                    row.get("review_issue_id") == issue["id"]
                    for row in audit.records(self.view)
                )
            )

    def test_queue_suggestion_direct_correction_is_exact_and_version_checked(self):
        from replacements import entry_hash
        from store import entries, load

        stale_entry, accepted_entry = test_review.ReviewTests.seed(self)[:2]
        proposals = {
            e["id"]: wire_entry(self.settings, e) for e in (stale_entry, accepted_entry)
        }
        for proposal in proposals.values():
            proposal["entry"]["notes"].append("The receipt confirms the shop name.")
        sources = {
            e["id"]: self.add(entry_id=e["id"]) for e in (stale_entry, accepted_entry)
        }
        findings = self.review_suggestions(
            *(
                (
                    source,
                    dict(kind="entry", target=identity, answer=proposals[identity]),
                )
                for identity, source in sources.items()
            )
        )

        def suggestion(entry, items):
            finding_id = findings[sources[entry["id"]]]["id"]
            item = next(row for row in items if row["id"] == finding_id)
            change = item["suggestion"]
            body = dict(
                version=change["version"],
                proposal=change["form"],
                approved_accounts=change["new_accounts"],
                review_issue_id=finding_id,
                review_suggestion_id=change["id"],
                review_direct=True,
            )
            return body, change

        with self.client(worker=False) as client:
            queue = "/api/drafts?include_added=true&include_review=true"
            items = client.get(queue).json()["review"]["items"]
            accepted, change = suggestion(accepted_entry, items)
            self.assertEqual(
                change["baseline"], wire_entry(self.settings, accepted_entry)
            )
            stale, _ = suggestion(stale_entry, items)
            edited = wire_entry(self.settings, stale_entry)
            edited["entry"]["notes"].append("The owner added a newer note.")
            url = f"/api/entries/{stale_entry['id']}/corrections/"
            update = client.post(
                url + token_hex(16),
                json=dict(version=entry_hash(stale_entry), proposal=edited),
            )
            self.assertEqual(update.status_code, 200, update.text)
            head = self.head()
            refused = client.post(url + token_hex(16), json=stale)
            self.assertEqual(refused.status_code, 409, refused.text)
            self.assertIn("Suggestion is out of date", refused.text)
            self.assertEqual(self.head(), head)

            op = token_hex(16)
            url = f"/api/entries/{accepted_entry['id']}/corrections/{op}"
            result = client.post(url, json=accepted)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["changed"], ["notes"])
            self.assertTrue(client.post(url, json=accepted).json()["replayed"])
            remaining = client.get(queue).json()["review"]["items"]
            self.assertNotIn(
                accepted["review_issue_id"], [row["id"] for row in remaining]
            )
            self.assertTrue(suggestion(stale_entry, remaining)[1]["outdated"])
        (record,) = [
            row for row in audit.records(self.view) if row.get("operation_id") == op
        ]
        self.assertEqual(record["actor"], "user")
        self.assertEqual(record["review_issue_id"], accepted["review_issue_id"])
        self.assertFalse(record["review_suggestion_edited"])
        saved = next(
            e for e in entries(load(self.view)) if e["id"] == accepted_entry["id"]
        )
        self.assertEqual(
            saved, {**accepted_entry, "notes": accepted["proposal"]["entry"]["notes"]}
        )
        message = self.last_change()
        self.assertIn("Changed: notes:", message)
        self.assertIn("Added-by: user (correction)", message)

    def test_review_owner_actions_close_only_on_verified_commit(self):
        from threading import Event
        from unittest.mock import patch
        from rules_service import snapshot
        from transactions import Transaction

        entry = test_review.ReviewTests.seed(self)[0]
        original = wire_entry(self.settings, entry)
        suggested = deepcopy(original)
        suggested["entry"]["description"] = "Willow Workshop admission"
        recurring = rule(
            "a" * 16, "2026-12-01", "Fictional membership", entry["postings"]
        )
        dump(self.ledger / "data/forecast.json", [recurring])
        rule_form = {
            key: deepcopy(recurring[key])
            for key in (
                "description",
                "date",
                "status",
                "postings",
                "schedule",
                "amount",
                "notes",
            )
        }
        rule_form["description"] = "Willow membership"
        entry_line, rule_line, keep_line = (
            self.add(entry_id=entry["id"]),
            self.add(rule_id=recurring["id"]),
            self.add(),
        )
        findings = self.review_suggestions(
            (entry_line, dict(kind="entry", target=entry["id"], answer=suggested)),
            (rule_line, dict(kind="rule", target=recurring["id"], form=rule_form)),
            (keep_line, dict(kind="question-only")),
            rules=[
                dict(
                    rule=recurring["id"],
                    verdict="propose-removal",
                    reason="Check the renewal",
                )
            ],
        )
        missing_target = self.add(entry_id="f" * 16)
        legacy = audit.event(
            "review",
            line_id=missing_target,
            verdict="issue",
            note="Check the archived source",
            reviewer="Offline reviewer",
        )
        audit.append(self.ledger, legacy)
        self.checkpoint("Fictional legacy issue")
        with self.client(worker=False) as client:

            def review_queue():
                response = client.get("/api/drafts?include_review=true")
                self.assertEqual(response.status_code, 200, response.text)
                queue = response.json()["review"]
                self.assertEqual(queue["needs_you"], len(queue["items"]))
                return {row["id"]: row for row in queue["items"]}

            def get_rule():
                return self.fresh_rules(client)["rules"][0]

            def prefill(line):
                issue = findings[line]
                suggestion = issue["suggestion"]
                url = f"/api/review/issues/{issue['id']}/suggestion/{suggestion['id']}"
                response = client.get(url)
                self.assertEqual(response.status_code, 200, response.text)
                link = dict(
                    review_issue_id=issue["id"], review_suggestion_id=suggestion["id"]
                )
                return dict(link, version=response.json()["version"]), response.json()[
                    "form"
                ]

            items = review_queue()
            self.assertEqual(client.get("/api/review/weekly").status_code, 200)
            self.assertEqual(items[legacy["id"]]["decide"], "Review the cited record.")
            self.assertEqual(
                client.get(items[legacy["id"]]["source_href"]).json()["id"],
                missing_target,
            )
            entry_link, proposal = prefill(entry_line)
            correct = f"/api/entries/{entry['id']}/corrections/" + token_hex(16)
            self.assertEqual(
                client.post(
                    correct, json=dict(entry_link, proposal=original)
                ).status_code,
                409,
            )
            entry_body = dict(entry_link, proposal=proposal)
            keep_issue = findings[keep_line]["id"]
            keep = f"/api/review/issues/{keep_issue}/keep/" + token_hex(16)
            note = dict(note="Confirmed the original details")
            # A save that fails before its commit: format 2's verifier, or format 3's last check.
            with (
                patch(
                    "ledger_writer.Pins.check",
                    side_effect=RuntimeError("Offline verifier refusal"),
                )
                if FORMAT3
                else patch.object(
                    Transaction,
                    "verified_commit",
                    side_effect=RuntimeError("Offline verifier refusal"),
                )
            ):
                self.assertEqual(client.post(correct, json=entry_body).status_code, 409)
                self.assertEqual(client.post(keep, json=note).status_code, 409)
            self.assertIn(entry_link["review_issue_id"], review_queue())
            self.assertIn(keep_issue, review_queue())
            saved = client.post(correct, json=entry_body)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertTrue(client.post(correct, json=entry_body).json()["replayed"])
            kept = client.post(keep, json=note)
            self.assertEqual(kept.status_code, 200, kept.text)
            self.assertEqual(
                client.post(keep, json=note).json()["audit_id"], kept.json()["audit_id"]
            )
            self.assertEqual(
                client.post(keep, json={"note": "Different note"}).status_code, 409
            )

            proposal_id = get_rule()["review"]["id"]
            frozen = self.format3_files is not None
            if frozen:  # The line waits in the root file for checkpoint() to seed it.
                self.freeze(0o644)
            audit.append(
                self.ledger,
                audit.event(
                    "rule-review",
                    rule_id=recurring["id"],
                    rule_verdict="confirm",
                    reason="The later payment matches",
                    reviewer="Offline reviewer",
                    run_id=token_hex(16),
                    batch=1,
                    rule_sources=[rule_line],
                ),
                lines=[] if frozen else None,
            )
            self.checkpoint("Fictional later automatic confirmation")
            before_edit = get_rule()
            self.assertEqual(before_edit["review"]["id"], proposal_id)
            self.assertIn(proposal_id, review_queue())

            rule_link, form = prefill(rule_line)
            form["description"] = "Willow annual membership"
            edit_rule = "/api/rules/operations/" + token_hex(16)
            dispose = "/api/rules/operations/" + token_hex(16)
            rebuilding, release = Event(), Event()

            def hold_edited_projection(*args, inputs, **kwargs):
                documents, _ = inputs
                forecast = documents[self.ledger / "data/forecast.json"]
                if any(row["description"] == form["description"] for row in forecast):
                    rebuilding.set()
                    self.assertTrue(
                        release.wait(30), "Rules rebuild was never released"
                    )
                return snapshot(*args, inputs=inputs, **kwargs)

            disposition = dict(action="kept", rule_id=recurring["id"])
            with patch("rules_service.snapshot", side_effect=hold_edited_projection):
                try:
                    edited = client.post(
                        edit_rule,
                        json=dict(
                            rule_link,
                            rule=form,
                            action="edited",
                            rule_id=recurring["id"],
                        ),
                    )
                    self.assertEqual(edited.status_code, 200, edited.text)
                    self.assertTrue(rebuilding.wait(10))
                    response = client.get("/api/rules")
                    self.assertEqual(response.status_code, 200, response.text)
                    stale = response.json()
                    self.assertIs(stale.get("fresh"), False)
                    stale_version = stale["rules"][0]["version"]
                    self.assertEqual(stale_version, before_edit["version"])
                    edited_head = self.head()
                    self.assertEqual(edited_head, edited.json()["commit_id"])
                    edited_audit = audit.records(self.view)
                    refused = client.post(
                        dispose,
                        json=dict(
                            disposition,
                            version=stale_version,
                            review_proposal_id=proposal_id,
                        ),
                    )
                    self.assertEqual(refused.status_code, 409, refused.text)
                    self.assertEqual(
                        refused.json()["detail"], "The rule changed; reload it"
                    )
                    self.assertEqual(self.head(), edited_head)
                    self.assertEqual(audit.records(self.view), edited_audit)
                finally:
                    release.set()

            fresh_rule = get_rule()
            self.assertEqual(fresh_rule["description"], form["description"])
            self.assertNotEqual(fresh_rule["version"], stale_version)
            disposition["version"] = fresh_rule["version"]
            self.assertEqual(
                client.post(
                    dispose, json=dict(disposition, review_proposal_id="b" * 32)
                ).status_code,
                409,
            )
            accepted = client.post(
                dispose, json=dict(disposition, review_proposal_id=proposal_id)
            )
            self.assertEqual(accepted.status_code, 200, accepted.text)
            accepted_commit = accepted.json()["commit_id"]
            self.assertEqual(self.head(), accepted_commit)
            self.assertNotEqual(accepted_commit, edited_head)
            items = review_queue()
            self.assertTrue(
                {
                    entry_link["review_issue_id"],
                    rule_link["review_issue_id"],
                    keep_issue,
                    proposal_id,
                }.isdisjoint(items)
            )
            self.assertIsNone(get_rule()["review"])
        audit_by_id = {row["id"]: row for row in audit.records(self.view)}
        self.assertFalse(
            audit_by_id[saved.json()["audit_id"]]["review_suggestion_edited"]
        )
        self.assertTrue(
            audit_by_id[edited.json()["audit_id"]]["review_suggestion_edited"]
        )
        self.assertEqual(
            audit_by_id[accepted.json()["audit_id"]]["review_proposal_id"], proposal_id
        )
        self.assertEqual(
            audit_by_id[kept.json()["audit_id"]]["review_issue_id"], keep_issue
        )
        self.assertNotIn(
            kept.json()["audit_id"],
            {r["id"] for r in audit.unreviewed(audit.records(self.view))},
        )

    def test_keep_recovers_unpublished_commit_and_lost_bookmark_reply(self):
        from unittest.mock import patch
        import commit
        from review_decisions import keep, owner_transaction

        for crash in (True, False):
            source = self.add()
            issue = audit.event(
                "review",
                line_id=source,
                verdict="issue",
                note="Check the fictional record",
                reviewer="Offline reviewer",
            )
            audit.append(self.ledger, issue)
            self.checkpoint("Prepare fictional Keep")
            operation = token_hex(16)
            before = self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
            original = commit.jj

            def bookmark(root, *args):
                if args[:2] == ("bookmark", "set"):
                    if crash:
                        raise SystemExit("Interrupted before bookmark")
                    original(root, *args)
                    raise OSError("Lost bookmark response")
                return original(root, *args)

            with patch.object(commit, "jj", bookmark):
                if crash:
                    with (
                        patch.object(commit, "rollback_commit", side_effect=SystemExit),
                        self.assertRaises(SystemExit),
                    ):
                        keep(self.settings, issue["id"], operation, "")
                    self.assertTrue(owner_transaction(self.settings).journal.is_file())
                    self.assertEqual(
                        self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id"),
                        before,
                    )
                else:
                    saved = keep(self.settings, issue["id"], operation, "")
            replay = keep(self.settings, issue["id"], operation, "")
            if not crash:
                self.assertEqual(saved["audit_id"], replay["audit_id"])
            self.assertFalse(owner_transaction(self.settings).journal.exists())
            self.assertEqual(
                [
                    r["id"]
                    for r in audit.records(self.view)
                    if r.get("operation_id") == operation
                ],
                [replay["audit_id"]],
            )
            self.assertEqual(
                self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"),
                self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id"),
            )

    def test_keep_refuses_unrelated_changes_after_its_baseline(self):
        from unittest.mock import patch
        from review_decisions import keep, owner_transaction
        from transactions import Transaction

        source = self.add()
        issue = audit.event(
            "review",
            line_id=source,
            verdict="issue",
            note="Check the fictional record",
            reviewer="Offline reviewer",
        )
        audit.append(self.ledger, issue)
        self.checkpoint("Prepare fictional Keep")
        before = self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
        path = self.ledger / "unrelated.txt"
        original = Transaction.verified_commit

        def edit(transaction, *args, **kwargs):
            path.write_text("Unrelated fictional edit")
            return original(transaction, *args, **kwargs)

        with (
            patch.object(Transaction, "verified_commit", edit),
            self.assertRaises(RuntimeError),
        ):
            keep(self.settings, issue["id"], token_hex(16), "")
        self.assertTrue(owner_transaction(self.settings).journal.exists())
        self.assertEqual(path.read_text(), "Unrelated fictional edit")
        self.assertEqual(
            self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id"), before
        )

    def test_keep_refuses_a_replaced_audit_prefix_before_the_snapshot(self):
        from unittest.mock import patch
        from review_decisions import keep, owner_transaction
        from transactions import Transaction

        self.add()  # An unrelated line that Keep must never drop.
        source = self.add()
        issue = audit.event(
            "review",
            line_id=source,
            verdict="issue",
            note="Check the fictional record",
            reviewer="Offline reviewer",
        )
        audit.append(self.ledger, issue)
        self.checkpoint("Prepare fictional Keep with prior audit rows")
        path = audit.audit_path(self.ledger, issue)
        original = path.read_bytes()
        stale = original.split(b"\n", 1)[1]
        before = self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
        operation = token_hex(16)
        snapshot = Transaction.snapshot

        def replace_prefix(transaction, targets, **options):
            path.write_bytes(stale)
            return snapshot(transaction, targets, **options)

        with (
            patch.object(Transaction, "snapshot", replace_prefix),
            self.assertRaisesRegex(RuntimeError, "before the audit append"),
        ):
            keep(self.settings, issue["id"], operation, "")
        self.assertEqual(path.read_bytes(), stale)
        self.assertFalse(owner_transaction(self.settings).journal.exists())
        self.assertEqual(
            self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id"), before
        )
        path.write_bytes(original)
        self.assertFalse(
            keep(self.settings, issue["id"], operation, "").get("replayed")
        )
        self.assertFalse(owner_transaction(self.settings).journal.exists())
        self.assertTrue(path.read_bytes().startswith(original))

    def test_review_attributes_a_missing_actor_once(self):
        from audit_changes import identity
        from store import read_json

        manifest_path = self.ledger / "ledger.json"
        manifest = read_json(manifest_path)
        manifest["auditStart"] = {"after": identity(self.ledger, "main")["commit"]}
        dump(manifest_path, manifest)
        self.checkpoint("Begin checking fictional history")
        test_review.ReviewTests.seed(self)
        commit = identity(self.ledger, "main")["commit"]

        with self.client(worker=False) as client:

            def items():
                return client.get("/api/drafts?include_review=true").json()["review"][
                    "items"
                ]

            found = next(row for row in items() if row["kind"] == "missing-actor")
            self.assertEqual(found["id"], commit)
            url = f"/api/review/unattributed/{commit}"
            self.assertEqual(
                client.post(url, json={"actor": "reviewer"}).status_code, 422
            )
            self.assertEqual(
                client.post(
                    "/api/review/unattributed/" + "b" * 40, json={"actor": "user"}
                ).status_code,
                409,
            )
            saved = client.post(url, json={"actor": "agent"})
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["actor"], "agent")
            replay = client.post(url, json={"actor": "user"}).json()
            self.assertEqual(replay["actor"], "agent")
            self.assertEqual(replay["audit_id"], saved.json()["audit_id"])
            self.assertEqual(items(), [])
            changes = [
                row
                for row in audit.unreviewed(audit.records(self.view))
                if row["kind"] == "change"
            ]
            if FORMAT3:
                from format3_review import revision_info

                for row in changes:
                    row["commit"] = revision_info(self.ledger, row["id"])["commit"]
            self.assertEqual(
                [(row["commit"], row["actor"]) for row in changes], [(commit, "agent")]
            )
            if FORMAT3:
                return  # Moving the audit boundary is a root (format 2) change.

            manifest["auditStart"]["after"] = "b" * 40
            dump(manifest_path, manifest)
            self.checkpoint("Fictional moved audit boundary")
            (diagnostic,) = items()
            self.assertEqual(diagnostic["kind"], "history-diagnostic")
            self.assertNotIn("actors", diagnostic)
