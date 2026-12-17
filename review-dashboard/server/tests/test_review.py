"""Human review writes use disposable ledgers; never agents or browser state."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from unittest.mock import patch

from fastapi.testclient import TestClient
from app import create_app
from support import (
    FORMAT3,
    Fixture,
    entry as store_entry,
    posting,
    metadata,
    format2_only,
    ready,
)
from store import dump, load, read_json, entries
from audit import records, event, append
from ledger_lock import ledger_lock
from review import snapshot, apply, import_preview, link_pair, merge_order
from transactions import clean

AT = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)


class ReviewTests(Fixture):
    def seed(self, *, pair=False, statement=False):
        rows = [
            store_entry(
                f"{i:016x}",
                f"2026-10-{20 + i:02d}",
                f"Willow Workshop {i}",
                [posting("Expenses:Food", "12.50"), posting("Assets:Cash", "-12.50")],
                status="pending",
                evidence=[f"Bills/receipt-{i}.md"],
                notes=[f"Invented note {i}"],
            )
            for i in range(1, 4)
        ]
        for row in rows:
            (self.ledger / row["evidence"][0]).write_text("Fictional evidence")
        if pair:
            link_pair(
                {e["id"]: e for e in rows},
                rows[0]["id"],
                rows[1]["id"],
                "amount-date-gap",
            )
        if statement:
            # A real membership statement on the second entry, separate card and
            # zero opening; its financial postings must survive merge unchanged.
            declarations = read_json(self.ledger / "data/accounts.json")
            declarations["accounts"]["Liabilities:Card"] = metadata(
                "Liabilities:Card", kind="card", currency="INR", label="Mosaic Card"
            )
            dump(self.ledger / "data/accounts.json", declarations)
            rows[1]["postings"][1]["account"] = "Liabilities:Card"
            rows[1]["statement"] = {
                "end": "2026-10-28",
                "serial": "RW-1",
                "page": 1,
                "source-page": None,
                "source-row": None,
            }
            rows[1]["evidence"].append("Bills/statement.pdf")
            (self.ledger / "Bills/statement.pdf").write_bytes(
                b"%PDF-fictional offline membership fixture"
            )
            rows.insert(
                0,
                store_entry(
                    "0000000000000004",
                    "2026-10-01",
                    "Card opening",
                    [
                        posting("Liabilities:Card", "0.00"),
                        posting("Equity:Opening Balances", "0.00"),
                    ],
                ),
            )
            declarations["accounts"]["Equity:Opening Balances"] = {}
            dump(self.ledger / "data/accounts.json", declarations)
            dump(
                self.ledger / "data/card-statements.json",
                [
                    dict(
                        kind="card",
                        id="0000000000000005",
                        account="Liabilities:Card",
                        start="2026-10-01",
                        end="2026-10-28",
                        source="Bills/statement.pdf",
                        **{
                            "previous-balance": "0.00",
                            "purchases": "12.50",
                            "cash-advances": None,
                            "credits": "0.00",
                            "total-due": "12.50",
                            "rows": 1,
                        },
                    )
                ],
            )
        dump(self.ledger / "data/expenses/2026.json", rows)
        self.checkpoint("Fictional review baseline")
        return rows

    def body(self, action, *ids, **extra):
        state = snapshot(self.view, clock=lambda: AT)
        return dict(
            action=action,
            request_id=__import__("secrets").token_hex(16),
            **({"entry_id": ids[0]} if ids else {}),
            **({"other_id": ids[1]} if len(ids) > 1 else {}),
            versions={i: state["entries"][i]["version"] for i in ids},
            **extra,
        )

    def decide(self, status="resolved", account="Expenses:Education"):
        return dict(
            status=status,
            account=account,
            label="Willow class",
            notes="Checked receipt\nConfirmed category",
            updatedAt=AT.isoformat(),
        )

    def check_commit(self, before, expected):
        self.assertTrue(clean(self.ledger))
        self.assertNotEqual(
            before, self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        )
        self.assertEqual(records(self.ledger)[-1]["action"], expected)
        self.assertIn(
            "Review: " + expected,
            self.jj("log", "-r", "@-", "--no-graph", "-T", "description"),
        )
        subprocess.run(
            ["make", "verify-data"],
            cwd=self.application,
            env={
                **os.environ,
                "LEDGER_DIR": str(self.ledger),
                "LEDGER_PYTHON": sys.executable,
            },
            check=True,
            capture_output=True,
        )

    def test_resolve_followup_idempotency_versions_and_audit(self):
        rows = self.seed()
        identity = rows[0]["id"]
        unchanged = deepcopy(rows[0])
        before = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        body = self.body("followup", identity, decision=self.decide("followup"))
        with patch("commit.commit", wraps=__import__("commit").commit) as run:
            result = apply(self.settings, body)
        self.check_commit(before, "followup")
        self.assertEqual(
            read_json(self.ledger / "data/expenses/2026.json")[0], unchanged
        )
        self.assertEqual(snapshot(self.ledger)["count"], 3)
        self.assertEqual(run.call_count, 1)
        self.assertGreaterEqual(run.call_args.kwargs["lock_fd"], 0)
        parent = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        self.assertTrue(apply(self.settings, body)["replayed"])
        self.assertEqual(
            parent, self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        )
        with self.assertRaisesRegex(ValueError, "different action"):
            apply(self.settings, {**body, "action": "resolve"})
        with self.assertRaisesRegex(ValueError, "changed since"):
            apply(self.settings, {**body, "request_id": "1" * 32})
        before = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        apply(self.settings, self.body("resolve", identity, decision=self.decide()))
        updated = read_json(self.ledger / "data/expenses/2026.json")[0]
        self.assertEqual(updated["status"], "confirmed")
        self.assertEqual(updated["description"], "Willow class")
        self.assertEqual(
            updated["postings"][0],
            {**unchanged["postings"][0], "account": "Expenses:Education"},
        )
        self.assertEqual(updated["postings"][1:], unchanged["postings"][1:])
        self.assertEqual(updated["evidence"], unchanged["evidence"])
        self.assertEqual(
            updated["notes"],
            ["Invented note 1", "Checked receipt", "Confirmed category"],
        )
        self.check_commit(before, "resolve")
        self.assertEqual(snapshot(self.ledger)["count"], 2)

    def test_pending_reasons_follow_category_notes_and_import_source(self):
        rows = self.seed()
        declarations_path = self.ledger / "data/accounts.json"
        declarations = read_json(declarations_path)
        declarations["accounts"]["Expenses:Uncategorized"] = {"category": None}
        dump(declarations_path, declarations)
        rows[0]["notes"] = ["Hold until the statement shows the charge."]
        rows[1]["postings"][0]["account"] = "Expenses:Uncategorized"
        rows[1]["notes"] = ["Waiting for a receipt."]
        rows[2]["statement"] = {
            "end": None,
            "serial": None,
            "page": None,
            "source-page": None,
            "source-row": 5,
        }
        path = self.ledger / "data/expenses/2026.json"
        dump(path, rows)
        items = snapshot(self.ledger, clock=lambda: AT)["items"]
        self.assertEqual(
            [(i["reason"], i["canConfirm"]) for i in items],
            [
                ("Waiting for a statement", True),
                ("Category not chosen", False),
                ("Imported as pending", True),
            ],
        )
        self.assertEqual(items[0]["entries"][0]["notes"], rows[0]["notes"])
        rows[0]["notes"] = ["Waiting for a receipt, statement already filed."]
        dump(path, rows)
        self.assertEqual(
            snapshot(self.ledger)["items"][0]["reason"], "Waiting for a receipt"
        )
        for note in ("No need for a receipt.", "We are not waiting for a statement."):
            rows[0]["notes"] = [note]
            dump(path, rows)
            self.assertEqual(
                snapshot(self.ledger)["items"][0]["reason"], "Still pending"
            )
        rows[0]["notes"] = ["Paid until the statement date."]
        dump(path, rows)
        with self.client(worker=False) as client:
            response = client.get("/api/review")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["items"][0]["reason"], "Still pending")

    def test_single_pending_confirm_and_keep_use_checked_review(self):
        first, second, third = self.seed()
        body = self.body(
            "confirm-pending",
            first["id"],
            entry_ids=[first["id"]],
            decision={
                **self.decide(account="Expenses:Food"),
                "label": "",
                "notes": first["notes"][0],
            },
        )
        with self.client(worker=False) as client:
            saved = client.post("/api/review/actions", json=body)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["changes"][0]["entry_id"], first["id"])
            self.assertTrue(
                client.post("/api/review/actions", json=body).json()["replayed"]
            )
            keep = self.body("keep-pending", second["id"], entry_ids=[second["id"]])
            kept = client.post("/api/review/actions", json=keep)
            self.assertEqual(kept.status_code, 200, kept.text)
        actual = entries(load(self.view))
        self.assertEqual(actual, [{**first, "status": "confirmed"}, second, third])
        self.assertEqual([i["id"] for i in snapshot(self.view)["items"]], [third["id"]])
        audit = records(self.view)
        self.assertEqual(
            [r["action"] for r in audit], ["confirm-pending", "keep-pending"]
        )
        message = (
            json.loads((self.view / "ledger-format3.json").read_bytes())["tables"][
                "changes"
            ][-2]["message"]
            if FORMAT3
            else self.jj("log", "-r", "@--", "--no-graph", "-T", "description")
        )
        self.assertIn(f"Edit {first['description']} via dashboard", message)
        self.assertIn('Changed: status: "pending" → "confirmed"', message)
        self.assertIn(f"Review: {body['request_id']}", message)
        self.assertIn("Added-by: user (correction)", message)

    def test_confirmation_checks_split_and_accepts_a_wallet_counter_account(self):
        row = self.seed()[0]
        entry_id = row["id"]
        path = self.ledger / "data/expenses/2026.json"
        row["postings"] = [
            posting("Expenses:Food", "5.00"),
            posting("Expenses:Uncategorized", "7.50"),
            posting("Assets:Cash", "-12.50"),
        ]
        dump(path, [row])
        self.checkpoint("Pending fictional split")
        item = snapshot(self.ledger)["items"][0]
        self.assertFalse(item["canConfirm"])
        body = self.body("confirm-pending", entry_id, entry_ids=[entry_id])
        self.assertIn(entry_id, apply(self.settings, body)["refused_entries"])
        declarations_path = self.ledger / "data/accounts.json"
        declarations = read_json(declarations_path)
        declarations["accounts"]["Expenses:Suspense"] = {"category": None}
        declarations["accounts"]["Assets:Wallet"] = metadata(
            "Assets:Wallet", kind="wallet", currency="INR"
        )
        dump(declarations_path, declarations)
        row["postings"][0]["account"] = "Expenses:Suspense"
        dump(path, [row])
        self.checkpoint("Two fictional unresolved categories")
        body = self.body(
            "confirm-pending",
            entry_id,
            entry_ids=[entry_id],
            decision=self.decide(account="Expenses:Food"),
        )
        with self.assertRaisesRegex(ValueError, "every posting"):
            apply(self.settings, body)
        row["postings"] = [
            posting("Expenses:Uncategorized", "12.50"),
            posting("Assets:Cash", "-12.50"),
        ]
        dump(path, [row])
        self.checkpoint("Pending fictional wallet transfer")
        with patch("review.refresh", side_effect=lambda _, result: result):
            body = self.body(
                "confirm-pending",
                entry_id,
                entry_ids=[entry_id],
                decision=self.decide(account="Income:Unknown"),
            )
            with self.assertRaisesRegex(ValueError, "category"):
                apply(self.settings, body)
            body = self.body(
                "confirm-pending",
                entry_id,
                entry_ids=[entry_id],
                decision=self.decide(account="Assets:Wallet"),
            )
            apply(self.settings, body)
        updated = entries(load(self.ledger))[0]
        self.assertEqual(updated["status"], "confirmed")
        self.assertEqual(updated["postings"][0]["account"], "Assets:Wallet")

    def test_confirm_preserves_ledger_notes_and_exports_only_additions(self):
        rows = self.seed()
        first, second, _ = rows
        entry_id = first["id"]
        declarations_path = self.ledger / "data/accounts.json"
        declarations = read_json(declarations_path)
        declarations["accounts"]["Expenses:Uncategorized"] = {"category": None}
        dump(declarations_path, declarations)
        first["postings"] = [
            posting("Expenses:Food", "5.00"),
            posting("Expenses:Uncategorized", "7.50"),
            posting("Assets:Cash", "-12.50"),
        ]
        dump(self.ledger / "data/expenses/2026.json", rows)
        self.checkpoint("Fictional pending split for export")
        decision = self.decide(account="Expenses:Food")
        with self.assertRaisesRegex(ValueError, "every posting"):
            apply(self.settings, self.body("resolve", entry_id, decision=decision))
        legacy = dict(
            reviewVersion=2,
            transactions=[
                dict(**snapshot(self.ledger)["entries"][entry_id], decision=decision)
            ],
        )
        preview = import_preview(self.ledger, legacy)
        with self.assertRaisesRegex(ValueError, "every posting"):
            apply(
                self.settings,
                self.body("import", payload=legacy, preview_token=preview["token"]),
            )
        self.assertEqual(entries(load(self.ledger)), rows)

        corrected = first["notes"][0] + " (corrected)"
        expected_notes = [corrected, "Checked receipt", "Confirmed category"]
        with patch("review.refresh", side_effect=lambda _, result: result):
            apply(
                self.settings,
                self.body(
                    "followup",
                    entry_id,
                    decision={
                        **self.decide("followup"),
                        "notes": first["notes"][0] + "\nRequest receipt",
                    },
                ),
            )
            self.assertEqual(
                snapshot(self.ledger)["decisions"][entry_id]["notes"], "Request receipt"
            )
            for row, account, text, replacement in (
                (
                    first,
                    "Expenses:Made Up",
                    "Checked receipt\nConfirmed category",
                    corrected,
                ),
                (second, "Expenses:Food", "", ""),
            ):
                apply(
                    self.settings,
                    self.body(
                        "confirm-pending",
                        row["id"],
                        entry_ids=[row["id"]],
                        decision={
                            **self.decide(account=account),
                            "notes": text,
                            "noteEdits": [
                                dict(index=0, before=row["notes"][0], after=replacement)
                            ],
                        },
                    ),
                )
        updated = entries(load(self.ledger))
        self.assertEqual(updated[0]["notes"], expected_notes)
        self.assertEqual(updated[1]["notes"], second["notes"])
        self.assertEqual(
            [p["account"] for p in updated[0]["postings"]],
            ["Expenses:Food", "Expenses:Made Up", "Assets:Cash"],
        )
        self.assertIn("Expenses:Made Up", read_json(declarations_path)["accounts"])
        state = snapshot(self.ledger)
        self.assertEqual(
            state["decisions"][entry_id]["notes"],
            "Checked receipt\nConfirmed category",
        )
        self.assertEqual(
            state["decisions"][entry_id]["postingTarget"],
            dict(account="Expenses:Uncategorized", indexes=[1]),
        )
        payload = dict(
            reviewVersion=2,
            transactions=[
                dict(
                    **state["export_entries"][entry_id],
                    decision=state["decisions"][entry_id],
                )
            ],
        )
        for path in (self.ledger / "data/additions").glob("*.jsonl"):
            path.unlink()
        dump(self.ledger / "data/expenses/2026.json", rows)
        self.checkpoint("Fictional original ledger for importing the notes")
        preview = import_preview(self.ledger, payload)
        self.assertEqual(preview["valid"], 1)
        with patch("review.refresh", side_effect=lambda _, result: result):
            apply(
                self.settings,
                self.body("import", payload=payload, preview_token=preview["token"]),
            )
        self.assertEqual(entries(load(self.ledger))[0], updated[0])

    def test_fully_refused_bulk_replay_does_not_act_after_entry_recovers(self):
        rows = self.seed()
        entry_id = rows[0]["id"]
        body = self.body("confirm-pending", entry_id, entry_ids=[entry_id])
        body.pop("entry_id")
        path = self.ledger / "data/expenses/2026.json"
        changed = deepcopy(rows)
        changed[0]["notes"].append("Temporary fictional detail")
        dump(path, changed)
        self.checkpoint("Fictional entry changed")
        refused = apply(self.settings, body)
        self.assertIn(entry_id, refused["refused_entries"])
        dump(path, rows)
        self.checkpoint("Fictional entry restored")
        replay = apply(self.settings, body)
        self.assertEqual(replay, {**refused, "replayed": True})
        self.assertEqual(entries(load(self.ledger)), rows)
        self.assertEqual(records(self.ledger), [])
        with self.assertRaises(ValueError):
            apply(self.settings, {**body, "action": "keep-pending"})

    def test_bulk_pending_verdicts_partial_refusal_and_replay(self):
        rows = self.seed()
        ids = [row["id"] for row in rows]
        for action in ("keep-pending", "confirm-pending"):
            with (
                self.subTest(action=action),
                patch("review.refresh", side_effect=lambda _, result: result),
            ):
                before = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
                body = self.body(action, *ids, entry_ids=ids)
                body["versions"][ids[1]] = "stale"
                result = apply(self.settings, body)
                self.assertEqual([c["entry_id"] for c in result["changes"]], ids[::2])
                self.assertIn("changed since", result["refused_entries"][ids[1]])
                self.assertEqual(
                    [i["id"] for i in snapshot(self.ledger)["items"]], ids[1:2]
                )
                self.assertEqual(
                    self.jj("log", "-r", "@--", "--no-graph", "-T", "commit_id"), before
                )
                replay = apply(self.settings, body)
                self.assertEqual(replay["refused_entries"], result["refused_entries"])
                self.assertTrue(replay["replayed"])
                self.assertEqual(
                    self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id"),
                    result["commit_id"],
                )
                if action == "keep-pending":
                    actual = entries(load(self.ledger))
                    self.assertEqual(actual, rows)
                    for i in actual:
                        i["notes"].append("New fictional information")
                    dump(self.ledger / "data/expenses/2026.json", actual)
                    self.checkpoint("Update fictional pending entries")
                    self.assertEqual(snapshot(self.ledger)["count"], 3)
        self.assertEqual(
            [entry["status"] for entry in entries(load(self.ledger))],
            ["confirmed", "pending", "confirmed"],
        )

    def test_separate_history_and_removed_reverse_action(self):
        rows = self.seed(pair=True)
        one, two = rows[0]["id"], rows[1]["id"]
        result = apply(self.settings, self.body("separate", one, two))
        self.assertEqual(snapshot(self.ledger)["important"], 0)
        with self.assertRaises(ValueError):
            apply(
                self.settings,
                self.body("undo-separate", one, two, undoes=result["audit_id"]),
            )

    def test_merge_keeps_statement_postings_and_moves_receipts_notes(self):
        rows = self.seed(pair=True, statement=True)
        one = "0000000000000001"
        two = "0000000000000002"
        prior = deepcopy(next(e for e in rows if e["id"] == two))
        result = apply(self.settings, self.body("merge", one, two))
        state = snapshot(self.ledger)
        self.assertNotIn(one, state["entries"])
        kept = next(e for e in entries(load(self.ledger)) if e["id"] == two)
        self.assertEqual(kept["postings"], prior["postings"])
        self.assertEqual(kept["status"], prior["status"])
        self.assertEqual(kept["notes"], ["Invented note 2", "Invented note 1"])
        self.assertIn("Bills/receipt-1.md", kept["evidence"])
        self.assertEqual(result["changes"][0]["kept_id"], two)
        self.assertTrue(clean(self.ledger))
        self.assertEqual(snapshot(self.ledger)["important"], 0)

    def test_merge_uses_first_addition_not_date_or_id_and_retargets_other_edges(self):
        rows = self.seed(pair=True)
        one, two, third = [r["id"] for r in rows]
        # Both were imported in the same baseline; lower ID is only the tie break.
        self.assertEqual(merge_order(rows[0], rows[1], [], self.ledger)[0]["id"], one)
        lines = [
            dict(
                kind="draft", outcome="added", entry_id=one, time="2026-10-30T00:00:00Z"
            ),
            dict(
                kind="draft", outcome="added", entry_id=two, time="2026-10-29T00:00:00Z"
            ),
        ]
        self.assertEqual(merge_order(rows[0], rows[1], lines)[0]["id"], two)
        link_pair({e["id"]: e for e in rows}, two, third, "several-candidates")
        dump(self.ledger / "data/expenses/2026.json", rows)
        self.checkpoint("Another uncertain pair")
        before = deepcopy(rows[0]["postings"])
        apply(self.settings, self.body("merge", one, two))
        current = entries(load(self.ledger))
        self.assertEqual(current[0]["postings"], before)
        self.assertEqual(
            current[0]["possible-duplicate-of"],
            [dict(id=third, reason="several-candidates")],
        )

    def test_merge_keeps_evidence_paths_when_the_kept_entry_date_is_unchanged(self):
        rows = self.seed(pair=True)
        one, two = [r["id"] for r in rows[:2]]
        for entry in rows[:2]:
            old = self.ledger / entry["evidence"][0]
            target = self.ledger / "Bills" / entry["date"] / old.name
            target.parent.mkdir(parents=True, exist_ok=True)
            old.rename(target)
            entry["evidence"] = [str(target.relative_to(self.ledger))]
        dump(self.ledger / "data/expenses/2026.json", rows)
        self.checkpoint("Dated duplicate evidence")
        expected = deepcopy(rows[1]["evidence"])
        apply(self.settings, self.body("merge", one, two))
        kept = next(e for e in entries(load(self.ledger)) if e["id"] == one)
        self.assertTrue(
            all(
                source in kept["evidence"] and (self.ledger / source).is_file()
                for source in expected
            )
        )

    def test_recent_doubt_boundary_reviewed_and_large_backlog(self):
        rows = self.seed()
        rows[0]["status"] = "confirmed"
        rows[0]["postings"][0]["account"] = "Assets:Wallet"
        declarations = read_json(self.ledger / "data/accounts.json")
        declarations["accounts"]["Assets:Wallet"] = metadata(
            "Assets:Wallet", kind="wallet", currency="INR"
        )
        dump(self.ledger / "data/accounts.json", declarations)
        dump(self.ledger / "data/expenses/2026.json", rows)
        self.assertEqual(snapshot(self.ledger, clock=lambda: AT)["important"], 0)
        for i, offset in enumerate(
            [timedelta(days=7), timedelta(days=7, microseconds=1), timedelta(days=6)]
        ):
            record = event(
                "draft",
                draft_id=str(i),
                outcome="added",
                text="Fictional",
                saved_at=None,
                pieces=None,
                files=[],
                questions=[],
                runs=[],
                proposal=None,
                doubts=["Unclear category"],
                check_errors=[],
                error=None,
                entry_id=rows[i]["id"],
            )
            record["time"] = (AT - offset).isoformat()
            append(self.ledger, record)
        self.checkpoint("Fictional doubtful additions")
        state = snapshot(self.ledger, clock=lambda: AT)
        self.assertEqual(state["count"], 3)
        self.assertEqual(state["important"], 2)
        self.assertEqual(
            [i["kind"] for i in state["items"]], ["doubt", "doubt", "pending"]
        )
        if not FORMAT3:
            important = rows[2]["id"]
            for action in ("keep-pending", "confirm-pending"):
                bulk = self.body(action, important, entry_ids=[important])
                bulk.pop("entry_id")
                result = apply(self.settings, bulk, clock=lambda: AT)
                self.assertIn(important, result["refused_entries"])
                self.assertEqual(result["changes"], [])
        audit_file = self.ledger / "data/additions/2026.jsonl"
        before_audit = audit_file.read_bytes()
        apply(self.settings, self.body("acknowledge", rows[0]["id"]), clock=lambda: AT)
        self.assertEqual(snapshot(self.ledger, clock=lambda: AT)["important"], 1)
        self.assertEqual(
            snapshot(self.ledger, clock=lambda: AT)["count"],
            2,
            "Acknowledging the confirmed entry settles its doubt without changing postings",
        )
        exported = snapshot(self.ledger, clock=lambda: AT)
        self.assertEqual(
            import_preview(
                self.ledger,
                dict(
                    reviewVersion=2,
                    transactions=[
                        dict(
                            **exported["export_entries"][rows[0]["id"]],
                            decision=exported["decisions"][rows[0]["id"]],
                        )
                    ],
                ),
                clock=lambda: AT,
            )["already"],
            1,
        )
        portable = dict(
            reviewVersion=2,
            transactions=[
                dict(
                    **exported["export_entries"][rows[0]["id"]],
                    decision=exported["decisions"][rows[0]["id"]],
                )
            ],
        )
        for path in (self.ledger / "data/additions").glob("*.jsonl"):
            path.unlink()
        audit_file.write_bytes(before_audit)
        self.checkpoint("Fictional original doubt audit for portable import")
        preview = import_preview(self.ledger, portable, clock=lambda: AT)
        self.assertEqual(preview["valid"], 1)
        apply(
            self.settings,
            self.body("import", payload=portable, preview_token=preview["token"]),
            clock=lambda: AT,
        )
        self.assertEqual(snapshot(self.ledger, clock=lambda: AT)["important"], 1)
        self.assertEqual(entries(load(self.ledger))[0]["postings"], rows[0]["postings"])
        if not FORMAT3:
            important, ordinary = rows[2]["id"], rows[1]["id"]
            body = self.body(
                "confirm-pending", important, ordinary, entry_ids=[important, ordinary]
            )
            result = apply(self.settings, body, clock=lambda: AT)
            self.assertEqual(
                result["refused_entries"],
                {important: "Review important entries individually"},
            )
            self.assertEqual(
                [change["entry_id"] for change in result["changes"]], [ordinary]
            )
            self.assertEqual(entries(load(self.ledger))[2]["status"], "pending")

    def test_review_cache_rebuilds_at_midnight_without_a_doubt_transition(self):
        self.seed()
        self.activate_format3()
        at = datetime(2026, 11, 2).astimezone() - timedelta.resolution
        app = create_app(self.settings, start_worker=False, review_clock=lambda: at)
        with (
            TestClient(app) as client,
            patch("review.snapshot", wraps=snapshot) as build,
        ):
            before = client.get("/api/review")
            self.assertEqual(build.call_count, 1)
            at += timedelta.resolution
            after = client.get(
                "/api/review", headers={"If-None-Match": before.headers["etag"]}
            )
            self.assertEqual(after.status_code, 304 if FORMAT3 else 200)
            self.assertEqual(after.content, b"" if FORMAT3 else before.content)
            self.assertEqual(build.call_count, 2)

    @format2_only("format2-transaction")
    def test_review_cache_observes_an_audit_only_commit(self):
        row = self.seed()[0]
        route = "/api/review/details"
        with self.client(worker=False) as client:
            before = client.get(route)
            self.assertNotIn(row["id"], before.json()["decisions"])
            apply(
                self.settings,
                self.body("followup", row["id"], decision=self.decide("followup")),
            )
            after = client.get(route, headers={"If-None-Match": before.headers["etag"]})
            self.assertEqual(after.status_code, 200)
            self.assertEqual(after.json()["decisions"][row["id"]]["status"], "followup")

    def test_repayment_doubt_shows_a_later_offset_without_resolving_it(self):
        person = "Assets:People:Willow"
        docs = load(self.ledger)
        accounts = docs[self.ledger / "data/accounts.json"]["accounts"]
        accounts[person] = metadata(person, kind="person", currency="INR")
        repayment = store_entry(
            "0000000000000001",
            "2026-10-31",
            "Workshop repayment",
            [posting("Assets:Cash", "8.00"), posting(person, "-8.00")],
        )
        purchase = store_entry(
            "0000000000000002",
            repayment["date"],
            "Shared workshop",
            [
                posting("Expenses:Food", "12.00"),
                posting(person, "8.00"),
                posting("Assets:Cash", "-20.00"),
            ],
        )
        line = dict(
            id="first",
            time=AT.isoformat(),
            kind="draft",
            outcome="added",
            entry_id=repayment["id"],
            doubts=["Original purchase not found."],
        )

        def card(*others):
            docs[self.ledger / "data/expenses/2026.json"] = [repayment, *others]
            state = snapshot(
                self.ledger,
                documents=docs,
                lines=[line],
                clock=lambda: AT,
                full_entries=False,
            )
            (doubt,) = [item for item in state["items"] if item["kind"] == "doubt"]
            self.assertEqual(doubt["id"], repayment["id"])
            self.assertEqual(doubt["doubts"], line["doubts"])
            return doubt.get("personOffset")

        self.assertIsNone(card())
        self.assertEqual(
            card(purchase), dict(id=purchase["id"], description=purchase["description"])
        )
        split = deepcopy(purchase)
        split["postings"].extend(
            [posting(person, "2.00"), posting("Assets:Cash", "-2.00")]
        )
        self.assertIsNone(card(split))
        self.assertIsNone(card(dict(purchase, status="pending")))
        self.assertIsNone(card(dict(purchase, date="2026-10-30")))
        self.assertIsNone(card(purchase, dict(purchase, id="0000000000000003")))
        self.assertIsNone(card(purchase, dict(repayment, id="0000000000000004")))
        for fields in (
            dict(amount="8.01"),
            dict(commodity="USD"),
            dict(account="Assets:People:Other"),
        ):
            other = deepcopy(purchase)
            other["postings"][1].update(fields)
            self.assertIsNone(card(other))

    def test_repayment_matches_are_exclusive_and_bound_to_both_versions(self):
        from review_checks import REPAYMENT

        person = "Assets:People:Willow"
        path = self.ledger / "data/accounts.json"
        accounts = read_json(path)
        accounts["accounts"][person] = metadata(person, kind="person", currency="INR")
        dump(path, accounts)
        entries_ = [
            store_entry(
                f"{i:016x}",
                "2026-10-31",
                name,
                [posting("Assets:Cash", "8.00"), posting(person, "-8.00")]
                if i < 3
                else [
                    posting("Expenses:Food", "12.00"),
                    posting(person, "8.00"),
                    posting("Assets:Cash", "-20.00"),
                ],
            )
            for i, name in enumerate(
                ["First transfer", "Second transfer", "Lunch share", "Workshop share"],
                1,
            )
        ]
        dump(self.ledger / "data/expenses/2026.json", entries_)
        for item in entries_[:2]:
            line = event(
                "draft",
                draft_id="fictional-" + item["id"],
                outcome="added",
                text="Repayment",
                saved_at=None,
                pieces=None,
                files=[],
                questions=[],
                runs=[],
                proposal={
                    "doubts": [REPAYMENT],
                    "review-checks": [dict(kind="repayment", memo="")],
                },
                doubts=[REPAYMENT],
                check_errors=[],
                error=None,
                entry_id=item["id"],
            )
            line["time"] = AT.isoformat()
            append(self.ledger, line)
        self.checkpoint("Two shared purchases with equal shares")
        with TestClient(
            create_app(self.settings, start_worker=False, review_clock=lambda: AT)
        ) as client:

            def matches():
                return {
                    i["id"]: [m["id"] for m in i["matches"]]
                    for i in client.get("/api/review").json()["items"]
                }

            a, b, x, y = [e["id"] for e in entries_]
            self.assertEqual(matches(), {a: [x, y], b: [x, y]})
            first = self.body("acknowledge", a, x)
            second = self.body("acknowledge", b, x)
            wrong = deepcopy(first)
            wrong["versions"][x] = "stale"
            path = "/api/review/actions"
            self.assertEqual(client.post(path, json=wrong).status_code, 409)
            for _ in range(2):
                response = client.post(path, json=first)
                self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(matches(), {b: [y]})
            self.assertEqual(client.post(path, json=second).status_code, 409)
            self.assertEqual(matches(), {b: [y]})
            details = self.body(
                "followup",
                b,
                decision=dict(
                    self.decide("followup"),
                    label="Repayment details",
                    notes="It covered the earlier concert.",
                ),
            )
            response = client.post(path, json=details)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(matches(), {})
            self.assertEqual(entries(load(self.view)), entries_)

    def test_repayment_wait_ends_after_discard_timeout_or_ambiguous_memo(self):
        from review_checks import observations, REPAYMENT

        person = "Assets:People:Willow"
        accounts = {person: {"kind": "person"}, "Assets:Cash": {"kind": "cash"}}
        payment = store_entry(
            "a" * 16,
            "2026-10-31",
            "Willow payment",
            [posting("Assets:Cash", "8.00"), posting(person, "-8.00")],
        )
        purchase = store_entry(
            "b" * 16,
            "2026-10-31",
            "Willow market",
            [
                posting("Expenses:Food", "12.00"),
                posting(person, "8.00"),
                posting("Assets:Cash", "-20.00"),
            ],
        )
        check = dict(kind="repayment", pending="waiting", memo="Willow market")
        source = dict(
            kind="draft",
            outcome="added",
            time=AT.isoformat(),
            text="Willow market repayment",
            entry_id=payment["id"],
            proposal={"review-checks": [check]},
        )

        def cards(saved=False, waiting=True, when=AT):
            items = [dict(kind="doubt", id=payment["id"], doubts=[REPAYMENT])]
            lines = [source]
            actual = [payment]
            if saved:
                actual.append(purchase)
                lines.append(
                    dict(
                        kind="draft",
                        entry_id=purchase["id"],
                        outcome="added",
                        draft_id="waiting",
                        text="Willow market",
                    )
                )
            history = observations(
                items, actual, accounts, set(), lines, when, pending=lambda _: waiting
            )
            return items, history

        self.assertEqual(cards(), ([], []))
        self.assertEqual(cards(waiting=False)[0][0]["matches"], [])
        self.assertEqual(cards(when=AT + timedelta(days=1))[0][0]["matches"], [])
        self.assertEqual(len(cards(True)[1]), 1)
        check["memo"] = "market"
        self.assertEqual(cards(True)[0][0]["matches"][0]["id"], purchase["id"])
        check["memo"] = "Willow market"
        source["text"] = "Repayment only"
        self.assertTrue(cards(True)[0])
        question = "Was this for Willow market?"
        for answer in (
            None,
            "Yes",
            "Not Willow market",
            "Maybe Willow market?",
            "Willow market or Willow garden",
            "Willow marketplace",
        ):
            with self.subTest(answer=answer):
                source["questions"] = [dict(question=question, answer=answer)]
                self.assertTrue(cards(True)[0])
        source["questions"] = [dict(question=question, answer="  WILLOW market. ")]
        self.assertEqual(len(cards(True)[1]), 1)
        source["questions"].append(dict(question="Are you sure?", answer="No"))
        self.assertTrue(cards(True)[0])
        del source["questions"]
        source["text"] = "Willow market"
        purchase["postings"][1]["account"] = "Assets:People:Other"
        self.assertEqual(cards(True)[0][0]["matches"], [])

    def test_decision_checks_rounding_uses_currency_and_actual_postings(self):
        from review_checks import balanced_rounding

        accounts = {"Assets:Cash": {"kind": "cash"}}
        for code, unit, small in [
            ("INR", "100.00", "9.99"),
            ("JPY", "100", "9"),
            ("KWD", "100.000", "9.999"),
        ]:
            expense = store_entry(
                "1" * 16,
                "2026-10-31",
                "Lunch",
                [posting("Expenses:Food", unit), posting("Assets:Cash", "-" + unit)],
            )
            for p in expense["postings"]:
                p["commodity"] = code
            check = dict(
                currency=code, printed=unit, charged=unit, components=["90", small]
            )
            self.assertTrue(balanced_rounding(check, expense, accounts), code)
            for wrong in [
                dict(printed="98"),
                dict(charged="101"),
                dict(components=["80", "10"]),
                dict(components=["NaN", "10"]),
            ]:
                self.assertFalse(
                    balanced_rounding({**check, **wrong}, expense, accounts)
                )
            expense["postings"][0]["amount"] = "101"
            self.assertFalse(balanced_rounding(check, expense, accounts))

    def test_review_shows_only_the_saved_proposals_doubts(self):
        settled, open_ = self.seed()[:2]
        earlier = "No account is declared for these points"
        for row, doubts in ((settled, []), (open_, ["Check the category"])):
            line = event(
                "draft",
                draft_id="fictional-" + row["id"],
                outcome="added",
                text="Willow workshop",
                saved_at=None,
                pieces=None,
                files=[],
                questions=[],
                runs=[],
                proposal=dict(ready(), doubts=doubts),
                doubts=[earlier, *doubts],
                check_errors=[],
                error=None,
                entry_id=row["id"],
            )
            line["time"] = (AT - timedelta(days=1)).isoformat()
            append(self.ledger, line)
        self.checkpoint("Fictional answered doubts")
        app = create_app(self.settings, start_worker=False, review_clock=lambda: AT)
        with TestClient(app) as client:
            for path in ("/api/review", "/api/review/details"):
                items = client.get(path).json()["items"]
                self.assertEqual(
                    {i["id"]: i["doubts"] for i in items if i["kind"] == "doubt"},
                    {open_["id"]: ["Check the category"]},
                )

    def test_review_cache_ages_out_doubts_and_reads_a_committed_decision(self):
        row = self.seed()[0]
        line = event(
            "draft",
            draft_id="fictional",
            outcome="added",
            text="Willow workshop",
            saved_at=None,
            pieces=None,
            files=[],
            questions=[],
            runs=[],
            proposal=None,
            doubts=["Check the category"],
            check_errors=[],
            error=None,
            entry_id=row["id"],
        )
        line["time"] = (AT - timedelta(days=7)).isoformat()
        append(self.ledger, line)
        self.checkpoint("Fictional review doubt")
        at = AT
        app = create_app(self.settings, start_worker=False, review_clock=lambda: at)
        with (
            TestClient(app) as client,
            patch("review.snapshot", wraps=snapshot) as build,
        ):
            response = client.get("/api/review")
            first = response.json()
            revision = response.headers["etag"]
            self.assertEqual(set(first), {"count", "important", "items"})
            self.assertEqual(first["important"], 1)
            with patch(
                "ledger_lock.ledger_lock",
                side_effect=AssertionError("Cache hit acquired the ledger lock"),
            ):
                unchanged = client.get(
                    "/api/review", headers={"If-None-Match": revision}
                )
                self.assertEqual((unchanged.status_code, unchanged.content), (304, b""))
                self.assertEqual(unchanged.headers["etag"], revision)
                badge = client.get(
                    "/api/review?summary=true", headers={"If-None-Match": revision}
                )
                self.assertEqual(
                    badge.json(),
                    {"count": first["count"], "important": first["important"]},
                )
                self.assertNotEqual(badge.headers["etag"], revision)
                details = client.get("/api/review/details")
                self.assertEqual(details.json()["items"], first["items"])
                self.assertIn(row["id"], details.json()["export_entries"])
            self.assertEqual(build.call_count, 1)

            at += timedelta.resolution
            response = client.get("/api/review", headers={"If-None-Match": revision})
            self.assertEqual(response.status_code, 200)
            expired = response.json()
            self.assertNotEqual(response.headers["etag"], revision)
            self.assertEqual(expired["important"], 0)
            self.assertEqual(expired["count"], first["count"])
            self.assertEqual(build.call_count, 2)

            apply(
                self.settings,
                self.body("resolve", row["id"], decision=self.decide()),
                clock=lambda: at,
            )
            before = build.call_count
            updated = client.get(
                "/api/review", headers={"If-None-Match": response.headers["etag"]}
            )
            self.assertEqual(updated.status_code, 200)
            self.assertNotEqual(updated.headers["etag"], response.headers["etag"])
            self.assertEqual(updated.json()["count"], expired["count"] - 1)
            self.assertEqual(build.call_count, before + 1)
            saved = client.get(
                "/api/review/details",
                headers={"If-None-Match": details.headers["etag"]},
            )
            self.assertEqual(saved.json()["entries"][row["id"]]["status"], "confirmed")

    def test_draft_and_statement_list_revisions_include_live_items(self):
        with self.client(worker=False) as client:

            def assert_unchanged(path):
                response = client.get(path)
                self.assertEqual(response.status_code, 200)
                headers = {"If-None-Match": response.headers["etag"]}
                unchanged = client.get(path, headers=headers)
                self.assertEqual((unchanged.status_code, unchanged.content), (304, b""))
                return headers

            draft_path = "/api/drafts?include_added=true&include_review=true"
            draft_revision = assert_unchanged(draft_path)
            created = client.app.state.drafts.create("Willow workshop")
            changed = client.get(draft_path, headers=draft_revision)
            self.assertEqual(changed.json()["drafts"][0]["id"], created["id"])
            self.assertNotEqual(
                changed.headers["etag"], draft_revision["If-None-Match"]
            )

            statement_path = "/api/statements"
            statement_revision = assert_unchanged(statement_path)
            from statements import Statements

            session = dict(
                id="a" * 32,
                state="locked",
                original_name="willow.pdf",
                created_at=AT.isoformat(),
                error=None,
                waiting=None,
            )
            Statements(self.settings).put(session)
            changed = client.get(statement_path, headers=statement_revision)
            self.assertEqual(changed.json()["sessions"][0]["id"], session["id"])
            self.assertNotEqual(
                changed.headers["etag"], statement_revision["If-None-Match"]
            )

    def test_import_preview_old_ids_changed_unknown_one_commit_and_replay(self):
        rows = self.seed()
        state = snapshot(self.ledger)
        one = {**state["entries"][rows[0]["id"]], "decision": self.decide()}
        two = {
            **state["entries"][rows[1]["id"]],
            "id": "legacy-derived-id",
            "decision": self.decide("followup"),
        }
        two.pop("version")
        unknown = dict(id="unknown", decision=self.decide())
        changed = {
            **state["entries"][rows[2]["id"]],
            "description": "Changed description",
            "decision": self.decide(),
        }
        payload = dict(
            reviewVersion=2,
            transactions=[one, two, unknown, changed],
            drafts={},
            unmatched={},
        )
        preview = import_preview(self.ledger, payload)
        self.assertEqual(
            [preview[k] for k in ("valid", "unknown", "changed")], [2, 1, 1]
        )
        recovery = dict(
            reviewVersion=2,
            transactions=[],
            drafts={
                rows[0]["id"]: dict(
                    account="", label="Unsent label", notes="Not yet decided"
                )
            },
        )
        recovered = import_preview(self.ledger, recovery)
        self.assertEqual((recovered["valid"], recovered["drafts"]), (0, 1))
        recovery["drafts"][rows[0]["id"]]["notes"] = []
        with self.assertRaisesRegex(ValueError, "invalid unsent edits"):
            import_preview(self.ledger, recovery)

        body = self.body("import", payload=payload, preview_token=preview["token"])
        result = apply(self.settings, body)
        self.assertEqual(len(records(self.ledger)), 1)
        self.assertEqual(len(result["changes"]), 2)
        self.assertEqual(snapshot(self.ledger)["count"], 2)
        self.assertTrue(apply(self.settings, body)["replayed"])
        self.assertEqual(import_preview(self.ledger, payload)["already"], 2)

    def test_import_stale_atomicity_and_verification_rollback(self):
        rows = self.seed()
        state = snapshot(self.ledger)
        payload = dict(
            reviewVersion=2,
            transactions=[
                {**e, "decision": self.decide()} for e in state["entries"].values()
            ],
        )
        preview = import_preview(self.ledger, payload)
        before = self.bytes()
        with (
            patch("commit.verify", side_effect=ValueError("Injected failure")),
            self.assertRaisesRegex(RuntimeError, "failed verification"),
        ):
            apply(
                self.settings,
                self.body("import", payload=payload, preview_token=preview["token"]),
            )
        self.assertEqual(self.bytes(), before)
        self.assertTrue(clean(self.ledger))
        self.assertEqual(records(self.ledger), [])
        apply(
            self.settings,
            self.body("followup", rows[0]["id"], decision=self.decide("followup")),
        )
        with self.assertRaisesRegex(ValueError, "preview changed"):
            apply(
                self.settings,
                self.body("import", payload=payload, preview_token=preview["token"]),
            )

    def test_access_rules_and_dirty_ledger_refusal(self):
        rows = self.seed()
        body = self.body("resolve", rows[0]["id"], decision=self.decide())
        with self.client(worker=False) as client:
            self.assertEqual(client.get("/api/review").status_code, 200)
            self.assertEqual(
                client.post(
                    "/api/review/actions",
                    json=body,
                    headers={"origin": "https://foreign.invalid"},
                ).status_code,
                403,
            )
            if FORMAT3:
                # Format 3 has no working copy: unrelated root files never block a save.
                (self.ledger / "unfinished").write_text("Human work")
                saved = client.post("/api/review/actions", json=body)
                self.assertEqual(saved.status_code, 200, saved.text)
                self.assertEqual(len(records(self.view)), 1)
                return
            (self.ledger / "unfinished").write_text("Human work")
            response = client.post("/api/review/actions", json=body)
            self.assertEqual(response.status_code, 409, response.text)
            self.assertIn("uncommitted", response.json()["detail"])
        self.assertEqual(records(self.view), [])

    def test_same_day_card_match_settles_only_for_a_unique_candidate(self):
        from statement_rules import plan

        self.seed(statement=True)
        docs = load(self.ledger)
        card = "Liabilities:Card"
        candidate = next(e for e in entries(docs) if e["id"] == "0000000000000003")
        candidate.update(date="2026-11-06", description="Fable Shop")
        candidate["postings"][1]["account"] = card
        row = dict(
            date=candidate["date"],
            serial="RW-2",
            amount="12.50",
            direction="Debit",
            page=1,
        )
        statement = dict(
            account=card,
            accountAssigned=True,
            periodStart="2026-10-29",
            periodEnd="2026-11-28",
            totalDue="25.00",
        )
        for printed in ("Cable fees", "FABLE SHOP PAYMENT"):
            with self.subTest(printed=printed):
                item = plan(
                    docs,
                    {**statement, "rows": [{**row, "description": printed}]},
                    self.ledger,
                )["items"][0]
                self.assertFalse(item["needs_user"])
                self.assertEqual(item["entry_id"], candidate["id"])
                self.assertEqual(
                    [c["entryId"] for c in item["candidates"]], [candidate["id"]]
                )

        other = next(e for e in entries(docs) if e["id"] == "0000000000000001")
        other["date"] = candidate["date"]
        other["postings"][1]["account"] = card
        item = plan(
            docs,
            {**statement, "rows": [{**row, "description": "FABLE SHOP PAYMENT"}]},
            self.ledger,
        )["items"][0]
        self.assertTrue(item["needs_user"])
        self.assertIsNone(item["entry_id"])
        self.assertEqual(
            [c["entryId"] for c in item["candidates"]], [candidate["id"], other["id"]]
        )

    def test_statement_uncertain_candidates_survive_pending_apply(self):
        from statement_rules import plan
        from statement_fixtures import statement_pdf
        from statements import StatementTransaction, fingerprint

        rows = self.seed(statement=True)
        docs = load(self.ledger)
        card = "Liabilities:Card"
        # Unbilled same-amount charge four days before the printed date.
        candidate = next(e for e in entries(docs) if e["id"] == "0000000000000003")
        candidate["date"] = "2026-11-02"
        candidate["postings"][1]["account"] = card
        dump(
            self.ledger / "data/expenses/2026.json",
            sorted(entries(docs), key=lambda e: e["date"]),
        )
        self.checkpoint("Fictional uncertain statement charge")
        statement = dict(
            account=card,
            accountAssigned=True,
            accountLabel="Mosaic Card",
            currency="INR",
            card_last4=None,
            periodStart="2026-10-29",
            periodEnd="2026-11-28",
            previousBalance="12.50",
            purchasesCharges="12.50",
            paymentsCredits="0.00",
            cashAdvances="0.00",
            totalDue="25.00",
            rows=[
                dict(
                    date="2026-11-06",
                    serial="RW-2",
                    description=candidate["description"],
                    amount="12.50",
                    direction="Debit",
                    page=1,
                )
            ],
        )
        planned = plan(load(self.ledger), statement, self.ledger)
        item = planned["items"][0]
        self.assertTrue(item["needs_user"])
        self.assertEqual(item["candidates"][0]["dayDistance"], 4)
        item["decision"] = dict(action="pending", account="Expenses:Uncategorized")
        from statements import Statements

        sessions = Statements(self.settings)
        session = dict(
            id="a" * 32,
            state="applying",
            original_name="fictional-next-statement.pdf",
            statement=statement,
            plan=planned,
            decisions=[dict(serial="RW-2", action="pending")],
            extraction="parser",
            runs=[],
            fingerprint=fingerprint(self.ledger),
        )
        sessions.put(session)
        (sessions.folder(session["id"]) / "read.pdf").write_bytes(
            statement_pdf("Fictional statement")
        )
        with ledger_lock(self.ledger) as fd:
            result = StatementTransaction(
                self.settings, sessions, session
            ).apply_statement(fd)
        actual = entries(load(self.ledger))
        pairs = [(e, l) for e in actual for l in e.get("possible-duplicate-of", [])]
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0][1]["reason"], "amount-date-gap")
        self.assertEqual(
            {pairs[0][0]["id"], pairs[0][1]["id"]},
            {candidate["id"], result["entry_ids"][0]},
        )
        self.assertTrue(clean(self.ledger))

    def test_resolved_export_retains_predecision_identity_for_portability(self):
        rows = self.seed()
        original = deepcopy(rows)
        apply(
            self.settings,
            self.body("followup", rows[0]["id"], decision=self.decide("followup")),
        )
        apply(
            self.settings, self.body("resolve", rows[0]["id"], decision=self.decide())
        )
        state = snapshot(self.ledger)
        exported = state["export_entries"][rows[0]["id"]]
        self.assertEqual(exported["description"], original[0]["description"])
        self.assertEqual(exported["currentAccount"], "Expenses:Food")
        self.assertEqual(state["entries"][rows[0]["id"]]["description"], "Willow class")
        payload = dict(
            reviewVersion=2,
            transactions=[dict(**exported, decision=state["decisions"][rows[0]["id"]])],
        )
        # A separate device's copy of the original ledger can import the decision.
        for path in (self.ledger / "data/additions").glob("*.jsonl"):
            path.unlink()
        dump(self.ledger / "data/expenses/2026.json", original)
        self.checkpoint("Fictional original ledger for portable import")
        self.assertEqual(import_preview(self.ledger, payload)["valid"], 1)

    def test_simultaneous_identical_requests_and_interrupted_commit_receipt(self):
        from concurrent.futures import ThreadPoolExecutor

        rows = self.seed()
        body = self.body("followup", rows[0]["id"], decision=self.decide("followup"))
        start = threading.Barrier(2)

        def submit():
            start.wait(timeout=10)
            return apply(self.settings, body)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: submit(), range(2)))
        self.assertEqual(len(records(self.ledger)), 1)
        self.assertEqual(sum(r.get("replayed", False) for r in results), 1)
        receipt = next(r for r in results if not r.get("replayed"))
        # An interrupted process can leave its durable transaction journal after
        # the commit. Recovery discovers the exact Review marker before replay.
        folder = self.ledger / "drafts/review" / body["request_id"]
        (folder / "transaction.json").write_text(json.dumps(dict(result=receipt)))
        parent = self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        self.assertTrue(apply(self.settings, body)["replayed"])
        self.assertFalse((folder / "transaction.json").exists())
        self.assertEqual(len(records(self.ledger)), 1)
        self.assertEqual(
            parent, self.jj("log", "-r", "@-", "--no-graph", "-T", "commit_id")
        )

    def test_review_amounts_retain_separate_currencies_and_refund_kind(self):
        rows = self.seed()
        declarations = read_json(self.ledger / "data/accounts.json")
        declarations["accounts"]["Assets:Travel"] = metadata(
            "Assets:Travel", kind="bank", currency="USD"
        )
        dump(self.ledger / "data/accounts.json", declarations)
        rows[0]["postings"] += [
            posting("Expenses:Food", "7.00", "USD"),
            posting("Assets:Travel", "-7.00", "USD"),
        ]
        rows[1]["postings"][0]["amount"] = "-12.50"
        rows[1]["postings"][1]["amount"] = "12.50"
        dump(self.ledger / "data/expenses/2026.json", rows)
        state = snapshot(self.ledger)
        self.assertEqual(
            state["entries"][rows[0]["id"]]["amounts"], dict(INR="12.50", USD="7.00")
        )
        self.assertEqual(state["entries"][rows[1]["id"]]["kind"], "Refund")
        exported = []
        for code, amount in state["entries"][rows[0]["id"]]["amounts"].items():
            exported.append(
                dict(
                    **{
                        **state["entries"][rows[0]["id"]],
                        "id": rows[0]["id"] + "-" + code,
                        "storeId": rows[0]["id"],
                        "amount": float(amount),
                        "currency": code,
                    },
                    decision=self.decide("followup"),
                )
            )
        payload = dict(reviewVersion=2, transactions=exported)
        self.assertEqual(import_preview(self.ledger, payload)["valid"], 1)
        conflicting = deepcopy(payload)
        conflicting["transactions"][1]["decision"]["account"] = "Expenses:Different"
        with self.assertRaisesRegex(ValueError, "Conflicting decisions"):
            import_preview(self.ledger, conflicting)

        # Legacy version-2 exports compacted whitespace and named absent evidence.
        rows[2]["evidence"] = []
        rows[2]["description"] = "Willow  Workshop 3"
        dump(self.ledger / "data/expenses/2026.json", rows)
        legacy = dict(
            id="old-derived-id",
            description="Willow Workshop 3",
            originalDate=rows[2]["date"],
            source="Derived ledger entry",
            sourceReference="",
            currentAccount="Expenses:Food",
            amount=12.5,
            decision=self.decide(),
        )
        self.assertEqual(
            import_preview(self.ledger, dict(reviewVersion=2, transactions=[legacy]))[
                "valid"
            ],
            1,
        )

    def test_merge_keeps_earlier_import_even_when_its_id_and_date_are_later(self):
        rows = self.seed()
        older = rows[1]
        newer = deepcopy(rows[0])
        newer["id"] = "0000000000000000"
        newer["date"] = "2026-10-20"
        newer["description"] = "Later imported receipt"
        rows.insert(0, newer)
        link_pair(
            {e["id"]: e for e in rows}, newer["id"], older["id"], "amount-date-gap"
        )
        dump(self.ledger / "data/expenses/2026.json", rows)
        self.checkpoint("Import a later receipt with an earlier calendar date")
        result = apply(self.settings, self.body("merge", newer["id"], older["id"]))
        self.assertEqual(result["changes"][0]["kept_id"], older["id"])
        self.assertEqual(
            snapshot(self.ledger)["entries"][older["id"]]["postings"], older["postings"]
        )

    def test_review_details_scopes_entries_and_accepts_extra_ids(self):
        rows = self.seed()
        unrelated = store_entry(
            "9999999999999999",
            "2026-10-05",
            "Willow unrelated confirmed",
            [posting("Expenses:Food", "25.00"), posting("Assets:Cash", "-25.00")],
            status="confirmed",
        )
        original_desc = rows[0]["description"]
        dump(self.ledger / "data/expenses/2026.json", [unrelated, *rows])
        self.checkpoint("Seed unrelated confirmed entry alongside pending items")
        expected_ids = {row["id"] for row in rows}
        with self.client(worker=False) as client:
            scoped = client.get("/api/review/details")
            self.assertEqual(scoped.status_code, 200)
            body = scoped.json()
            self.assertEqual(set(body["entries"]), expected_ids)
            self.assertEqual(set(body["export_entries"]), expected_ids)
            self.assertNotIn(unrelated["id"], body["entries"])

            extra = client.get(
                f"/api/review/details?ids={unrelated['id']}-INR,not-valid,deadbeefdeadbeef"
            )
            self.assertEqual(extra.status_code, 200)
            extra_body = extra.json()
            self.assertEqual(
                set(extra_body["entries"]), expected_ids | {unrelated["id"]}
            )
            self.assertEqual(
                set(extra_body["export_entries"]), expected_ids | {unrelated["id"]}
            )
            self.assertEqual(
                extra_body["entries"][unrelated["id"]]["description"],
                unrelated["description"],
            )

            # Querying with extra IDs must not pollute the cached default response.
            cached = client.get("/api/review/details")
            self.assertEqual(cached.status_code, 200)
            self.assertEqual(set(cached.json()["entries"]), expected_ids)

            identity = rows[0]["id"]
            saved = client.post(
                "/api/review/actions",
                json=self.body("resolve", identity, decision=self.decide()),
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            after = client.get(
                "/api/review/details",
                headers={"If-None-Match": scoped.headers["etag"]},
            )
            self.assertEqual(after.status_code, 200)
            after_body = after.json()
            self.assertEqual(set(after_body["entries"]), expected_ids)
            current = after_body["entries"][identity]
            self.assertEqual(current["description"], "Willow class")
            self.assertEqual(current["currentAccount"], "Expenses:Education")
            self.assertEqual(
                current["notes"],
                [*rows[0]["notes"], "Checked receipt", "Confirmed category"],
            )
            self.assertEqual(
                saved.json()["changes"][0]["after_version"], current["version"]
            )
            self.assertEqual(
                after_body["export_entries"][identity]["description"],
                original_desc,
            )
            self.assertNotIn(unrelated["id"], after_body["entries"])
