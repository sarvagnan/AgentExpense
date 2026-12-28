"""Isolated timing worker for the development-only snapshot benchmark."""

import json
import math
from pathlib import Path
import resource
from statistics import median
import sys
from time import perf_counter_ns


APPLICATION = Path(__file__).resolve().parents[2]
sys.path[:0] = [
    str(APPLICATION / folder)
    for folder in ("scripts/ledger", "review-dashboard/server", "scripts/bench")
]
from core_projections import PythonProjections


def measure(operation, repeats):
    times = []
    for _ in range(repeats):
        start = perf_counter_ns()
        value = operation()
        times.append((perf_counter_ns() - start) / 1_000_000)
        del value
    return median(times), sorted(times)[math.ceil(0.95 * repeats) - 1]


def worker(root, backend, phase, repeats, target):
    if backend == "rust":
        from agentexpense_core import load_snapshot as load
    else:
        load = PythonProjections
    warm = load(root) if phase == "warm" else None
    operations = {
        "entry": ("entry", (target,)),
        "entry list": ("entries", ()),
    }
    results = {"load": measure(lambda: load(root), repeats)} if phase == "cold" else {}
    for label, (method, args) in operations.items():

        def run():
            snapshot = warm if warm is not None else load(root)
            return getattr(snapshot, method)(*args)

        if warm is not None:
            run()
        results[label] = measure(run, repeats)
    # macOS reports bytes and Linux reports KiB. Each worker starts a new
    # process so one phase/backend's peak never carries into another.
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak = rss / (2**20 if sys.platform == "darwin" else 2**10)
    return dict(timings=results, peak_mib=peak)


if __name__ == "__main__":
    root, backend, phase, repeats, target = sys.argv[1:]
    print(json.dumps(worker(Path(root), backend, phase, int(repeats), target)))
