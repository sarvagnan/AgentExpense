"""Differential checks against the current Python format 2 reader."""

from contextlib import closing
from copy import deepcopy
from decimal import InvalidOperation
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


APPLICATION = Path(__file__).resolve().parents[2]
FIXTURES = APPLICATION / "fixtures/ledgers"
sys.path[:0] = [
    str(APPLICATION / folder)
    for folder in (
        "scripts/ledger",
        "scripts/bench",
        "scripts/fixtures",
        "review-dashboard/server",
    )
]

import store
import store_models
from core_projections import PythonProjections
from generate_large import DEFAULT_ENTRIES, main as generate_large
from ledger_manifest import read_manifest
from lookups import LookupStore
from rules_service import read_match_inputs


def rust_module():
    try:
        import agentexpense_core
    except ModuleNotFoundError as error:
        if (
            error.name != "agentexpense_core"
            or os.environ.get("AGENTEXPENSE_REQUIRE_CORE") == "1"
        ):
            raise
        raise unittest.SkipTest("Rust wheel is missing. Run make core.") from error
    return agentexpense_core


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


def copied_ledger(base, destination):
    for path in [*store.store_paths(base), *store.settings_paths(base)]:
        target = destination / path.relative_to(base)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)


def sample_trash(root):
    entry = deepcopy(store.entries(store.load(root))[0])
    entry.update(
        id="eeeeeeeeeeeeeeee", evidence=[], rule=None, **{"possible-duplicate-of": []}
    )
    return dict(
        id="f" * 32,
        entry=entry,
        reason="",
        index=0,
        files=[],
        kept=[],
        **{
            "removed-at": "2024-02-29T23:59:59+05:30",
            "added-at": None,
            "rule-changes": [],
            "duplicate-links": {},
        },
    )


def bank_statement():
    return dict(
        kind="bank",
        id="bbbbbbbbbbbbbbbb",
        account="Assets:Bank:Sample",
        start="2099-01-01",
        end="2099-01-31",
        source="Bills/fictional.xlsx",
        debits="0.00",
        credits="2.00",
        rows=1,
        reader="sample-reader",
        members=[
            dict(
                date="2099-01-01",
                serial="1",
                description="Fictional deposit",
                amount="2.00",
                direction="Credit",
                citation={"page": 1, "line": 2},
                reference=None,
                balance="2.00",
                disposition="pre-start",
                **{"entry-id": None, "review-candidates": []},
            )
        ],
        **{
            "source-balance-style": "debt",
            "opening-balance": "0.00",
            "closing-balance": "2.00",
            "assertion-id": None,
        },
    )


def set_field(path, value):
    def set_(document):
        key, *rest = path
        for child in rest:
            document, key = document[key], child
        document[key] = deepcopy(value)

    return set_


def delete_field(path):
    def delete(document):
        *parents, key = path
        for child in parents:
            document = document[child]
        del document[key]

    return delete


class StoreParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rust = rust_module()
        cls.temporary = TemporaryDirectory(prefix="agentexpense-core-parity-")
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.work = Path(cls.temporary.name)
        size = int(os.environ.get("AGENTEXPENSE_CORE_LARGE_ENTRIES", DEFAULT_ENTRIES))
        large = generate_large(
            [
                "--dir",
                str(cls.work / "large"),
                "--entries",
                str(size),
                "--no-repository",
            ]
        )
        cls.roots = [
            *sorted(
                root for root in FIXTURES.iterdir() if (root / "ledger.json").is_file()
            ),
            large,
        ]
        cls.reference = {}
        cls.snapshots = {}
        for root in cls.roots:
            cls.reference[root] = PythonProjections(root)
            cls.snapshots[root] = cls.rust.load_snapshot(root)

    def test_documents_manifests_extensions_and_signature(self):
        for root in self.roots:
            with self.subTest(ledger=root.name):
                snapshot = self.snapshots[root]
                documents = {
                    str(path.relative_to(root)): doc
                    for path, doc in self.reference[root].documents.items()
                }
                self.assertEqual(snapshot.documents(), documents)
                self.assertEqual(snapshot.manifest(), read_manifest(root))
                self.assertEqual(
                    snapshot.extension_definitions(),
                    {
                        item.name: json.loads(item.text)
                        for item in store.extensions_of(root)
                    },
                )
                self.assertEqual(snapshot.signature, store.store_signature(root))
                self.assertEqual(list(snapshot.documents()), list(documents))

    def test_every_account_commodity_and_running_balance(self):
        for root in self.roots:
            with self.subTest(ledger=root.name):
                python, rust = self.reference[root], self.snapshots[root]
                self.assertEqual(rust.balances(), python.balances())
                self.assertEqual(rust.commodity_balances(), python.commodity_balances())
                histories = python.histories()
                self.assertEqual(rust.histories(), histories)
                for account, postings in histories.items():
                    self.assertEqual(rust.posting_history(account), postings)
                    end_of_day = {}
                    balances = {}
                    for row in postings:
                        balances[row["posting"]["commodity"]] = row["running_balance"]
                        end_of_day[row["date"]] = balances.copy()
                    for day, expected in end_of_day.items():
                        self.assertEqual(
                            rust.balances_on(account, day), expected, (account, day)
                        )
                    self.assertEqual(rust.balances_on(account, "0001-01-01"), {})
                    for code, value in balances.items():
                        self.assertEqual(rust.account_balance(account, code), value)
                    for day in (postings[0]["date"], postings[-1]["date"]):
                        self.assertEqual(
                            rust.balances_on(account, day),
                            python.balances_on(account, day),
                        )
                self.assertEqual(rust.posting_history("Assets:Unknown"), [])
                self.assertEqual(rust.account_balance("Assets:Unknown", "USD"), "0")

    def test_entries_accounts_and_scoped_aliases(self):
        for root in self.roots:
            with self.subTest(ledger=root.name):
                python, rust = self.reference[root], self.snapshots[root]
                actual = python.entries()
                self.assertEqual(rust.entries(), actual)
                for entry in actual:
                    self.assertEqual(rust.entry(entry["id"]), entry)
                self.assertIsNone(rust.entry(""))
                self.assertIsNone(rust.account_metadata("Assets:Unknown"))
                for account, metadata in python.accounts.items():
                    self.assertEqual(rust.account_metadata(account), metadata)
                cutoff = actual[len(actual) // 2]["date"] if actual else "2025-01-01"
                exclude = [e["id"] for e in actual[::3]]
                for day, excluded in (
                    ("9999-12-31", []),
                    (cutoff, exclude),
                    ("0001-01-01", []),
                ):
                    lookup = LookupStore(root, cutoff=day, exclude=set(excluded))
                    for query, limit in (
                        ("", 150),
                        ("A", 400),
                        ("", -2),
                        ("", 0),
                        ("impossible query", 2),
                    ):
                        self.assertEqual(
                            rust.list_accounts(
                                query, limit, cutoff=day, exclude=excluded
                            ),
                            lookup.list_accounts(query, limit),
                        )

    def test_rule_dates_and_match_inputs(self):
        for root in self.roots:
            with self.subTest(ledger=root.name):
                python, rust = self.reference[root], self.snapshots[root]
                self.assertEqual(rust.rule_list(), python.rule_list())
                self.assertEqual(rust.match_inputs(), read_match_inputs(root))

    def test_balance_for_every_posting_set_and_exact_edges(self):
        def check(postings):
            self.assertEqual(
                self.rust.balance(postings),
                {
                    code: str(value)
                    for code, value in store_models.balance(postings).items()
                },
            )
            self.assertEqual(
                self.rust.unbalanced(postings), store_models.unbalanced(postings)
            )

        for root in self.roots:
            with self.subTest(ledger=root.name):
                python = self.reference[root]
                for row in [*python.entries(), *python.rules]:
                    check(row["postings"])

        def row(amount, commodity="USD", cost=None):
            return {"amount": amount, "commodity": commodity, "cost": cost}

        total = dict(amount="1.2000", commodity="USD", per="total")
        unit = dict(amount="0.00000001", commodity="USD", per="unit")
        for postings in (
            [row("1.0001"), row("-1.00")],
            [row("99.00"), row("-0.0000")],
            [row("-0.000", "FUND", total)],
            [row("0.01", "FUND", unit), row("-0.00000000009")],
            [row("-1.40", "FUND", total), row("1.20")],
            [row("2.0", "USD"), row("-2.0", "GBP")],
            [row("9" * 199 + ".0"), row("1.0")],
            [row("9" * 201 + ".0"), row("1.0")],
            [row("-" + "9" * 201 + ".0", "FUND", unit)],
            [row("0." + "0" * 220 + "1")],
        ):
            with self.subTest(postings=postings):
                check(postings)

    def test_bank_trash_and_nonempty_groups(self):
        root = self.work / "extra"
        copied_ledger(FIXTURES / "asha", root)
        statements = root / "data/card-statements.json"
        bank = bank_statement()
        workbook = bank_statement()
        workbook.update(
            id="a" * 16, **{"source-balance-style": None, "assertion-id": "b" * 16}
        )
        workbook["members"][0]["citation"] = {"sheet": "Summary", "row": 2}
        store.dump(statements, [*store.read_json(statements), bank, workbook], root)
        trash = root / "data/trash.json"
        item = sample_trash(root)
        item["added-at"] = "9999-12-31T24:00:00.000+00:00"
        item["entry"]["extensions"]["fuel"] = {
            key: None for key in next(iter(store.extensions_of(root))).definition.fields
        }
        field = next(iter(item["entry"]["extensions"]["fuel"]))
        item["entry"]["extensions"]["fuel"][field] = "0.00"
        store.dump(trash, [item], root)
        snapshot = self.rust.load_snapshot(root)
        self.assertEqual(
            snapshot.documents(),
            {
                str(path.relative_to(root)): content
                for path, content in store.load(root).items()
            },
        )
        self.rust.sqlite_refresh(root)
        with closing(self.rust.sqlite_read(root)) as view:
            exported = view.export()
        for path in (statements, trash):
            self.assertEqual(exported[str(path.relative_to(root))], path.read_bytes())

    def test_snapshot_isolated_from_callers_and_replacements(self):
        root = self.work / "snapshot"
        copied_ledger(FIXTURES / "asha", root)
        snapshot = self.rust.load_snapshot(root)
        entry = snapshot.entries()[0]
        identity = entry["id"]
        old = entry["description"]
        entry["description"] = "Caller mutation"
        self.assertEqual(snapshot.entry(identity)["description"], old)
        path = next((root / "data/expenses").glob("*.json"))
        changed = store.read_json(path)
        changed[0]["description"] = "Fictional corrected entry"
        replacement = path.with_suffix(".replacement")
        write(replacement, changed)
        replacement.replace(path)
        self.assertEqual(snapshot.entry(identity)["description"], old)
        new = self.rust.load_snapshot(root)
        self.assertNotEqual(snapshot.signature, new.signature)
        self.assertEqual(new.signature, store.store_signature(root))
        self.assertEqual(new.entry(identity)["description"], changed[0]["description"])

    def test_race_cannot_publish_a_mismatched_signature(self):
        root = self.work / "race"
        copied_ledger(FIXTURES / "asha", root)
        signature = store.store_signature(root)
        with patch.object(
            store, "store_signature", side_effect=[signature, (None, ())]
        ):
            with self.assertRaisesRegex(ValueError, "ledger changed"):
                self.rust.load_snapshot(root)


class RefusalParityTests(unittest.TestCase):
    def setUp(self):
        self.rust = rust_module()
        temporary = TemporaryDirectory(prefix="agentexpense-core-invalid-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        copied_ledger(FIXTURES / "jordan", self.root)
        self.entries_path = str(
            next((self.root / "data/expenses").glob("*.json")).relative_to(self.root)
        )
        self.trash_path = "data/trash.json"
        self.statements_path = "data/card-statements.json"
        self.forecast_path = "data/forecast.json"
        self.accounts_path = "data/accounts.json"
        statements = self.root / self.statements_path
        write(statements, [*store.read_json(statements), bank_statement()])
        self.bank_index = len(store.read_json(statements)) - 1
        write(self.root / self.trash_path, [sample_trash(self.root)])
        self.load = self.rust.load_snapshot
        self.load(self.root)

    def invalid(self, path, change, field, python_pattern=None):
        file = self.root / path
        source = file.read_bytes()
        document = json.loads(source)
        try:
            change(document)
            write(file, document)
            with self.assertRaises(ValueError) as python:
                store.load(self.root)
            with self.assertRaises(ValueError) as rust:
                self.load(self.root)
            prefix = path + ":" + field + ":"
            self.assertTrue(str(rust.exception).startswith(prefix), str(rust.exception))
            if python_pattern:
                self.assertRegex(str(python.exception), python_pattern)
            else:
                self.assertTrue(
                    str(python.exception).startswith(prefix), str(python.exception)
                )
        finally:
            file.write_bytes(source)
        return python.exception, rust.exception

    def matrix(self, path, rows):
        for label, field, change, *pattern in rows:
            with self.subTest(validator=label):
                self.invalid(path, change, field, *pattern)

    def test_entry_fields_and_model_invariants(self):
        original = store.read_json(self.root / self.entries_path)[0]
        unit = original["postings"][0]["commodity"]
        other = "FUND" if unit != "FUND" else "USD"
        self.matrix(
            self.entries_path,
            [
                ("id", "0.id", set_field([0, "id"], "A" * 16)),
                ("day pattern", "0.date", set_field([0, "date"], "2024-2-29")),
                ("calendar day", "0.date", set_field([0, "date"], "2025-02-29")),
                ("status enum", "0.status", set_field([0, "status"], "other")),
                ("line", "0.description", set_field([0, "description"], "Zero\nTwo")),
                ("line empty", "0.evidence.0", set_field([0, "evidence"], [""])),
                ("note type", "0.notes.0", set_field([0, "notes"], [6])),
                ("note newline", "0.notes.0", set_field([0, "notes"], ["one\rTwo"])),
                (
                    "required nullable field",
                    "0.original-amount",
                    delete_field([0, "original-amount"]),
                ),
                ("unknown field", "0.extra", set_field([0, "extra"], None)),
                (
                    "code forbidden whitespace",
                    "0.original-amount.commodity",
                    set_field(
                        [0, "original-amount"],
                        {"amount": "1", "commodity": "US\ufeffD"},
                    ),
                ),
                (
                    "number pattern",
                    "0.original-amount.amount",
                    set_field(
                        [0, "original-amount"], {"amount": "01", "commodity": "USD"}
                    ),
                ),
                (
                    "empty statement group",
                    "0.statement",
                    set_field(
                        [0, "statement"],
                        {
                            "end": None,
                            "serial": None,
                            "page": None,
                            "source-page": None,
                            "source-row": None,
                        },
                    ),
                ),
                (
                    "card statement row incomplete",
                    "0",
                    set_field(
                        [0, "statement"],
                        {
                            "end": "2026-01-01",
                            "serial": None,
                            "page": None,
                            "source-page": None,
                            "source-row": None,
                        },
                    ),
                ),
                (
                    "strict integer",
                    "0.statement.page",
                    set_field(
                        [0, "statement"],
                        {
                            "end": None,
                            "serial": None,
                            "page": True,
                            "source-page": None,
                            "source-row": None,
                        },
                    ),
                ),
                (
                    "positive bounds",
                    "0.statement.page",
                    set_field(
                        [0, "statement"],
                        {
                            "end": None,
                            "serial": None,
                            "page": 0,
                            "source-page": None,
                            "source-row": None,
                        },
                    ),
                ),
                (
                    "unique references",
                    "0.references.order-id",
                    set_field(
                        [0, "references"],
                        {"reference": None, "order-id": ["same", "same"]},
                    ),
                ),
                (
                    "reference group",
                    "0.references",
                    set_field([0, "references"], {"reference": None, "order-id": []}),
                ),
                (
                    "invalid account segment",
                    "0.postings.0.account",
                    set_field([0, "postings", 0, "account"], "Assets::Cash"),
                ),
                (
                    "invalid commodity",
                    "0.postings.0.commodity",
                    set_field([0, "postings", 0, "commodity"], 'U"SD'),
                ),
                (
                    "no decimal point",
                    "0.postings.0.amount",
                    set_field([0, "postings", 0, "amount"], "1"),
                ),
                (
                    "strict amount text",
                    "0.postings.0.amount",
                    set_field([0, "postings", 0, "amount"], 1.0),
                ),
                ("minimum posting count", "0.postings", set_field([0, "postings"], [])),
                ("strict posting array", "0.postings", set_field([0, "postings"], {})),
                (
                    "cost greater than zero",
                    "0.postings.0.cost.amount",
                    set_field(
                        [0, "postings", 0, "cost"],
                        dict(amount="0.00", commodity=other, per="total"),
                    ),
                ),
                (
                    "cost commodity differs",
                    "0.postings.0",
                    set_field(
                        [0, "postings", 0, "cost"],
                        dict(amount="9.00", commodity=unit, per="total"),
                    ),
                ),
                (
                    "total cost on zero",
                    "0.postings.0",
                    set_field(
                        [0, "postings", 0],
                        dict(
                            original["postings"][0],
                            amount="-0.00",
                            cost=dict(amount="1", commodity=other, per="total"),
                        ),
                    ),
                ),
                ("balance", "0", set_field([0, "postings", 0, "amount"], "9876543.21")),
                (
                    "duplicate links must point upward",
                    "0",
                    set_field(
                        [0, "possible-duplicate-of"],
                        [dict(id=original["id"], reason="amount-date-gap")],
                    ),
                ),
                (
                    "duplicate links must be unique and sorted",
                    "0",
                    set_field(
                        [0, "possible-duplicate-of"],
                        [
                            dict(id="f" * 16, reason="amount-date-gap"),
                            dict(id="e" * 16, reason="amount-date-gap"),
                        ],
                    ),
                ),
                (
                    "year matches filename",
                    "0.date",
                    set_field([0, "date"], "2099-01-01"),
                    r"does not belong in",
                ),
                (
                    "actual ID unique",
                    "1.id",
                    set_field([1, "id"], original["id"]),
                    r"Duplicate id",
                ),
                (
                    "existing rule link",
                    "0.rule.id",
                    set_field(
                        [0, "rule"], dict(id="f" * 16, occurrence=original["date"])
                    ),
                    r"rule link must name an existing rule",
                ),
                (
                    "existing duplicate target",
                    "0.possible-duplicate-of.0.id",
                    set_field(
                        [0, "possible-duplicate-of"],
                        [dict(id="f" * 16, reason="amount-date-gap")],
                    ),
                    r"duplicate link must name an existing",
                ),
            ],
        )

    def test_forecast_rules(self):
        original = store.read_json(self.root / self.forecast_path)[0]
        postings = original["postings"]
        self.matrix(
            self.forecast_path,
            [
                (
                    "schedule frequency",
                    "0.schedule.every",
                    set_field([0, "schedule", "every"], "week"),
                ),
                (
                    "schedule interval",
                    "0.schedule.interval",
                    set_field([0, "schedule", "interval"], 1.0),
                ),
                (
                    "schedule anchor bounds",
                    "0.schedule.anchor-day",
                    set_field([0, "schedule", "anchor-day"], 32),
                ),
                (
                    "rule date equals schedule",
                    "0",
                    set_field([0, "schedule", "from"], "2099-01-01"),
                ),
                (
                    "removed rule needs proof",
                    "0",
                    set_field([0, "lifecycle"], "removed"),
                ),
                (
                    "rule assertion forbidden",
                    "0",
                    set_field(
                        [0, "postings", 0, "assert"],
                        {"amount": "0.00", "commodity": postings[0]["commodity"]},
                    ),
                ),
                (
                    "varying needs two postings",
                    "0",
                    lambda doc: doc[0].update(
                        amount="varies",
                        postings=[*postings, dict(postings[-1], amount="0.00")],
                    ),
                ),
                (
                    "bill needs a positive varying current amount",
                    "0",
                    lambda doc: doc[0].update(
                        amount="varies",
                        bill={
                            "amount": "0.00",
                            "received": original["date"],
                            "pay-by": None,
                            "occurrence": original["date"],
                            "evidence": [],
                        },
                    ),
                ),
                (
                    "forecast note cannot set next date",
                    "",
                    set_field([0, "notes"], ["Next FORECAST payment in the spring."]),
                ),
                (
                    "anchor agrees with date",
                    "0.schedule.anchor-day",
                    set_field(
                        [0, "schedule", "anchor-day"],
                        1 if original["date"][-2:] != "01" else 2,
                    ),
                    r"schedule.from must agree with anchor-day",
                ),
                (
                    "varying needs a payer",
                    "0.postings",
                    lambda doc: doc[0].update(
                        amount="varies",
                        postings=[dict(p, account="Income:Sample") for p in postings],
                    ),
                    r"only simple two-posting payments",
                ),
                (
                    "origin evidence exists",
                    "0.origin.entry-ids.0",
                    set_field(
                        [0, "origin"],
                        {
                            "kind": "owner",
                            "words": None,
                            "entry-ids": ["f" * 16],
                            "came-back": False,
                        },
                    ),
                    r"rule evidence must name existing",
                ),
            ],
        )

    def test_statements_accounts_and_settings(self):
        i = self.bank_index
        account = next(
            name
            for name, meta in store.read_json(self.root / self.accounts_path)[
                "accounts"
            ].items()
            if meta.get("kind") and meta["kind"] != "points"
        )
        self.matrix(
            self.statements_path,
            [
                ("discriminator value", f"{i}", set_field([i, "kind"], "unknown")),
                ("discriminator required", f"{i}", delete_field([i, "kind"])),
                (
                    "bank source extension",
                    f"{i}.bank.source",
                    set_field([i, "source"], "Bills/no-extension"),
                ),
                (
                    "opening balance amount",
                    f"{i}.bank.opening-balance",
                    set_field([i, "opening-balance"], "-1"),
                ),
                (
                    "bank member array minimum",
                    f"{i}.bank.members",
                    set_field([i, "members"], []),
                ),
                (
                    "bank member amount unsigned",
                    f"{i}.bank.members.0.amount",
                    set_field([i, "members", 0, "amount"], "-1.00"),
                ),
                (
                    "bank member direction",
                    f"{i}.bank.members.0.direction",
                    set_field([i, "members", 0, "direction"], "in"),
                ),
                (
                    "bank member disposition",
                    f"{i}.bank.members.0.disposition",
                    set_field([i, "members", 0, "disposition"], "off"),
                ),
                (
                    "bank member citation union",
                    f"{i}.bank.members.0.citation.PageCitation.page",
                    set_field([i, "members", 0, "citation"], {"sheet": "", "row": 1}),
                ),
                (
                    "bank member candidates unique",
                    f"{i}.bank.members.0.review-candidates",
                    set_field([i, "members", 0, "review-candidates"], ["f" * 16] * 2),
                ),
                (
                    "bank needs assertion or debt",
                    f"{i}.bank",
                    set_field([i, "source-balance-style"], None),
                ),
                (
                    "statement date order",
                    f"{i}.start",
                    set_field([i, "start"], "2099-02-01"),
                    r"statement start is after end",
                ),
            ],
        )
        card = store.read_json(FIXTURES / "asha" / self.statements_path)[0]
        write(self.root / self.statements_path, [card, bank_statement()])
        self.matrix(
            self.statements_path,
            [
                (
                    "card source pdf",
                    "0.card.source",
                    set_field([0, "source"], "Bills/wrong.txt"),
                ),
                (
                    "card exact cents",
                    "0.card.purchases",
                    set_field([0, "purchases"], "1.001"),
                ),
            ],
        )
        self.matrix(
            self.accounts_path,
            [
                (
                    "commodity declarations unique",
                    "commodities",
                    set_field(["commodities"], ["USD", "USD"]),
                ),
                (
                    "commodity directive style",
                    "commodities.0",
                    set_field(["commodities", 0], "1.000,00 USD"),
                    r"Commodity directive",
                ),
                (
                    "account key pattern",
                    "accounts..[key]",
                    set_field(["accounts", ""], {}),
                ),
                (
                    "aliases lowercase",
                    f"accounts.{account}.BalanceSheetAccount.aliases.0",
                    set_field(["accounts", account, "aliases"], ["Uppercase"]),
                ),
                (
                    "aliases unique",
                    f"accounts.{account}.BalanceSheetAccount.aliases",
                    set_field(["accounts", account, "aliases"], ["same", "same"]),
                ),
                (
                    "account metadata by root",
                    "",
                    set_field(["accounts", account], {}),
                    r"need BalanceSheetAccount",
                ),
                (
                    "category has text",
                    "accounts.Expenses:Example.BalanceSheetAccount.kind",
                    set_field(
                        ["accounts", "Expenses:Example"], {"category": " \ufeff"}
                    ),
                ),
                (
                    "declared account currency",
                    f"accounts.{account}.currency",
                    set_field(["accounts", account, "currency"], "XYZ"),
                    r"account currency is not a declared",
                ),
            ],
        )
        self.invalid(
            "data/recurring-settings.json",
            set_field(["never-automatic"], ["Assets:Cash"] * 2),
            "never-automatic",
        )

    def test_trash_fields_and_evidence(self):
        self.matrix(
            self.trash_path,
            [
                ("operation id", "0.id", set_field([0, "id"], "f" * 31)),
                (
                    "moment offset",
                    "0.removed-at",
                    set_field([0, "removed-at"], "2025-01-01T11:00:00+25:00"),
                ),
                (
                    "moment offset minute",
                    "0.removed-at",
                    set_field([0, "removed-at"], "2025-01-01T11:00:00-08:99"),
                ),
                (
                    "moment midnight fraction",
                    "0.removed-at",
                    set_field([0, "removed-at"], "2025-01-01T24:00:00.001Z"),
                ),
                (
                    "moment day",
                    "0.removed-at",
                    set_field([0, "removed-at"], "2025-02-29T00:00:00Z"),
                ),
                ("nonnegative index", "0.index", set_field([0, "index"], -1)),
                (
                    "bad source path",
                    "0.files.0.original",
                    set_field(
                        [0, "files"],
                        [{"original": "Bills/.hidden", "stored": "not a trash path"}],
                    ),
                ),
                (
                    "bad stored path",
                    "0.files.0.stored",
                    set_field(
                        [0, "files"],
                        [
                            {
                                "original": "Bills/receipt",
                                "stored": "data/trash-files/example",
                            }
                        ],
                    ),
                ),
                (
                    "evidence path mapping",
                    "0.files",
                    set_field([0, "entry", "evidence"], ["Bills/fictional.md"]),
                    r"evidence must map every",
                ),
                (
                    "nested rule validation",
                    "0.rule-changes.0.before.postings",
                    set_field(
                        [0, "rule-changes"],
                        [
                            dict(
                                id="f" * 16,
                                before=dict(
                                    store.read_json(self.root / self.forecast_path)[0],
                                    postings=[],
                                ),
                                after=None,
                            )
                        ],
                    ),
                ),
            ],
        )

    def test_extension_definition_and_dynamic_fields(self):
        extension = "extensions/learning.json"
        self.matrix(
            extension,
            [
                (
                    "extension name format",
                    "name",
                    set_field(["name"], "Wrong_name"),
                    r"name",
                ),
                (
                    "definition name matches file",
                    "name",
                    set_field(["name"], "different"),
                    r"match the file name",
                ),
                (
                    "extension needs fields",
                    "fields",
                    set_field(["fields"], {}),
                    r"fields",
                ),
                (
                    "definition field kind",
                    "fields.course.ChoiceField.type",
                    set_field(["fields", "course", "type"], "unknown"),
                    r"fields.course.ChoiceField.type",
                ),
                (
                    "definition field filled-by",
                    "fields.course.ChoiceField.type",
                    set_field(["fields", "course", "filled-by"], "any"),
                    r"fields.course.PlainField.filled-by",
                ),
                (
                    "choice options required",
                    "fields.level.ChoiceField.values",
                    set_field(["fields", "level", "values"], []),
                    r"fields.level.ChoiceField.values",
                ),
                (
                    "choice options unique",
                    "fields.level.ChoiceField.values",
                    set_field(["fields", "level", "values"], ["a", "a"]),
                    r"fields.level.ChoiceField.values",
                ),
                (
                    "tags unique",
                    "",
                    set_field(["fields", "course", "journal-tag"], "learning-level"),
                    r"journal tags must differ",
                ),
                (
                    "reserved tag",
                    "",
                    set_field(["fields", "course", "journal-tag"], "amount"),
                    r"journal tags clash with core labels",
                ),
            ],
        )
        empty = dict.fromkeys(store.read_json(self.root / extension)["fields"])
        cases = [
            ("text", "course", "one\ntwo"),
            ("decimal", "hours", 2.0),
            ("choice", "level", "sometimes"),
            ("whole-number bool", "sessions", True),
            ("whole-number negative", "sessions", -1),
            ("yes-no", "certificate", 1),
            ("date", "next-session", "2025-02-29"),
            ("unknown field", "stray", "not defined"),
        ]
        self.matrix(
            self.entries_path,
            [
                (
                    name,
                    f"0.extensions.learning.{field}",
                    set_field([0, "extensions", "learning"], {**empty, field: value}),
                )
                for name, field, value in cases
            ]
            + [
                (
                    "all-null group",
                    "0.extensions.learning",
                    set_field([0, "extensions", "learning"], empty),
                ),
                (
                    "missing group field",
                    "0.extensions.learning.sessions",
                    set_field(
                        [0, "extensions", "learning"],
                        {key: val for key, val in empty.items() if key != "sessions"},
                    ),
                ),
                (
                    "unlisted group",
                    "0.extensions.extra",
                    set_field([0, "extensions", "extra"], None),
                    r"groups that differ",
                ),
                (
                    "listed group required",
                    "0.extensions.learning",
                    delete_field([0, "extensions", "learning"]),
                    r"groups that differ",
                ),
            ],
        )

    def test_manifest_and_duplicate_keys(self):
        self.matrix(
            "ledger.json",
            [
                (
                    "format type",
                    "format",
                    set_field(["format"], True),
                    r"ledger format",
                ),
                ("old format", "format", set_field(["format"], 1), r"upgrade-ledger"),
                (
                    "new format",
                    "format",
                    set_field(["format"], 3),
                    r"newer AgentExpense",
                ),
                ("uuid", "id", set_field(["id"], "not a uuid"), r"ledger\.json\.id"),
                (
                    "name has content",
                    "name",
                    set_field(["name"], " \u0085"),
                    r"ledger\.json\.name",
                ),
                (
                    "default currency code",
                    "defaultCurrency",
                    set_field(["defaultCurrency"], "U SD"),
                    r"ledger\.json\.defaultCurrency",
                ),
                (
                    "locale syntax",
                    "locale",
                    set_field(["locale"], "en-!"),
                    r"ledger\.json\.locale",
                ),
                (
                    "calendar start date",
                    "startDate",
                    set_field(["startDate"], "2025-02-29"),
                    r"ledger\.json\.startDate",
                ),
                (
                    "weekly review strict bool",
                    "modules.weeklyReview",
                    set_field(["modules"], {"weeklyReview": 0}),
                    r"modules\.weeklyReview",
                ),
                (
                    "weekly review day variant",
                    "modules.weeklyReviewDay",
                    set_field(["modules"], {"weeklyReviewDay": "Today"}),
                    r"modules\.weeklyReviewDay",
                ),
                (
                    "weekly review day date",
                    "modules.weeklyReviewEnabledOn",
                    set_field(["modules"], {"weeklyReviewEnabledOn": "2026-11-31"}),
                    r"modules\.weeklyReviewEnabledOn",
                ),
                (
                    "investment false or object",
                    "modules.investments",
                    set_field(["modules"], {"investments": True}),
                    r"modules\.investments",
                ),
                (
                    "nullable history path has content",
                    "modules.history.oldLedger",
                    set_field(["modules"], {"history": {"oldLedger": ""}}),
                    r"history\.oldLedger",
                ),
                (
                    "extensions name format",
                    "extensions",
                    set_field(["extensions"], {"CAPS": {"ask": False}}),
                    r"ledger\.json\.extensions",
                ),
                (
                    "extensions ask required",
                    "extensions.learning.ask",
                    set_field(["extensions", "learning"], {}),
                    r"ledger\.json\.extensions.*missing ask",
                ),
                (
                    "missing extension definition",
                    "extensions.missing",
                    set_field(["extensions", "missing"], {"ask": True}),
                    r"extensions/missing.json is missing",
                ),
                (
                    "nullable review key has content",
                    "review.storageKey",
                    set_field(["review"], {"storageKey": ""}),
                    r"ledger\.json\.review\.storageKey",
                ),
                (
                    "retention limit choice",
                    "retention.delete_days",
                    set_field(
                        ["retention"],
                        {"delete_days": 2, "trash_days": 7, "saved_hours": 24},
                    ),
                    r"retention\.delete_days",
                ),
                (
                    "audit boundary hex",
                    "auditStart.after",
                    set_field(["auditStart"], {"after": "f" * 39}),
                    r"auditStart\.after",
                ),
                (
                    "closed top-level manifest",
                    "unused",
                    set_field(["unused"], 5),
                    r"ledger\.json.*unexpected unused",
                ),
            ],
        )
        file = self.root / self.accounts_path
        text = file.read_text()
        file.write_text(
            text.replace('"commodities":', '"commodit\\u0069es": [], "commodities":', 1)
        )
        with self.assertRaisesRegex(
            ValueError, "data/accounts.json.*Duplicate JSON key.*commodities"
        ):
            store.load(self.root)
        with self.assertRaisesRegex(
            ValueError, "data/accounts.json:commodities:.*Duplicate JSON key"
        ):
            self.load(self.root)

    def test_cross_document_points_and_bounds(self):
        rows = store.read_json(self.root / self.entries_path)
        points_name, points = next(
            (name, info["currency"])
            for name, info in store.read_json(self.root / self.accounts_path)[
                "accounts"
            ].items()
            if info.get("kind") == "points"
        )
        bank = next(
            name
            for name, info in store.read_json(self.root / self.accounts_path)[
                "accounts"
            ].items()
            if info.get("kind") == "bank"
        )
        index = next(
            i
            for i, row in enumerate(rows)
            if row["postings"][0]["account"] == points_name
        )
        amount, counter = rows[index]["postings"]
        original = rows[index]
        code = rows[0]["postings"][0]["commodity"]
        self.invalid(
            self.accounts_path,
            set_field(["accounts", bank, "currency"], points),
            f"accounts.{bank}.currency",
            r"points code must be distinct",
        )
        self.invalid(
            self.accounts_path,
            set_field(["accounts", points_name, "statement"], {}),
            f"accounts.{points_name}.statement",
        )
        message = "Points codes must use uppercase ASCII letters ending in PTS, such as FERNPTS."
        python_error, rust_error = self.invalid(
            self.accounts_path,
            set_field(["accounts", points_name, "currency"], "FERN"),
            f"accounts.{points_name}.currency",
        )
        self.assertIn(message, str(python_error))
        self.assertEqual(str(python_error), str(rust_error))
        self.invalid(
            self.forecast_path,
            set_field([0, "postings"], [dict(amount, **{"assert": None}), counter]),
            "0.postings.0.commodity",
            r"recurring rules cannot include points",
        )
        p = lambda n, unit, **fields: dict(amount, amount=n, commodity=unit, **fields)
        self.matrix(
            self.entries_path,
            [
                (
                    "fractional points quantity",
                    f"{index}.postings.0.amount",
                    set_field(
                        [index, "postings"],
                        [dict(amount, amount="1.25"), dict(counter, amount="-1.25")],
                    ),
                    r"points postings and balances must use whole points",
                ),
                (
                    "fractional points balance",
                    f"{index}.postings.0.amount",
                    set_field([index, "postings", 0, "assert", "amount"], "1000.25"),
                    r"points postings and balances must use whole points",
                ),
                (
                    "points need counterpart",
                    f"{index}.postings.1.account",
                    set_field([index, "postings", 1, "account"], "Income:Fictional"),
                    r"points must use a points account",
                ),
                (
                    "points as cost currency",
                    f"{index}.postings.0.cost.commodity",
                    set_field(
                        [index, "postings"],
                        [
                            p(
                                "1.00",
                                code,
                                cost=dict(amount="1.00", commodity=points, per="total"),
                            ),
                            dict(counter, amount="-1.00"),
                        ],
                    ),
                    r"points cannot be a cost currency",
                ),
                (
                    "incoming points with cost",
                    f"{index}.postings.0.cost",
                    set_field(
                        [index, "postings"],
                        [
                            p(
                                "1.00",
                                points,
                                cost=dict(amount="1.00", commodity=code, per="total"),
                            ),
                            dict(counter, amount="-1.00", commodity=code),
                        ],
                    ),
                    r"only outgoing points",
                ),
                (
                    "assertion in another currency",
                    f"{index}.postings.0.assert.commodity",
                    set_field([index, "postings", 0, "assert", "commodity"], "XYZ"),
                    r"assertion must use its account currency",
                ),
                (
                    "entry date order",
                    f"{index}.date",
                    set_field([index, "date"], "2026-01-01"),
                    r"dates out of order",
                ),
            ],
        )
        self.assertNotEqual(original["date"], "2026-01-01")
        rows[index]["postings"][0]["assert"]["amount"] = "1" * 29 + ".00"
        write(self.root / self.entries_path, rows)
        with self.assertRaises(InvalidOperation):
            store.load(self.root)
        with self.assertRaisesRegex(
            ValueError, rf"{self.entries_path}:{index}\.postings\.0\.assert\.amount:"
        ):
            self.load(self.root)

    def test_extension_order_and_tag_ownership(self):
        path = "extensions/learning.json"
        manifest_path = self.root / "ledger.json"
        own_path = self.root / path
        other_path = self.root / "extensions/second.json"
        definition = store.read_json(own_path)
        manifest = store.read_json(manifest_path)
        manifest["extensions"]["second"] = {"ask": False}
        write(manifest_path, manifest)
        field = definition["fields"]["course"]
        write(
            other_path,
            dict(
                name="second",
                description="Second fictional extension",
                fields={"item": field},
            ),
        )
        with self.assertRaisesRegex(ValueError, 'clashes with extension "learning"'):
            store.load(self.root)
        with self.assertRaisesRegex(
            ValueError,
            'extensions/second.json:fields:.*clashes with extension "learning"',
        ):
            self.load(self.root)

        write(
            other_path,
            dict(
                name="second",
                description="Second fictional extension",
                fields={"item": dict(field, **{"journal-tag": "second-item"})},
            ),
        )
        entries_path = self.root / self.entries_path
        entries = store.read_json(entries_path)
        trash_path = self.root / self.trash_path
        trash = store.read_json(trash_path)
        for entry in [*entries, *(item["entry"] for item in trash)]:
            entry["extensions"]["second"] = None
        write(entries_path, entries)
        write(trash_path, trash)
        self.assertEqual(
            self.load(self.root).entries(), store.entries(store.load(self.root))
        )
        self.invalid(
            self.entries_path,
            set_field(
                [0, "extensions"],
                {"second": None, "learning": entries[0]["extensions"]["learning"]},
            ),
            "0.extensions",
            r"groups that differ",
        )
        self.invalid(
            self.entries_path,
            set_field([0, "extensions", "held"], {"sample": "reading"}),
            "0.extensions.held",
            r'entries hold values of the extension "held"',
        )

    def test_manifest_enum_quirk_and_bill_due_override(self):
        path = self.root / "ledger.json"
        manifest = store.read_json(path)
        manifest.pop("modules", None)
        manifest.pop("review", None)
        manifest["retention"] = dict(delete_days=True, trash_days=7.0, saved_hours=24)
        write(path, manifest)
        path = self.root / self.forecast_path
        forecast = store.read_json(path)
        rule = forecast[0]
        rule["amount"] = "varies"
        rule["bill"] = dict(
            amount="8.50",
            received=rule["date"],
            occurrence=rule["date"],
            evidence=[],
            **{"pay-by": "2099-01-01"},
        )
        write(path, forecast)
        rust = self.load(self.root)
        self.assertEqual(rust.manifest(), read_manifest(self.root))
        self.assertEqual(rust.rule_list(), PythonProjections(self.root).rule_list())
        self.assertEqual(rust.rule_list()[0]["next_due"], "2099-01-01")

    def test_cross_document_filenames_statements_investments_and_trash(self):
        original_path = self.root / self.entries_path
        bad_path = original_path.with_name("not-a-year.json")
        original_path.rename(bad_path)
        try:
            with self.assertRaisesRegex(
                ValueError, "Not a calendar-year filename: not-a-year.json"
            ):
                store.load(self.root)
            with self.assertRaisesRegex(
                ValueError, r"data/expenses/not-a-year\.json::"
            ):
                self.load(self.root)
        finally:
            bad_path.rename(original_path)

        statements = store.read_json(self.root / self.statements_path)
        earlier = dict(
            bank_statement(), id="c" * 16, start="2026-01-01", end="2026-01-31"
        )
        self.invalid(
            self.statements_path,
            lambda data: data.append(earlier),
            f"{len(statements)}.end",
            r"statements out of end-date order",
        )

        accounts_path = self.root / self.accounts_path
        accounts = store.read_json(accounts_path)
        rows = store.read_json(original_path)
        investment = "Assets:Investments:Fictional"
        bank, code = next(
            (name, info["currency"])
            for name, info in accounts["accounts"].items()
            if info.get("kind") == "bank"
        )
        accounts["accounts"][investment] = dict(
            kind="investment", currency=code, label=None, aliases=[], statement=None
        )
        write(accounts_path, accounts)
        posting = rows[0]["postings"][0]
        self.matrix(
            self.entries_path,
            [
                (
                    "account currency mismatch",
                    "0.postings.0.commodity",
                    set_field(
                        [0, "postings"],
                        [
                            dict(
                                posting,
                                account=bank,
                                amount="1.00",
                                commodity="BENCHFUND",
                                cost=None,
                                **{"assert": None},
                            ),
                            dict(
                                posting,
                                account="Equity:Opening Balances",
                                amount="-1.00",
                                commodity="BENCHFUND",
                                cost=None,
                                **{"assert": None},
                            ),
                        ],
                    ),
                    r"must use its account currency",
                ),
                (
                    "investment units need money cost",
                    "0.postings.0.cost",
                    set_field(
                        [0, "postings"],
                        [
                            dict(
                                posting,
                                account=investment,
                                amount="1.00",
                                commodity="BENCHFUND",
                                cost=None,
                                **{"assert": None},
                            ),
                            dict(
                                posting,
                                account="Equity:Opening Balances",
                                amount="-1.00",
                                commodity="BENCHFUND",
                                cost=None,
                                **{"assert": None},
                            ),
                        ],
                    ),
                    r"investment units need a cost in a currency",
                ),
            ],
        )

        source = "Bills/folder/../fictional.md"
        self.matrix(
            self.trash_path,
            [
                (
                    "Trash entry ID unique",
                    "1.entry.id",
                    lambda data: data.append(dict(data[0], id="e" * 32)),
                    r"Trash entries must be unique",
                ),
                (
                    "Trash operation ID unique",
                    "1.id",
                    lambda data: data.append(
                        dict(data[0], entry=dict(data[0]["entry"], id="d" * 16))
                    ),
                    r"Trash operation IDs must be unique",
                ),
                (
                    "Trash files stay in operation folder",
                    "0.files.0",
                    lambda data: data[0].update(
                        entry=dict(data[0]["entry"], evidence=["Bills/fictional.md"]),
                        files=[
                            {
                                "original": "Bills/fictional.md",
                                "stored": f"data/trash-files/{'e' * 32}/fictional.md",
                            }
                        ],
                    ),
                    r"Trash files must stay inside their operation folder",
                ),
                (
                    "Trash original path stays inside Bills",
                    "0.files.0",
                    lambda data: data[0].update(
                        entry=dict(data[0]["entry"], evidence=[source]),
                        files=[
                            {
                                "original": source,
                                "stored": f"data/trash-files/{'f' * 32}/fictional.md",
                            }
                        ],
                    ),
                    r"Trash files must stay inside their operation folder",
                ),
                (
                    "Trash kept paths stay inside Bills",
                    "0.kept.0.path",
                    lambda data: data[0].update(
                        entry=dict(data[0]["entry"], evidence=[source]),
                        kept=[{"path": source, "citations": 1}],
                    ),
                    r"Kept Trash evidence must stay inside Bills",
                ),
            ],
        )
