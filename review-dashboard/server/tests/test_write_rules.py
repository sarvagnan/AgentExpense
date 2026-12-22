"""What rule, bill and usual-payment writes save on a SQLite ledger, and what they refuse."""

from pathlib import Path
import json
import threading
from unittest.mock import patch

from corrections import apply, wire_entry
from drafts import Drafts
from ledger_writer import LedgerWriter
from replacements import entry_hash
from rules_service import (
    AmountCheck,
    queue_bill,
    queue_usual,
    snapshot,
)
from statements import Statements
from store import dump, empty_entry, load, posting
from support import operate, rule
from transactions import Transaction
from worker import Worker
from write_case import CLIENT, NOW, OPERATION, WriteCase

PERSONA_SENSITIVE = True
RULE = "b3" * 8
OLD = "b4" * 8
CASH = "Assets:Cash:Willow Purse"
EXPENSE = "Expenses:Willow Energy"
FORECAST = Path("data/forecast.json")
YEAR = Path("data/expenses/2026.json")
DUE = "2026-11-30"
SOURCE = "Bills/2026-11-23/Willow.txt"


class RuleWrites(WriteCase):
    def setUp(self):
        super().setUp()
        self.use_persona()
        docs = load(self.ledger)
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

    def write(self, run, **kwargs):
        with patch("drafts.now", return_value=NOW.isoformat()):
            return super().write(run, **kwargs)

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
        docs = self.load()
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

    def add(self, settings, drafts, draft):
        """Save a queued payment as the worker does, without its queue."""
        with LedgerWriter(settings.ledger).session() as session:
            return Transaction(settings, drafts, draft).apply(
                draft["proposal"], session.fd, session=session
            )

    def run_usual(self, settings, **fields):
        drafts = Drafts(settings.ledger, clock=lambda: NOW)
        draft = drafts.create("Willow Energy payment", **CLIENT)
        queue_usual(
            settings, drafts, draft, dict(rule_id=RULE, date=DUE, **CLIENT) | fields
        )
        return self.add(settings, drafts, draft)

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

        observed = self.write(run)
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

        removed = self.write(run)["result"]["changes"][0]["after"]
        self.assertEqual(removed["removal"]["entry-ids"], evidence)
        current = self.entry("b6" * 8, "2026-10-25", "10.00")
        self.seed(exists=False, actual=[current])
        result = self.write(lambda settings: self.op(settings, "backfill"))["result"]
        self.assertTrue(
            any(
                change["after"]["origin"]["kind"] == "history-pass"
                for change in result["changes"]
            )
        )
        self.seed(date="2026-09-25")
        result = self.write(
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
                observed = self.write(
                    lambda settings, body=body: operate(
                        settings, OPERATION, body, clock=lambda: NOW
                    ),
                    refusals={message: code},
                )
                self.assertEqual(observed["refusal"], (code, message, None))
                self.assertEqual(observed["messages"], [])
        result = self.write(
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
        worker = Worker(settings, drafts)
        worker.active_sqlite = True
        worker.sqlite_ready = threading.Event()
        worker.process(draft)
        return drafts.get(draft["id"])["result"]

    def test_bill_draft_save_and_direct_remove(self):
        self.seed(varying=True)

        def run(settings):
            result = self.save_bill_upload(settings)
            self.assertEqual(result["outcome"], "bill")
            self.assertTrue((settings.ledger / result["sources"][0]).is_file())
            return self.op(settings, "bill-removed", rule_id=RULE)

        observed = self.write(run)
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
        observed = self.write(self.run_usual)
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

        checked = self.write(run)["result"]
        self.assertEqual(
            checked,
            [dict(amount="100.00", min="10.00", max="10.00", currency=self.currency)]
            * 2,
        )
        observed = self.write(
            lambda s: self.op(s, "bill-removed", rule_id=RULE),
            refusals={"There is no saved bill": "missing_bill"},
        )
        self.assertEqual(observed["messages"], [])
        observed = self.write(
            lambda s: self.op(s, "bill-saved", rule_id=RULE, bill=self.bill("-1.00")),
            refusals=True,
        )
        self.assertRegex(
            observed["refusal"][1],
            r"^data/forecast\.json:\d+\.bill\.amount: String should match pattern",
        )
        self.assertEqual(observed["messages"], [])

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
            return self.add(settings, drafts, draft)

        message = "The rule changed; choose Add as usual again"
        result = self.write(stale, refusals={message: "stale_rule"})
        self.assertEqual(result["refusal"], ("stale_rule", message, None))
        result = self.write(
            lambda s: self.run_usual(s, account="Expenses:Willow Energy"),
            refusals=True,
        )
        self.assertEqual(result["refusal"][1], "Choose a paying account")

        self.seed(
            exists=False,
            actual=[
                self.entry(OLD, DUE, "10.00", rule={"id": RULE, "occurrence": DUE})
            ],
        )
        result = self.write(self.run_usual, refusals=True)
        self.assertIn("already has a payment", result["refusal"][1])
        result = self.write(lambda s: self.run_usual(s, another_anyway=True))["result"]
        self.assertEqual(result["next_due"], DUE)

    def test_statement_pays_the_bill_with_its_exact_amount_and_leaves_others_unlinked(
        self,
    ):
        bank = "Assets:Bank:Willow Current"
        path = self.ledger / "data/accounts.json"
        accounts = self.load()[path]
        accounts["accounts"][bank] = dict(
            kind="bank",
            currency=self.currency,
            label=None,
            aliases=[],
            statement=dict(
                reader="generic-csv",
                identifier=None,
                options=dict(
                    currency=self.currency,
                    date_format="%Y-%m-%d",
                    period=dict(start="2026-11-01", end="2026-11-25"),
                    opening_balance="50.00",
                    closing_balance="28.00",
                    debits="22.00",
                    credits="0.00",
                    columns=dict(
                        date="Date",
                        description="Description",
                        amount="Amount",
                        balance="Balance",
                    ),
                ),
            ),
        )
        dump(path, accounts)
        current = rule(
            RULE,
            DUE,
            "Willow Energy",
            [
                posting(EXPENSE, "10.00", self.currency),
                posting(bank, "-10.00", self.currency),
            ],
            amount="varies",
            bill=self.bill(evidence=[SOURCE]),
        )
        rules = self.load()[self.ledger / FORECAST]
        dump(self.ledger / FORECAST, [*rules, current])

        def run(settings):
            sessions = Statements(settings)
            identity = sessions.create(
                b"Date,Description,Amount,Balance\n"
                b"2026-11-24,Willow Energy,-10.00,40.00\n"
                b"2026-11-25,Willow Energy,-12.00,28.00\n",
                "Willow.csv",
                **CLIENT,
            )["id"]
            session = sessions.get(identity)
            session["assigned_account"] = bank
            sessions.put(session)
            sessions.read(session)
            for item in sessions.get(identity)["plan"]["items"]:
                if item["needs_user"]:
                    sessions.decide(
                        identity,
                        item["row"]["serial"],
                        dict(action="account", account=EXPENSE),
                    )
            sessions.queue_apply(identity)
            sessions.work(threading.Event())
            session = sessions.get(identity)
            self.assertEqual(session["state"], "applied", session.get("error"))
            return session["result"]

        observed = self.write(run)
        rows = {
            row["date"]: row
            for row in json.loads(observed["files"][str(YEAR)])
            if row["description"] == "Willow Energy"
        }
        wrong, right = rows["2026-11-24"], rows["2026-11-25"]
        self.assertIsNone(wrong["rule"])
        self.assertNotIn(SOURCE, wrong["evidence"])
        self.assertEqual(right["rule"], {"id": RULE, "occurrence": DUE})
        self.assertIn(SOURCE, right["evidence"])
        saved = next(
            row
            for row in json.loads(observed["files"][str(FORECAST)])
            if row["id"] == RULE
        )
        self.assertIsNone(saved["bill"])
        self.assertEqual(saved["date"], "2026-12-30")

    def test_invalid_bill_draft_and_existing_bill(self):
        self.seed(varying=True)

        def invalid(settings, **fields):
            drafts = Drafts(settings.ledger, clock=lambda: NOW)
            draft = drafts.create("Willow Energy bill", **CLIENT)
            return self.op(
                settings,
                "bill-saved",
                rule_id=RULE,
                bill=self.bill(),
                draft_id=draft["id"],
                **{"operation": draft["id"], **fields},
            )

        for message, fields in (
            ("This item cannot save a bill now", {}),
            (
                "A queued bill uses its draft id as the operation id",
                {"operation": OPERATION},
            ),
        ):
            observed = self.write(
                lambda settings, fields=fields: invalid(settings, **fields),
                refusals={message: "ValueError"},
            )
            self.assertEqual(observed["messages"], [])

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
        observed = self.write(existing, refusals={message: "saved_bill"})
        self.assertEqual(len(observed["messages"]), 1)

    def test_failed_save_of_a_rule_bill_or_usual_payment_changes_nothing(self):
        self.seed(varying=True)
        original = self.files()
        for name, call in (
            ("rule", lambda settings: self.op(settings, "paused", rule_id=RULE)),
            ("bill", self.save_bill_upload),
            ("payment", lambda settings: self.run_usual(settings, amount="12.00")),
        ):

            def run(settings, call=call):
                with self.failing_save(RuntimeError("Fictional save fault")):
                    return call(settings)

            with self.subTest(save=name):
                observed = self.write(
                    run, refusals={"Fictional save fault": "RuntimeError"}
                )
                self.assertEqual(observed["files"], original)
                self.assertEqual(observed["messages"], [])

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

        observed = self.write(run)
        self.assertEqual(observed["result"]["rule"]["status"], "kept")
        saved = next(
            row
            for row in json.loads(observed["files"][str(FORECAST)])
            if row["id"] == RULE
        )
        self.assertEqual(
            [leg["amount"] for leg in saved["postings"]], ["10.005", "-10.005"]
        )

    def test_varying_edit_includes_foreign_purchase_at_settlement(self):
        currency = "EUR" if self.currency == "USD" else "USD"
        path = self.ledger / "data/accounts.json"
        accounts = self.load()[path]
        accounts["commodities"] = sorted({*accounts["commodities"], currency})
        dump(path, accounts)
        foreign = self.entry(OLD, "2026-08-30", "53.00")
        foreign["postings"][0].update(
            commodity=currency,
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

        result = self.write(edit)["result"]
        self.assertEqual(
            result["changes"][0]["after"]["postings"][0]["amount"], "49.00"
        )
