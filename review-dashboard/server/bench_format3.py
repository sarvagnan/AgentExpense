"""Time format 3 saves on an activated disposable ledger (the R0 cost budget).

Activates a copy of the asha fixture, or a generated large fictional ledger, in /tmp and
times, through the real server and its worker: startup (recovery and validation), the
first export (cold) and a repeated one (warm), the first save after startup, saves with
the publication keeping up (save p50/p95, lock wait, commit to fresh view), and rapid saves
while publication is slowed (coalescing). A rename uses the settings route. The Add-shaped
plan uses the worker and writer with a prepared fictional expense, reading accounts, rules
and the target year. Fictional data only; nothing touches the network.

    uv run --locked --offline --project review-dashboard/server python review-dashboard/server/bench_format3.py \\
        [--fixture asha|large] [--plan rename|add] [--entries N] [--saves 20] [--slow 1.0] [--ledger-check]
"""

import argparse
from contextlib import ExitStack, redirect_stdout
import io
import logging
import math
import os
from pathlib import Path
import secrets
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

SERVER = Path(__file__).resolve().parent
APPLICATION = SERVER.parents[1]
sys.path[:0] = [
    str(SERVER),
    str(APPLICATION / "scripts"),
    str(APPLICATION / "scripts/ledger"),
    str(APPLICATION / "scripts/fixtures"),
]


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[max(math.ceil(fraction * len(ordered)) - 1, 0)]


def summary(values):
    return f"{statistics.median(values) * 1000:.0f} / {percentile(values, 0.95) * 1000:.0f} ms"


def ledger(root, fixture, entries):
    target = root / "ledger"
    if fixture == "large":
        import generate_large

        with redirect_stdout(io.StringIO()):
            return generate_large.main(
                [
                    "--dir",
                    str(target),
                    *(["--entries", str(entries)] if entries else []),
                ]
            )
    shutil.copytree(
        APPLICATION / "fixtures/ledgers" / fixture,
        target,
        ignore=shutil.ignore_patterns("expense_ledger.ledger"),
    )
    (target / ".gitignore").write_text("/drafts/\n/.lock\n/expense_ledger.ledger\n")
    jj = [
        "jj",
        "--config",
        'user.name="Bench"',
        "--config",
        'user.email="bench@example.invalid"',
    ]
    subprocess.run(
        [*jj, "git", "init", "--colocate", str(target)], check=True, capture_output=True
    )
    subprocess.run(
        [*jj, "-R", str(target), "commit", "-m", "Fixture"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [*jj, "-R", str(target), "bookmark", "set", "main", "-r", "@-"],
        check=True,
        capture_output=True,
    )
    return target


def add_expense(writer, description):
    from audit import stamp
    from draft_time import saved_local
    from generate_large import posting, typed
    from outcomes import draft_event
    from save_timing import step
    from transactions import payment

    when, operation = stamp(), secrets.token_hex(16)
    draft = dict(
        id=operation,
        text=description,
        saved_at=when,
        client_time=when,
        client_zone="UTC",
        files=[],
        questions=[],
        runs=[],
        check_errors=[],
    )
    audit = draft_event(draft, "added")
    day = "2026-12-01"
    accounts_path, forecast_path, year_path = (
        "data/accounts.json",
        "data/forecast.json",
        f"data/expenses/{day[:4]}.json",
    )
    with writer.session() as session:

        def snapshot():
            with step("snapshot"):
                versions, documents = session.snapshot(
                    accounts_path, forecast_path, year_path
                )
            accounts = documents[accounts_path]["accounts"]
            currency = accounts["Assets:Cash"]["currency"]
            row = typed(
                secrets.token_hex(8),
                day,
                description,
                [
                    posting("Expenses:Groceries", "12.00", currency),
                    posting("Assets:Cash", "-12.00", currency),
                ],
            )
            # A one-off expense with existing accounts and no recurring payment.
            add = dict(
                entry=row,
                audit=audit,
                payment=payment(row, accounts),
                copies=[],
                questions=[],
                doubts=[],
                model="offline",
                effort="low",
                declarations_changed=False,
                recurring=dict(
                    result=dict(rule=None, resume_rules=[], rule_changes=[])
                ),
            )
            return dict(
                versions={"ledger": versions["ledger"]},
                documents=documents,
                add_edit=dict(add=add),
            )

        command = dict(
            add=dict(
                proposal_hash="bench",
                prepared_hash="bench",
                new_accounts=[],
                required_accounts=[],
            )
        )
        context = dict(
            time=when,
            actor="agent",
            operation_id=operation,
            audit_id=audit["id"],
            saved_local=saved_local(draft),
        )
        save = session.plan(
            "add_edit", command, snapshot, lambda: context, key=operation
        )
        return save()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--fixture", choices=("asha", "large"), default="asha")
    parser.add_argument("--plan", choices=("rename", "add"), default="rename")
    parser.add_argument("--entries", type=int)
    parser.add_argument("--saves", type=int, default=20)
    parser.add_argument(
        "--ledger-check",
        action="store_true",
        help="run the background hledger check alongside publication",
    )
    parser.add_argument(
        "--slow",
        type=float,
        default=1.0,
        help="seconds added to each publication build",
    )
    args = parser.parse_args(argv)
    if args.ledger_check and not shutil.which("hledger"):
        parser.error("--ledger-check requires hledger")
    os.environ.update(
        PYTHONDONTWRITEBYTECODE="1",
        npm_config_update_notifier="false",
        EXPENSES_TIMING_LOG="0",
    )
    root = Path(tempfile.mkdtemp(prefix="agentexpense-bench-format3-", dir="/tmp"))
    lines, rows = [], []
    try:
        from format3_activation import activate
        from format3_store import pinned_export

        target = ledger(root, args.fixture, args.entries)
        started = time.perf_counter()
        with redirect_stdout(io.StringIO()):
            activate(target)
        rows.append(("Activation", f"{time.perf_counter() - started:.2f} s"))
        from audit import stamp
        from ledger_writer import LedgerWriter

        writer = LedgerWriter(target)
        started = time.perf_counter()  # A new revision, so the first export is cold.
        if args.plan == "add":
            add_expense(writer, "Bench cold")
        else:
            with writer.session() as session:
                session.plan(
                    "setup",
                    dict(action="change_name", name="Bench cold"),
                    lambda: dict(
                        versions=session.versions("ledger"),
                        documents=session.documents("ledger.json"),
                        setup=dict(change_id="", canonical_manifest=True),
                    ),
                    lambda: dict(
                        time=stamp(),
                        actor="user",
                        operation_id=secrets.token_hex(16),
                        audit_id=secrets.token_hex(16),
                    ),
                    key="bench",
                )()
        rows.append(
            (
                "Save without the server (cold handle, no publication)",
                f"{(time.perf_counter() - started) * 1000:.0f} ms",
            )
        )
        for label in ("Export, cold", "Export, warm"):
            started = time.perf_counter()
            with pinned_export(target):
                pass
            rows.append((label, f"{(time.perf_counter() - started) * 1000:.0f} ms"))
        os.environ["DASHBOARD_DATA_DIR"] = str(root / "dashboard")
        from fastapi.testclient import TestClient
        from app import create_app
        from format3_server import after_commit
        from settings import Settings
        import save_timing

        class Capture(logging.Handler):
            def emit(self, record):
                lines.append(record.save_timing)

        handler = Capture(logging.INFO)
        save_timing.LOG.addHandler(handler)
        settings = Settings(
            application=APPLICATION,
            ledger=target,
            dashboard_data=root / "dashboard",
            state_dir=root / "state",
            dev=True,
            old_ledger=None,
            ledger_check=args.ledger_check,
        )
        with ExitStack() as stack:
            started = time.perf_counter()
            client = stack.enter_context(
                TestClient(create_app(settings, start_worker=True))
            )
            rows.append(
                (
                    "Server startup (recovery, validation)",
                    f"{time.perf_counter() - started:.2f} s",
                )
            )
            refresh = client.app.state.data_refresh
            published_writer = LedgerWriter(
                target, post_commit=(after_commit(settings),)
            )

            def idle(revision=None):
                status = refresh.wait_idle(600) and refresh.status()
                if (
                    not status
                    or revision
                    and (status["ready"] != revision or status["data_stale"])
                ):
                    raise RuntimeError("The saved revision was not published")

            def save(name):
                started = time.perf_counter()
                if args.plan == "add":
                    result = client.app.state.worker.call(
                        lambda: add_expense(published_writer, name), "bench-add"
                    )
                    return time.perf_counter() - started, result["commit_id"]
                response = client.post("/api/settings/name", json={"name": name})
                if response.status_code != 200:
                    raise RuntimeError(f"{response.status_code} {response.text[:300]}")
                return time.perf_counter() - started, response.json()["commit_id"]

            idle()
            elapsed, saved = save("Bench first")
            rows.append(("First save after startup", f"{elapsed * 1000:.0f} ms"))
            idle(saved)
            saves, fresh, waits, snapshots = [], [], [], []
            for index in range(args.saves):
                elapsed, saved = save(f"Bench {index}")
                idle(saved)  # Commit to fresh view of exactly this save.
                saves.append(elapsed)
                fresh.append(refresh.fresh_seconds)
                waits.append(lines[-1]["steps"].get("lock_wait", 0.0))
                if args.plan == "add":
                    snapshots.append(lines[-1]["steps"]["snapshot"])
            rows += [
                ("Save, publication keeping up (p50 / p95)", summary(saves)),
                ("Lock wait (p50 / p95)", summary(waits)),
                ("Commit to fresh view (p50 / p95)", summary(fresh)),
            ]
            if snapshots:
                rows.append(("Add document snapshot (p50 / p95)", summary(snapshots)))
            original, builds = refresh.runner, []

            def slow(candidate):
                builds.append(candidate["commit"])
                time.sleep(args.slow)
                original(candidate)

            refresh.runner = slow
            rapid = [save(f"Rapid {index}") for index in range(args.saves)]
            started = time.perf_counter()
            idle(rapid[-1][1])
            rows += [
                (
                    f"Rapid saves, publication +{args.slow:g} s (p50 / p95)",
                    summary([e for e, _ in rapid]),
                ),
                ("Rapid saves: builds for saves", f"{len(builds)} for {args.saves}"),
                (
                    "Rapid saves: last commit to fresh view",
                    f"{refresh.fresh_seconds:.2f} s",
                ),
                (
                    "Rapid saves: drain after the last save",
                    f"{time.perf_counter() - started:.2f} s",
                ),
            ]
            if args.ledger_check:
                rows.append(
                    (
                        "Background hledger check runs",
                        str(client.app.state.ledger_check.runs),
                    )
                )
        save_timing.LOG.removeHandler(handler)
        print(
            f"# Format 3 {args.plan} save cost ({args.fixture}{f', {args.entries} entries' if args.entries else ''}, {args.saves} saves)\n"
        )
        print("| Measure | Value |\n|---|---|")
        for label, value in rows:
            print(f"| {label} | {value} |")
        print("\nMilliseconds are median / 95th percentile (nearest rank).")
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
