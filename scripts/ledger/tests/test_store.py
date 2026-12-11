import os

"""Canonical JSON publication must remain readable during a concurrent write."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from store import canonical_text, dump, read_json


class PublicationTests(unittest.TestCase):
    def test_readers_keep_the_previous_document_until_publication(self):
        with tempfile.TemporaryDirectory(
            dir=os.environ.get("EXPENSES_TEST_TMP", "/tmp")
        ) as folder:
            target = Path(folder) / "accounts.json"
            previous, updated = {"accounts": {"Old": {}}}, {"accounts": {"New": {}}}
            target.write_text(canonical_text(previous))
            target.chmod(0o640)
            observed = []

            def paused_write(path, text, encoding=None):
                # This is the real truncate-before-write boundary, not a timing
                # window: a concurrent reader runs while the writer is paused.
                with path.open("w", encoding=encoding) as handle:
                    observed.append(read_json(target))
                    return handle.write(text)

            with patch.object(Path, "write_text", paused_write):
                dump(target, updated)
            self.assertEqual(observed, [previous])
            self.assertEqual(read_json(target), updated)
            # Not a store document (no data/ parent): the plain layout, no model.
            self.assertEqual(target.read_text(), canonical_text(updated, flat=False))
            self.assertEqual(target.stat().st_mode & 0o777, 0o640)
            self.assertEqual(list(Path(folder).iterdir()), [target])


from test_ledger import Fixture, entry, write
from store import load
from generate_ledger import render


class DuplicateLinkTests(Fixture):
    def test_canonical_pair_validation_and_unchanged_journal(self):
        rows = [entry(), entry(identity="0000000000000002")]
        dump(self.year, rows)
        before = render(load(self.root), self.root)
        rows[0]["possible-duplicate-of"] = [
            dict(id=rows[1]["id"], reason="amount-date-gap")
        ]
        dump(self.year, rows)
        self.assertEqual(render(load(self.root), self.root), before)
        self.assertLess(
            canonical_text(rows).index("possible-duplicate-of"),
            canonical_text(rows).index("postings"),
        )
        for links in (
            [dict(id=rows[0]["id"], reason="dissimilar-name")],
            [dict(id="f" * 16, reason="amount-date-gap")],
            [dict(id=rows[1]["id"], reason="unknown")],
            rows[0]["possible-duplicate-of"] * 2,
        ):
            rows[0]["possible-duplicate-of"] = links
            write(self.year, rows)
            with self.assertRaises(ValueError):
                load(self.root)
        rows[0]["possible-duplicate-of"] = []
        rows[1]["possible-duplicate-of"] = [
            dict(id=rows[0]["id"], reason="amount-date-gap")
        ]
        write(self.year, rows)
        with self.assertRaisesRegex(ValueError, "greater than the entry ID"):
            load(self.root)


FIXTURES = Path(__file__).resolve().parents[3] / "fixtures/ledgers"


@unittest.skipUnless(
    FIXTURES.is_dir(), "the fixture ledgers are not in this application copy"
)
class RoundTripTests(unittest.TestCase):
    def test_every_fixture_document_round_trips_byte_for_byte(self):
        from store import load, serialize

        for root in sorted(
            path for path in FIXTURES.iterdir() if (path / "ledger.json").is_file()
        ):
            for path, value in load(root).items():
                with self.subTest(
                    ledger=root.name, document=str(path.relative_to(root))
                ):
                    self.assertEqual(
                        serialize(path, value, root), path.read_text(encoding="utf-8")
                    )


class ReadonlyCacheTests(Fixture):
    def test_load_readonly_caches_invalidates_and_stays_isolated_from_load(self):
        from store import load, load_readonly

        first = load_readonly(self.root)
        second = load_readonly(self.root)
        self.assertIs(first, second)
        mutable = load(self.root)
        self.assertIsNot(mutable, first)
        self.assertEqual(mutable, first)
        # Mutating load() output must not affect load_readonly() cache.
        mutable[self.year].append(entry(identity="0000000000000002"))
        self.assertEqual(len(load_readonly(self.root)[self.year]), 1)
        # Writing via dump() invalidates load_readonly() cache.
        dump(self.year, mutable[self.year])
        refreshed = load_readonly(self.root)
        self.assertIsNot(refreshed, first)
        self.assertEqual(len(refreshed[self.year]), 2)

    def test_load_readonly_and_load_parsed_respect_monkeypatched_validate(self):
        import store

        store.load_readonly(self.root)
        calls = []
        original_validate = store.validate

        def counting_validate(*args, **kwargs):
            calls.append(1)
            return original_validate(*args, **kwargs)

        with patch.object(store, "validate", counting_validate):
            store.load_readonly(self.root)
            store.load_parsed(self.root)
        self.assertEqual(len(calls), 2)

    def test_model_memo_file_cache_and_serialize_expenses_round_trip(self):
        import store

        memo = store.ModelMemo()
        store._model_memos[self.root.resolve()] = memo
        try:
            docs_a, _ = store.load_parsed(self.root, readonly=True)
            docs_b, _ = store.load_parsed(self.root, readonly=True)
            self.assertIs(docs_a[self.year], docs_b[self.year])
            mutable, _ = store.load_parsed(self.root)
            self.assertIsNot(mutable[self.year], docs_a[self.year])
            mutable[self.year].append(entry(identity="0000000000000002"))
            dump(self.year, mutable[self.year])
            self.assertEqual(
                self.year.read_text(encoding="utf-8"),
                canonical_text(mutable[self.year]),
            )
            docs_c, _ = store.load_parsed(self.root, readonly=True)
            self.assertEqual(len(docs_c[self.year]), 2)
        finally:
            store._model_memos.pop(self.root.resolve(), None)

    def test_load_readonly_invalidates_on_symlink_target_edit_and_builtin_extension(
        self,
    ):
        import store
        import store_models

        # Replace data/expenses/2026.json with a symlink to an external file.
        external = self.root / "external-2026.json"
        external.write_bytes(self.year.read_bytes())
        self.year.unlink()
        self.year.symlink_to(external)

        first = store.load_readonly(self.root)
        self.assertEqual(len(first[self.year]), 1)
        self.assertIs(store.load_readonly(self.root), first)

        # Edit the symlink target in place without touching the symlink itself.
        updated_rows = [entry(), entry(identity="0000000000000002")]
        external.write_text(canonical_text(updated_rows), encoding="utf-8")
        refreshed = store.load_readonly(self.root)
        self.assertIsNot(refreshed, first)
        self.assertEqual(len(refreshed[self.year]), 2)

        # Changing a built-in extension definition also invalidates load_readonly.
        builtin_dir = self.root / "builtin-extensions"
        builtin_dir.mkdir()
        fuel_def = builtin_dir / "fuel.json"
        fuel_def.write_bytes(store_models.built_in_extension("fuel").read_bytes())
        with patch.object(store_models, "BUILT_IN_EXTENSIONS", builtin_dir):
            before = store.load_readonly(self.root)
            self.assertIs(store.load_readonly(self.root), before)
            fuel_def.write_bytes(fuel_def.read_bytes() + b"\n")
            after = store.load_readonly(self.root)
            self.assertIsNot(after, before)

    def test_format3_projection_complete_marker_validation(self):
        import hashlib
        import json
        from format3_store import (
            NO_EVIDENCE_MARKER,
            PROJECTION_COMPLETE_MARKER,
            _projection_complete,
        )

        gen = self.root / "00000000-0000-0000-0000-000000000001-00000000000000000001"
        gen.mkdir()
        table_bytes = b'{"format":3,"schema_version":3,"tables":{}}'
        journal_bytes = b"; Generated journal\n"
        (gen / "ledger-format3.json").write_bytes(table_bytes)
        (gen / "expense_ledger.ledger").write_bytes(journal_bytes)

        # Missing completion marker must be rejected.
        self.assertFalse(_projection_complete(gen))

        manifest_bytes = b'{"format":2,"name":"Test"}\n'
        (gen / "ledger.json").write_bytes(manifest_bytes)
        (gen / "Bills").mkdir()
        bill_bytes = b"receipt"
        (gen / "Bills" / "receipt.txt").write_bytes(bill_bytes)
        inventory = [
            ("Bills/receipt.txt", len(bill_bytes)),
            ("expense_ledger.ledger", len(journal_bytes)),
            ("ledger-format3.json", len(table_bytes)),
            ("ledger.json", len(manifest_bytes)),
        ]
        marker = {
            "format": 3,
            "mode": "full",
            "ledger_format3_sha256": hashlib.sha256(table_bytes).hexdigest(),
            "journal_sha256": hashlib.sha256(journal_bytes).hexdigest(),
            "file_count": len(inventory),
            "total_bytes": sum(size for _, size in inventory),
            "files": [[rel, size] for rel, size in inventory],
        }
        (gen / PROJECTION_COMPLETE_MARKER).write_text(
            json.dumps(marker), encoding="utf-8"
        )
        self.assertTrue(_projection_complete(gen))

        # Missing ledger.json or evidence file fails validation even if marker/table/journal match.
        (gen / "ledger.json").unlink()
        self.assertFalse(_projection_complete(gen))
        (gen / "ledger.json").write_bytes(manifest_bytes)
        (gen / "Bills" / "receipt.txt").unlink()
        self.assertFalse(_projection_complete(gen))
        (gen / "Bills" / "receipt.txt").write_bytes(bill_bytes)
        self.assertTrue(_projection_complete(gen))

        # Truncating ledger-format3.json fails validation.
        (gen / "ledger-format3.json").write_bytes(b"")
        self.assertFalse(_projection_complete(gen))
        (gen / "ledger-format3.json").write_bytes(table_bytes)
        self.assertTrue(_projection_complete(gen))

        # Mismatched .no-evidence marker fails validation.
        (gen / NO_EVIDENCE_MARKER).write_bytes(b"")
        self.assertFalse(_projection_complete(gen))
        (gen / PROJECTION_COMPLETE_MARKER).write_text(
            json.dumps({**marker, "mode": "no-evidence"}), encoding="utf-8"
        )
        self.assertTrue(_projection_complete(gen))

        # Warm cache hit skips re-hashing when marker, table, journal, and full tree are intact.
        with patch(
            "format3_store.Compatibility.file_sha256",
            side_effect=AssertionError("should use verified projection cache"),
        ):
            self.assertTrue(_projection_complete(gen, use_cache=True))

        # Warm cache must reject deleted receipt, truncated journal, extra file, or symlinked parent.
        (gen / "Bills" / "receipt.txt").unlink()
        self.assertFalse(_projection_complete(gen, use_cache=True))
        (gen / "Bills" / "receipt.txt").write_bytes(bill_bytes)
        self.assertTrue(_projection_complete(gen, use_cache=True))

        (gen / "expense_ledger.ledger").write_bytes(b"")
        self.assertFalse(_projection_complete(gen, use_cache=True))
        (gen / "expense_ledger.ledger").write_bytes(journal_bytes)
        self.assertTrue(_projection_complete(gen, use_cache=True))

        extra = gen / "extra.json"
        extra.write_bytes(b"[]")
        self.assertFalse(_projection_complete(gen, use_cache=True))
        extra.unlink()
        self.assertTrue(_projection_complete(gen, use_cache=True))

        real_bills = gen.parent / "external-bills"
        real_bills.mkdir()
        (real_bills / "receipt.txt").write_bytes(bill_bytes)
        (gen / "Bills" / "receipt.txt").unlink()
        (gen / "Bills").rmdir()
        (gen / "Bills").symlink_to(real_bills)
        self.assertFalse(_projection_complete(gen, use_cache=True))
        self.assertFalse(_projection_complete(gen, use_cache=False))
