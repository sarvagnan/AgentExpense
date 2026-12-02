"""Byte parity for the Rust formatter and the Python format 2 store."""

import json
import os
from pathlib import Path
import sys
import unittest


APPLICATION = Path(__file__).resolve().parents[2]
FIXTURES = APPLICATION / "fixtures/ledgers"


class CanonicalParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            from agentexpense_core import canonical_text as rust
        except ModuleNotFoundError as error:
            if (
                error.name != "agentexpense_core"
                or os.environ.get("AGENTEXPENSE_REQUIRE_CORE") == "1"
            ):
                raise
            raise unittest.SkipTest(
                "Rust wheel is missing from the server environment. Run make core."
            ) from error

        sys.path.insert(0, str(APPLICATION / "scripts/ledger"))
        from store import canonical_text as python

        cls.rust = staticmethod(rust)
        cls.python = staticmethod(python)

    def assert_parity(self, value):
        for flat in (True, False):
            with self.subTest(flat=flat):
                self.assertEqual(
                    self.rust(value, flat=flat).encode("utf-8"),
                    self.python(value, flat=flat).encode("utf-8"),
                )

    def test_every_fixture_document(self):
        personas = sorted(
            path for path in FIXTURES.iterdir() if (path / "ledger.json").is_file()
        )
        self.assertTrue(personas)
        for persona in personas:
            paths = [persona / "ledger.json"]
            for folder in ("data", "extensions"):
                paths.extend(sorted((persona / folder).rglob("*.json")))
            for path in paths:
                with self.subTest(document=path.relative_to(FIXTURES)):
                    self.assert_parity(json.loads(path.read_text(encoding="utf-8")))
            for path in sorted((persona / "data/additions").glob("*.jsonl")):
                for number, line in enumerate(
                    path.read_text(encoding="utf-8").split("\n"), 1
                ):
                    if line.strip():
                        with self.subTest(
                            document=path.relative_to(FIXTURES), line=number
                        ):
                            self.assert_parity(json.loads(line))

    def test_scalar_encoding_and_compact_children(self):
        self.assert_parity(
            {
                'é\n"': ["\u001f𝄞\\", 10**80, -0.0, 1e-7, True, False, None],
                "postings": [
                    {
                        "amount": "123456789012345678901234567890.000000001",
                        "cost": {"amount": "-0.0000", "notes": ["one", "two"]},
                    }
                ],
                "plain": {"empty list": [], "empty object": {}},
            }
        )
        for value in (None, [], {}, "", "café", -1e-7, {"postings": []}):
            with self.subTest(value=value):
                self.assert_parity(value)

    def test_rejects_nonfinite_numbers(self):
        for value in (float("nan"), float("inf"), -float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.rust({"amount": value})
