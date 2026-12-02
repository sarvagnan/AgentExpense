"""W1 parity on the four fictional ledgers with real commits and file writes."""

import json
from datetime import datetime, timezone
from pathlib import Path
import shutil
from unittest.mock import patch

from write_parity import CLIENT, NOW, OPERATION, WriteParity, files

from add_entry import add_entry
from answers import answer_extensions
from confirmed_balances import BalanceRefusal
from corrections import apply, open_form, wire_entry
from drafts import Drafts
from ledger_lock import ledger_lock
from proposal_consent import proposal_hash
from receipts import choose, compare_entry, read
from replacements import entry_hash
from store import dump, empty_entry, load, posting
from support import rule
from transactions import Transaction
from worker import Worker

# The matrix opens the checked-in ledgers, including the selected one.
PERSONA_SENSITIVE = True

DAY = "2026-11-25"
CASH = "Assets:Cash:Parity Purse"
EXPENSE = "Expenses:Parity Supplies"
NEW = "Expenses:Parity Materials"
ID = "b1" * 8
YEAR = Path("data/expenses/2026.json")
SOURCE = f"Bills/{DAY}/Filed Slip.txt"
SHARED = f"Bills/{DAY}/Shared Slip.txt"


class AddEditCases:
    def setUp(self):
        super().setUp()
        fixture = (
            Path(__file__).resolve().parents[3] / "fixtures/ledgers" / self.persona
        )
        shutil.rmtree(self.ledger)
        shutil.copytree(
            fixture,
            self.ledger,
            ignore=shutil.ignore_patterns(
                ".git", ".jj", ".lock", "drafts", "expense_ledger.ledger"
            ),
        )
        (self.ledger / ".gitignore").write_text(
            "/drafts/\n/.lock\n/expense_ledger.ledger\n"
        )
        self.jj("git", "init", "--colocate", str(self.ledger), at=self.base)
        self.currency = json.loads((self.ledger / "ledger.json").read_text())[
            "defaultCurrency"
        ]
        docs = load(self.ledger)
        accounts = docs[self.ledger / "data/accounts.json"]
        accounts["accounts"].update(
            {
                CASH: dict(
                    kind="cash",
                    currency=self.currency,
                    label=None,
                    aliases=[],
                    statement=None,
                ),
                EXPENSE: dict(category=None),
            }
        )
        dump(self.ledger / "data/accounts.json", accounts)
        for name in (SOURCE, SHARED, f"Bills/{DAY}/Étoile-Slip.txt"):
            path = self.ledger / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("Fictional supporting receipt\n")
        first = self.entry(ID, evidence=[SOURCE, SHARED])
        second = self.entry("b2" * 8, evidence=[SHARED])
        rows = [*docs.get(self.ledger / YEAR, []), first, second]
        dump(self.ledger / YEAR, sorted(rows, key=lambda row: row["date"]))
        self.checkpoint("Fictional parity inputs")

    def compare_write(self, *args, **kwargs):
        # Keep deterministic allocations above the IDs already filed by the fixtures.
        return super().compare_write(*args, first_id=0xAE01, **kwargs)

    def entry(self, identity=None, **fields):
        return empty_entry(
            self.ledger,
            id=identity,
            date=DAY,
            description="Paper supplies",
            postings=[
                posting(EXPENSE, "10.00", self.currency),
                posting(CASH, "-10.00", self.currency),
            ],
            **fields,
        )

    def seeded(self, settings):
        return next(
            row
            for row in load(settings.ledger)[settings.ledger / YEAR]
            if row["id"] == ID
        )

    def draft_add(self, settings, *, hand=False, consent=True, invalid=None):
        drafts = Drafts(settings.ledger, clock=lambda: NOW)
        draft = drafts.create('Fictional supplies\n"filed"', **CLIENT)
        proposal = wire_entry(settings, self.entry())
        proposal["entry"]["description"] = "Étoile stationery"
        if not hand:
            proposal["entry"].pop("extensions", None)
            if (extensions := answer_extensions(settings.ledger)) is not None:
                proposal["entry"]["extensions"] = extensions
        if hand:
            proposal["entry"]["postings"][0]["account"] = NEW
            proposal["new-accounts"] = [NEW]
            draft["finished_by"] = dict(actor="user", reason="owner finished")
        proposal["attachment-names"] = ["Étoile Slip", "Étoile Slip"]
        if invalid == "evidence":
            proposal["entry"]["date"] = "2027-02-01"
        if invalid == "schema":
            proposal["entry"]["date"] = "yesterday"
        if invalid == "unbalanced":
            proposal["entry"]["postings"][0]["amount"] = "11.00"
        if hand and consent:
            draft["account_consent"] = dict(
                proposal_hash=proposal_hash(proposal),
                accounts=[NEW],
                method="hand-ticks",
            )
        folder = drafts.folder(draft["id"]) / "files"
        for name in ("a.txt", "b.txt"):
            (folder / name).write_text(f"Fictional upload {name}\n")
            draft["files"].append(dict(name=name, original_name=name, extension=".txt"))
        draft["questions"] = [
            dict(
                question='Which receipt?\n"first"',
                answer="Both",
                asked_at=NOW.isoformat(),
                answered_at=NOW.isoformat(),
            )
        ]
        draft.update(
            state="queued",
            proposal=proposal,
            saved_at=NOW.isoformat(),
            queued_at=NOW.isoformat(),
        )
        drafts.put(draft)
        return drafts, draft

    def add(self, settings, **kwargs):
        drafts, draft = self.draft_add(settings, **kwargs)
        Worker(settings, drafts).process(draft)
        return drafts.get(draft["id"])["result"]

    def direct_add(self, settings, **kwargs):
        drafts, draft = self.draft_add(settings, **kwargs)
        transaction = Transaction(settings, drafts, draft)
        with ledger_lock(settings.ledger) as fd:
            self.assertTrue(transaction.clean())
            return transaction.apply(draft["proposal"], fd)

    def correct(self, settings, mutate=None, *, repeat=False):
        before = self.seeded(settings)
        body = dict(
            version=entry_hash(before),
            proposal=wire_entry(settings, before),
            sources=before["evidence"],
            reason='From the signed slip\n"corrected"',
        )
        if mutate:
            mutate(body)
        result = apply(settings, ID, OPERATION, body)
        if repeat:
            replay = apply(settings, ID, OPERATION, body)
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["audit_id"], result["audit_id"])
        return result

    def receipt(
        self, settings, choice, *, amount="14.00", old_version=None, read_ready=False
    ):
        before = self.seeded(settings)
        root = settings.ledger
        drafts = Drafts(root, clock=lambda: NOW)
        draft = drafts.create("Read filed slip", **CLIENT)
        reading = dict(
            entry_id=ID,
            operation_id=OPERATION,
            sources=before["evidence"],
            answer=dict(
                read_ok=True,
                date=DAY,
                amount=amount,
                currency=self.currency,
                paying_account=CASH,
                payment_datetime=None,
                payee="Étoile stationery",
                references=["REF-X"],
                notes=["Receipt details"],
            ),
        )
        compare_entry(
            reading, before, load(root)[root / "data/accounts.json"]["accounts"]
        )
        draft.update(
            state="added",
            completed_at=NOW.isoformat(),
            receipt_reading=reading,
            result=dict(outcome="ready", entry_id=ID, sources=before["evidence"]),
        )
        drafts.put(draft)
        if read_ready:
            read(Worker(settings, drafts), draft)
            return drafts.get(draft["id"])["receipt_reading"]["result"]
        return choose(
            settings, drafts, draft, choice, old_version or reading["version"]
        )["receipt_reading"].get("result")

    def refusals(self, cases):
        original = files(self.ledger)
        for name, run, plans, message in cases:
            with self.subTest(case=name):
                try:
                    observed = self.compare_write(
                        run, plans=plans, refusals={"No changes yet": "no_change"}
                    )
                    self.assertIn(message, observed["refusal"][1])
                    self.assertEqual(observed["files"], original)
                    self.assertEqual(observed["messages"], [])
                finally:
                    for selected in ("0", "1"):
                        shutil.rmtree(
                            self.base / f"ledger-parity-{selected}", ignore_errors=True
                        )

    def test_agent_add_files_duplicate_names_and_preserves_same_day_order(self):
        observed = self.compare_write(self.add)
        result = observed["result"]
        self.assertEqual(
            result["sources"],
            [f"Bills/{DAY}/Étoile-Slip-2.txt", f"Bills/{DAY}/Étoile-Slip-3.txt"],
        )
        same_day = [
            row["id"]
            for row in json.loads(observed["files"][str(YEAR)])
            if row["date"] == DAY
        ]
        self.assertEqual(same_day[-3:], [ID, "b2" * 8, result["entry_id"]])
        self.assertIn("Added-by: dashboard agent", observed["messages"][0])

    def test_hand_add_saves_exact_account_consent(self):
        observed = self.compare_write(lambda settings: self.add(settings, hand=True))
        self.assertEqual(observed["result"]["new_accounts"], [NEW])
        self.assertIn("finished by hand: owner finished", observed["messages"][0])

    def test_add_refusals(self):
        (self.ledger / "Bills/2027-02-01").symlink_to(DAY, target_is_directory=True)
        self.checkpoint("Fictional symlink destination")
        self.refusals(
            [
                (
                    "missing consent",
                    lambda s: self.direct_add(s, hand=True, consent=False),
                    1,
                    "Approve the exact proposal",
                ),
                (
                    "unsafe evidence",
                    lambda s: self.direct_add(s, invalid="evidence"),
                    0,
                    "Evidence directory escapes Bills",
                ),
                (
                    "input schema",
                    lambda s: self.direct_add(s, invalid="schema"),
                    0,
                    "date",
                ),
                (
                    "posting balance",
                    lambda s: self.direct_add(s, invalid="unbalanced"),
                    0,
                    "balance exactly",
                ),
            ]
        )

    def test_add_dirty_wait_and_stale_prepared_consent(self):
        def dirty(settings):
            drafts, draft = self.draft_add(settings)
            worker = Worker(settings, drafts)
            marker = settings.ledger / "unrelated-fixture-edit.txt"
            marker.write_text("Uncommitted fictional work")
            try:
                with patch.object(
                    worker.stop_event,
                    "wait",
                    side_effect=lambda _: worker.stop_event.set(),
                ):
                    worker.process(draft)
                return dict(waiting=drafts.get(draft["id"])["waiting"])
            finally:
                marker.unlink()

        result = self.compare_write(dirty, plans=0)["result"]
        self.assertIn("Waiting for a clean ledger", result["waiting"])
        for selected in ("0", "1"):
            shutil.rmtree(self.base / f"ledger-parity-{selected}")

        def changed(settings):
            drafts, draft = self.draft_add(settings, hand=True)
            transaction = Transaction(settings, drafts, draft)
            transaction.prepared_add(draft["proposal"], person=True)
            draft["proposal"]["entry"]["description"] = "Changed after checking"
            drafts.put(draft)
            Worker(settings, drafts).process(draft)
            return dict(question=drafts.get(draft["id"])["questions"][-1]["question"])

        observed = self.compare_write(changed)
        self.assertIn("Approve the exact proposal", observed["result"]["question"])
        self.assertEqual(observed["files"], files(self.ledger))

    def test_confirmed_balance_refusals_keep_structured_details(self):
        path = self.ledger / YEAR
        docs = load(self.ledger)
        assertion = self.entry("b3" * 8)
        assertion.update(date="2026-11-26", description="Purse balance confirmed")
        assertion["postings"] = [
            posting(
                CASH,
                "0.00",
                self.currency,
                assertion=dict(amount="-20.00", commodity=self.currency),
            )
        ]
        dump(path, sorted([*docs[path], assertion], key=lambda row: row["date"]))
        self.checkpoint("Fictional confirmed balance")

        def refusal(run, settings):
            try:
                return run(settings)
            except BalanceRefusal as error:
                error.details = error.refusal
                raise

        def staged(settings):
            with ledger_lock(settings.ledger):
                return add_entry(self.entry(), root=settings.ledger)

        def edit(settings):
            def change(body):
                for posting, amount in zip(
                    body["proposal"]["entry"]["postings"], ("14.00", "-14.00")
                ):
                    posting["amount"] = amount

            return self.correct(settings, change)

        self.refusals(
            [
                (
                    "edit balance",
                    lambda s: refusal(edit, s),
                    0,
                    "locked by a confirmed balance",
                ),
                (
                    "receipt balance",
                    lambda s: refusal(lambda ledger: self.receipt(ledger, "use"), s),
                    0,
                    "locked by a confirmed balance",
                ),
                (
                    "staged balance",
                    lambda s: refusal(staged, s),
                    1,
                    "confirmed balance",
                ),
                (
                    "saved balance",
                    lambda s: refusal(self.direct_add, s),
                    0,
                    "confirmed balance",
                ),
            ]
        )

    def test_add_preserves_python_paid_bill_effects_and_audit_order(self):
        root = self.ledger
        path = root / "data/forecast.json"
        docs = load(root)
        recurring = rule(
            "b4" * 8,
            DAY,
            "Étoile stationery",
            self.entry()["postings"],
            amount="varies",
            bill=dict(
                amount="10.00",
                received=DAY,
                occurrence=DAY,
                evidence=[SOURCE],
                **{"pay-by": None},
            ),
        )
        dump(path, [*docs[path], recurring])
        self.checkpoint("Fictional unpaid rule bill")
        observed = self.compare_write(self.add)
        self.assertEqual(observed["result"]["rule"]["id"], recurring["id"])
        rows = [
            json.loads(line)
            for data in observed["audit"].values()
            for line in data.splitlines()
        ]
        self.assertEqual(rows[-2]["outcome"], "added")
        self.assertEqual(rows[-1]["rule_action"], "bill-paid")
        self.assertEqual(rows[-1]["files"], rows[-2]["files"])

    def test_add_fault_after_evidence_and_audit_rolls_back(self):
        def run(settings):
            with patch.object(
                Transaction,
                "verified_commit",
                side_effect=RuntimeError("injected checked commit failure"),
            ):
                return self.add(settings, hand=True)

        self.refusals(
            [("Add checked commit", run, 1, "injected checked commit failure")]
        )

    def test_staged_cli_add_preserves_same_day_order_and_no_commit(self):
        def run(settings):
            with ledger_lock(settings.ledger):
                return dict(entry_id=add_entry(self.entry(), root=settings.ledger))

        observed = self.compare_write(run, expect_clean=False)
        self.assertEqual(observed["messages"], [])
        same_day = [
            row["id"]
            for row in json.loads(observed["files"][str(YEAR)])
            if row["date"] == DAY
        ]
        self.assertEqual(same_day[-3:], [ID, "b2" * 8, observed["result"]["entry_id"]])

    def test_stage_add_refusals_and_atomic_replace_fault(self):
        def add(settings, **fields):
            with ledger_lock(settings.ledger):
                return add_entry({**self.entry(), **fields}, root=settings.ledger)

        def undeclared(settings):
            value = self.entry()["postings"]
            value[0]["account"] = NEW
            return add(settings, postings=value)

        def unbalanced(settings):
            value = self.entry()["postings"]
            value[0]["amount"] = "11.00"
            return add(settings, postings=value)

        def fault(settings):
            with patch.object(
                Path,
                "replace",
                side_effect=RuntimeError("injected staged replacement fault"),
            ):
                return add(settings)

        self.refusals(
            [
                ("id", lambda s: add(s, id=ID), 0, "Supply one format 2 entry"),
                ("shape", lambda s: add(s, schedule={}), 0, "actual entries"),
                ("missing date", lambda s: add(s, date=None), 0, "Entry needs a date"),
                (
                    "invalid date",
                    lambda s: add(s, date="never"),
                    1,
                    "String should match pattern",
                ),
                ("undeclared", undeclared, 1, "Undeclared account"),
                (
                    "missing evidence",
                    lambda s: add(s, evidence=["Bills/missing.txt"]),
                    1,
                    "Missing or invalid evidence path",
                ),
                ("strict", unbalanced, 1, "balance exactly"),
                ("atomic replace", fault, 1, "injected staged replacement fault"),
            ]
        )

    def test_edit_cross_year_moves_exclusive_evidence_keeps_shared_and_replays(self):
        def change(body):
            body["proposal"]["entry"]["description"] = "Étoile — corrected"
            body["proposal"]["entry"]["date"] = "2027-01-02"

        observed = self.compare_write(lambda s: self.correct(s, change, repeat=True))
        self.assertEqual(
            observed["result"]["sources"], ["Bills/2027-01-02/Filed Slip.txt", SHARED]
        )
        self.assertNotIn(SOURCE, observed["files"])
        self.assertIn(SHARED, observed["files"])

    def test_edit_consent_stale_invalid_sources_and_no_change(self):
        def new_account(body):
            body["proposal"]["entry"]["postings"][0]["account"] = NEW
            body["proposal"]["new-accounts"] = [NEW]

        def invalid_sources(body):
            body["sources"] = ["Bills/unknown.txt"]

        self.refusals(
            [
                (
                    "entry ID",
                    lambda s: apply(s, "invalid", OPERATION, {}),
                    0,
                    "Invalid correction identity",
                ),
                (
                    "entry version",
                    lambda s: self.correct(s, lambda b: b.update(version="outdated")),
                    0,
                    "entry changed",
                ),
                (
                    "sources",
                    lambda s: self.correct(s, invalid_sources),
                    0,
                    "Choose sources",
                ),
                (
                    "account consent",
                    lambda s: self.correct(s, new_account),
                    1,
                    "Tick every new account",
                ),
                ("no change", self.correct, 1, "No changes yet"),
            ]
        )

    def test_edit_review_pin_and_statement_restrict_financial_changes(self):
        def review_pin(settings):
            return self.correct(
                settings,
                lambda body: body.update(
                    review_issue_id="c1" * 16, review_suggestion_id="c2" * 16
                ),
            )

        def statement(settings):
            def change(body):
                for posting, amount in zip(
                    body["proposal"]["entry"]["postings"], ("14.00", "-14.00")
                ):
                    posting["amount"] = amount

            with patch("replacements.statement_locked", return_value=True):
                return self.correct(settings, change)

        def receipt_statement(settings):
            with patch("replacements.statement_locked", return_value=True):
                return self.receipt(settings, "use")

        self.refusals(
            [
                ("review pin", review_pin, 0, "Suggestion is out of date"),
                ("statement fields", statement, 0, "belongs to a filed statement"),
                (
                    "receipt statement fields",
                    receipt_statement,
                    0,
                    "belongs to a filed statement",
                ),
            ]
        )

    def test_edit_upload_and_replay_pin(self):
        def edit(settings):
            drafts = Drafts(settings.ledger, clock=lambda: NOW)
            opened = open_form(settings, drafts, ID)
            (drafts.folder(opened["id"]) / "files" / "upload.txt").write_text(
                "Fictional correction receipt"
            )
            opened["files"] = [
                dict(name="upload.txt", original_name="upload.txt", extension=".txt")
            ]
            drafts.put(opened)
            proposal = opened["hand_form"]
            proposal["attachment-names"] = ["Edited slip"]
            body = dict(
                version=opened["correction"]["version"],
                draft_id=opened["id"],
                proposal=proposal,
            )
            saved = apply(settings, ID, OPERATION, body, drafts=drafts)
            with self.assertRaisesRegex(
                ValueError, "earlier correction may already be saved"
            ):
                apply(
                    settings,
                    ID,
                    OPERATION,
                    {**body, "reason": "Different request"},
                    drafts=drafts,
                )
            return saved

        observed = self.compare_write(edit)
        self.assertIn(f"Bills/{DAY}/Edited-slip.txt", observed["files"])
        same_day = [
            row["id"]
            for row in json.loads(observed["files"][str(YEAR)])
            if row["date"] == DAY
        ]
        self.assertEqual(same_day[-2:], [ID, "b2" * 8])

    def test_edit_fault_rolls_back_moved_evidence_and_audit(self):
        def run(settings):
            with patch.object(
                Transaction,
                "verified_commit",
                side_effect=RuntimeError("injected correction commit failure"),
            ):
                return self.correct(
                    settings, lambda b: b["proposal"]["entry"].update(date="2027-01-02")
                )

        self.refusals(
            [("Edit checked commit", run, 1, "injected correction commit failure")]
        )

    def test_receipt_ready_agrees_and_preserves_amount(self):
        observed = self.compare_write(
            lambda s: self.receipt(s, "agree", amount="10.00", read_ready=True)
        )
        self.assertIn("receipt details for", observed["messages"][0])
        self.assertEqual(observed["result"]["changed"], ["notes", "references"])

    def test_receipt_choice_use(self):
        observed = self.compare_write(lambda s: self.receipt(s, "use"))
        self.assertIn("postings", observed["result"]["changed"])

    def test_receipt_choice_keep(self):
        observed = self.compare_write(lambda s: self.receipt(s, "keep"))
        self.assertNotIn("postings", observed["result"]["changed"])

    def test_receipt_split_amount_requires_edit(self):
        path = self.ledger / YEAR
        rows = load(self.ledger)[path]
        first = next(row for row in rows if row["id"] == ID)
        first["postings"][0]["amount"] = "5.00"
        first["postings"].insert(1, posting(EXPENSE, "5.00", self.currency))
        dump(path, rows)
        self.checkpoint("Fictional split expense")
        self.refusals(
            [
                (
                    "split receipt",
                    lambda s: self.receipt(s, "use"),
                    0,
                    "changes a split payment",
                )
            ]
        )

    def test_receipt_version_choice_and_fault(self):
        self.assertIsNone(
            self.compare_write(
                lambda s: self.receipt(s, "use", old_version="outdated"), plans=0
            )["result"]
        )
        for selected in ("0", "1"):
            shutil.rmtree(self.base / f"ledger-parity-{selected}")

        def fault(settings):
            with patch.object(
                Transaction,
                "verified_commit",
                side_effect=RuntimeError("injected receipt commit failure"),
            ):
                return self.receipt(settings, "use")

        self.refusals(
            [
                (
                    "unknown choice",
                    lambda s: self.receipt(s, "ignore"),
                    0,
                    "Choose Use the receipt",
                ),
                (
                    "disagreement without choice",
                    lambda s: self.receipt(s, "agree"),
                    0,
                    "disagreement needs a choice",
                ),
                ("receipt checked commit", fault, 1, "injected receipt commit failure"),
            ]
        )


class AshaWrites(AddEditCases, WriteParity):
    def test_stage_add_refuses_store_or_extension_changes_after_read(self):
        from store_models import built_in_extension

        for drift in ("year", "definition"):
            with self.subTest(drift=drift):

                def run(settings):
                    root = settings.ledger
                    year = root / YEAR
                    definition = self.base / "fuel.json"
                    definition.write_bytes(built_in_extension("fuel").read_bytes())
                    candidate = self.entry()
                    saved = {}

                    def edited(root):
                        documents = load(root)
                        if drift == "year":
                            rows = load(root)[year]
                            rows[-1]["notes"].append("Fictional unrelated edit")
                            dump(year, rows)
                            saved["bytes"] = year.read_bytes()
                        else:
                            definition.write_text(definition.read_text() + "\n")
                        return documents

                    before = year.read_bytes()
                    with (
                        patch("store_models.BUILT_IN_EXTENSIONS", definition.parent),
                        patch("add_entry.load", side_effect=edited),
                        ledger_lock(root),
                        self.assertRaisesRegex(ValueError, "changed before the write"),
                    ):
                        add_entry(candidate, root=root)
                    self.assertEqual(year.read_bytes(), saved.get("bytes", before))

                self.compare_write(run, expect_clean=drift == "definition")
                for path in self.base.glob("ledger-parity-*"):
                    shutil.rmtree(path)

    def test_paid_bill_rolls_back_both_audit_years(self):
        from audit import append

        root = self.ledger
        path = root / "data/forecast.json"
        recurring = rule(
            "b4" * 8,
            DAY,
            "Étoile stationery",
            self.entry()["postings"],
            amount="varies",
            bill=dict(
                amount="10.00",
                received=DAY,
                occurrence=DAY,
                evidence=[SOURCE],
                **{"pay-by": None},
            ),
        )
        dump(path, [*load(root)[path], recurring])
        self.checkpoint("Fictional unpaid rule bill")
        years = [
            datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc).isoformat(),
            datetime(2027, 1, 1, tzinfo=timezone.utc).isoformat(),
        ]

        def run(settings):
            before = files(settings.ledger)
            appended = []

            def fail_after_second(root, row, **kwargs):
                append(root, row, **kwargs)
                appended.append(row["time"])
                if len(appended) == 2:
                    raise RuntimeError("injected after bill-paid append")

            with (
                patch("audit.stamp", side_effect=years),
                patch("audit.append", side_effect=fail_after_second),
                self.assertRaisesRegex(RuntimeError, "after bill-paid append"),
            ):
                self.direct_add(settings)
            self.assertEqual(appended, years)
            self.assertEqual(files(settings.ledger), before)

        self.compare_write(run)

    persona = "asha"

    def test_native_upload_pin_refuses_changed_prepared_input_before_publish(self):
        from agentexpense_core import WriteConflict

        drafts, draft = self.draft_add(self.settings, hand=True)
        upload = drafts.folder(draft["id"]) / "files/a.txt"
        plan_write = self.core.plan_write
        original = files(self.ledger)

        def change_upload(*args):
            plan = plan_write(*args)
            upload.write_text("A different fictional upload")
            return plan

        with (
            patch.dict("os.environ", EXPENSES_CORE="1"),
            patch.object(self.core, "plan_write", side_effect=change_upload),
            patch.object(Transaction, "publish_add") as publish,
        ):
            with self.assertRaises(WriteConflict):
                Worker(self.settings, drafts).process(draft)
            publish.assert_not_called()
        self.assertEqual(files(self.ledger), original)

    def test_planner_failure_falls_back_before_publication(self):
        with (
            patch.dict("os.environ", EXPENSES_CORE="1"),
            patch.object(
                self.core,
                "plan_write",
                side_effect=RuntimeError("injected unavailable planner"),
            ),
            self.assertLogs("write_commands", "WARNING"),
        ):
            result = self.add(self.settings, hand=True)
        self.assertEqual(result["new_accounts"], [NEW])


class EmptyWrites(AddEditCases, WriteParity):
    persona = "empty"


class JordanWrites(AddEditCases, WriteParity):
    persona = "jordan"


class SamWrites(AddEditCases, WriteParity):
    persona = "sam"
