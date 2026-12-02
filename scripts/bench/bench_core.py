"""Compare the Python and Rust format 2 store on fictional data, offline."""

import argparse
from collections import Counter
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


APPLICATION = Path(__file__).resolve().parents[2]
WORKER = APPLICATION / "core/tests/bench_core_worker.py"
sys.path[:0] = [
    str(APPLICATION / folder)
    for folder in (
        "scripts",
        "scripts/ledger",
        "review-dashboard/server",
        "scripts/fixtures",
    )
]
from core_projections import PythonProjections
from generate_large import DEFAULT_ENTRIES, main as generate_large


def describe(root, name, repeats):
    snapshot = PythonProjections(root)
    entries = snapshot.entries()
    counts = Counter(
        (p["account"], p["commodity"])
        for _, p in snapshot.postings()
        if p["account"] in snapshot.accounts
        and snapshot.accounts[p["account"]].get("currency") == p["commodity"]
    )
    if not counts:
        raise ValueError(
            "The benchmark needs at least one posting in a declared account currency"
        )
    (account, commodity), history_size = counts.most_common(1)[0]
    target = account, commodity, entries[len(entries) // 2]["date"], entries[-1]["id"]
    print(
        f"\n{name} · {len(entries)} entries · {history_size} postings in the measured account/commodity · {repeats} repetitions",
        flush=True,
    )
    del snapshot, entries
    for phase in ("cold", "warm"):
        results = {}
        for backend in ("python", "rust"):
            command = [
                sys.executable,
                str(WORKER),
                str(root),
                backend,
                phase,
                str(repeats),
                json.dumps(target),
            ]
            results[backend] = json.loads(subprocess.check_output(command, text=True))
        python, rust = results["python"], results["rust"]
        print(f"\n{phase.title()} · milliseconds (p50 / p95)")
        print(f"{'Projection':<24} {'Python':>17} {'Rust':>17}")
        for label, (p50, p95) in python["timings"].items():
            r50, r95 = rust["timings"][label]
            print(f"{label:<24} {p50:8.3f}/{p95:<8.3f} {r50:8.3f}/{r95:<8.3f}")
        print(
            f"Peak process memory (MiB)  Python {python['peak_mib']:.1f}  Rust {rust['peak_mib']:.1f}",
            flush=True,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", choices=("asha", "large", "both"), default="both")
    parser.add_argument(
        "--entries",
        type=int,
        default=DEFAULT_ENTRIES,
        help="generated entry target (at least 600)",
    )
    parser.add_argument("--repeats", type=int, default=20)
    args = parser.parse_args()
    if args.repeats < 2:
        parser.error("--repeats must be at least 2")
    if args.fixture in ("asha", "both"):
        describe(APPLICATION / "fixtures/ledgers/asha", "Asha", args.repeats)
    if args.fixture in ("large", "both"):
        with TemporaryDirectory(prefix="agentexpense-bench-core-") as directory:
            root = generate_large(
                ["--dir", directory, "--entries", str(args.entries), "--no-repository"]
            )
            describe(root, f"Generated (target {args.entries})", args.repeats)


if __name__ == "__main__":
    main()
