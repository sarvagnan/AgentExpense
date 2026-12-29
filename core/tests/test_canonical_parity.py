"""Byte parity for the Rust formatter and the Python format 2 store."""

import json
import unittest

from test_store_parity import FIXTURES, rust_module, store


class CanonicalParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rust = staticmethod(rust_module().canonical_text)

    def assert_parity(self, value):
        for flat in (True, False):
            with self.subTest(flat=flat):
                self.assertEqual(
                    self.rust(value, flat=flat).encode("utf-8"),
                    (store._render_canonical(value, 0, flat) + "\n").encode("utf-8"),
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
