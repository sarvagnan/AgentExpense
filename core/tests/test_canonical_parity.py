"""Byte-stable encoding for the Rust formatter."""

import json
import unittest

from test_store_parity import FIXTURES, rust_module, store


class CanonicalParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rust = staticmethod(rust_module().canonical_text)

    def test_fixture_documents_match_checked_in_bytes(self):
        for root in sorted(FIXTURES.iterdir()):
            manifest = root / "ledger.json"
            if not manifest.is_file():
                continue
            for path in [manifest, *sorted((root / "data").rglob("*.json"))]:
                with self.subTest(document=path.relative_to(FIXTURES)):
                    self.assertEqual(
                        store.serialize(path, store.read_json(path), root).encode(
                            "utf-8"
                        ),
                        path.read_bytes(),
                    )

    def test_fixture_audit_lines_match_checked_in_bytes(self):
        from audit import line_bytes

        for root in sorted(FIXTURES.iterdir()):
            for path in sorted((root / "data/additions").glob("*.jsonl")):
                with self.subTest(document=path.relative_to(FIXTURES)):
                    self.assertEqual(
                        b"".join(
                            line_bytes(json.loads(line))
                            for line in path.read_bytes().splitlines()
                            if line.strip()
                        ),
                        path.read_bytes(),
                    )

    def test_scalar_encoding_and_compact_children(self):
        value = {
            "name": "café ♫",
            "scalars": [True, False, None, 1e-7, -0.0, "a\nb"],
            "postings": [{"amount": "-0.100", "cost": {"amount": "2.00"}}],
            "plain": {"empty list": [], "empty object": {}},
        }
        compact = """{
  "name": "café ♫",
  "scalars": [
    true,
    false,
    null,
    1e-07,
    -0.0,
    "a\\nb"
  ],
  "postings": [
    {"amount": "-0.100", "cost": {"amount": "2.00"}}
  ],
  "plain": {"empty list": [], "empty object": {}}
}
"""
        expanded = compact.replace(
            '  "plain": {"empty list": [], "empty object": {}}',
            '  "plain": {\n    "empty list": [],\n    "empty object": {}\n  }',
        )
        self.assertEqual(self.rust(value, flat=True), compact)
        self.assertEqual(self.rust(value, flat=False), expanded)
        self.assertEqual(self.rust(10**80), "1" + "0" * 80 + "\n")
        self.assertEqual(self.rust("\x1f𝄞"), '"\\u001f𝄞"\n')

    def test_rejects_nonfinite_numbers(self):
        for value in (float("nan"), float("inf"), -float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.rust({"amount": value})
