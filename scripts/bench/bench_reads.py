"""Time live HTTP and lookup reads on fictional ledgers with Python, Rust snapshots and the SQLite shadow."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from math import ceil
import os
from pathlib import Path
import shutil
from statistics import median
import sys
from tempfile import TemporaryDirectory
from threading import Event
import time

from bench_core import APPLICATION, DEFAULT_ENTRIES, generate_large
from fastapi.testclient import TestClient

from app import create_app
from audit import records
from core_reads import sqlite_backend
from ledger_lock import ledger_lock
from lookups import LookupStore
from review_lookup import ReviewLookup, probe_grant
from settings import Settings
from store import ModelMemo, _model_memos, dump, entries, load


def timings(setup, repeats, phase, before, save):
    samples = []
    for _ in range(repeats):
        request = setup()
        if phase in ("warm", "price only", "save warm"):
            request()
        before()
        start = time.perf_counter()
        if save:
            samples.append(save(request))
        else:
            request()
            samples.append(time.perf_counter() - start)
    samples.sort()
    return median(samples) * 1000, samples[ceil(0.95 * len(samples)) - 1] * 1000


def locked_read(root, request, hold):
    """Issue the read while a writer holds the real ledger lock before a file replacement."""
    started = Event()

    def read():
        now = time.perf_counter()
        started.set()
        request()
        return time.perf_counter() - now

    path = root / "data/accounts.json"
    staged = path.with_suffix(".bench")
    staged.write_bytes(path.read_bytes())
    with ThreadPoolExecutor(max_workers=1) as pool:
        with ledger_lock(root):
            response = pool.submit(read)
            if not started.wait(5):
                raise RuntimeError("The benchmark read did not start")
            time.sleep(hold)
            staged.replace(path)
        return response.result()


def cases(root, pinned, work):
    docs = load(root)
    actual = entries(docs)
    line = next(row for row in records(pinned) if row.get("entry_id"))
    identity = line["entry_id"]
    account = next(
        name
        for name, meta in docs[root / "data/accounts.json"]["accounts"].items()
        if meta.get("kind") == "bank"
    )
    settings = Settings(
        ledger=root,
        dev=True,
        ledger_check=False,
        state_dir=work / "state",
        dashboard_data=work / "dashboard",
    )

    def http(method, path, **opts):
        def setup():
            # The live SaveService installs this memo for Python store reads.
            _model_memos[root.resolve()] = ModelMemo()
            client = TestClient(create_app(settings, start_worker=False))

            def request():
                response = client.request(method, path, **opts)
                response.raise_for_status()
                return response.content

            return request

        return setup

    def tool(name, arguments, *, review=False):
        def setup():
            def request():
                nonlocal lookup
                if lookup is None:
                    reviewer = None
                    if review:
                        grant = replace(probe_grant(pinned), lines=(line["id"],))
                        reviewer = ReviewLookup(root, grant)
                    lookup = LookupStore(
                        root,
                        cutoff=actual[-1]["date"],
                        exclude=(actual[-1]["id"],),
                        review=reviewer,
                    )
                result = lookup.call(name, arguments, wire_id="1")
                if isinstance(result, bytes):
                    return result
                reply = dict(
                    jsonrpc="2.0",
                    id=1,
                    result=dict(
                        content=[
                            dict(
                                type="text", text=json.dumps(result, ensure_ascii=False)
                            )
                        ],
                        isError=False,
                    ),
                )
                return (json.dumps(reply) + "\n").encode()

            lookup = None
            return request

        return setup

    return len(actual), {
        "Account details": http(
            "GET", "/api/accounts/details", params={"account": account}
        ),
        "Rule from entry": http("GET", f"/api/rules/from-entry/{identity}"),
        "Add account aliases": tool("list_accounts", {"contains": "bank"}),
        "Review account aliases": tool(
            "list_accounts", {"contains": "bank"}, review=True
        ),
        "Review entry": tool("review_entry", {"entry_id": identity}, review=True),
    }


def replace_document(path, extra=b""):
    staged = path.with_suffix(".bench")
    staged.write_bytes(path.read_bytes() + extra)
    staged.replace(path)


def checked_saves(root, work, args):
    """Time the shared checked commit and the first Account details read after it."""
    from agentexpense_core import sqlite_refresh
    from commit import commit
    from generate_large import init_repository
    from save_checks import SaveChecks
    from save_service import SaveService
    import step_timings

    if not (root / ".gitignore").exists():
        shutil.copyfile(
            APPLICATION / "templates/ledger/.gitignore", root / ".gitignore"
        )
    init_repository(root)
    settings = Settings(
        ledger=root,
        dev=True,
        ledger_check=False,
        state_dir=work / "checked-state",
        dashboard_data=work / "checked-dashboard",
    )
    documents = load(root)
    account = next(
        name
        for name, metadata in documents[root / "data/accounts.json"]["accounts"].items()
        if metadata.get("kind") == "bank"
    )
    path, position = next(
        (path, index)
        for path, rows in documents.items()
        if path.parent.name == "expenses"
        for index, row in enumerate(rows)
        if not row["statement"]
    )
    original = documents[path][position]["description"]
    prices = root / "data/prices/mutual-funds.prices"
    print(f"\n{root.name} checked edit and first Account details read, p50/p95 ms")
    print(
        f"{'Backend':<12} {'Store gate':>20} {'Commit':>20} {'After save':>20} {'After price':>20}"
    )
    for core, mode in (("0", "snapshot"), ("1", "snapshot"), ("1", "sqlite")):
        if args.save_only and mode == "sqlite":
            continue
        os.environ.update(EXPENSES_CORE=core, EXPENSES_STORE_READS=mode)
        client = TestClient(create_app(settings, start_worker=False))
        sample = {
            kind: [] for kind in ("store_check", "commit", "after save", "after price")
        }
        service = SaveService(settings)
        service.start()

        def read_account():
            response = client.get("/api/accounts/details", params={"account": account})
            response.raise_for_status()
            return response.content

        try:
            for rep in range(args.repeats + 1):
                if mode == "sqlite":
                    with ledger_lock(root):
                        sqlite_refresh(root)
                if not args.save_only:
                    read_account()
                measured = {}
                observer = step_timings.observer.set(measured.__setitem__)
                try:
                    with ledger_lock(root) as lock:
                        service.before()
                        rows = load(root)[path]
                        rows[position]["description"] = (
                            f"{original} (timed {core}/{mode}/{rep})"
                        )
                        dump(path, rows)
                        checks = SaveChecks(service.index)
                        started = time.perf_counter()
                        commit(
                            root,
                            "Time a fictional correction",
                            actor="user",
                            lock_fd=lock,
                            emit=lambda *args: None,
                            hledger_mode="background",
                            save_checks=checks,
                            canonical_cache=service.canonical,
                            after_commit=lambda identity, docs: service.accepted(
                                identity, docs, checks.validated
                            ),
                        )
                        measured["commit"] = time.perf_counter() - started
                        if core == "1" and checks.validated is None:
                            raise RuntimeError(
                                "The native benchmark fell back to Python"
                            )
                finally:
                    step_timings.observer.reset(observer)
                if not args.save_only:
                    started = time.perf_counter()
                    fresh = read_account()
                    measured["after save"] = time.perf_counter() - started
                    with ledger_lock(root):
                        replace_document(prices, b"; Benchmark price book update\n")
                    started = time.perf_counter()
                    priced = read_account()
                    measured["after price"] = time.perf_counter() - started
                    if fresh != priced:
                        raise RuntimeError(
                            "A price change altered the account projection"
                        )
                if rep:
                    for key, seconds in measured.items():
                        if key in sample:
                            sample[key].append(seconds * 1000)
        finally:
            service.close()

        def cell(samples):
            return (
                f"{median(samples):.3f}/{sorted(samples)[ceil(0.95 * len(samples)) - 1]:.3f}"
                if samples
                else "–"
            )

        backend = "Python" if core == "0" else mode.title()
        print(
            f"{backend:<12} "
            + " ".join(f"{cell(values):>20}" for values in sample.values()),
            flush=True,
        )


def describe(root, work, args):
    from agentexpense_core import sqlite_refresh

    pinned = shutil.copytree(
        root, work / "pinned", ignore=shutil.ignore_patterns(".lock", "drafts")
    )
    size, reads = cases(root, pinned, work)
    print(
        f"\n{root.name} · {size} entries · {args.repeats} repetitions · {args.hold_ms:g} ms writer hold",
        flush=True,
    )
    start = time.perf_counter()
    sqlite_refresh(root)
    build_ms = (time.perf_counter() - start) * 1000
    database = root / "drafts/format2-shadow-v1.sqlite3"
    print(f"SQLite build {build_ms:.1f} ms · {database.stat().st_size} bytes")
    sqlite_refresh(pinned)
    print(
        "Each cell is p50/p95 ms. Review uses the in-process transport with a sealed grant."
    )
    for phase in (
        "cold changed",
        "cold indexed",
        "warm",
        "price only",
        "save cold",
        "save warm",
    ):
        print(
            f"\n{phase:<24} {'Python':>18} {'Snapshot':>18} {'SQLite':>18}", flush=True
        )
        for endpoint, setup in reads.items():
            reported = []
            review = endpoint.startswith("Review")
            source = pinned if review else root
            for core, mode in (("0", "snapshot"), ("1", "snapshot"), ("1", "sqlite")):
                os.environ.update(EXPENSES_CORE=core, EXPENSES_STORE_READS=mode)
                if mode == "sqlite" and phase != "cold changed":
                    sqlite_refresh(source)

                def before():
                    if mode == "sqlite" and not review and phase.startswith("save "):
                        sqlite_refresh(root)
                    if phase == "cold changed":
                        replace_document(source / "data/accounts.json")
                    elif phase == "price only":
                        replace_document(
                            source / "data/prices/mutual-funds.prices",
                            b"; Benchmark price book update\n",
                        )
                    # Production seals the Review shadow on grant issuance, before the lookup.
                    if (
                        review
                        and mode == "sqlite"
                        and phase in ("cold changed", "price only")
                    ):
                        sqlite_refresh(pinned)

                save = (
                    (lambda read: locked_read(root, read, args.hold_ms / 1000))
                    if phase.startswith("save ")
                    else None
                )
                p50, p95 = timings(setup, args.repeats, phase, before, save)
                reported.append(f"{p50:8.3f}/{p95:<8.3f}")
            print(f"{endpoint:<24} " + " ".join(reported), flush=True)
    _model_memos.pop(root.resolve(), None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", choices=("asha", "large", "both"), default="both")
    parser.add_argument("--entries", type=int, default=DEFAULT_ENTRIES)
    parser.add_argument("--repeats", type=int, default=20)
    parser.add_argument(
        "--save-only",
        action="store_true",
        help="time only the checked save in both gate backends",
    )
    parser.add_argument("--hold-ms", type=float, default=30)
    args = parser.parse_args()
    if args.repeats < 2 or args.hold_ms <= 0:
        parser.error("Use at least two repeats and a positive writer hold.")
    os.environ.update(EXPENSES_CORE="1", EXPENSES_STORE_READS="sqlite")
    if not sqlite_backend():
        parser.error("The comparison needs the development wheel. Run make core.")
    for name in ("asha", "large") if args.fixture == "both" else (args.fixture,):
        with TemporaryDirectory(prefix="agentexpense-bench-reads-") as temp:
            work = Path(temp)
            root = work / name
            if name == "asha":
                shutil.copytree(
                    APPLICATION / "fixtures/ledgers/asha",
                    root,
                    ignore=shutil.ignore_patterns(".lock", "drafts"),
                )
            else:
                generate_large(
                    [
                        "--dir",
                        str(root),
                        "--entries",
                        str(args.entries),
                        "--no-repository",
                    ]
                )
            if not args.save_only:
                describe(root, work, args)
            checked_saves(root.resolve(), work, args)


if __name__ == "__main__":
    main()
