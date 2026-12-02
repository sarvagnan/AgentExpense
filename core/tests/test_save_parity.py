"""Compare the save gate with the reference, including refusal payloads."""

from copy import deepcopy
from pathlib import Path
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_store_parity import APPLICATION, FIXTURES, rust_module

sys.path.insert(0, str(APPLICATION / "scripts/ledger/tests"))

from check_store import check_card_statements
from incremental_check import LedgerIndex
from ledger_manifest import read_manifest
from save_checks import SaveChecks
from store import dump, empty_entry, entries, load_parsed, posting, read_json
import test_bank_statements
from test_strict_check import BANK_CHECKS, CONTROLS, MUTATIONS, STORE_CHECKS, Base


def verdict(function):
    try:
        function()
    except (ValueError, RuntimeError) as error:
        return (
            type(error).__name__,
            str(error),
            getattr(error, "kind", None),
            getattr(error, "refusal", None),
            getattr(error, "problems", None),
        )
    return None


class SaveParity(Base):
    @classmethod
    def setUpClass(cls):
        cls.rust = rust_module()
        super().setUpClass()

    def pair(self, root, baseline=None):
        def check():
            gate = SaveChecks(baseline)
            return gate.run(
                root, load_parsed(root), {}, lambda *args: None
            ), gate.validated

        with patch.dict(os.environ, EXPENSES_CORE="0"):
            expected = verdict(check)
        with (
            patch.dict(os.environ, EXPENSES_CORE="1"),
            patch("save_checks.log.warning") as fallback,
        ):
            gate = SaveChecks(baseline)
            actual = verdict(
                lambda: gate.run(root, load_parsed(root), {}, lambda *args: None)
            )
            self.assertEqual(actual, expected)
            fallback.assert_not_called()
            if actual is None:
                self.assertIsNotNone(gate.validated)
            return actual, gate.validated

    def test_existing_mutations_keep_the_exact_verdict_and_payload(self):
        ledger = self.copy("reference")
        _, native = self.pair(ledger.root)
        base = {
            path.relative_to(ledger.root): value
            for path, value in load_parsed(ledger.root)[0].items()
        }
        cases = [(name, case[-1]) for name, *case in MUTATIONS]
        cases += [(name, mutate) for name, mutate, _ in STORE_CHECKS] + CONTROLS

        def combined(ledger):
            ledger.assertion()[3]["assert"]["amount"] = "1.00"
            ledger.plain()["postings"][1]["notes"] = ["paid [2/30]"]

        for number, (name, mutate) in enumerate(
            [*cases, ("assertion with another problem", combined)]
        ):
            with self.subTest(mutation=name):
                ledger = self.copy(f"candidate-{number}")
                baseline = LedgerIndex(
                    {ledger.root / path: value for path, value in base.items()},
                    ledger.root,
                    native=native,
                )
                mutate(ledger)
                ledger.write()
                full, _ = self.pair(ledger.root)
                incremental, _ = self.pair(ledger.root, baseline)
                self.assertEqual(full, incremental)

    def test_bank_membership_and_row_date_refusals(self):
        fixture = test_bank_statements.BankMembershipTests(
            "test_membership_totals_and_assertion"
        )
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        (fixture.root / "Bills").mkdir()
        (fixture.root / "Bills/bank.csv").write_text("Fictional statement\n")
        documents = fixture.documents()
        root = fixture.root.resolve()
        absolute = {path.resolve(): value for path, value in documents.items()}
        manifest = read_manifest(root)
        native = self.rust.save_documents(
            root,
            APPLICATION,
            {
                path.relative_to(root).as_posix(): value
                for path, value in absolute.items()
            },
            manifest.get("startDate"),
        )
        self.assertEqual(
            native.membership(None)["result"], check_card_statements(absolute, root)
        )

        statement_path = root / "data/card-statements.json"
        year = root / "data/expenses/2026.json"
        _, state = self.pair(root)
        baseline = LedgerIndex(absolute, root, native=state)
        for name, change, _ in [
            *BANK_CHECKS,
            ("late row", lambda s, rows: s["members"][0].update(date="2026-01-29"), ""),
        ]:
            with self.subTest(mutation=name):
                summary, rows = (
                    deepcopy(absolute[statement_path][0]),
                    deepcopy(absolute[year]),
                )
                change(summary, rows)
                dump(statement_path, [summary], root=root)
                dump(year, rows, root=root)
                full, _ = self.pair(root)
                incremental, _ = self.pair(root, baseline)
                self.assertEqual(full, incremental)

    def test_mixed_candidates_for_each_fixture_and_generated_ledger(self):
        for source in [*sorted(FIXTURES.iterdir()), self.base]:
            with (
                self.subTest(ledger=source.name),
                tempfile.TemporaryDirectory(dir=self.folder) as folder,
            ):
                root = Path(folder).resolve() / "ledger"
                shutil.copytree(
                    source,
                    root,
                    ignore=shutil.ignore_patterns(".lock", "drafts", ".git", ".jj"),
                )
                base_documents, _ = load_parsed(root)
                _, state = self.pair(root)
                baseline = LedgerIndex(base_documents, root, native=state)
                manifest = read_json(root / "ledger.json")
                currency = manifest["defaultCurrency"]
                declarations = deepcopy(base_documents[root / "data/accounts.json"])
                for name in ("Expenses:Fictional test", "Income:Fictional test"):
                    declarations["accounts"][name] = (
                        {}
                        if name.startswith("Income")
                        else {"category": "Fictional test"}
                    )
                if currency not in declarations["commodities"]:
                    declarations["commodities"].append(currency)
                dump(root / "data/accounts.json", declarations)

                actual = entries(base_documents)
                day = max("2026-01-01", actual[-1]["date"] if actual else "")
                path = root / "data/expenses" / f"{day[:4]}.json"
                path.parent.mkdir(exist_ok=True)
                rows = deepcopy(base_documents.get(path, []))
                entry = empty_entry(
                    root,
                    id="c7" * 8,
                    date=day,
                    description="Fictional save",
                    postings=[
                        posting("Expenses:Fictional test", "1.00", currency),
                        posting("Income:Fictional test", "-1.00", currency),
                    ],
                )
                for operation in ("add", "edit", "delete", "restore", "settings"):
                    with self.subTest(operation=operation):
                        if operation in ("add", "restore"):
                            rows.append(entry)
                        elif operation == "edit":
                            entry["description"] += " checked"
                        elif operation == "delete":
                            rows.pop()
                        else:
                            manifest["name"] += " checked"
                            dump(root / "ledger.json", manifest)
                        dump(path, rows)
                        full, _ = self.pair(root)
                        incremental, state = self.pair(root, baseline)
                        self.assertEqual(incremental, full)
                        self.assertIsNone(full)
                        baseline = LedgerIndex(
                            load_parsed(root)[0], root, previous=baseline, native=state
                        )

    def test_core_error_logs_once_and_python_still_refuses(self):
        ledger = self.copy("fallback")
        ledger.plain()["postings"][1]["notes"] = ["paid [2/30]"]
        ledger.write()
        checks = SaveChecks()
        args = (ledger.root, load_parsed(ledger.root), None, lambda *args: None)
        with patch.dict(os.environ, EXPENSES_CORE="0"):
            expected = verdict(lambda: checks.run(*args))
        self.assertEqual(expected[2], "parseable")
        with (
            patch.dict(os.environ, EXPENSES_CORE="1"),
            patch.object(
                self.rust, "save_documents", side_effect=RuntimeError("injected")
            ),
        ):
            with self.assertLogs("save_checks", level="WARNING") as logs:
                self.assertEqual(verdict(lambda: checks.run(*args)), expected)
            self.assertEqual(len(logs.output), 1)
        self.assertIsNone(checks.validated)

    def test_decimal_exponent_fallback_keeps_underflow_refusal(self):
        with tempfile.TemporaryDirectory(dir=self.folder) as folder:
            root = Path(folder).resolve() / "ledger"
            shutil.copytree(FIXTURES / "empty", root)
            path = root / "data/accounts.json"
            declarations = read_json(path)
            commodity = read_manifest(root)["defaultCurrency"]
            declarations["commodities"] = [commodity]
            declarations["accounts"] = {
                "Expenses:Fictional test": {"category": None},
                "Income:Fictional test": {},
            }
            dump(path, declarations)
            tiny = "0." + "0" * 1_000_199 + "1"
            row = empty_entry(
                root,
                id="d1" * 8,
                date="2026-01-01",
                description="Fictional rounding edge",
                postings=[
                    posting(
                        "Expenses:Fictional test",
                        tiny,
                        commodity,
                        assertion={"amount": tiny, "commodity": commodity},
                    ),
                    posting("Income:Fictional test", "-" + tiny, commodity),
                ],
            )
            path = root / "data/expenses/2026.json"
            path.parent.mkdir(exist_ok=True)
            dump(path, [row])
            checks = SaveChecks()
            args = (root, load_parsed(root), None, lambda *args: None)
            with patch.dict(os.environ, EXPENSES_CORE="0"):
                expected = verdict(lambda: checks.run(*args))
            self.assertEqual(expected[2], "assertions")
            with (
                patch.dict(os.environ, EXPENSES_CORE="1"),
                self.assertLogs("save_checks", level="WARNING") as logs,
            ):
                self.assertTrue(verdict(lambda: checks.run(*args)) == expected)
            self.assertEqual(len(logs.output), 1)
            self.assertIsNone(checks.validated)
