"""Checks what Review decisions, owner messages and the weekly review save and refuse."""

from copy import deepcopy
from datetime import datetime
from functools import partial
import json
import threading
from unittest.mock import Mock, patch

from support import Fixture, entry, metadata, png, posting, ready, rule

import audit
from confirmed_balances import BalanceRefusal
from drafts import Drafts
from format3_store import pinned_export, revision
from outcomes import draft_event
from review import apply, digest, import_preview, link_pair, snapshot
from review_decisions import keep, review_writer
from review_followup import owner_message, pending, reply_id, turn
from store import dump, entries, read_json
from weekly_review_service import WeeklyReview
from worker import Worker
from write_case import CLIENT, NOW, OPERATION, WriteCase, audit_rows, documents

PERSONA_SENSITIVE = True


class ReviewWrite(WriteCase):
    def setUp(self):
        super().setUp()
        self.use_persona()

    def check_write(self, run, *, code="ValueError", message=None, fault=False):
        """Save on a copy, or check that nothing was saved: a refusal with this message and
        code, or an injected fault."""

        if fault:
            message, code = "Injected failure", "RuntimeError"
        found = self.write(run, refusals={message: code} if message else None)
        if message:
            self.assertEqual(found["messages"], [])
            self.assertEqual(found["files"], self.files())
        return found

    def failing(self, run):
        """The same write, failed just before the store saves it."""

        def fail(settings):
            with self.failing_save(RuntimeError("Injected failure")) as save:
                try:
                    return run(settings)
                finally:
                    save.assert_called_once()

        return fail

    def state(self, root=None):
        """Review as the app reads it, from the committed ledger."""
        if root is None:
            return snapshot(self.view, clock=lambda: NOW)
        with pinned_export(root) as view:
            return snapshot(view, clock=lambda: NOW)

    def seed(self, *, issue=True, line_count=1):
        existing = audit.records(self.ledger)
        lines = [f"{10**18 + index:032x}" for index in range(line_count)]
        for line in lines:
            row = audit.event(
                "draft",
                draft_id="e" * 32,
                outcome="failed",
                text="Fictional expense",
                saved_at=None,
                pieces=None,
                files=[],
                questions=[],
                runs=[],
                proposal=None,
                doubts=[],
                check_errors=[],
                error=None,
                entry_id=None,
            )
            audit.append(
                self.ledger, dict(row, id=line, time=NOW.isoformat()), lines=existing
            )
        issue_id = "d" * 32
        if issue:
            row = audit.event(
                "review",
                line_id=lines[0],
                verdict="issue",
                note="Check the source",
                reviewer="Offline reviewer",
            )
            audit.append(
                self.ledger,
                dict(row, id=issue_id, time=NOW.isoformat()),
                lines=existing,
            )
        self.checkpoint("Seed fictional audit sources")
        return issue_id, lines

    def entry(self, *, pending=False, doubt=False, recurring=False):
        root = self.ledger
        day = NOW.date().isoformat()
        currency = read_json(root / "ledger.json")["defaultCurrency"]
        path = root / "data/accounts.json"
        accounts = read_json(path)
        cash, food = "Assets:Cash Box", "Expenses:Workshop"
        accounts["accounts"].update(
            {
                cash: metadata(cash, kind="cash", currency=currency),
                food: {"category": None},
            }
        )
        dump(path, accounts)
        postings = [posting(food, "10.00", currency), posting(cash, "-10.00", currency)]
        entry_id = "aa" * 8
        path = root / f"data/expenses/{day[:4]}.json"
        rows = read_json(path) if path.exists() else []
        row = entry(
            entry_id,
            day,
            "Willow Workshop",
            postings,
            status="pending" if pending else "confirmed",
            extensions={
                name: None for name in read_json(root / "ledger.json")["extensions"]
            },
        )
        dump(path, sorted([*rows, row], key=lambda value: value["date"]))
        if recurring:
            path = root / "data/forecast.json"
            scheduled = rule("fa" * 8, day, "Willow Workshops", postings)
            dump(path, [*read_json(path), scheduled])
        if doubt:
            row = audit.event(
                "draft",
                draft_id="e" * 32,
                outcome="added",
                text="Willow Workshop",
                saved_at=None,
                pieces=None,
                files=[],
                questions=[],
                runs=[],
                proposal=None,
                doubts=["Check the category"],
                check_errors=[],
                error=None,
                entry_id=entry_id,
            )
            audit.append(root, dict(row, id="ee" * 16, time=NOW.isoformat()))
        self.checkpoint("Seed fictional review entry")
        return entry_id

    def test_keep_then_replay(self):
        issue, _ = self.seed()

        def run(settings):
            saved = keep(settings, issue, OPERATION, "  Source checked.\nAll fine.  ")
            replay = keep(settings, issue, OPERATION, "Source checked.\nAll fine.")
            self.assertEqual(replay, dict(saved, replayed=True))
            with self.assertRaisesRegex(ValueError, "different payload"):
                keep(settings, issue, OPERATION, "Changed the note")
            return saved

        found = self.check_write(run)
        self.assertEqual(found["messages"], ["Keep as is after weekly review"])

    def test_keep_refusals(self):
        issue, _ = self.seed(issue=False)
        self.check_write(
            lambda settings: keep(settings, issue, OPERATION, ""),
            code="closed_issue",
            message="This review issue is already closed or unavailable",
        )
        self.check_write(
            lambda settings: keep(settings, issue, "invalid", ""),
            message="Supply an operation ID and a note of up to 2,000 characters",
        )

    def acknowledge(self, settings, entry_id, versions, **extra):
        with patch("review.datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            return apply(
                settings,
                dict(
                    action="acknowledge",
                    request_id=OPERATION,
                    entry_id=entry_id,
                    versions=versions,
                    **extra,
                ),
                clock=lambda: NOW,
            )

    def test_acknowledge_and_stale_pin(self):
        entry_id = self.entry(doubt=True)
        versions = {entry_id: self.state()["entries"][entry_id]["version"]}
        self.check_write(
            lambda settings: self.acknowledge(settings, entry_id, versions)
        )
        self.check_write(
            lambda settings: self.acknowledge(settings, entry_id, {}),
            message="These entries changed since you loaded Review. Reload and check them again.",
        )
        self.check_write(
            lambda settings: self.acknowledge(
                settings, entry_id, versions, statement_id="ff" * 8
            ),
            message="This overlapping row is no longer waiting for review",
        )

        self.check_write(
            self.failing(
                lambda settings: self.acknowledge(settings, entry_id, versions)
            ),
            fault=True,
        )

    def test_acknowledge_pending_refusal(self):
        entry_id = self.entry(pending=True)
        versions = {entry_id: self.state()["entries"][entry_id]["version"]}
        self.check_write(
            lambda settings: self.acknowledge(settings, entry_id, versions),
            message="Choose a category to resolve this pending entry",
        )

    def test_acknowledge_bank_overlap_links_statement_evidence(self):
        entry_id = self.entry()
        root = self.ledger
        account = "Assets:Cash Box"
        accounts = read_json(root / "data/accounts.json")
        currency = accounts["accounts"][account]["currency"]
        accounts["accounts"][account] = metadata(
            account, kind="bank", currency=currency
        )
        dump(root / "data/accounts.json", accounts)
        (root / "Bills").mkdir(exist_ok=True)
        sources = ["Bills/earlier.csv", "Bills/later.csv"]
        for source in sources:
            (root / source).write_text("Fictional bank statement")
        path = root / "data/expenses/2026.json"
        entries = read_json(path)
        expense = next(row for row in entries if row["id"] == entry_id)
        expense["evidence"] = [sources[0]]
        day = expense["date"]
        members = dict(
            date=day,
            serial="1",
            description="Willow Workshop",
            amount="10.00",
            direction="Debit",
            citation=dict(page=1, line=1),
            reference=None,
            balance=None,
        )
        path_to_statements = root / "data/card-statements.json"
        statements = read_json(path_to_statements)
        for index, (end, identity, assertion, source) in enumerate(
            zip(
                ("2026-11-26", "2026-11-27"),
                ("bb" * 8, "bc" * 8),
                ("bd" * 8, "be" * 8),
                sources,
                strict=True,
            )
        ):
            row = dict(
                members,
                disposition="recorded" if index == 0 else "overlap-pending",
                **{
                    "entry-id": entry_id if index == 0 else None,
                    "review-candidates": [entry_id] if index else [],
                },
            )
            statements.append(
                dict(
                    id=identity,
                    kind="bank",
                    account=account,
                    start=day,
                    end=end,
                    source=source,
                    rows=1,
                    members=[row],
                    reader="fictional-csv",
                    **{
                        "source-balance-style": None,
                        "opening-balance": "0.00",
                        "closing-balance": "-10.00",
                        "debits": "10.00",
                        "credits": "0.00",
                        "assertion-id": assertion,
                    },
                )
            )
            entries.append(
                entry(
                    assertion,
                    end,
                    "Statement closing balance",
                    [
                        posting(
                            account,
                            "0.00",
                            currency,
                            **{"assert": dict(amount="-10.00", commodity=currency)},
                        )
                    ],
                    evidence=[source],
                    extensions=expense["extensions"],
                )
            )
        dump(path, sorted(entries, key=lambda row: row["date"]))
        dump(path_to_statements, sorted(statements, key=lambda row: row["end"]))
        self.checkpoint("Seed the two fictional overlapping statements")
        versions = {entry_id: self.state()["entries"][entry_id]["version"]}
        result = self.check_write(
            lambda settings: self.acknowledge(
                settings, entry_id, versions, statement_id="bc" * 8, row_serial="1"
            )
        )
        self.assertNotEqual(
            result["files"]["data/card-statements.json"],
            self.files()["data/card-statements.json"],
        )
        saved = next(
            row
            for row in json.loads(result["files"]["data/card-statements.json"])
            if row["id"] == "bc" * 8
        )
        self.assertEqual(
            [
                saved["members"][0][key]
                for key in ("disposition", "entry-id", "review-candidates")
            ],
            ["already-in-ledger", entry_id, []],
        )
        expense = next(
            row
            for row in json.loads(result["files"]["data/expenses/2026.json"])
            if row["id"] == entry_id
        )
        self.assertEqual(expense["evidence"], sources)
        self.assertEqual(
            result["result"]["changes"][0]["reason"], "overlapping-statements"
        )

    def action_seed(self):
        root = self.ledger
        day = NOW.date().isoformat()
        manifest = read_json(root / "ledger.json")
        currency = manifest["defaultCurrency"]
        accounts_path = root / "data/accounts.json"
        accounts = read_json(accounts_path)
        cash, category = "Assets:Cash:Workshop", "Expenses:Workshop"
        accounts["accounts"].update(
            {
                cash: metadata(cash, kind="cash", currency=currency),
                category: {"category": None},
            }
        )
        dump(accounts_path, accounts)
        postings = [
            posting(category, "10.00", currency),
            posting(cash, "-10.00", currency),
        ]
        folder = root / "Bills" / day
        folder.mkdir(parents=True, exist_ok=True)
        rows = {}
        # The first duplicate precedes its eventual survivor among same-day rows.
        for suffix in ("b2", "b3", "b1", "b4"):
            identity = suffix * 8
            evidence = f"Bills/{day}/workshop-{suffix}.md"
            (root / evidence).write_text("Fictional workshop receipt")
            rows[identity] = entry(
                identity,
                day,
                "Atelier Érable",
                deepcopy(postings),
                status="pending",
                notes=["Original note"],
                evidence=[evidence],
                extensions={name: None for name in manifest["extensions"]},
            )
        one, two, third, last = (suffix * 8 for suffix in ("b1", "b2", "b3", "b4"))
        link_pair(rows, one, two, "amount-date-gap")
        link_pair(rows, one, last, "dissimilar-name")
        link_pair(rows, two, last, "several-candidates")
        path = root / "data/expenses/2026.json"
        original = read_json(path) if path.exists() else []
        dump(path, sorted([*original, *rows.values()], key=lambda row: row["date"]))
        self.checkpoint("Seed fictional review actions")
        return one, two, third, last

    def replace_action_rows(self, replacements, *added):
        path = "data/expenses/2026.json"
        originals = [replacements.get(row["id"], row) for row in self.stored(path)]
        dump(
            self.ledger / path,
            sorted([*originals, *added], key=lambda row: row["date"]),
        )

    def action_body(self, action, *ids, **extra):
        state = self.state()
        return dict(
            action=action,
            request_id=OPERATION,
            versions={i: state["entries"][i]["version"] for i in ids},
            **dict(zip(("entry_id", "other_id"), ids, strict=False)),
            **extra,
        )

    def check_action(self, body, **kwargs):
        def run(settings):
            return apply(settings, body, clock=lambda: NOW)

        return self.check_write(run, **kwargs)

    def classification(self, **extra):
        return dict(
            dict(
                status="resolved",
                account="Expenses:Classes",
                label="  Atelier Érable  ",
                notes=" Premiers mots\r\nDeuxième ligne\u2028Encore ",
                updatedAt=NOW.isoformat(),
            ),
            **extra,
        )

    def test_action_resolve_and_followup_versions_and_replay(self):
        one, _, pending, _ = self.action_seed()
        for action, identity in (("resolve", one), ("followup", pending)):
            with self.subTest(action=action):
                body = self.action_body(
                    action, identity, decision=self.classification(status="unreviewed")
                )

                def run(settings, action=action, identity=identity, body=body):
                    before = next(
                        row
                        for row in entries(documents(settings.ledger))
                        if row["id"] == identity
                    )
                    saved = apply(settings, body, clock=lambda: NOW)
                    after = self.state(settings.ledger)["entries"][identity]
                    self.assertEqual(
                        saved["changes"][0]["after_version"], after["version"]
                    )
                    self.assertEqual(
                        apply(settings, body, clock=lambda: NOW),
                        dict(saved, replayed=True),
                    )
                    with self.assertRaisesRegex(
                        ValueError, "already used for a different action"
                    ):
                        apply(
                            settings,
                            dict(body, decision=self.classification(label="Changed")),
                            clock=lambda: NOW,
                        )
                    row = next(
                        row
                        for row in entries(documents(settings.ledger))
                        if row["id"] == identity
                    )
                    if action == "resolve":
                        self.assertEqual(
                            row["notes"],
                            [
                                "Original note",
                                "Premiers mots",
                                "Deuxième ligne",
                                "Encore",
                            ],
                        )
                        self.assertEqual(
                            row["postings"][0]["account"], "Expenses:Classes"
                        )
                        self.assertEqual(row["postings"][1:], before["postings"][1:])
                        self.assertEqual(row["description"], "Atelier Érable")
                    else:
                        self.assertEqual(row, before)
                    return saved

                self.check_write(run)

    def test_action_decision_refusals(self):
        one, _, transfer_id, confirmed_id = self.action_seed()
        rows = {row["id"]: row for row in entries(self.load())}
        transfer, confirmed = rows[transfer_id], rows[confirmed_id]
        transfer["postings"][0]["account"] = transfer["postings"][1]["account"]
        confirmed["status"] = "confirmed"
        self.replace_action_rows({transfer_id: transfer, confirmed_id: confirmed})
        self.checkpoint("Seed a transfer and a reviewed entry")
        for action, identity, decision, message in (
            (
                "resolve",
                one,
                {},
                "A decision needs status, account, label, notes and updatedAt",
            ),
            (
                "followup",
                one,
                self.classification(label="x\u200fy"),
                "label: invisible or control character",
            ),
            (
                "resolve",
                one,
                self.classification(account=" "),
                "Choose an account to resolve this entry",
            ),
            (
                "resolve",
                one,
                self.classification(account="Expenses::Classes"),
                "Choose a valid ledger account",
            ),
            (
                "resolve",
                one,
                self.classification(account="Assets:Unclassified"),
                "Create this account with its kind and currency before choosing it",
            ),
            (
                "resolve",
                transfer_id,
                self.classification(),
                "This entry has no review posting",
            ),
            (
                "followup",
                confirmed_id,
                self.classification(),
                "This entry is no longer waiting for review",
            ),
        ):
            with self.subTest(message=message):
                self.check_action(
                    self.action_body(action, identity, decision=decision),
                    message=message,
                    # The words of a decision get the same check as an agent's.
                    code="ProposalError"
                    if message.startswith("label:")
                    else "ValueError",
                )

    def import_body(self, *decisions):
        payload = dict(
            reviewVersion=2, transactions=[dict(id=i, decision=d) for i, d in decisions]
        )
        preview = import_preview(self.view, payload, clock=lambda: NOW)
        return self.action_body(
            "import", payload=payload, preview_token=preview["token"]
        )

    def test_action_import_batch_and_pins(self):
        one, _, two, _ = self.action_seed()
        transfer = next(row for row in entries(self.load()) if row["id"] == two)
        transfer["status"] = "confirmed"
        cash = transfer["postings"][1]["account"]
        transfer["postings"][0]["account"] = cash
        self.replace_action_rows({two: transfer})
        record = audit.event(
            "draft",
            draft_id="e" * 32,
            outcome="added",
            text="Fictional workshop",
            saved_at=None,
            pieces=None,
            files=[],
            questions=[],
            runs=[],
            proposal=None,
            doubts=["Check both legs"],
            check_errors=[],
            error=None,
            entry_id=two,
        )
        audit.append(self.ledger, dict(record, id="ee" * 16, time=NOW.isoformat()))
        self.checkpoint("Seed an imported classification for a confirmed transfer")
        body = self.import_body(
            (one, self.classification()),
            (two, self.classification(account=cash, label="", notes="")),
        )
        result = self.check_action(body)["result"]
        self.assertEqual([row["entry_id"] for row in result["changes"]], [one, two])
        self.assertEqual(
            result["changes"][1]["after_version"],
            digest([transfer, result["audit_id"]]),
        )
        self.check_action(
            dict(body, preview_token="stale"),
            message="The import preview changed. Preview this file again.",
        )
        self.check_action(
            self.import_body(),
            message="No valid decisions to apply",
        )
        self.check_action(
            dict(body, payload={}),
            message="Choose a version 2 review export",
        )

    def test_action_separate_pair_and_refusals(self):
        one, two, third, _ = self.action_seed()
        body = self.action_body("separate", two, one)
        result = self.check_action(body)
        rows = {
            row["id"]: row
            for row in json.loads(result["files"]["data/expenses/2026.json"])
        }
        saved = result["result"]
        self.assertEqual(
            saved["changes"][0]["after_version"],
            digest([digest([rows[i], saved["audit_id"]]) for i in (two, one)]),
        )
        self.assertFalse(
            any(link["id"] == two for link in rows[one]["possible-duplicate-of"])
        )
        for action in ("separate", "merge"):
            self.check_action(
                self.action_body(action, one, one),
                message="Choose two different entries",
            )
            self.check_action(
                self.action_body(action, one, third),
                message="This duplicate was already settled. Reload Review.",
            )

    def test_action_merge_keeps_order_retargets_rules_and_keeps_evidence(self):
        one, two, third, last = self.action_seed()
        rows = {row["id"]: row for row in entries(self.load())}
        day = rows[one]["date"]
        forecast_path = self.ledger / "data/forecast.json"
        origin = {
            "kind": "owner",
            "words": None,
            "entry-ids": [two, one, third],
            "came-back": False,
        }
        removed = {"date": day, "entry-ids": [third, two]}
        linked = rule(
            "fa" * 8,
            day,
            "Workshop membership",
            rows[two]["postings"],
            lifecycle="removed",
            origin=origin,
            removal=removed,
        )
        rows[two]["rule"] = {"id": linked["id"], "occurrence": day}
        dump(forecast_path, [*read_json(forecast_path), linked])
        self.replace_action_rows({two: rows[two]})
        self.checkpoint("Seed a linked occurrence and rule evidence")
        result = self.check_action(self.action_body("merge", two, one))
        surviving = [
            row
            for row in json.loads(result["files"]["data/expenses/2026.json"])
            if row["id"] in (one, two, third, last)
        ]
        self.assertEqual([row["id"] for row in surviving], [third, one, last])
        kept = surviving[1]
        self.assertEqual(kept["postings"], rows[one]["postings"])
        self.assertEqual(kept["rule"], rows[two]["rule"])
        self.assertEqual(
            kept["possible-duplicate-of"], [dict(id=last, reason="dissimilar-name")]
        )
        self.assertEqual(kept["notes"], ["Original note"])
        self.assertEqual(
            kept["evidence"], rows[one]["evidence"] + rows[two]["evidence"]
        )
        self.assertTrue(all(source in result["files"] for source in kept["evidence"]))
        row = json.loads(
            result["audit"][f"data/additions/{NOW.year}.jsonl"].splitlines()[-1]
        )
        changed = row["rule_changes"][0]
        self.assertEqual(changed["before"], linked)
        self.assertEqual(changed["after"]["origin"]["entry-ids"], [one, third])
        self.assertEqual(changed["after"]["removal"]["entry-ids"], [third, one])
        self.assertEqual(
            row["changes"][0]["after_version"],
            digest([None, digest([kept, row["id"]])]),
        )

    def test_action_merge_refuses_conflicting_occurrences(self):
        one, two, _, _ = self.action_seed()
        rows = {row["id"]: row for row in entries(self.load())}
        path = self.ledger / "data/forecast.json"
        day = rows[one]["date"]
        linked = rule("fa" * 8, day, "Workshop membership", rows[one]["postings"])
        rows[one]["rule"] = {"id": linked["id"], "occurrence": day}
        rows[two]["rule"] = {"id": linked["id"], "occurrence": "2026-10-25"}
        dump(path, [*read_json(path), linked])
        self.replace_action_rows({i: rows[i] for i in (one, two)})
        self.checkpoint("Seed conflicting rule occurrences")
        self.check_action(
            self.action_body("merge", one, two),
            message="These entries link different rule occurrences. Reconcile their rules before merging.",
        )

    def test_action_merge_prefers_filed_membership_and_refuses_two_members(self):
        one, two, _, _ = self.action_seed()
        root = self.ledger
        rows = {row["id"]: row for row in entries(self.load())}
        accounts_path, statements_path = (
            root / "data/accounts.json",
            root / "data/card-statements.json",
        )
        accounts = self.stored("data/accounts.json")
        statements = self.stored("data/card-statements.json")
        equity = "Equity:Opening Balances:Workshop"
        accounts["accounts"][equity] = {}
        for number, identity in enumerate((two, one), start=1):
            row = rows[identity]
            currency = row["postings"][1]["commodity"]
            account = f"Liabilities:Credit Cards:Workshop {number}"
            accounts["accounts"][account] = metadata(
                account, kind="card", currency=currency
            )
            source = f"Bills/workshop-statement-{number}.pdf"
            (root / source).write_bytes(b"%PDF-fictional workshop statement")
            end, start = "2026-11-27", "2026-11-24"
            row["postings"][1]["account"] = account
            row["statement"] = {
                "end": end,
                "serial": f"workshop-card-{number}",
                "page": 1,
                "source-page": None,
                "source-row": None,
            }
            row["evidence"].append(source)
            statements.append(
                dict(
                    kind="card",
                    id=f"f{number}" * 8,
                    account=account,
                    start=start,
                    end=end,
                    source=source,
                    purchases="10.00",
                    credits="0.00",
                    rows=1,
                    **{
                        "previous-balance": "0.00",
                        "cash-advances": None,
                        "total-due": "10.00",
                    },
                )
            )
            opening = entry(
                f"e{number}" * 8,
                start,
                "Workshop card opening",
                [posting(account, "0.00", currency), posting(equity, "0.00", currency)],
                extensions=row["extensions"],
            )
            self.replace_action_rows({identity: row}, opening)
            dump(accounts_path, accounts)
            dump(statements_path, statements)
            self.checkpoint("File a fictional card statement")
            body = self.action_body("merge", one, two)
            if number == 1:
                saved = self.check_action(body)
                self.assertEqual(saved["result"]["changes"][0]["kept_id"], two)
                candidate = next(
                    r
                    for r in json.loads(saved["files"]["data/expenses/2026.json"])
                    if r["id"] == two
                )
                self.assertEqual(candidate["postings"], row["postings"])
                self.assertEqual(
                    saved["files"]["data/card-statements.json"],
                    self.files()["data/card-statements.json"],
                )
            else:
                self.check_action(
                    body,
                    message="Both entries belong to filed statements. "
                    "Reconcile their membership before merging.",
                )

    def test_action_merge_refuses_confirmed_balance_change(self):
        one, two, _, _ = self.action_seed()
        row = next(row for row in entries(self.load()) if row["id"] == one)
        cash = row["postings"][1]
        assertion = entry(
            "fa" * 8,
            row["date"],
            "Workshop cash balance",
            [
                dict(
                    cash,
                    amount="0.00",
                    **{"assert": dict(amount="-40.00", commodity=cash["commodity"])},
                )
            ],
            extensions=row["extensions"],
        )
        self.replace_action_rows({}, assertion)
        self.checkpoint("Seed a same-day balance after both duplicate payments")
        body = self.action_body("merge", one, two)
        refusals = []

        def run(settings):
            with self.assertRaises(ValueError) as refused:
                apply(settings, body, clock=lambda: NOW)
            refusals.append(refused.exception)

        found = self.check_write(run)
        self.assertEqual(found["messages"], [])
        self.assertEqual(found["files"], self.files())
        (error,) = refusals
        self.assertEqual(str(error), "Not saved: a confirmed balance would change")
        assert isinstance(error, BalanceRefusal)
        self.assertEqual(error.refusal["entry_id"], assertion["id"])
        self.assertEqual(error.refusal["difference"], "10.00")

    def test_action_merge_refuses_missing_evidence(self):
        one, two, _, _ = self.action_seed()
        source = next(row for row in entries(self.load()) if row["id"] == two)[
            "evidence"
        ][0]
        body = self.action_body("merge", one, two)

        def run(settings):
            receipt = settings.ledger / source
            content = receipt.read_bytes()
            receipt.unlink()
            try:
                return apply(settings, body, clock=lambda: NOW)
            finally:  # `write` reads every file of the ledger afterwards.
                receipt.write_bytes(content)

        self.check_write(
            run, message=f'{one}: missing or invalid evidence path "{source}"'
        )

    def test_each_action_refuses_stale_entries_and_a_failed_save_changes_nothing(self):
        one, two, third, _ = self.action_seed()
        decision = self.classification()
        bodies = [
            self.action_body("resolve", third, decision=decision),
            self.action_body("followup", third, decision=decision),
            self.import_body((third, decision)),
            self.action_body("separate", one, two),
            self.action_body("merge", one, two),
        ]
        for body in bodies:
            with self.subTest(action=body["action"]):
                if body["action"] != "import":
                    self.check_action(
                        dict(body, versions={}),
                        message="These entries changed since you loaded Review. Reload and check them again.",
                    )
                self.check_write(
                    self.failing(partial(apply, body=body, clock=lambda: NOW)),
                    fault=True,
                )

    def send(
        self,
        settings,
        issue,
        *,
        attachment=False,
        text="The receipt is final.\r\nIt includes delivery.",
    ):
        drafts = Drafts(settings.ledger, clock=lambda: NOW)
        draft_id = None
        if attachment:
            draft = drafts.create(
                client_time=CLIENT["client_time"], client_zone=CLIENT["client_zone"]
            )
            draft_id = draft["id"]
            upload = drafts.folder(draft_id) / "files" / ("f" * 32 + ".png")
            upload.write_bytes(png())
            draft["files"] = [dict(name=upload.name, original_name="confirmation.png")]
            drafts.put(draft)
        result = owner_message(
            settings, drafts, issue, OPERATION, "answer", text, draft_id
        )
        replay = owner_message(
            settings, drafts, issue, OPERATION, "answer", text, draft_id
        )
        self.assertEqual(replay, dict(result, replayed=True))
        return result

    def test_owner_message_evidence_replay_and_empty_refusal(self):
        issue, _ = self.seed()
        result = self.check_write(
            lambda settings: self.send(settings, issue, attachment=True)
        )
        evidence = (
            f"Bills/Reviews/{issue}/{result['result']['audit_id']}/" + "f" * 32 + ".png"
        )
        self.assertEqual(result["files"][evidence], png())
        self.check_write(
            lambda settings: self.send(settings, issue, text=" "),
            code="empty_message",
            message="Supply an answer or an attachment",
        )

        def failure(settings):
            try:
                return self.failing(
                    lambda settings: self.send(settings, issue, attachment=True)
                )(settings)
            finally:
                # The upload stays in its draft, free for another try.
                (draft,) = [
                    draft
                    for draft in Drafts(settings.ledger, clock=lambda: NOW).all()
                    if draft["files"]
                ]
                self.assertEqual(draft["state"], "editing")
                self.assertNotIn("reserved_op", draft)

        self.check_write(failure, fault=True)

    def test_reviewer_reply_stale_and_failed_turn(self):
        issue, _ = self.seed()
        owner = audit.event(
            "review-message",
            actor="user",
            review_issue_id=issue,
            operation_id=OPERATION,
            reply_to=issue,
            text="It includes delivery.",
            request_hash="f" * 64,
        )
        audit.append(self.ledger, dict(owner, time=NOW.isoformat()))
        self.checkpoint("Fictional owner question")

        def reply(settings, *, stale=False):
            current = revision(settings.ledger)
            rows = audit_rows(settings.ledger)
            owner = pending(rows)[issue]
            weekly = WeeklyReview(
                settings,
                Mock(),
                threading.Event(),
                clock=lambda: NOW.timestamp(),
                today=lambda: NOW.date().isoformat(),
            )
            job = dict(
                id=reply_id(owner),
                answer=dict(text="That resolves the question.", suggestion=None),
                revision=current,
                profile="stale" if stale else weekly.profile,
            )
            state = dict(followups={issue: job})
            with patch.object(weekly, "write"):
                self.assertTrue(turn(weekly, state, current, rows, owner))
            return state

        found = self.check_write(reply)
        self.assertEqual(found["messages"], ["Record weekly reviewer reply"])
        self.assertEqual(
            self.check_write(lambda settings: reply(settings, stale=True))["messages"],
            [],
        )

        def failure(settings):
            result = self.failing(reply)(settings)
            self.assertEqual(
                result["followups"][issue]["error"],
                "The reviewer reply could not be saved.",
            )
            return result

        with self.assertLogs(level="ERROR"):
            self.assertEqual(self.check_write(failure)["files"], self.files())

    def batch(self, settings, verdicts, *, issue=None, rule_sources=None):
        """Save one batch of verdicts as run_batch does."""
        marker = audit.event(
            "weekly-review-run",
            run_id="b" * 32,
            trigger="manual",
            slot=None,
            started=NOW.isoformat(),
            batch=1,
            status="batch",
            ended=NOW.isoformat(),
            adapter="fake",
            model="offline",
            effort="high",
            period=[NOW.isoformat(), NOW.isoformat()],
            checked=len(verdicts),
            issues=sum(row["verdict"] == "issue" for row in verdicts),
        )
        carry = [
            audit.event(
                "review-carry-over",
                run_id=marker["run_id"],
                review_issue_id=issue,
                decide="Check the earlier source.",
                prior_turns=[],
            )
        ]
        with review_writer(settings).session() as session:
            return audit.review(
                settings.ledger,
                verdicts,
                "fake/offline",
                "Weekly review batch",
                lock_fd=session.fd,
                marker=marker,
                rule_sources=rule_sources,
                carry=carry if issue else (),
                session=session,
                operation=OPERATION,
            )

    def test_weekly_batch_covered_rule_carry_and_failure(self):
        issue, (_, covered, open_line) = self.seed(line_count=3)
        self.entry(recurring=True)
        rule_id = "fa" * 8
        verdicts = [
            dict(line=covered, verdict="covered", issue_line=open_line),
            dict(
                line=open_line,
                verdict="issue",
                note="Check these entries",
                title="Check the source",
                points=["The audit needs an answer"],
                decide="Is this correct?",
                evidence=[],
                evidence_refs=[],
                choices=["Keep", "Check"],
                suggestion=dict(kind="question-only"),
            ),
            dict(rule=rule_id, verdict="propose-removal", reason="Check the renewal"),
        ]

        def save(settings):
            return self.batch(
                settings, verdicts, issue=issue, rule_sources={rule_id: [open_line]}
            )

        def run(settings):
            before = len(audit_rows(settings.ledger))
            saved = save(settings)
            rows = audit_rows(settings.ledger)[before:]
            self.assertEqual([row["id"] for row in rows], saved["audit_ids"])
            self.assertEqual(
                [row["kind"] for row in rows],
                [
                    "review",
                    "review",
                    "rule-review",
                    "review-carry-over",
                    "weekly-review-run",
                ],
            )
            self.assertEqual(rows[0]["review_issue_id"], rows[1]["id"])
            self.assertEqual(rows[2]["rule_sources"], [open_line])
            self.assertEqual(rows[3]["review_issue_id"], issue)
            return saved

        self.assertEqual(self.check_write(run)["messages"], ["Weekly review batch"])
        self.check_write(self.failing(save), fault=True)

    def test_weekly_batch_refusals(self):
        _, (one, two) = self.seed(line_count=2)
        verdict = dict(line=two, verdict="ok", note="Checked")
        for verdicts, code, message in (
            (
                [verdict, verdict],
                "duplicate_verdict",
                f"A line has a verdict more than once: {two}",
            ),
            (
                [dict(verdict, line=one)],
                "ValueError",
                "The audit line already has a verdict",
            ),
            (
                [dict(verdict, line="bad")],
                "missing_line",
                "--line must identify a draft or statement audit line, or a rule operation: bad",
            ),
            (
                [dict(verdict, verdict="maybe")],
                "invalid_verdict",
                "A verdict must be ok or issue",
            ),
            ([dict(verdict, note=" ")], "missing_note", "Each verdict needs a note"),
            (
                [dict(verdict, extra="unexpected")],
                "invalid_verdict_shape",
                "Each outcome verdict needs exactly line, verdict and note; a rule verdict needs rule, verdict and reason",
            ),
            (
                [dict(rule="af" * 8, verdict="confirm", reason="Checked")],
                "missing_rule",
                "A rule verdict must identify an existing rule",
            ),
        ):
            with self.subTest(message=message):
                self.check_write(
                    partial(self.batch, verdicts=verdicts),
                    code=code,
                    message=message,
                )

    def test_weekly_finish_and_fault(self):
        def finish(settings):
            weekly = WeeklyReview(
                settings, Mock(), threading.Event(), clock=lambda: NOW
            )
            run = dict(
                run_id="b" * 32,
                trigger="manual",
                slot=None,
                started=NOW.isoformat(),
                **weekly.reviewer,
            )
            pinned, _, rows = weekly.published()
            report = dict(fine=[], decisions=[], patterns=[])
            self.assertTrue(weekly.finish(run, rows, pinned, report))
            summary, marker = audit_rows(settings.ledger)[-2:]
            self.assertEqual(summary["report"], report)
            self.assertEqual((marker["status"], marker["checked"]), ("empty", 0))

        self.assertEqual(self.check_write(finish)["messages"], ["Finish weekly review"])
        self.check_write(self.failing(finish), fault=True)

    def outcome(self, settings, outcome, **fields):
        """Record a draft's outcome as the worker does, and give the draft it leaves."""
        drafts = Drafts(settings.ledger, clock=lambda: NOW)
        draft = drafts.create(text="Fictional expense", **CLIENT)
        row = dict(draft_event(draft, outcome), **fields)
        draft["audit_pending"] = [row]
        drafts.put(draft)
        worker = Worker(settings, drafts)
        worker.active_sqlite = True
        worker.flush_store_audits(drafts, [draft])
        return row, drafts.get(draft["id"])

    def test_each_draft_outcome_is_recorded(self):
        for outcome in ("failed", "not_expense", "discarded"):
            with self.subTest(outcome=outcome):

                def run(settings, outcome=outcome):
                    row, draft = self.outcome(settings, outcome)
                    self.assertEqual(draft["audit_pending"], [])
                    saved = audit_rows(settings.ledger)[-1]
                    self.assertEqual({key: saved[key] for key in row}, row)

                (message,) = self.check_write(run)["messages"]
                self.assertTrue(
                    message.startswith(f"Record dashboard draft outcome: {outcome}\n"),
                    message,
                )

    def test_an_outcome_that_cannot_be_saved_stays_pending_with_its_error(self):
        def malformed(settings):
            row, draft = self.outcome(settings, "failed", version=0)
            self.assertEqual(draft["audit_pending"], [row])
            self.assertIn("1 was expected", draft["audit_error"])

        def failed(settings):
            row, draft = self.failing(lambda s: self.outcome(s, "failed"))(settings)
            self.assertEqual(draft["audit_pending"], [row])
            self.assertEqual(draft["audit_error"], "Injected failure")

        for run in (malformed, failed):
            found = self.check_write(run)
            self.assertEqual(found["messages"], [])
            self.assertEqual(found["files"], self.files())


class TypingAndHandPreview(Fixture):
    def test_typing_hint_keeps_the_unsupported_format_guard(self):
        with self.client(worker=False) as client:
            path = self.ledger / "ledger.json"
            original = path.read_bytes()
            try:
                manifest = json.loads(original)
                manifest["format"] = 4
                path.write_text(json.dumps(manifest))
                self.assertEqual(
                    client.post(
                        "/api/add/interpret", json={"text": "bank statement October"}
                    ).status_code,
                    409,
                )
            finally:
                path.write_bytes(original)

    def test_typing_interpretation_neither_loads_the_store_nor_takes_a_writer_lock(
        self,
    ):
        with self.client(worker=False) as client:
            with (
                patch(
                    "add_intake.load",
                    side_effect=ValueError("Temporary cross-document rule link"),
                ),
                patch(
                    "app.ledger_lock",
                    side_effect=AssertionError(
                        "Typing must not acquire the exclusive lock"
                    ),
                ),
            ):
                response = client.post(
                    "/api/add/interpret", json={"text": "bank statement October"}
                )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["kind"], "statement")

    def test_public_hand_preview_translates_store_cross_field_cost_refusals(self):
        with self.client(worker=False) as client:
            identity = self.create(client)
            self.save(client, identity)
            url = "/api/drafts/" + identity
            token = client.post(url + "/claim", json={}).json()["claim_token"]
            for amount, cost_currency, words in [
                ("100.00", "INR", "different currency"),
                ("0.00", "USD", "other than zero"),
            ]:
                with self.subTest(amount=amount):
                    form = deepcopy(ready())
                    form["entry"]["postings"][0].update(
                        amount=amount,
                        cost={"amount": "12.00", "commodity": cost_currency},
                    )
                    response = client.post(
                        url + "/hand-form",
                        json={"claim_token": token, "proposal": form},
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertFalse(response.json()["ok"])
                    message = " ".join(response.json()["checks"])
                    self.assertIn(words, message)
                    for raw in (
                        "validation error",
                        "Value error",
                        "input_value",
                        "StorePosting",
                        "type=value_error",
                        "https://errors.pydantic",
                    ):
                        self.assertNotIn(raw, message)
