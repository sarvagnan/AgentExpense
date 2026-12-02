"""W4 parity through the checked retention service on the selected fictional ledger."""

from datetime import datetime, timedelta
from dataclasses import replace
from functools import partial
from itertools import product
from io import BytesIO
import os
from pathlib import Path
import secrets
import shutil
from unittest.mock import patch
from pypdf import PdfWriter

from write_parity import CLIENT, NOW, OPERATION, WriteParity, files
from audit import append, event, records
from draft_time import client_context
from drafts import Drafts
from ledger_manifest import read_manifest
from replacements import entry_hash
from retention_service import Retention, RetentionRecords
from rules_service import digest
from settings import APPLICATION
from statements import Statements
from store import dump, entries, load
from support import entry, metadata, posting, rule
from transactions import Transaction, jj

# An order different from the UI's tests that canonical manifest and audit
# encoding preserve the original order of the nested settings object.
LIMITS = dict(saved_hours=12, trash_days=1, delete_days=14)
CONFIRM = "Confirm the items affected by these time limits before saving."
PERSONA_SENSITIVE = True
REASON = 'Owner said "remove it"\nReview again — tomorrow'
DAY = "2026-11-21"
RECEIPT = f"Bills/{DAY}/Willow receipt.txt"
SHARED = f"Bills/{DAY}/Shared receipt.txt"
EXPENSE = "Expenses:Willow Services"
PAYER = "Assets:Willow Retention"


class RetentionWriteParity(WriteParity):
    def setUp(self):
        super().setUp()
        fixtures = APPLICATION / "fixtures/ledgers"
        persona = Path(os.environ.get("LEDGER_DIR", "asha")).name
        if persona not in ("asha", "jordan", "sam", "empty"):
            persona = "asha"
        self.ledger = self.base / "retention-ledger"
        self.settings = replace(self.settings, ledger=self.ledger)
        shutil.copytree(
            fixtures / persona,
            self.ledger,
            ignore=shutil.ignore_patterns("expense_ledger.ledger", ".lock"),
        )
        (self.ledger / ".gitignore").write_text(
            "/drafts/\n/.lock\n/expense_ledger.ledger\n"
        )
        self.jj("git", "init", "--colocate", str(self.ledger), at=self.base)
        self.checkpoint("Set up fictional retention ledger")
        drafts = Drafts(self.ledger, clock=lambda: NOW - timedelta(days=2))
        self.old_trash = drafts.create("Expired fictional item", **CLIENT)
        self.old_trash.update(
            trashed_at=(NOW - timedelta(days=2)).isoformat(),
            discarded_until=(NOW + timedelta(days=5)).isoformat(),
        )
        drafts.put(self.old_trash)
        self.saved = drafts.create("Expired saved work", **CLIENT)

    def compare_write(self, run, **kwargs):
        def allocate(settings):
            allocate_id = secrets.token_hex
            # The fixture already uses low sequential IDs in its audit log.
            with patch(
                "secrets.token_hex", new=lambda size: "e6" + allocate_id(size)[2:]
            ):
                return run(settings)

        return super().compare_write(allocate, **kwargs)

    def service(self, settings, now=NOW):
        service = Retention(
            settings, Drafts(settings.ledger, clock=lambda: now), lambda: now
        )
        service.statements = Statements(settings)
        return service

    def op(self, service, action, index=0, **body):
        return service.operate(
            OPERATION if not index else f"{index:032x}",
            dict(action=action, reason=REASON, **CLIENT, **body),
        )

    def seed(self, *, payer_kind="cash", shared=False, linked=False):
        path = self.ledger / "data/accounts.json"
        docs = load(self.ledger)
        manifest = read_manifest(self.ledger)
        currency = manifest["defaultCurrency"]
        declarations = docs[path]
        declarations["accounts"][EXPENSE] = {"category": None}
        declarations["accounts"][PAYER] = metadata(
            PAYER, kind=payer_kind, currency=currency
        )
        dump(path, declarations)
        payment = [
            posting(EXPENSE, "10.00", currency),
            posting(PAYER, "-10.00", currency),
        ]
        paid = (
            [posting(EXPENSE, "12.00", currency), posting(PAYER, "-12.00", currency)]
            if linked and shared
            else payment
        )
        target = entry(
            "f125cccccccccccd",
            DAY,
            "Willow Services",
            paid,
            extensions=dict.fromkeys(manifest["extensions"]),
            evidence=[RECEIPT, SHARED] if shared else [RECEIPT],
        )
        expense_path = self.ledger / "data/expenses/2026.json"
        rows = docs.get(expense_path, [])
        if shared:
            other = entry(
                "f125cccccccccccc",
                DAY,
                "Willow Services",
                payment,
                **{
                    "extensions": target["extensions"],
                    "evidence": [SHARED],
                    "possible-duplicate-of": [
                        dict(id=target["id"], reason="amount-date-gap")
                    ],
                },
            )
            rows.append(other)
        if linked:
            rule_id = "f125dddddddddddd"
            target["rule"] = dict(id=rule_id, occurrence="2026-11-30")
            due = "2026-12-31"
            estimate = (
                [
                    posting(EXPENSE, "11.00", currency),
                    posting(PAYER, "-11.00", currency),
                ]
                if shared
                else payment
            )
            recurring = rule(
                rule_id,
                due,
                "Willow Services",
                estimate,
                amount="varies",
                schedule={
                    "every": "month",
                    "from": due,
                    "interval": 1,
                    "anchor-day": 31,
                },
                origin={
                    "kind": "owner",
                    "words": None,
                    "entry-ids": [target["id"]],
                    "came-back": False,
                },
            )
            forecast = self.ledger / "data/forecast.json"
            dump(forecast, [*docs[forecast], recurring])
        rows.append(target)
        dump(expense_path, sorted(rows, key=lambda row: row["date"]))
        for source in target["evidence"]:
            evidence = self.ledger / source
            evidence.parent.mkdir(parents=True, exist_ok=True)
            evidence.write_text("Fictional receipt\n")
        self.checkpoint("Record a fictional payment")
        return target

    def delete(self, service, target):
        return self.op(
            service, "delete", entry_id=target["id"], version=entry_hash(target)
        )

    def runtime_files(self, service, *identities):
        return {
            folder.name: {
                str(path.relative_to(folder)): path.read_bytes()
                for path in folder.rglob("*")
                if path.is_file()
            }
            for identity in identities
            for folder in (
                service.drafts.folder(identity),
                service.statements.folder(identity),
            )
            if folder.exists()
        }

    def run_settings(self, settings, *, approve=False, token=None):
        service = Retention(
            settings, Drafts(settings.ledger, clock=lambda: NOW), lambda: NOW
        )
        body = dict(
            action="settings", limits=LIMITS, reason='Review "limits"\nnow', **CLIENT
        )
        if approve:
            preview = service.preview(LIMITS)
            self.assertEqual(
                [item["id"] for item in preview["remove_now"]], [self.old_trash["id"]]
            )
            self.assertEqual(
                [item["id"] for item in preview["move_to_trash"]], [self.saved["id"]]
            )
            body["confirmation_token"] = preview["confirmation_token"]
        elif token:
            body["confirmation_token"] = token
        result = service.operate(OPERATION, body)
        if approve:
            self.assertEqual(
                [item["id"] for item in service.listing()["items"]], [self.saved["id"]]
            )
            self.assertTrue(service.operate(OPERATION, body)["replayed"])
        return result

    def test_confirm_time_limits_and_apply_only_approved_effects(self):
        with patch(
            "retention_service.client_context",
            side_effect=partial(client_context, at=NOW),
        ):
            observed = self.compare_write(
                lambda settings: self.run_settings(settings, approve=True), plans=3
            )
        self.assertEqual(observed["result"]["limits"], LIMITS)
        self.assertEqual(len(observed["messages"]), 3)

    def test_missing_confirmation(self):
        observed = self.compare_write(
            self.run_settings, refusals={CONFIRM: "confirmation_required"}
        )
        self.assertEqual(observed["refusal"], ("confirmation_required", CONFIRM, None))
        self.assertEqual(observed["files"], files(self.ledger))

    def test_stale_confirmation(self):
        observed = self.compare_write(
            lambda settings: self.run_settings(settings, token="old-token"),
            refusals={CONFIRM: "confirmation_required"},
        )
        self.assertEqual(observed["refusal"], ("confirmation_required", CONFIRM, None))
        self.assertEqual(observed["files"], files(self.ledger))

    def test_time_limit_preview_does_not_release_expired_claim(self):
        service = self.service(self.settings)
        draft = service.drafts.get(self.saved["id"])
        draft["claim"] = dict(expires_at=NOW.isoformat())
        service.drafts.put(draft)
        path = service.drafts.folder(draft["id"]) / "draft.json"
        before = path.read_bytes()
        service.preview(LIMITS)
        self.assertEqual(path.read_bytes(), before)

    def test_time_limit_confirmation_rechecked_after_planning(self):
        from replacements import check_documents

        for drift, backend in product(("clock", "draft"), ("0", "1")):
            with self.subTest(drift=drift, core=backend):
                current = NOW
                service = self.service(self.settings)
                service.clock = lambda: current
                draft = service.drafts.get(self.saved["id"])
                draft["updated_at"] = (
                    (NOW - timedelta(hours=12) + timedelta(seconds=1)).isoformat()
                    if drift == "clock"
                    else (NOW - timedelta(hours=13)).isoformat()
                )
                service.drafts.put(draft)
                preview = service.preview(LIMITS)
                callback = self.core.plan_write if backend == "1" else check_documents
                target = (
                    "agentexpense_core.plan_write"
                    if backend == "1"
                    else "replacements.check_documents"
                )

                def change(*args, **kwargs):
                    nonlocal current
                    result = callback(*args, **kwargs)
                    if drift == "clock":
                        current += timedelta(seconds=2)
                    else:
                        draft["text"] = "New fictional draft words"
                        service.drafts.put(draft)
                    return result

                before = files(self.ledger)
                with (
                    patch.dict(os.environ, EXPENSES_CORE=backend),
                    patch(target, side_effect=change) as held,
                    patch(
                        "transactions._refresh", side_effect=lambda _, result: result
                    ),
                    self.assertRaisesRegex(ValueError, CONFIRM),
                ):
                    self.op(
                        service,
                        "settings",
                        limits=LIMITS,
                        confirmation_token=preview["confirmation_token"],
                    )
                held.assert_called_once()
                self.assertEqual(files(self.ledger), before)
                self.saved["updated_at"] = (NOW - timedelta(days=2)).isoformat()
                service.drafts.put(self.saved)

    def test_delete_and_restore_refuse_an_edit_after_store_read(self):
        target = self.seed(shared=True)

        def run(settings, action):
            service = self.service(settings)
            year = settings.ledger / "data/expenses/2026.json"
            before = files(settings.ledger)
            saved = {}

            def edited(root):
                documents = load(root)
                changed = load(root)[year]
                next(row for row in changed if row["id"] == "f125cccccccccccc")[
                    "notes"
                ].append("Fictional concurrent note")
                dump(year, changed)
                saved["bytes"] = year.read_bytes()
                return documents

            with patch("retention_service.load", side_effect=edited):
                with self.assertRaisesRegex(ValueError, "changed before the write"):
                    if action == "delete":
                        self.delete(service, target)
                    else:
                        self.op(service, "restore", index=1, item_id=OPERATION)
            self.assertEqual(
                files(settings.ledger),
                {**before, "data/expenses/2026.json": saved["bytes"]},
            )

        self.compare_write(lambda settings: run(settings, "delete"), expect_clean=False)
        for path in self.base.glob("ledger-parity-*"):
            shutil.rmtree(path)
        with patch("transactions._refresh", side_effect=lambda _, result: result):
            self.delete(self.service(self.settings), target)
        self.compare_write(
            lambda settings: run(settings, "restore"), expect_clean=False
        )

    def test_apply_failure_does_not_retry_or_sweep(self):
        def run(settings):
            with patch(
                "commit.verify", side_effect=ValueError("injected verification failure")
            ) as verify:
                try:
                    return self.run_settings(settings, approve=True)
                finally:
                    self.assertEqual(verify.call_count, 1)

        observed = self.compare_write(run)
        self.assertIn("injected verification failure", observed["refusal"][1])
        self.assertEqual(observed["files"], files(self.ledger))
        self.assertEqual(observed["messages"], [])

    def test_delete_restore_rule_links_and_receipts(self):
        target = self.seed(shared=True, linked=True)

        def run(settings):
            service = self.service(settings)
            draft = service.drafts.create("Read fictional receipt", **CLIENT)
            draft["receipt_reading"] = dict(entry_id=target["id"], state="queued")
            service.drafts.put(draft)
            before = files(settings.ledger)
            result = self.delete(service, target)
            self.assertTrue(self.delete(service, target)["replayed"])
            self.assertFalse((settings.ledger / RECEIPT).exists())
            self.assertTrue((settings.ledger / SHARED).exists())
            changed = next(
                r
                for r in records(settings.ledger)
                if r.get("operation_id") == OPERATION
            )
            self.assertEqual(
                changed["details"]["kept"], [dict(path=SHARED, citations=1)]
            )
            self.assertEqual(
                changed["details"]["rule-changes"][0]["after"]["date"], "2026-11-30"
            )
            self.assertEqual(
                changed["details"]["rule-changes"][0]["after"]["postings"][0]["amount"],
                "10.00",
            )
            self.assertEqual(
                service.drafts.get(draft["id"])["receipt_reading"]["state"], "cancelled"
            )
            self.op(service, "restore", 1, item_id=result["item_id"])
            after = files(settings.ledger)
            for path in (
                RECEIPT,
                SHARED,
                "data/expenses/2026.json",
                "data/forecast.json",
            ):
                self.assertEqual(before[path], after[path])
            return self.runtime_files(service, draft["id"])

        self.compare_write(run, plans=2)

    def test_stale_delete(self):
        target = self.seed()
        message = "This entry changed since the form opened. Reopen it and check the saved entry."
        self.compare_write(
            lambda settings: self.op(
                self.service(settings), "delete", entry_id=target["id"], version="stale"
            ),
            refusals={message: "stale_entry"},
        )

    def test_delete_at_expiry_boundary(self):
        target = self.seed()

        def run(settings):
            service = self.service(settings)
            added = service.eligibility(target["id"])["added_at"]
            return self.delete(
                self.service(
                    settings, datetime.fromisoformat(added) + timedelta(days=7)
                ),
                target,
            )

        self.compare_write(
            run, refusals={"The Delete window has passed.": "delete_window_closed"}
        )

    def test_delete_with_unknown_addition(self):
        target = self.seed()

        def run(settings):
            service = self.service(settings)
            with patch.object(service.history, "get", return_value=None):
                return self.delete(service, target)

        self.compare_write(
            run,
            refusals={
                "The addition time is unknown. Entries from the first ledger commit cannot be deleted.": "unknown_addition",
            },
        )

    def confirm_bank(self, root, target, *, deleted=False):
        path = root / "data/expenses/2026.json"
        rows = load(root)[path]
        currency = target["postings"][1]["commodity"]
        balance = "0.00" if deleted else "-10.00"
        rows.append(
            entry(
                "f125eeeeeeeeeeee",
                DAY,
                "Willow confirmed balance",
                [
                    posting(
                        PAYER,
                        "0.00",
                        currency,
                        **{"assert": dict(amount=balance, commodity=currency)},
                    )
                ],
                extensions=target["extensions"],
            )
        )
        dump(path, sorted(rows, key=lambda row: row["date"]))
        jj(root, "commit", "-m", "Confirm fictional balance")
        jj(root, "bookmark", "set", "main", "-r", "@-")

    def test_delete_statement_coverage(self):
        target = self.seed(payer_kind="bank")
        self.confirm_bank(self.ledger, target)
        self.compare_write(
            lambda settings: self.delete(self.service(settings), target),
            refusals={
                "A statement-confirmed balance covers this date for the paying account.": "statement_coverage",
            },
        )

    def test_restore_refusal_is_committed_and_replayed(self):
        target = self.seed(payer_kind="bank")

        def run(settings):
            service = self.service(settings)
            self.delete(service, target)
            self.confirm_bank(settings.ledger, target, deleted=True)
            result = self.op(service, "restore", 1, item_id=OPERATION)
            self.assertTrue(result["refused"])
            self.assertTrue(
                self.op(service, "restore", 1, item_id=OPERATION)["replayed"]
            )
            self.assertEqual(
                records(settings.ledger)[-1]["retention_action"], "restore-refused"
            )
            return result

        self.compare_write(run, plans=2)

    def test_filed_card_member_refuses_delete_and_covers_restore(self):
        target = self.seed(payer_kind="card")
        pdf = BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=200, height=200)
        writer.write(pdf)

        def run(settings):
            root = settings.ledger
            service = self.service(settings)
            self.delete(service, target)
            docs = load(root)
            currency = target["postings"][0]["commodity"]
            account_path = root / "data/accounts.json"
            docs[account_path]["accounts"].setdefault("Equity:Opening Balances", {})
            dump(account_path, docs[account_path])

            source = f"Bills/{DAY}/Willow statement.pdf"
            (root / source).write_bytes(pdf.getvalue())
            opening = entry(
                "f125aaaaaaaaaaaa",
                "2026-11-01",
                "Willow opening balance",
                [
                    posting(PAYER, "0.00", currency),
                    posting("Equity:Opening Balances", "0.00", currency),
                ],
                extensions=target["extensions"],
            )
            member = entry(
                "f125bbbbbbbbbbbb",
                "2026-11-20",
                "Willow billed payment",
                target["postings"],
                evidence=[source],
                extensions=target["extensions"],
                statement={
                    "serial": "Willow-w4-row",
                    "end": "2026-11-28",
                    "page": 1,
                    "source-page": None,
                    "source-row": None,
                },
            )
            path = root / "data/expenses/2026.json"
            dump(
                path,
                sorted([*docs[path], opening, member], key=lambda row: row["date"]),
            )
            summaries = root / "data/card-statements.json"
            summary = {
                "id": "f125222222222222",
                "kind": "card",
                "account": PAYER,
                "start": "2026-11-22",
                "end": "2026-11-28",
                "source": source,
                "previous-balance": "0.00",
                "purchases": "10.00",
                "cash-advances": None,
                "credits": "0.00",
                "total-due": "10.00",
                "rows": 1,
            }
            dump(
                summaries,
                sorted([*docs[summaries], summary], key=lambda row: row["end"]),
            )
            jj(root, "commit", "-m", "File fictional card statement")
            jj(root, "bookmark", "set", "main", "-r", "@-")

            result = self.op(service, "restore", 1, item_id=OPERATION)
            self.assertEqual(
                result["reason"],
                "A statement filed since removal covers this date without this entry.",
            )
            with self.assertRaisesRegex(
                ValueError, "This entry is included in a filed statement."
            ) as refused:
                self.op(
                    service,
                    "delete",
                    2,
                    entry_id=member["id"],
                    version=entry_hash(member),
                )
            self.assertEqual(
                getattr(refused.exception, "code", "statement_coverage"),
                "statement_coverage",
            )
            return result

        self.compare_write(run, plans=3)

    def test_missing_restore(self):
        self.compare_write(
            lambda settings: self.op(
                self.service(settings), "restore", item_id=OPERATION
            ),
            refusals={"This entry is no longer in Trash": "missing_trash"},
        )

    def test_restore_refuses_occupied_evidence(self):
        target = self.seed()

        def run(settings):
            service = self.service(settings)
            self.delete(service, target)
            (settings.ledger / RECEIPT).write_text("Another fictional receipt")
            jj(settings.ledger, "commit", "-m", "File fictional evidence")
            jj(settings.ledger, "bookmark", "set", "main", "-r", "@-")
            return self.op(service, "restore", 1, item_id=OPERATION)

        self.compare_write(
            run,
            plans=2,
            refusals={
                "The original evidence path is occupied; restore cannot replace it": "unsafe_evidence",
            },
        )

    def test_delete_rejects_symlink_evidence(self):
        target = self.seed(shared=True)

        def run(settings):
            path = settings.ledger / RECEIPT
            path.unlink()
            path.symlink_to(Path(SHARED).name)
            jj(settings.ledger, "commit", "-m", "Simulate unsafe evidence")
            jj(settings.ledger, "bookmark", "set", "main", "-r", "@-")
            return self.delete(self.service(settings), target)

        self.compare_write(
            run, refusals={"Evidence symlinks are not allowed": "unsafe_evidence"}
        )

    def seed_paid_bill(self, *, newer=False):
        target = self.seed(linked=True)
        rule_id = target["rule"]["id"]
        bill = {
            "amount": "10.00",
            "received": DAY,
            "pay-by": None,
            "occurrence": "2026-11-30",
            "evidence": [RECEIPT],
        }
        if newer:
            path = self.ledger / "data/forecast.json"
            forecast = load(self.ledger)[path]
            current = next(r for r in forecast if r["id"] == rule_id)
            current["bill"] = {**bill, "occurrence": current["date"], "evidence": []}
            dump(path, forecast)
        append(
            self.ledger,
            event(
                "rule",
                rule_action="bill-paid",
                rule_id=rule_id,
                request_id="e8" * 16,
                request_hash=digest(bill),
                rule_changes=[],
                bill=bill,
                text="Paid fictional bill",
                files=[],
                doubts=[],
                entry_id=target["id"],
            ),
        )
        self.checkpoint("Record fictional paid bill history")
        return target, bill

    def test_delete_restores_the_paid_bill_and_restore_clears_it(self):
        target, bill = self.seed_paid_bill()

        def run(settings):
            service = self.service(settings)
            self.delete(service, target)
            trash = load(settings.ledger)[settings.ledger / "data/trash.json"][-1]
            self.assertEqual(trash["files"], [])
            self.assertEqual(trash["kept"], [dict(path=RECEIPT, citations=1)])
            self.assertEqual(trash["rule-changes"][0]["after"]["bill"], bill)
            result = self.op(service, "restore", 1, item_id=OPERATION)
            docs = load(settings.ledger)
            restored = next(
                r
                for r in docs[settings.ledger / "data/forecast.json"]
                if r["id"] == target["rule"]["id"]
            )
            self.assertIsNone(restored["bill"])
            self.assertEqual(restored["date"], "2026-12-31")
            return result

        self.compare_write(run, plans=2)

    def test_delete_refuses_a_newer_saved_bill(self):
        target, _ = self.seed_paid_bill(newer=True)
        self.compare_write(
            lambda settings: self.delete(self.service(settings), target),
            refusals={
                "A newer bill is saved; remove it before deleting this payment": "newer_bill",
            },
        )

    def test_restore_advances_through_a_payment_after_a_schedule_edit(self):
        target = self.seed(linked=True)

        def run(settings):
            service = self.service(settings)
            self.delete(service, target)
            path = settings.ledger / "data/forecast.json"
            forecast = load(settings.ledger)[path]
            saved = next(r for r in forecast if r["id"] == target["rule"]["id"])
            saved["schedule"]["anchor-day"] = 30
            dump(path, forecast)
            jj(settings.ledger, "commit", "-m", "Edit fictional rule schedule")
            jj(settings.ledger, "bookmark", "set", "main", "-r", "@-")
            result = self.op(service, "restore", 1, item_id=OPERATION)
            restored = next(
                r for r in load(settings.ledger)[path] if r["id"] == saved["id"]
            )
            self.assertEqual(restored["date"], "2026-12-30")
            return result

        self.compare_write(run, plans=2)

    def test_remove_mixed_selection_cleans_references_and_uploads(self):
        target = self.seed(shared=True, linked=True)

        def run(settings):
            service = self.service(settings)
            self.delete(service, target)
            self.op(service, "queue-discard", 1, item_id=self.saved["id"])
            result = self.op(
                service,
                "remove",
                2,
                items=[self.old_trash["id"], OPERATION, self.saved["id"]],
            )
            self.assertEqual(
                result["removed"], [self.old_trash["id"], OPERATION, self.saved["id"]]
            )
            self.assertFalse(service.drafts.folder(self.saved["id"]).exists())
            self.assertFalse(service.drafts.folder(self.old_trash["id"]).exists())
            self.assertTrue((settings.ledger / SHARED).is_file())
            self.assertFalse(any((settings.ledger / "data/trash-files").rglob("*.txt")))
            docs = load(settings.ledger)
            recurring = next(
                r
                for r in docs[settings.ledger / "data/forecast.json"]
                if r["id"] == target["rule"]["id"]
            )
            self.assertEqual(recurring["origin"]["entry-ids"], [])
            return result

        self.compare_write(run, plans=3)

    def test_invalid_remove_selection(self):
        self.compare_write(
            lambda settings: self.op(
                self.service(settings), "remove", items=[OPERATION, OPERATION]
            ),
            refusals={"Choose unique Trash items": "invalid_selection"},
        )

    def test_missing_remove_selection(self):
        self.compare_write(
            lambda settings: self.op(
                self.service(settings), "remove", items=[OPERATION]
            ),
            refusals={"A selected item is no longer in Trash": "missing_selection"},
        )

    def test_remove_refuses_missing_trash_evidence(self):
        target = self.seed()

        def run(settings):
            service = self.service(settings)
            self.delete(service, target)
            for path in (settings.ledger / "data/trash-files" / OPERATION).iterdir():
                path.unlink()
            jj(settings.ledger, "commit", "-m", "Simulate missing Trash file")
            jj(settings.ledger, "bookmark", "set", "main", "-r", "@-")
            return self.op(service, "remove", 1, items=[OPERATION])

        self.compare_write(
            run, plans=2, refusals={"Trash evidence is missing": "unsafe_evidence"}
        )

    def test_queue_and_statement_round_trip(self):
        def run(settings):
            service = self.service(settings)
            with patch("statements.now", return_value=NOW.isoformat()):
                session = service.statements.create(
                    b"Fictional,statement\n", "Willow statement.csv", **CLIENT
                )
                draft = service.drafts.get(self.saved["id"])
                draft.update(
                    state="failed",
                    correction={"before": {"description": "Fictional entry"}},
                    ledger_fix=dict(state="queued", message="Preparing fix"),
                    claim=None,
                )
                service.drafts.put(draft)
                for index, identity in enumerate((draft["id"], session["id"])):
                    self.op(service, "queue-discard", index * 2, item_id=identity)
                    self.assertTrue(
                        self.op(service, "queue-discard", index * 2, item_id=identity)[
                            "replayed"
                        ]
                    )
                    self.op(service, "queue-restore", index * 2 + 1, item_id=identity)
                self.assertEqual(
                    service.statements.get(session["id"])["state"], "saved"
                )
                restored = service.drafts.get(draft["id"])
                self.assertEqual(restored["state"], "failed")
                self.assertEqual(restored["correction"], draft["correction"])
                self.assertNotIn("claim", restored)
                return self.runtime_files(service, draft["id"], session["id"])

        self.compare_write(run, plans=4)

    def queue_refusal(self, changes, message, code, *, action="queue-discard"):
        def run(settings):
            service = self.service(settings)
            draft = service.drafts.get(self.saved["id"])
            draft.update(changes)
            service.drafts.put(draft)
            return self.op(service, action, item_id=draft["id"])

        self.compare_write(run, refusals={message: code})

    def test_missing_queue_item(self):
        self.compare_write(
            lambda settings: self.op(
                self.service(settings), "queue-discard", item_id=OPERATION
            ),
            refusals={"This Queue item is no longer available": "missing_queue_item"},
        )

    def test_already_moved_queue_item(self):
        self.queue_refusal(
            {},
            "The item is not in the expected location",
            "queue_location_changed",
            action="queue-restore",
        )

    def test_completed_queue_item(self):
        self.queue_refusal(
            dict(state="added"),
            "Added entries leave the Queue; use the entry inspector",
            "completed_queue_item",
        )

    def test_claimed_queue_item(self):
        self.queue_refusal(
            dict(claim=dict(expires_at=(NOW + timedelta(minutes=1)).isoformat())),
            "Release the form or wait for the reading to finish",
            "active_queue_item",
        )

    def test_saving_queue_item(self):
        self.queue_refusal(
            dict(correction_save="in-progress"),
            "Save is in progress; check its result before discarding this item",
            "save_started",
        )

    def test_statement_apply_started(self):
        def run(settings):
            service = self.service(settings)
            session = service.statements.create(
                b"Fictional,statement\n", "Willow statement.csv", **CLIENT
            )
            session.update(state="applying", apply_started=True)
            service.statements.put(session)
            return self.op(service, "queue-discard", item_id=session["id"])

        self.compare_write(
            run,
            refusals={
                "The checked apply has started; wait for it to finish": "apply_started"
            },
        )

    def test_dirty_and_replay_mismatch_diverge_before_planning(self):
        def run(settings):
            service = self.service(settings)
            self.op(service, "queue-discard", item_id=self.saved["id"])
            with self.assertRaisesRegex(ValueError, "different action"):
                self.op(service, "queue-restore", item_id=self.saved["id"])
            (settings.ledger / "Bills").mkdir(exist_ok=True)
            (settings.ledger / "Bills/unfinished.txt").write_text(
                "Fictional pending evidence"
            )
            return self.op(service, "queue-restore", 1, item_id=self.saved["id"])

        self.compare_write(
            run,
            expect_clean=False,
            refusals={
                "Waiting for a clean ledger before changing retention": "LedgerBusy",
            },
        )

    def test_each_financial_operation_rolls_back_and_can_retry(self):
        target = self.seed()

        def run(settings):
            service = self.service(settings)
            actions = [
                ("delete", dict(entry_id=target["id"], version=entry_hash(target))),
                ("restore", dict(item_id=OPERATION)),
                ("delete", dict(entry_id=target["id"], version=entry_hash(target))),
                ("remove", dict(items=[f"{2:032x}"])),
            ]
            for index, (action, body) in enumerate(actions):
                before = files(settings.ledger)
                with patch.object(
                    Transaction,
                    "verified_commit",
                    side_effect=RuntimeError("after audit append"),
                ) as fault:
                    with self.assertRaisesRegex(RuntimeError, "after audit append"):
                        self.op(service, action, index, **body)
                    fault.assert_called_once()
                self.assertEqual(files(settings.ledger), before)
                self.op(service, action, index, **body)
            self.assertFalse(
                any(row["id"] == target["id"] for row in entries(load(settings.ledger)))
            )
            return dict(done=True)

        self.compare_write(run, plans=8)

    def test_queue_runtime_recovers_after_each_durable_commit(self):
        def run(settings):
            service = self.service(settings)
            for index, action in enumerate(("queue-discard", "queue-restore")):
                with patch.object(
                    service,
                    "runtime",
                    side_effect=RuntimeError("before Queue publication"),
                ):
                    with self.assertRaisesRegex(
                        RuntimeError, "before Queue publication"
                    ):
                        self.op(service, action, index, item_id=self.saved["id"])
                service = self.service(settings)
                service.recover(RetentionRecords(settings.ledger))
                result = self.op(service, action, index, item_id=self.saved["id"])
                self.assertTrue(result["replayed"])
                draft = service.drafts.get(self.saved["id"], include_discarded=True)
                self.assertEqual(
                    bool(draft.get("trashed_at")), action == "queue-discard"
                )
            return self.runtime_files(service, self.saved["id"])

        self.compare_write(run, plans=2)

    def test_invalid_limits(self):
        self.compare_write(
            lambda settings: self.op(self.service(settings), "settings", limits={}),
            plans=0,
            refusals={"Choose one of the offered time limits": "ValueError"},
        )

    def test_sweep_uses_current_deadlines_for_saved_work_and_trash(self):
        def run(settings):
            service = self.service(settings)
            saved = service.drafts.get(self.saved["id"])
            saved["updated_at"] = (NOW - timedelta(hours=24)).isoformat()
            service.drafts.put(saved)
            trashed = service.drafts.get(self.old_trash["id"], include_discarded=True)
            trashed["trashed_at"] = (NOW - timedelta(days=7)).isoformat()
            service.drafts.put(trashed)
            with patch(
                "retention_service.client_context",
                side_effect=partial(client_context, at=NOW),
            ):
                service.sweep(force=True)
            self.assertFalse(service.drafts.folder(self.old_trash["id"]).exists())
            self.assertEqual(
                [item["id"] for item in service.listing()["items"]], [self.saved["id"]]
            )
            return self.runtime_files(service, self.saved["id"])

        self.compare_write(run, plans=2)

    def test_changed_queue_dependency_refuses_before_writing(self):
        service = self.service(self.settings)
        before = files(self.ledger)
        planner = self.core.plan_write

        def change_draft(*args):
            result = planner(*args)
            draft = service.drafts.get(self.saved["id"])
            draft["text"] = "Fictional edit after planning"
            service.drafts.put(draft)
            return result

        with (
            patch.dict(os.environ, EXPENSES_CORE="1"),
            patch.object(self.core, "plan_write", side_effect=change_draft),
            patch.object(Transaction, "publish") as publish,
        ):
            with self.assertRaisesRegex(
                self.core.WriteConflict,
                "The ledger changed before the write could be applied.",
            ):
                self.op(service, "queue-discard", item_id=self.saved["id"])
            publish.assert_not_called()
        self.assertEqual(files(self.ledger), before)
        self.assertEqual(
            service.drafts.get(self.saved["id"])["text"],
            "Fictional edit after planning",
        )

    def test_planning_fallback_precedes_expired_claim_cleanup(self):
        service = self.service(self.settings)
        draft = service.drafts.get(self.saved["id"])
        draft["claim"] = dict(expires_at=NOW.isoformat())
        service.drafts.put(draft)
        before = files(self.ledger)

        def unavailable(*args):
            self.assertEqual(files(self.ledger), before)
            still_claimed = service.drafts.get(
                draft["id"], include_discarded=True, release_expired_claim=False
            )
            self.assertEqual(still_claimed["claim"], draft["claim"])
            raise RuntimeError("injected planner error")

        with (
            patch.dict(os.environ, EXPENSES_CORE="1"),
            patch.object(self.core, "plan_write", side_effect=unavailable) as planner,
            patch("write_commands.log.warning") as warning,
            patch("transactions._refresh", side_effect=lambda _, result: result),
        ):
            result = self.op(service, "queue-discard", item_id=draft["id"])
        planner.assert_called_once()
        warning.assert_called_once()
        self.assertEqual(result["item_id"], draft["id"])
        self.assertNotIn(
            "claim", service.drafts.get(draft["id"], include_discarded=True)
        )
        self.assertEqual(
            len(
                [r for r in records(self.ledger) if r.get("operation_id") == OPERATION]
            ),
            1,
        )
