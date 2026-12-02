#!/usr/bin/env python3
"""Read route-timing records from service logs and print per-route latency in ms."""

from collections import Counter, defaultdict
import fileinput
import json
from math import ceil
import sys
from typing import Any


def percentile(values, rank):
    ordered = sorted(values)
    return ordered[ceil(len(ordered) * rank) - 1]


def summarize(lines):
    routes = defaultdict(list)
    for line in lines:
        _, marker, payload = line.partition("route-timing {")
        if marker:
            row = json.loads("{" + payload)
            routes[row["method"], row["route"]].append(row)
    result: list[dict[str, Any]] = []
    for (method, route), rows in routes.items():
        duration = [row["duration_ms"] for row in rows]
        lock_waits = [row["lock_wait_ms"] for row in rows]
        lookups = [row["cache_hit"] for row in rows if row["cache_hit"] is not None]
        result.append(
            {
                "route": f"{method} {route}",
                "count": len(rows),
                "p50": percentile(duration, 0.5),
                "p95": percentile(duration, 0.95),
                "max": max(duration),
                "lock_p95": percentile(lock_waits, 0.95),
                "lock_max": max(lock_waits),
                "hits": f"{sum(lookups)}/{len(lookups)}" if lookups else "—",
                "statuses": Counter(row["status"] for row in rows),
            }
        )
    return sorted(result, key=lambda row: (-row["p95"], -row["max"], row["route"]))


if __name__ == "__main__":
    with fileinput.input() as logs:
        summary = summarize(logs)
    if not summary:
        sys.exit("No route-timing records found")
    print(
        "| API route | N | p50 ms | p95 ms | max ms | Lock p95 ms | Lock max ms | Cache hits | Status counts |"
    )
    print("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |")
    for row in summary:
        statuses = ", ".join(
            f"{status}×{count}" for status, count in sorted(row["statuses"].items())
        )
        print(
            f"| `{row['route']}` | {row['count']} | {row['p50']:.1f} | {row['p95']:.1f}"
            f" | {row['max']:.1f} | {row['lock_p95']:.1f} | {row['lock_max']:.1f}"
            f" | {row['hits']} | {statuses} |"
        )
