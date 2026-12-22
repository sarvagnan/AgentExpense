"""What adding, editing and receipt answers save on a SQLite ledger, and what they refuse."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import threading
from unittest.mock import patch

from write_case import CLIENT, FIRST_ID, NOW, OPERATION, WriteCase, documents

from add_entry import add_entry
from answers import answer_extensions
from confirmed_balances import BalanceRefusal
from corrections import apply, open_form, wire_entry
from drafts import Drafts
import hand_commit
from ledger_writer import LedgerWriter
from proposal_consent import proposal_hash
from receipts import choose, compare_entry, read
from replacements import entry_hash
from store import dump, empty_entry, load, posting
from support import hand_edit, rule
from transactions import Transaction
from worker import Worker

PERSONA_SENSITIVE = True

DAY = "2026-11-25"
CASH = "Assets:Cash:Harbour Purse"
EXPENSE = "Expenses:Harbour Supplies"
NEW = "Expenses:Harbour Materials"
ID = "b1" * 8
YEAR = Path("data/expenses/2026.json")
SOURCE = f"Bills/{DAY}/Filed Slip.txt"
SHARED = f"Bills/{DAY}/Shared Slip.txt"


class AddEditWrites(WriteCase):
    def setUp(self):
        super().setUp()
        self.use_persona()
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
            for row in documents(settings.ledger)[settings.ledger / YEAR]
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

    def worker(self, settings, drafts):
        """The app's worker for the copied ledger."""
        worker = Worker(settings, drafts)
        worker.active_sqlite = True
        worker.sqlite_ready = threading.Event()
        return worker

    def audit(self, observed):
        return [
            json.loads(line)
            for path in sorted(observed["audit"])
            for line in observed["audit"][path].splitlines()
        ]

    def amounts(self, observed):
        """The seeded entry's saved amounts."""
        rows = json.loads(observed["files"][str(YEAR)])
        entry = next(row for row in rows if row["id"] == ID)
        return [leg["amount"] for leg in entry["postings"]]

    def same_day(self, observed):
        rows = json.loads(observed["files"][str(YEAR)])
        return [row["id"] for row in rows if row["date"] == DAY]

    def add(self, settings, **kwargs):
        drafts, draft = self.draft_add(settings, **kwargs)
        self.worker(settings, drafts).process(draft)
        return drafts.get(draft["id"])["result"]

    def direct_add(self, settings, **kwargs):
        drafts, draft = self.draft_add(settings, **kwargs)
        with LedgerWriter(settings.ledger).session() as session:
            return Transaction(settings, drafts, draft).apply(
                draft["proposal"], session.fd, session=session
            )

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
                payment_references=["REF-X"],
                merchant_order_ids=None,
                notes=["Receipt details"],
            ),
        )
        accounts = documents(root)[root / "data/accounts.json"]["accounts"]
        compare_entry(reading, before, accounts)
        draft.update(
            state="added",
            completed_at=NOW.isoformat(),
            receipt_reading=reading,
            result=dict(outcome="ready", entry_id=ID, sources=before["evidence"]),
        )
        drafts.put(draft)
        if read_ready:
            read(self.worker(settings, drafts), draft)
            return drafts.get(draft["id"])["receipt_reading"]["result"]
        return choose(
            settings, drafts, draft, choice, old_version or reading["version"]
        )["receipt_reading"].get("result")

    def refusals(self, cases):
        original = self.files()
        for name, run, message in cases:
            with self.subTest(case=name):
                observed = self.write(run, refusals=True)
                self.assertEqual(observed["refusal"][1], message)
                self.assertEqual(observed["files"], original)
                self.assertEqual(observed["messages"], [])

    def test_agent_add_files_duplicate_names_and_preserves_same_day_order(self):
        observed = self.write(self.add)
        result = observed["result"]
        self.assertEqual(
            result["sources"],
            [f"Bills/{DAY}/Étoile-Slip-2.txt", f"Bills/{DAY}/Étoile-Slip-3.txt"],
        )
        same_day = self.same_day(observed)
        self.assertEqual(same_day[-3:], [ID, "b2" * 8, result["entry_id"]])
        self.assertEqual(
            observed["messages"],
            [
                "Add Étoile stationery via dashboard\n\n"
                'Typed: "Fictional supplies\\n\\"filed\\""\n'
                "Saved: 2026-11-25 12:00 +00:00 Etc/UTC\n"
                f"Total: 10.00 {self.currency}, {CASH}\n"
                f"Evidence: {', '.join(result['sources'])}\n"
                'Asked: "Which receipt?\\n\\"first\\"" Answered: "Both"\n'
                "Agent doubts: none\n"
                "New accounts: none\n"
                f"Draft: {FIRST_ID:032x}\n"
                "Added-by: dashboard agent "
                f"({self.settings.model}, {self.settings.effort})"
            ],
        )

    def test_hand_add_saves_exact_account_consent(self):
        observed = self.write(lambda settings: self.add(settings, hand=True))
        self.assertEqual(observed["result"]["new_accounts"], [NEW])
        self.assertIn(f"\nNew accounts: {NEW}\n", observed["messages"][0])
        self.assertTrue(
            observed["messages"][0].endswith(
                "\nAdded-by: user (finished by hand: owner finished)"
            )
        )
        accounts = json.loads(observed["files"]["data/accounts.json"])["accounts"]
        self.assertIn(NEW, accounts)
        consent = self.audit(observed)[-1]["account_consent"]
        self.assertEqual(consent["accounts"], [NEW])
        self.assertEqual(consent["method"], "hand-ticks")

    def test_add_refusals(self):
        (self.ledger / "Bills/2027-02-01").symlink_to(DAY, target_is_directory=True)
        self.refusals(
            [
                (
                    "missing consent",
                    lambda s: self.direct_add(s, hand=True, consent=False),
                    "Approve the exact proposal before creating these accounts",
                ),
                (
                    "unsafe evidence",
                    lambda s: self.direct_add(s, invalid="evidence"),
                    "Evidence directory escapes Bills",
                ),
                (
                    "input schema",
                    lambda s: self.direct_add(s, invalid="schema"),
                    "Please check entry.date: Choose a real calendar date.",
                ),
                (
                    "posting balance",
                    lambda s: self.direct_add(s, invalid="unbalanced"),
                    f"the postings do not balance exactly in {self.currency}",
                ),
            ]
        )

    def test_add_refuses_a_proposal_changed_after_consent(self):
        def changed(settings):
            drafts, draft = self.draft_add(settings, hand=True)
            transaction = Transaction(settings, drafts, draft)
            transaction.prepared_add(draft["proposal"], person=True)
            draft["proposal"]["entry"]["description"] = "Changed after checking"
            drafts.put(draft)
            self.worker(settings, drafts).process(draft)
            draft = drafts.get(draft["id"])
            return dict(state=draft["state"], question=draft["questions"][-1])

        observed = self.write(changed)
        self.assertEqual(observed["result"]["state"], "question")
        self.assertEqual(
            observed["result"]["question"]["question"],
            "Approve the exact proposal before creating these accounts",
        )
        self.assertEqual(observed["files"], self.files())
        self.assertEqual(observed["messages"], [])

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

        original = self.files()

        def details(run):
            def refused(settings):
                with self.assertRaises(BalanceRefusal) as caught:
                    run(settings)
                return str(caught.exception), caught.exception.refusal

            observed = self.write(refused)
            self.assertEqual(observed["files"], original)
            self.assertEqual(observed["messages"], [])
            return observed["result"]

        def edit(settings):
            def change(body):
                for leg, amount in zip(
                    body["proposal"]["entry"]["postings"],
                    ("14.00", "-14.00"),
                    strict=True,
                ):
                    leg["amount"] = amount

            return self.correct(settings, change)

        balance = dict(
            kind="confirmed_balance",
            account=CASH,
            account_label="Harbour Purse",
            date="2026-11-26",
            entry_id="b3" * 8,
            source=dict(kind="balance", label="Harbour Purse", date="2026-11-26"),
            commodity=self.currency,
            asserted="-20.00",
        )
        locked = (
            "Amount and paying account are locked by a confirmed balance; "
            "reopen the correction form."
        )
        for name, run in (
            ("edit", edit),
            ("receipt", lambda settings: self.receipt(settings, "use")),
        ):
            with self.subTest(case=name):
                self.assertEqual(
                    details(run),
                    (
                        locked,
                        dict(
                            balance,
                            calculated="-24.00",
                            difference="-4.00",
                            possible_duplicates=[],
                            detail=locked,
                            restriction="locked_posting",
                        ),
                    ),
                )
        duplicate = dict(
            date=DAY,
            description="Paper supplies",
            amount="-10.00",
            commodity=self.currency,
        )
        self.assertEqual(
            details(self.direct_add),
            (
                "Not saved: a confirmed balance would change",
                dict(
                    balance,
                    calculated="-30.00",
                    difference="-10.00",
                    possible_duplicates=[
                        dict(duplicate, entry_id=identity)
                        for identity in (ID, "b2" * 8)
                    ],
                    detail=f"Balance assertion failed in {CASH} on 2026-11-26 "
                    f"({'b3' * 8}): asserted -20.00 {self.currency}, "
                    f"calculated -30.00 {self.currency}",
                    other_problems=[],
                ),
            ),
        )

    def test_add_pays_the_saved_bill_and_audits_it_after_the_addition(self):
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
        observed = self.write(self.add)
        self.assertEqual(observed["result"]["rule"]["id"], recurring["id"])
        rows = self.audit(observed)
        self.assertEqual(rows[-2]["outcome"], "added")
        self.assertEqual(rows[-1]["rule_action"], "bill-paid")
        self.assertEqual(rows[-1]["entry_id"], observed["result"]["entry_id"])
        self.assertIn(SOURCE, observed["result"]["sources"])
        self.assertEqual(rows[-1]["files"], rows[-2]["files"])

    def test_add_entry_command_in_a_hand_edit_keeps_same_day_order(self):
        def run(settings):
            hand_edit(
                settings.ledger,
                lambda tree: identities.append(add_entry(self.entry(), root=tree)),
            )

        identities = []
        observed = self.write(run)
        self.assertEqual(len(observed["messages"]), 1)
        self.assertEqual(self.same_day(observed)[-3:], [ID, "b2" * 8, *identities])

    def test_add_entry_command_refusals_leave_the_hand_edit_unchanged(self):
        root = self.settings.ledger
        with redirect_stdout(io.StringIO()):
            hand_commit.main(["edit", "--root", str(root)])
        tree = hand_commit.find(root)
        original = hand_commit.digests(tree)
        undeclared, unbalanced = self.entry(), self.entry()
        undeclared["postings"][0]["account"] = NEW
        unbalanced["postings"][0]["amount"] = "11.00"
        for name, entry, message in (
            ("id", self.entry(ID), "Supply one format 2 entry"),
            ("shape", {**self.entry(), "schedule": {}}, "actual entries"),
            ("missing date", {**self.entry(), "date": None}, "Entry needs a date"),
            (
                "invalid date",
                {**self.entry(), "date": "never"},
                "String should match pattern",
            ),
            ("undeclared", undeclared, f"Undeclared account: {NEW}"),
            (
                "missing evidence",
                self.entry(evidence=["Bills/missing.txt"]),
                "Missing or invalid evidence path: Bills/missing.txt",
            ),
            ("strict", unbalanced, "balance exactly"),
        ):
            with self.subTest(case=name):
                with self.assertRaises(ValueError) as refused:
                    add_entry(entry, root=tree)
                self.assertIn(message, str(refused.exception))
                self.assertEqual(hand_commit.digests(tree), original)
        with (
            self.subTest(case="failed file write"),
            patch.object(Path, "replace", side_effect=RuntimeError("injected fault")),
            self.assertRaisesRegex(RuntimeError, "injected fault"),
        ):
            add_entry(self.entry(), root=tree)
        self.assertEqual(hand_commit.digests(tree), original)

    def test_edit_cross_year_moves_exclusive_evidence_keeps_shared_and_replays(self):
        def change(body):
            body["proposal"]["entry"]["description"] = "Étoile — corrected"
            body["proposal"]["entry"]["date"] = "2027-01-02"

        observed = self.write(lambda s: self.correct(s, change, repeat=True))
        self.assertEqual(
            observed["result"]["sources"], ["Bills/2027-01-02/Filed Slip.txt", SHARED]
        )
        self.assertNotIn(SOURCE, observed["files"])
        self.assertIn("Bills/2027-01-02/Filed Slip.txt", observed["files"])
        self.assertIn(SHARED, observed["files"])
        self.assertEqual(len(observed["messages"]), 1)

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
                    "Invalid correction identity",
                ),
                (
                    "entry version",
                    lambda s: self.correct(s, lambda b: b.update(version="outdated")),
                    "This entry changed since the form opened. Reopen it and check the saved entry.",
                ),
                (
                    "sources",
                    lambda s: self.correct(s, invalid_sources),
                    "Choose sources already attached to this entry, or upload more attachments",
                ),
                (
                    "account consent",
                    lambda s: self.correct(s, new_account),
                    "Tick every new account before correcting",
                ),
                ("no change", self.correct, "No changes yet"),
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
                for leg, amount in zip(
                    body["proposal"]["entry"]["postings"],
                    ("14.00", "-14.00"),
                    strict=True,
                ):
                    leg["amount"] = amount

            with patch("replacements.statement_locked", return_value=True):
                return self.correct(settings, change)

        def receipt_statement(settings):
            with patch("replacements.statement_locked", return_value=True):
                return self.receipt(settings, "use")

        locked = (
            "This entry belongs to a filed statement. Amounts, currencies, costs, "
            "posting count and paying accounts are locked."
        )
        self.refusals(
            [
                ("review pin", review_pin, "Suggestion is out of date"),
                ("statement fields", statement, locked),
                (
                    "receipt statement fields",
                    receipt_statement,
                    locked,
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

        observed = self.write(edit)
        self.assertIn(f"Bills/{DAY}/Edited-slip.txt", observed["files"])
        same_day = self.same_day(observed)
        self.assertEqual(same_day[-2:], [ID, "b2" * 8])

    def test_edit_fault_keeps_moved_evidence_and_saves_nothing(self):
        def run(settings):
            try:
                with self.failing_save(RuntimeError("injected correction failure")):
                    self.correct(
                        settings,
                        lambda b: b["proposal"]["entry"].update(date="2027-01-02"),
                    )
            finally:
                self.assertTrue((settings.ledger / SOURCE).is_file())
                self.assertFalse((settings.ledger / "Bills/2027-01-02").exists())

        self.refusals([("failed edit", run, "injected correction failure")])

    def test_receipt_ready_agrees_and_preserves_amount(self):
        observed = self.write(
            lambda s: self.receipt(s, "agree", amount="10.00", read_ready=True)
        )
        self.assertIn(f"(receipt details for {ID})", observed["messages"][0])
        self.assertEqual(observed["result"]["changed"], ["notes", "references"])
        self.assertEqual(self.amounts(observed), ["10.00", "-10.00"])

    def test_receipt_choice_use(self):
        observed = self.write(lambda s: self.receipt(s, "use"))
        self.assertEqual(
            observed["result"]["changed"], ["notes", "postings", "references"]
        )
        self.assertEqual(self.amounts(observed), ["14.00", "-14.00"])

    def test_receipt_choice_keep(self):
        observed = self.write(lambda s: self.receipt(s, "keep"))
        self.assertEqual(observed["result"]["changed"], ["notes", "references"])
        self.assertEqual(self.amounts(observed), ["10.00", "-10.00"])

    def test_receipt_split_amount_requires_edit(self):
        path = self.ledger / YEAR
        rows = load(self.ledger)[path]
        first = next(row for row in rows if row["id"] == ID)
        first["postings"][0]["amount"] = "5.00"
        first["postings"].insert(1, posting(EXPENSE, "5.00", self.currency))
        dump(path, rows)
        self.refusals(
            [
                (
                    "split receipt",
                    lambda s: self.receipt(s, "use"),
                    "The receipt changes a split payment or currency conversion. "
                    "Use Edit entry to allocate it, or Keep the entry.",
                )
            ]
        )

    def test_receipt_version_choice_and_fault(self):
        observed = self.write(lambda s: self.receipt(s, "use", old_version="outdated"))
        self.assertIsNone(observed["result"])
        self.assertEqual(observed["files"], self.files())

        def fault(settings):
            with self.failing_save(RuntimeError("injected receipt failure")):
                return self.receipt(settings, "use")

        self.refusals(
            [
                (
                    "unknown choice",
                    lambda s: self.receipt(s, "ignore"),
                    "Choose Use the receipt or Keep the entry",
                ),
                (
                    "disagreement without choice",
                    lambda s: self.receipt(s, "agree"),
                    "A receipt disagreement needs a choice",
                ),
                ("failed save", fault, "injected receipt failure"),
            ]
        )
