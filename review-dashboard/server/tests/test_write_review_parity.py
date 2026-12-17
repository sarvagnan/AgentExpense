"""Checked format 2 review writes on cloned fictional ledgers."""

from copy import deepcopy
from datetime import datetime
import json
import os
import secrets
import shutil
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch

from support import APPLICATION, entry, metadata, png, posting, rule

import audit
from audit_changes import identity
from drafts import Drafts
from ledger_lock import ledger_lock
from outcomes import OutcomeTransaction, draft_event
from review import apply, digest, import_preview, link_pair, snapshot
from review_decisions import attribute, keep, owner_transaction
from review_followup import owner_message, pending, reply_id, turn
from store import dump, entries, load, read_json
from transactions import Transaction
from weekly_review_service import WeeklyReview
from write_parity import CLIENT, NOW, OPERATION, WriteParity, files

PERSONA_SENSITIVE = True


class ReviewWriteParity(WriteParity):
    def setUp(self):
        super().setUp()
        persona = os.environ.get("W5_FIXTURE", "asha")
        source = APPLICATION / "fixtures/ledgers" / persona
        for path in self.ledger.iterdir():
            if path.name in ("data", "Bills"):
                shutil.rmtree(path)
        for name in ("data", "Bills", "extensions", "readers"):
            if (source / name).is_dir():
                shutil.copytree(source / name, self.ledger / name)
        for name in ("ledger.json", "AGENTS.md"):
            shutil.copyfile(source / name, self.ledger / name)
        self.checkpoint("Start from the fictional persona")
        self.addCleanup(self.remove_parity_copies)

    def remove_parity_copies(self):
        for path in self.base.glob("ledger-parity-*"):
            shutil.rmtree(path)

    def compare_case(
        self, run, *, code=None, message=None, plans=1, fault=False, recover=None
    ):
        def allocate(settings):
            # Checked-in ledgers can already use the harness's smallest IDs.
            allocate_id = secrets.token_hex
            with patch(
                "secrets.token_hex",
                side_effect=lambda size: "c" + allocate_id(size)[1:],
            ):
                return run(settings)

        try:
            found = self.compare_write(
                allocate,
                refusals={message: code} if code else None,
                plans=plans,
                recover=recover,
            )
            if message:
                self.assertEqual(found["refusal"][1], message)
                self.assertEqual(found["messages"], [])
            elif fault:
                self.assertIn("Injected", found["refusal"][1])
                self.assertEqual(found["messages"], [])
            else:
                self.assertIsNone(found["refusal"])
            return found
        finally:
            self.remove_parity_copies()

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

        found = self.compare_case(run)
        self.assertEqual(found["messages"], ["Keep as is after weekly review\n"])

    def test_keep_refusals(self):
        issue, _ = self.seed(issue=False)
        self.compare_case(
            lambda settings: keep(settings, issue, OPERATION, ""),
            code="closed_issue",
            message="This review issue is already closed or unavailable",
        )
        self.compare_case(
            lambda settings: keep(settings, issue, "invalid", ""),
            plans=0,
            message="Supply an operation ID and a note of up to 2,000 characters",
        )

    def test_keep_interrupted_append_recovers_the_suffix(self):
        issue, _ = self.seed()

        def run(settings):
            with patch.object(
                Transaction,
                "verified_commit",
                side_effect=SystemExit("Injected interruption"),
            ):
                with self.assertRaisesRegex(SystemExit, "Injected interruption"):
                    keep(settings, issue, OPERATION, "")
            self.assertTrue(owner_transaction(settings).journal.is_file())
            raise RuntimeError("Injected interruption")

        def recover(settings):
            from review_decisions import recover_owner

            with ledger_lock(settings.ledger):
                tx = owner_transaction(settings)
                recover_owner(tx)
                self.assertFalse(tx.journal.exists())

        found = self.compare_case(run, fault=True, recover=recover)
        self.assertEqual(found["files"], files(self.ledger))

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
        versions = {
            entry_id: snapshot(self.ledger, clock=lambda: NOW)["entries"][entry_id][
                "version"
            ]
        }
        self.compare_case(
            lambda settings: self.acknowledge(settings, entry_id, versions)
        )
        self.compare_case(
            lambda settings: self.acknowledge(settings, entry_id, {}),
            code="stale_entries",
            message="These entries changed since you loaded Review. Reload and check them again.",
        )
        self.compare_case(
            lambda settings: self.acknowledge(
                settings, entry_id, versions, statement_id="ff" * 8
            ),
            code="stale_overlap",
            message="This overlapping row is no longer waiting for review",
        )

        def failure(settings):
            with patch.object(
                Transaction,
                "verified_commit",
                side_effect=RuntimeError("Injected failure"),
            ):
                return self.acknowledge(settings, entry_id, versions)

        found = self.compare_case(failure, fault=True)
        self.assertEqual(found["files"], files(self.ledger))

    def test_acknowledge_pending_refusal(self):
        entry_id = self.entry(pending=True)
        versions = {
            entry_id: snapshot(self.ledger, clock=lambda: NOW)["entries"][entry_id][
                "version"
            ]
        }
        self.compare_case(
            lambda settings: self.acknowledge(settings, entry_id, versions),
            code="pending_entry",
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
        versions = {
            entry_id: snapshot(root, clock=lambda: NOW)["entries"][entry_id]["version"]
        }
        result = self.compare_case(
            lambda settings: self.acknowledge(
                settings, entry_id, versions, statement_id="bc" * 8, row_serial="1"
            )
        )
        self.assertNotEqual(
            result["files"]["data/card-statements.json"],
            path_to_statements.read_bytes(),
        )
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
        path = self.ledger / "data/expenses/2026.json"
        originals = [replacements.get(row["id"], row) for row in read_json(path)]
        dump(path, sorted([*originals, *added], key=lambda row: row["date"]))

    def action_body(self, action, *ids, **extra):
        state = snapshot(self.ledger, clock=lambda: NOW)
        return dict(
            action=action,
            request_id=OPERATION,
            versions={i: state["entries"][i]["version"] for i in ids},
            **dict(zip(("entry_id", "other_id"), ids)),
            **extra,
        )

    def action_compare(self, body, **kwargs):
        def run(settings):
            return apply(settings, body, clock=lambda: NOW)

        return self.compare_case(run, **kwargs)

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

                def run(settings):
                    before = next(
                        row
                        for row in entries(load(settings.ledger))
                        if row["id"] == identity
                    )
                    saved = apply(settings, body, clock=lambda: NOW)
                    after = snapshot(settings.ledger, clock=lambda: NOW)["entries"][
                        identity
                    ]
                    self.assertEqual(
                        saved["changes"][0]["after_version"], after["version"]
                    )
                    self.assertEqual(
                        apply(settings, body, clock=lambda: NOW),
                        dict(audit_id=saved["audit_id"], replayed=True),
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
                        for row in entries(load(settings.ledger))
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

                self.compare_case(run)

    def test_action_decision_refusals(self):
        one, _, transfer_id, confirmed_id = self.action_seed()
        rows = {row["id"]: row for row in entries(load(self.ledger))}
        transfer, confirmed = rows[transfer_id], rows[confirmed_id]
        transfer["postings"][0]["account"] = transfer["postings"][1]["account"]
        confirmed["status"] = "confirmed"
        self.replace_action_rows({transfer_id: transfer, confirmed_id: confirmed})
        self.checkpoint("Seed a transfer and a reviewed entry")
        for action, identity, decision, code, message in (
            (
                "resolve",
                one,
                {},
                "invalid_decision",
                "A decision needs status, account, label, notes and updatedAt",
            ),
            (
                "followup",
                one,
                self.classification(label="x\u200fy"),
                "invalid_text",
                "label: invisible or control character",
            ),
            (
                "resolve",
                one,
                self.classification(account=" "),
                "missing_account",
                "Choose an account to resolve this entry",
            ),
            (
                "resolve",
                one,
                self.classification(account="Expenses::Classes"),
                "invalid_account",
                "Choose a valid ledger account",
            ),
            (
                "resolve",
                one,
                self.classification(account="Assets:Unclassified"),
                "unknown_account_kind",
                "Create this account with its kind and currency before choosing it",
            ),
            (
                "resolve",
                transfer_id,
                self.classification(),
                "no_review_posting",
                "This entry has no review posting",
            ),
            (
                "followup",
                confirmed_id,
                self.classification(),
                "not_waiting",
                "This entry is no longer waiting for review",
            ),
        ):
            with self.subTest(code=code):
                self.action_compare(
                    self.action_body(action, identity, decision=decision),
                    code=code,
                    message=message,
                )

    def import_body(self, *decisions):
        payload = dict(
            reviewVersion=2, transactions=[dict(id=i, decision=d) for i, d in decisions]
        )
        preview = import_preview(self.ledger, payload, clock=lambda: NOW)
        return self.action_body(
            "import", payload=payload, preview_token=preview["token"]
        )

    def test_action_import_batch_and_pins(self):
        one, _, two, _ = self.action_seed()
        transfer = next(row for row in entries(load(self.ledger)) if row["id"] == two)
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
        result = self.action_compare(body)["result"]
        self.assertEqual([row["entry_id"] for row in result["changes"]], [one, two])
        self.assertEqual(
            result["changes"][1]["after_version"],
            digest([transfer, result["audit_id"]]),
        )
        self.action_compare(
            dict(body, preview_token="stale"),
            code="stale_import",
            message="The import preview changed. Preview this file again.",
        )
        self.action_compare(
            self.import_body(),
            code="empty_import",
            message="No valid decisions to apply",
        )
        self.action_compare(
            dict(body, payload={}),
            plans=0,
            code="invalid_export",
            message="Choose a version 2 review export",
        )

    def test_action_separate_pair_and_refusals(self):
        one, two, third, _ = self.action_seed()
        body = self.action_body("separate", two, one)
        result = self.action_compare(body)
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
            self.action_compare(
                self.action_body(action, one, one),
                code="same_entry",
                message="Choose two different entries",
            )
            self.action_compare(
                self.action_body(action, one, third),
                code="settled_duplicate",
                message="This duplicate was already settled. Reload Review.",
            )

    def test_action_merge_keeps_order_retargets_rules_and_keeps_evidence(self):
        one, two, third, last = self.action_seed()
        rows = {row["id"]: row for row in entries(load(self.ledger))}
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
        result = self.action_compare(self.action_body("merge", two, one))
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
        rows = {row["id"]: row for row in entries(load(self.ledger))}
        path = self.ledger / "data/forecast.json"
        day = rows[one]["date"]
        linked = rule("fa" * 8, day, "Workshop membership", rows[one]["postings"])
        rows[one]["rule"] = {"id": linked["id"], "occurrence": day}
        rows[two]["rule"] = {"id": linked["id"], "occurrence": "2026-10-25"}
        dump(path, [*read_json(path), linked])
        self.replace_action_rows({i: rows[i] for i in (one, two)})
        self.checkpoint("Seed conflicting rule occurrences")
        self.action_compare(
            self.action_body("merge", one, two),
            code="conflicting_rules",
            message="These entries link different rule occurrences. Reconcile their rules before merging.",
        )

    def test_action_merge_prefers_filed_membership_and_refuses_two_members(self):
        one, two, _, _ = self.action_seed()
        root = self.ledger
        rows = {row["id"]: row for row in entries(load(root))}
        accounts_path, statements_path = (
            root / "data/accounts.json",
            root / "data/card-statements.json",
        )
        accounts, statements = read_json(accounts_path), read_json(statements_path)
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
                saved = self.action_compare(body)
                self.assertEqual(saved["result"]["changes"][0]["kept_id"], two)
                candidate = next(
                    r
                    for r in json.loads(saved["files"]["data/expenses/2026.json"])
                    if r["id"] == two
                )
                self.assertEqual(candidate["postings"], row["postings"])
                self.assertEqual(
                    saved["files"]["data/card-statements.json"],
                    statements_path.read_bytes(),
                )
            else:
                self.action_compare(
                    body,
                    code="filed_statements",
                    message="Both entries belong to filed statements. "
                    "Reconcile their membership before merging.",
                )

    def test_action_merge_refuses_confirmed_balance_change(self):
        one, two, _, _ = self.action_seed()
        row = next(row for row in entries(load(self.ledger)) if row["id"] == one)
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
        from confirmed_balances import BalanceRefusal

        details = []

        def run(settings):
            try:
                return apply(settings, body, clock=lambda: NOW)
            except BalanceRefusal as error:
                self.assertEqual(error.refusal["entry_id"], assertion["id"])
                self.assertEqual(error.refusal["difference"], "10.00")
                details.append(error.refusal)
                raise

        result = self.compare_case(
            run,
            code="confirmed_balance",
            message="Not saved: a confirmed balance would change",
        )
        self.assertEqual(len(details), 2)
        self.assertEqual(details[0], details[1])
        self.assertEqual(result["files"], files(self.ledger))

    def test_action_merge_refuses_missing_evidence(self):
        one, two, _, _ = self.action_seed()
        removed = next(row for row in entries(load(self.ledger)) if row["id"] == two)
        source = removed["evidence"][0]
        (self.ledger / source).unlink()
        self.checkpoint("Seed a missing workshop receipt")
        body = self.action_body("merge", one, two)

        def run(settings):
            with self.assertRaisesRegex(
                RuntimeError, "missing or invalid evidence path"
            ) as failure:
                apply(settings, body, clock=lambda: NOW)
            self.assertIn(source, str(failure.exception))
            return {"error": str(failure.exception)}

        result = self.compare_case(run)
        self.assertEqual(result["messages"], [])
        self.assertEqual(result["files"], files(self.ledger))

    def test_action_stale_dirty_and_rollback_matrix(self):
        one, two, third, _ = self.action_seed()
        decision = self.classification()
        bodies = [
            self.action_body("resolve", third, decision=decision),
            self.action_body("followup", third, decision=decision),
            self.import_body((third, decision)),
            self.action_body("separate", one, two),
            self.action_body("merge", one, two),
        ]
        baseline = files(self.ledger)
        for body in bodies:
            with self.subTest(action=body["action"]):
                if body["action"] != "import":
                    self.action_compare(
                        dict(body, versions={}),
                        code="stale_entries",
                        message="These entries changed since you loaded Review. Reload and check them again.",
                    )

                def dirty(settings):
                    with patch.object(Transaction, "clean", return_value=False):
                        return apply(settings, body, clock=lambda: NOW)

                self.compare_case(
                    dirty,
                    plans=0,
                    code="dirty_ledger",
                    message="The ledger has uncommitted changes; finish them before reviewing",
                )

                def fail(settings):
                    def interrupt(tx, *_):
                        self.assertTrue(tx.journal.is_file())
                        self.assertEqual(
                            audit.records(tx.root)[-1]["action"], body["action"]
                        )
                        raise RuntimeError("Injected failure after audit append")

                    with patch.object(
                        Transaction,
                        "verified_commit",
                        autospec=True,
                        side_effect=interrupt,
                    ):
                        return apply(settings, body, clock=lambda: NOW)

                result = self.compare_case(fail, fault=True)
                self.assertEqual(result["files"], baseline)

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
        result = self.compare_case(
            lambda settings: self.send(settings, issue, attachment=True)
        )
        evidence = (
            f"Bills/Reviews/{issue}/{result['result']['audit_id']}/" + "f" * 32 + ".png"
        )
        self.assertEqual(result["files"][evidence], png())
        self.compare_case(
            lambda settings: self.send(settings, issue, text=" "),
            code="empty_message",
            message="Supply an answer or an attachment",
        )

        def failure(settings):
            with patch.object(
                Transaction,
                "verified_commit",
                side_effect=RuntimeError("Injected failure"),
            ):
                return self.send(settings, issue, attachment=True)

        self.assertEqual(
            self.compare_case(failure, fault=True)["files"], files(self.ledger)
        )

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
            revision = identity(settings.ledger, "main")["commit"]
            rows = audit.records(settings.ledger)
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
                revision=revision,
                profile="stale" if stale else weekly.profile,
            )
            state = dict(followups={issue: job})
            with patch.object(weekly, "write"):
                self.assertTrue(turn(weekly, state, revision, rows, owner))
            return state

        found = self.compare_case(reply)
        self.assertEqual(found["messages"], ["Record weekly reviewer reply\n"])
        self.assertEqual(
            self.compare_case(lambda settings: reply(settings, stale=True), plans=0)[
                "messages"
            ],
            [],
        )

        def failure(settings):
            with patch.object(
                Transaction,
                "verified_commit",
                side_effect=RuntimeError("Injected failure"),
            ):
                result = reply(settings)
                self.assertEqual(
                    result["followups"][issue]["error"],
                    "The reviewer reply could not be saved.",
                )
                return result

        with self.assertLogs(level="ERROR"):
            self.assertEqual(self.compare_case(failure)["files"], files(self.ledger))

    def batch(self, settings, lines, issue, rule_id):
        root = settings.ledger
        with ledger_lock(root) as fd:
            tx = owner_transaction(settings)
            tx.journal.parent.mkdir(parents=True, exist_ok=True)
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
                checked=2,
                issues=1,
            )
            carry = audit.event(
                "review-carry-over",
                run_id=marker["run_id"],
                review_issue_id=issue,
                decide="Check the earlier source.",
                prior_turns=[],
            )
            verdicts = [
                dict(line=lines[0], verdict="covered", issue_line=lines[1]),
                dict(
                    line=lines[1],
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
                dict(
                    rule=rule_id, verdict="propose-removal", reason="Check the renewal"
                ),
            ]
            _, ids = audit.review(
                root,
                verdicts,
                "fake/offline",
                "Weekly review batch",
                lock_fd=fd,
                marker=marker,
                rule_sources={rule_id: [lines[1]]},
                carry=[carry],
                publish=tx.publish_audit,
            )
            return dict(audit_ids=ids)

    def test_weekly_batch_covered_rule_carry_and_failure(self):
        issue, lines = self.seed(line_count=3)
        self.entry(recurring=True)
        rule_id = "fa" * 8
        found = self.compare_case(
            lambda settings: self.batch(settings, lines[1:], issue, rule_id)
        )
        self.assertEqual(len(found["result"]["audit_ids"]), 5)

        def failure(settings):
            with patch.object(
                Transaction,
                "verified_commit",
                side_effect=RuntimeError("Injected failure"),
            ):
                return self.batch(settings, lines[1:], issue, rule_id)

        self.assertEqual(
            self.compare_case(failure, fault=True)["files"], files(self.ledger)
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
            revision = identity(settings.ledger, "main")["commit"]
            report = dict(fine=[], decisions=[], patterns=[])
            return dict(
                ok=weekly.finish(run, audit.records(settings.ledger), revision, report)
            )

        self.assertEqual(
            self.compare_case(finish)["messages"], ["Finish weekly review\n"]
        )

        def failure(settings):
            with patch.object(
                Transaction,
                "verified_commit",
                side_effect=RuntimeError("Injected failure"),
            ):
                return finish(settings)

        self.assertEqual(
            self.compare_case(failure, fault=True)["files"], files(self.ledger)
        )

    def test_terminal_review_and_refusals(self):
        _, (one, two) = self.seed(line_count=2)
        verdict = dict(line=two, verdict="ok", note="Checked")

        def review(settings, verdicts):
            _, ids = audit.review(
                settings.ledger,
                verdicts,
                "Offline reviewer",
                "Fictional terminal review",
            )
            return dict(audit_ids=ids)

        self.compare_case(lambda settings: review(settings, [verdict]))
        cases = [
            (
                [verdict, verdict],
                "duplicate_verdict",
                f"A line has a verdict more than once: {two}",
            ),
            ([dict(verdict, line=one)], None, "The audit line already has a verdict"),
            (
                [dict(verdict, line="bad")],
                "missing_line",
                "--line must identify a draft or statement audit line, or a rule operation: bad",
            ),
            (
                [dict(verdict, verdict="covered")],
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
        ]
        for verdicts, code, message in cases:
            with self.subTest(message=message):
                self.compare_case(
                    lambda settings: review(settings, verdicts),
                    code=code,
                    message=message,
                )

        def failure(settings):
            with patch("commit.verify", side_effect=ValueError("Injected failure")):
                return review(settings, [verdict])

        self.assertEqual(
            self.compare_case(failure, fault=True)["files"], files(self.ledger)
        )

    def seed_hand_change(self):
        path = self.ledger / "ledger.json"
        manifest = read_json(path)
        manifest["auditStart"] = {"after": identity(self.ledger, "main")["commit"]}
        dump(path, manifest)
        self.checkpoint("Start tracking fictional hand changes")
        self.entry()
        return identity(self.ledger, "main")["commit"]

    def test_attribution_and_terminal_record(self):
        commit = self.seed_hand_change()

        def terminal(settings):
            _, ids = audit.record(
                settings.ledger,
                [dict(commit=commit, actor="agent", note="Fictional note")],
            )
            with self.assertRaisesRegex(ValueError, "already recorded"):
                audit.record(settings.ledger, [dict(commit=commit, actor="user")])
            return dict(audit_ids=ids)

        result = self.compare_case(terminal)
        self.assertEqual(
            result["messages"], ["Record earlier hand changes in the audit log\n"]
        )

        def owner(settings):
            saved = attribute(settings, commit, "agent")
            self.assertEqual(
                attribute(settings, commit, "user"), dict(saved, replayed=True)
            )
            return saved

        self.compare_case(owner)
        self.compare_case(
            lambda settings: attribute(settings, commit, "reviewer"),
            plans=0,
            message="This commit is no longer waiting for attribution",
        )

        def failure(settings):
            with patch("commit.verify", side_effect=ValueError("Injected failure")):
                return terminal(settings)

        self.assertEqual(
            self.compare_case(failure, fault=True)["files"], files(self.ledger)
        )

    def test_outcome_replay_collision_and_failure(self):
        def record(settings, outcome, *, conflict=False):
            drafts = Drafts(settings.ledger, clock=lambda: NOW)
            draft = drafts.create(text="Fictional expense", **CLIENT)
            row = draft_event(draft, outcome)
            with ledger_lock(settings.ledger) as fd:
                tx = OutcomeTransaction(settings, drafts, draft, row)
                tx.apply_record(fd)
                tx.apply_record(fd)
                if conflict:
                    with self.assertRaisesRegex(
                        ValueError, "Audit ID already contains a different record"
                    ):
                        OutcomeTransaction(
                            settings, drafts, draft, dict(row, text="Different")
                        ).apply_record(fd)
            return dict(audit_id=row["id"])

        for outcome in ("failed", "not_expense", "discarded"):
            with self.subTest(outcome=outcome):
                self.compare_case(
                    lambda settings: record(settings, outcome, conflict=True)
                )

        def failure(settings):
            with patch(
                "save_timing.make_commit",
                return_value=SimpleNamespace(
                    returncode=1, stdout="", stderr="Injected failure"
                ),
            ):
                return record(settings, "failed")

        self.assertEqual(
            self.compare_case(failure, fault=True)["files"], files(self.ledger)
        )

    def test_worker_outcome_defers_dirty_ledger_and_refuses_malformed_record(self):
        from worker import Worker

        def flush(settings):
            root = settings.ledger
            drafts = Drafts(root, clock=lambda: NOW)
            draft = drafts.create(text="Fictional expense", **CLIENT)
            row = dict(draft_event(draft, "failed"), version=0)
            draft["audit_pending"] = [row]
            drafts.put(draft)
            worker = Worker(settings, drafts)
            dirty = root / "unfinished"
            dirty.write_text("Fictional pending work")
            try:
                worker.flush_store_audits(drafts, [draft])
                self.assertEqual(drafts.get(draft["id"])["audit_pending"], [row])
                self.assertNotIn("audit_error", drafts.get(draft["id"]))
            finally:
                dirty.unlink()
            worker.flush_store_audits(drafts, [draft])
            current = drafts.get(draft["id"])
            self.assertEqual(current["audit_pending"], [row])
            self.assertIn("1 was expected", current["audit_error"])
            self.assertEqual(list(drafts.folder(draft["id"]).glob("audit-*.json")), [])
            return dict(pending=current["audit_pending"])

        self.assertEqual(self.compare_case(flush)["files"], files(self.ledger))
