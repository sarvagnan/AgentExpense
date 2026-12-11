"""Retention first-appearance history, stat-guarded refresh and incremental git batching."""

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from retention import AdditionTimes
from store import dump
from test_ledger import Fixture, entry


class RetentionHistoryTests(Fixture):
    def _jj(self, *args):
        subprocess.run(
            ["jj", "-R", str(self.root), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    def test_stat_guard_and_incremental_refresh_match_full_scan(self):
        subprocess.run(
            ["jj", "git", "init", "--colocate", str(self.root)],
            check=True,
            capture_output=True,
            text=True,
        )
        self._jj("commit", "-m", "Initial import")

        history = AdditionTimes(self.root)
        self.assertEqual(history.commit_count, 1)
        self.assertEqual(history.initial, {"0000000000000001"})
        self.assertEqual(history.times, {})

        # Warm refresh must not spawn jj or git when repo state is unchanged.
        with (
            mock.patch("retention.subprocess.check_output") as spawned,
            mock.patch("retention.subprocess.Popen") as popped,
        ):
            history.refresh()
        spawned.assert_not_called()
        popped.assert_not_called()

        # Non-expense commit advances commit_count without re-reading expense blobs.
        (self.root / "notes.txt").write_text("memo\n")
        self._jj("commit", "-m", "Add note")
        history.refresh()
        self.assertEqual(history.commit_count, 2)
        self.assertEqual(history.times, {})

        # Expense commit records exact commit rank and UTC timestamp.
        added = entry(identity="0000000000000002", day="2026-01-03")
        dump(self.year, [entry(), added])
        self._jj("commit", "-m", "Add second entry")
        history.refresh()
        self.assertEqual(history.commit_count, 3)
        self.assertEqual(history.first_commits["0000000000000001"], 0)
        self.assertEqual(history.first_commits["0000000000000002"], 2)
        self.assertIn("0000000000000002", history.times)
        self.assertIsNone(history.get("0000000000000001", []))
        self.assertEqual(
            history.get("0000000000000002", []), history.times["0000000000000002"]
        )

        # Fresh full scan matches incremental state identically.
        fresh = AdditionTimes(self.root)
        self.assertEqual(fresh.head, history.head)
        self.assertEqual(fresh.commit_count, history.commit_count)
        self.assertEqual(fresh.initial, history.initial)
        self.assertEqual(fresh.times, history.times)
        self.assertEqual(fresh.first_commits, history.first_commits)
        self.assertEqual(json.loads(self.year.read_text())[1]["id"], added["id"])

    def test_streaming_blob_batch_reads_multiple_chunks_and_commits(self):
        import retention

        subprocess.run(
            ["jj", "git", "init", "--colocate", str(self.root)],
            check=True,
            capture_output=True,
            text=True,
        )
        self._jj("commit", "-m", "Initial import")
        rows = [entry()]
        for index in range(2, 8):
            rows.append(entry(identity=f"{index:016x}", day=f"2026-01-{index + 1:02d}"))
            dump(self.year, rows)
            self._jj("commit", "-m", f"Add entry {index}")

        # Collect distinct blob OIDs across history and verify streaming across chunks.
        oid_lines = subprocess.check_output(
            [
                "git",
                "-C",
                str(self.root),
                "rev-list",
                "--objects",
                "HEAD",
                "--",
                "data/expenses/2026.json",
            ],
            text=True,
        ).splitlines()
        oids = [
            line.split(" ", 1)[0]
            for line in oid_lines
            if line.endswith(" data/expenses/2026.json")
        ]
        self.assertGreaterEqual(len(oids), 6)

        stream = retention._read_blobs_batch(self.root, oids, chunk_size=2)
        self.assertIs(iter(stream), stream)
        yielded = dict(stream)
        self.assertEqual(set(yielded), set(oids))
        for oid in oids:
            expected = subprocess.check_output(
                ["git", "-C", str(self.root), "cat-file", "-p", oid]
            )
            self.assertEqual(yielded[oid], expected)

        # Cold scan using small chunk size matches full expected commit ranks.
        with mock.patch.object(retention, "_BLOB_BATCH_CHUNK_SIZE", 2):
            history = AdditionTimes(self.root)
        self.assertEqual(history.commit_count, 7)
        self.assertEqual(history.initial, {"0000000000000001"})
        for index in range(2, 8):
            identity = f"{index:016x}"
            self.assertEqual(history.first_commits[identity], index - 1)
            self.assertIn(identity, history.times)

    def test_interrupted_refresh_leaves_cached_ranks_atomic_on_retry(self):
        import retention
        from store import load

        subprocess.run(
            ["jj", "git", "init", "--colocate", str(self.root)],
            check=True,
            capture_output=True,
            text=True,
        )
        self._jj("commit", "-m", "Initial import")

        history = AdditionTimes(self.root)
        self.assertEqual(history.commit_count, 1)

        # Create a commit touching two distinct year files so _read_blobs_batch yields 2 blobs.
        year_2025 = self.root / "data/expenses/2025.json"
        dump(year_2025, [entry(identity="0000000000000020", day="2025-12-01")])
        rows_2026 = load(self.root)[self.year]
        rows_2026.append(entry(identity="0000000000000021", day="2026-02-01"))
        dump(self.year, rows_2026)

        self._jj("commit", "-m", "Add two entries in one commit")
        real_batch = retention._read_blobs_batch

        def interrupted_batch(root, oids, **kwargs):
            it = iter(real_batch(root, oids, **kwargs))
            yield next(it)
            raise RuntimeError("simulated mid-stream read failure")

        with (
            mock.patch.object(
                retention, "_read_blobs_batch", side_effect=interrupted_batch
            ),
            self.assertRaisesRegex(RuntimeError, "simulated mid-stream read failure"),
        ):
            history.refresh()

        # State must remain untouched after failure.
        self.assertEqual(history.commit_count, 1)
        self.assertNotIn("0000000000000020", history.first_commits)
        self.assertNotIn("0000000000000021", history.first_commits)

        # Retry assigns the exact same commit rank (1) to both entries from that commit.
        history.refresh()
        self.assertEqual(history.commit_count, 2)
        self.assertEqual(history.first_commits["0000000000000020"], 1)
        self.assertEqual(history.first_commits["0000000000000021"], 1)
