"""W2 format 2 writes on all four fictional personas."""

from pathlib import Path
import json
import shutil
from unittest.mock import patch

from corrections import apply, wire_entry
from drafts import Drafts
from ledger_lock import ledger_lock
from replacements import entry_hash
from rules_service import (
    AmountCheck,
    queue_bill,
    queue_usual,
    snapshot,
    statement_effects,
)
from store import dump, empty_entry, load, posting
from support import operate, rule
from transactions import Transaction, clean
from worker import Worker
from write_parity import CLIENT, NOW, OPERATION, WriteParity

PERSONA_SENSITIVE = True
RULE = "b3" * 8
OLD = "b4" * 8
CASH = "Assets:Cash:Willow Purse"
EXPENSE = "Expenses:Willow Energy"
FORECAST = Path("data/forecast.json")
YEAR = Path("data/expenses/2026.json")
DUE = "2026-11-30"
SOURCE = "Bills/2026-11-23/Willow.txt"


class RuleCases:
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
        docs = load(self.ledger)
        self.currency = json.loads((self.ledger / "ledger.json").read_text())[
            "defaultCurrency"
        ]
        account_file = self.ledger / "data/accounts.json"
        docs[account_file]["accounts"].update(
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
        dump(account_file, docs[account_file])
        (self.ledger / SOURCE).parent.mkdir(parents=True, exist_ok=True)
        (self.ledger / SOURCE).write_text("Fictional energy bill\n")
        self.checkpoint("Fictional rule test accounts and evidence")

    def compare_write(self, run, *, effects=None, **kwargs):
        try:
            with (
                patch("drafts.now", return_value=NOW.isoformat()),
                patch.object(
                    self.core, "rule_effect", wraps=self.core.rule_effect
                ) as planner,
            ):
                observed = super().compare_write(run, first_id=0xBE01, **kwargs)
            if effects is not None:
                self.assertEqual(
                    [next(iter(call.args[0])) for call in planner.call_args_list],
                    effects,
                )
            return observed
        finally:
            for selected in ("0", "1"):
                shutil.rmtree(
                    self.base / f"ledger-parity-{selected}", ignore_errors=True
                )

    def postings(self, amount):
        return [
            posting(EXPENSE, amount, self.currency),
            posting(CASH, "-" + amount, self.currency),
        ]

    def entry(self, identity, day, amount, **fields):
        return empty_entry(
            self.ledger,
            id=identity,
            date=day,
            description="Willow Energy",
            postings=self.postings(amount),
            **fields,
        )

    def bill(self, amount="12.00", evidence=()):
        return {
            "amount": amount,
            "received": "2026-11-23",
            "pay-by": DUE,
            "occurrence": DUE,
            "evidence": list(evidence),
        }

    def seed(self, *, varying=False, bill=None, date=DUE, actual=None, exists=True):
        docs = load(self.ledger)
        if exists:
            current = rule(
                RULE,
                date,
                "Willow Energy",
                self.postings("10.00"),
                amount="varies" if varying else "fixed",
                bill=bill,
            )
            dump(self.ledger / FORECAST, [*docs[self.ledger / FORECAST], current])
        if actual is not None:
            rows = [*docs.get(self.ledger / YEAR, []), *actual]
            dump(self.ledger / YEAR, sorted(rows, key=lambda item: item["date"]))
        self.checkpoint("Fictional rule or payment setup")

    def op(self, settings, action, *, operation=OPERATION, **fields):
        return operate(
            settings,
            operation,
            dict(action=action, **CLIENT, **fields),
            clock=lambda: NOW,
        )

    def run_usual(self, settings, **fields):
        drafts = Drafts(settings.ledger, clock=lambda: NOW)
        draft = drafts.create("Willow Energy payment", **CLIENT)
        queue_usual(
            settings, drafts, draft, dict(rule_id=RULE, date=DUE, **CLIENT) | fields
        )
        with ledger_lock(settings.ledger) as lock:
            return Transaction(settings, drafts, draft).apply(draft["proposal"], lock)

    def test_owner_operations_and_replay(self):
        self.seed(exists=False, actual=[self.entry(OLD, "2026-10-30", "10.00")])

        def run(settings):
            form = rule(None, DUE, "Willow Energy", self.postings("10.00"))
            made = self.op(settings, "made", rule=form)
            identity = made["changes"][0]["id"]
            actions = [
                (
                    "edited",
                    {"rule": {"amount": "varies", "notes": ["Meter readings drift."]}},
                ),
                ("kept", {}),
                ("paused", {}),
                ("resumed", {}),
                ("ended", {}),
                ("restored", {}),
                ("removed", {}),
            ]
            for i, (action, fields) in enumerate(actions, 1):
                result = self.op(
                    settings, action, operation=f"{i:032x}", rule_id=identity, **fields
                )
            replay = self.op(
                settings, "removed", operation=f"{len(actions):032x}", rule_id=identity
            )
            self.assertTrue(replay["replayed"])
            return result

        observed = self.compare_write(run, plans=8)
        self.assertEqual(
            observed["result"]["changes"][0]["after"]["removal"]["entry-ids"], [OLD]
        )
        self.assertEqual(len(observed["messages"]), 8)

    def test_bulk_detection_suggestion_dismissal_and_catch_up(self):
        old = self.entry(OLD, "2026-09-25", "10.00")
        irregular = self.entry("b5" * 8, "2026-11-25", "10.75")
        self.seed(exists=False, actual=[old, irregular])
        evidence = [OLD, irregular["id"]]

        def run(settings):
            return self.op(
                settings, "removed", rule={"origin": {"entry-ids": evidence}}
            )

        removed = self.compare_write(run, effects=["detect"])["result"]["changes"][0][
            "after"
        ]
        self.assertEqual(removed["removal"]["entry-ids"], evidence)
        current = self.entry("b6" * 8, "2026-10-25", "10.00")
        self.seed(exists=False, actual=[current])
        result = self.compare_write(
            lambda settings: self.op(settings, "backfill"), effects=["detect"]
        )["result"]
        self.assertTrue(
            any(
                change["after"]["origin"]["kind"] == "history-pass"
                for change in result["changes"]
            )
        )
        self.seed(date="2026-09-25")
        result = self.compare_write(
            lambda settings: self.op(settings, "catch-up", rule_id=RULE)
        )["result"]
        self.assertEqual(result["changes"][0]["after"]["date"], "2026-12-25")

    def test_rule_refusals_and_noop(self):
        self.seed()
        paths = [
            (
                "stale_rule",
                "The rule changed; reload it",
                dict(action="kept", version="old"),
            ),
            (
                "rule_lifecycle",
                "This operation does not apply to the rule lifecycle",
                dict(action="resumed"),
            ),
            (
                "rule_fields",
                "Edit description, postings, schedule, date, status, amount or notes",
                dict(action="edited", rule={"extra": True}),
            ),
            ("fixed_rule", "Bills need a varying rule", dict(action="bill-removed")),
            (
                "ValueError",
                "The rule version is missing; reload it",
                dict(action="edited", rule_id="f0" * 8),
            ),
            (
                "rule_id_exists",
                "Rule id already exists",
                dict(action="made", rule={"id": RULE}),
            ),
            (
                "ValueError",
                "The rule removal proposal changed; reload rules",
                dict(action="removed", review_proposal_id="f1" * 16),
            ),
        ]
        for code, message, fields in paths:
            with self.subTest(message=message):
                body = dict(rule_id=RULE, **CLIENT) | fields
                observed = self.compare_write(
                    lambda settings: operate(
                        settings, OPERATION, body, clock=lambda: NOW
                    ),
                    plans=0 if code == "ValueError" else 1,
                    refusals={message: code},
                )
                self.assertEqual(observed["refusal"], (code, message, None))
                self.assertEqual(observed["messages"], [])
        result = self.compare_write(
            lambda settings: self.op(settings, "catch-up", rule_id=RULE)
        )
        self.assertEqual(result["result"], {"changes": [], "changed": 0})
        self.assertFalse(result["messages"])

    def queue_bill_upload(self, settings):
        drafts = Drafts(settings.ledger, clock=lambda: NOW)
        draft = drafts.create('Willow Energy bill\n"meter"', **CLIENT)
        (drafts.folder(draft["id"]) / "files/willow.txt").write_text(
            "Fictional bill upload\n"
        )
        draft["files"] = [
            dict(
                id="1" * 32,
                name="willow.txt",
                original_name="Willow.txt",
                extension=".txt",
            )
        ]
        drafts.put(draft)
        queue_bill(
            settings,
            drafts,
            draft,
            dict(rule_id=RULE, amount="12", date="2026-11-23", **CLIENT),
        )
        return drafts, draft

    def save_bill_upload(self, settings):
        drafts, draft = self.queue_bill_upload(settings)
        Worker(settings, drafts).process(draft)
        return drafts.get(draft["id"])["result"]

    def test_bill_draft_save_and_direct_remove(self):
        self.seed(varying=True)

        def run(settings):
            result = self.save_bill_upload(settings)
            self.assertEqual(result["outcome"], "bill")
            self.assertTrue((settings.ledger / result["sources"][0]).is_file())
            return self.op(settings, "bill-removed", rule_id=RULE)

        observed = self.compare_write(
            run, plans=2, effects=["amount_check", "amount_check"]
        )
        self.assertEqual(observed["result"]["action"], "bill-removed")
        self.assertTrue(
            any(
                "Record Willow Energy bill via dashboard" in message
                for message in observed["messages"]
            )
        )

    def test_usual_pays_bill_and_recomputes_exact_median(self):
        self.seed(
            varying=True,
            bill=self.bill("10.01", [SOURCE]),
            actual=[
                self.entry(
                    OLD,
                    "2026-10-30",
                    "10.00",
                    rule={"id": RULE, "occurrence": "2026-10-30"},
                )
            ],
        )
        observed = self.compare_write(
            self.run_usual, effects=["amount_check", "addition"]
        )
        result = observed["result"]
        self.assertEqual(result["sources"], [SOURCE])
        self.assertEqual(result["next_due"], "2026-12-30")
        self.assertEqual(
            result["rule_changes"][0]["after"]["postings"][0]["amount"], "10.005"
        )
        self.assertIn("usual payment, rule", observed["messages"][0])

    def test_bill_and_usual_amount_refusals(self):
        self.seed(varying=True, actual=[self.entry(OLD, "2026-10-30", "10.00")])

        def run(settings):
            checks = []
            for call in (
                lambda: self.run_usual(settings, amount="100.00"),
                lambda: self.op(
                    settings, "bill-saved", rule_id=RULE, bill=self.bill("100.00")
                ),
            ):
                with self.assertRaises(AmountCheck) as refused:
                    call()
                checks.append(refused.exception.check)
            return checks

        checked = self.compare_write(run, plans=0)["result"]
        self.assertEqual(
            checked,
            [dict(amount="100.00", min="10.00", max="10.00", currency=self.currency)]
            * 2,
        )
        for action, fields, message, code, count in (
            ("bill-removed", {}, "There is no saved bill", "missing_bill", 1),
            ("bill-saved", {"bill": self.bill("-1.00")}, None, "ValueError", 0),
        ):
            with self.subTest(action=action, fields=fields):
                result = self.compare_write(
                    lambda s: self.op(s, action, rule_id=RULE, **fields),
                    refusals={message: code} if message else None,
                    plans=count,
                )
                self.assertIsNotNone(result["refusal"])

    def test_usual_consent_duplicates_and_frozen_version(self):
        self.seed()

        def stale(settings):
            drafts = Drafts(settings.ledger, clock=lambda: NOW)
            draft = drafts.create("Willow Energy payment", **CLIENT)
            queue_usual(settings, drafts, draft, dict(rule_id=RULE, date=DUE, **CLIENT))
            self.op(
                settings,
                "edited",
                rule_id=RULE,
                rule={"notes": ["Changed while the draft waited."]},
            )
            with ledger_lock(settings.ledger) as lock:
                return Transaction(settings, drafts, draft).apply(
                    draft["proposal"], lock
                )

        message = "The rule changed; choose Add as usual again"
        result = self.compare_write(stale, refusals={message: "stale_rule"})
        self.assertEqual(result["refusal"], ("stale_rule", message, None))
        result = self.compare_write(
            lambda s: self.run_usual(s, account="Expenses:Willow Energy"), plans=0
        )
        self.assertEqual(result["refusal"][1], "Choose a paying account")

        self.seed(
            exists=False,
            actual=[
                self.entry(OLD, DUE, "10.00", rule={"id": RULE, "occurrence": DUE})
            ],
        )
        result = self.compare_write(self.run_usual, plans=0)
        self.assertIn("already has a payment", result["refusal"][1])
        result = self.compare_write(lambda s: self.run_usual(s, another_anyway=True))[
            "result"
        ]
        self.assertEqual(result["next_due"], DUE)

    def test_statement_effects_use_exact_bill_amount_and_leave_other_payments_unlinked(
        self,
    ):
        wrong = self.entry(OLD, "2026-11-24", "10.00")
        right = self.entry("b5" * 8, "2026-11-25", "12.00")
        self.seed(
            varying=True, bill=self.bill(evidence=[SOURCE]), actual=[wrong, right]
        )

        def run(settings):
            root = settings.ledger
            session = dict(
                id=OPERATION,
                original_name="Willow.txt",
                statement={"periodEnd": "2026-11-23"},
                **CLIENT,
            )
            with ledger_lock(root):
                docs = load(root)
                return statement_effects(
                    root, [wrong["id"], right["id"]], session, documents=docs
                )

        result = self.compare_write(
            run, plans=0, expect_clean=False, effects=["addition", "addition"]
        )
        rows = {e["id"]: e for e in json.loads(result["files"][str(YEAR)])}
        self.assertIsNone(rows[OLD]["rule"])
        self.assertEqual(rows[right["id"]]["rule"], {"id": RULE, "occurrence": DUE})
        self.assertEqual(rows[right["id"]]["evidence"], [SOURCE])

    def test_invalid_bill_draft_and_existing_bill(self):
        self.seed(varying=True)

        def invalid(settings):
            drafts = Drafts(settings.ledger, clock=lambda: NOW)
            draft = drafts.create("Willow Energy bill", **CLIENT)
            return self.op(
                settings,
                "bill-saved",
                rule_id=RULE,
                bill=self.bill(),
                draft_id=draft["id"],
            )

        observed = self.compare_write(invalid, plans=0)
        self.assertEqual(observed["refusal"][1], "This item cannot save a bill now")

        def existing(settings):
            self.op(settings, "bill-saved", rule_id=RULE, bill=self.bill())
            return self.op(
                settings,
                "bill-saved",
                rule_id=RULE,
                bill=self.bill(),
                operation="c" * 32,
            )

        message = "Remove the saved bill before replacing it"
        observed = self.compare_write(
            existing, plans=2, refusals={message: "saved_bill"}
        )
        self.assertEqual(observed["refusal"][1], message)

    def test_rollback_after_rule_bill_and_usual_audit_append(self):
        self.seed(varying=True)
        for call in (
            lambda settings: self.op(settings, "paused", rule_id=RULE),
            self.save_bill_upload,
            lambda settings: self.run_usual(settings, amount="12.00"),
        ):

            def run(settings):
                with patch.object(
                    Transaction,
                    "verified_commit",
                    side_effect=RuntimeError("Fictional commit fault"),
                ):
                    return call(settings)

            observed = self.compare_write(run)
            self.assertEqual(observed["refusal"][1], "Fictional commit fault")
            self.assertFalse(observed["messages"])

    def test_edit_recomputes_linked_varying_median(self):
        old = self.entry(
            OLD, "2026-10-30", "10.00", rule={"id": RULE, "occurrence": "2026-10-30"}
        )
        other = self.entry("b5" * 8, "2026-09-30", "10.00")
        self.seed(varying=True, actual=[old, other])

        def run(settings):
            proposal = wire_entry(settings, old)
            proposal["entry"]["postings"][0]["amount"] = "10.01"
            proposal["entry"]["postings"][1]["amount"] = "-10.01"
            return apply(
                settings,
                OLD,
                OPERATION,
                dict(version=entry_hash(old), proposal=proposal),
            )

        result = self.compare_write(run, effects=["correction"])["result"]
        self.assertEqual(result["rule"]["status"], "kept")


class AshaRuleWrites(RuleCases, WriteParity):
    persona = "asha"

    def test_varying_edit_includes_foreign_purchase_at_settlement(self):
        foreign = self.entry(OLD, "2026-08-30", "53.00")
        foreign["postings"][0].update(
            commodity="USD",
            amount="8.00",
            cost=dict(commodity=self.currency, amount="53.00", per="total"),
        )
        self.seed(
            varying=True,
            actual=[
                foreign,
                self.entry("b5" * 8, "2026-09-30", "49.00"),
                self.entry("b6" * 8, "2026-10-30", "48.01"),
            ],
        )

        def edit(settings):
            saved = next(r for r in snapshot(settings)["rules"] if r["id"] == RULE)
            self.assertEqual(
                [r["amount"] for r in saved["varying"]["history"]],
                ["48.01", "49.00", "53.00"],
            )
            return self.op(
                settings, "edited", rule_id=RULE, rule={"notes": ["Check history"]}
            )

        result = self.compare_write(edit, plans=1)["result"]
        self.assertEqual(
            result["changes"][0]["after"]["postings"][0]["amount"], "49.00"
        )

    def test_payment_effect_error_falls_back_before_publication(self):
        self.seed()
        with (
            patch.dict("os.environ", EXPENSES_CORE="1"),
            patch.object(
                self.core,
                "rule_effect",
                side_effect=RuntimeError("Fictional planner error"),
            ),
            self.assertLogs("write_commands", "WARNING"),
        ):
            result = self.run_usual(self.settings)
        self.assertEqual(result["next_due"], "2026-12-30")
        self.assertTrue(clean(self.ledger))


class EmptyRuleWrites(RuleCases, WriteParity):
    persona = "empty"


class JordanRuleWrites(RuleCases, WriteParity):
    persona = "jordan"


class SamRuleWrites(RuleCases, WriteParity):
    persona = "sam"
