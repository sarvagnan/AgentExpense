"""Check a disposable format 2 ledger's SQLite export and print counts only."""

from contextlib import closing
import json
from pathlib import Path
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from audit import records
from ledger_lock import ledger_lock
from project_paths import ledger_root
from store import kind_of, serialize, store_paths


def rehearsal(root):
    from agentexpense_core import sqlite_read, sqlite_refresh

    with ledger_lock(root):
        start = perf_counter()
        sqlite_refresh(root)
        refresh_ms = (perf_counter() - start) * 1000
        start = perf_counter()
        with closing(sqlite_read(root)) as view:
            view.check()
            documents = view.export()
            counts = view.counts()
        expected = {root / "ledger.json", *store_paths(root)}
        for pattern in (
            "extensions/*.json",
            "data/additions/*.jsonl",
            "data/fuel-log.json",
            "data/prices/fund-sources.json",
            "data/prices/mutual-funds.prices",
        ):
            expected.update(root.glob(pattern))
        paths = {root / path for path in documents}
        mismatches = len(paths ^ expected) + sum(
            (root / path).read_bytes() != data
            or (
                kind_of(root / path) is not None
                and serialize(root / path, json.loads(data), root).encode() != data
            )
            for path, data in documents.items()
            if root / path in expected
        )
        counts["audit_events"] = len(records(root))
        compare_ms = (perf_counter() - start) * 1000
    database = root / "drafts/format2-shadow-v1.sqlite3"
    size = sum(
        path.stat().st_size
        for path in [database, *database.parent.glob(database.name + "-*")]
    )
    return len(documents), mismatches, counts, size, refresh_ms, compare_ms


def main():
    try:
        count, mismatches, counts, size, refresh, compare = rehearsal(ledger_root())
    except ImportError:
        print("FAIL · SQLite wheel unavailable. Run make core.")
        return 1
    except Exception as exc:
        print(f"FAIL · {type(exc).__name__}")
        return 1
    print(
        f"{'FAIL' if mismatches else 'PASS'} · {count} documents · {mismatches} byte mismatches · "
        f"{size} bytes · refresh {refresh:.1f} ms · export/check {compare:.1f} ms"
    )
    print(
        " · ".join(
            f"{value} {name.replace('_', ' ')}" for name, value in counts.items()
        )
    )
    return bool(mismatches)


if __name__ == "__main__":
    sys.exit(main())
