"""Usage: python save_baseline.py --app TREE --out DIR [--entries 2500]; diff -r two runs to prove format 2 unchanged.

Records a format 2 save baseline to compare one application tree with another.

Runs `bench_save`'s representative saves (Add, Hand add, Edit, Delete, Restore, bill,
statement Apply, review, rename) and time limits on a generated ledger in /tmp. It
also runs first-run and settings saves on a fresh ledger. Both use the real server
from the tree given by --app and fictional data only. The driver writes
normalized commit messages, audit lines, store documents, save timing phase names,
the journal, four hledger reports and dashboard JSON (without meta.generatedAt).
IDs and clock times are replaced by first-seen placeholders. Compare two runs with
`diff -r`; run the same tree twice first to see that the run itself is stable.

    python save_baseline.py --app /path/to/tree --out /tmp/baseline-before [--entries 2500]

Set EXPENSES_CORE=0 for the Python reference planners.
"""

import argparse
from contextlib import ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile

TOKEN = re.compile(
    r"\b[0-9a-f]{64}\b|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b|\b[0-9a-f]{32}\b|\b[0-9a-f]{16}\b"
    r"|\b[0-9a-f]{40}\b|\b[k-z]{32}\b"
)
TIME = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z| ?[+-]\d{2}:?\d{2})?(?: [A-Za-z_]+/[A-Za-z_]+)?"
)
DURATION = re.compile(r'"duration":[0-9.e-]+')
REPORTS = (("print",), ("bal", "--flat"), ("bal", "--flat", "-B"), ("reg",))


class Normalizer:
    def __init__(self):
        self.names = {}

    def __call__(self, text):
        text = DURATION.sub('"duration":0', TIME.sub("<time>", text))
        return TOKEN.sub(
            lambda m: self.names.setdefault(m[0], f"<id{len(self.names)}>"), text
        )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--app", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--entries", type=int, default=2500)
    args = parser.parse_args(argv)
    app = args.app.resolve()
    sys.path[:0] = [
        str(app / "review-dashboard/server"),
        str(app / "scripts"),
        str(app / "scripts/ledger"),
    ]
    from bench_save import Bench

    root = Path(tempfile.mkdtemp(prefix="agentexpense-baseline-", dir="/tmp"))
    os.environ["BENCH_SKIP_BILL"] = "0"
    bench = Bench(root, args.entries, 1, None)
    original_run = bench.run

    def run_and_limit():
        # Time limits that affect nothing, after the bench's own saves, through the same server.
        original_start = bench.start

        def start(stack):
            original_start(stack)
            stack.callback(time_limits)

        bench.start = start
        original_run()

    def time_limits():
        values = dict(delete_days=30, trash_days=30, saved_hours=168)
        preview = bench.ok(
            bench.client.post("/api/settings/retention-preview", json=values)
        )
        since = len(bench.lines)
        body = dict(
            action="settings",
            limits=values,
            reason='Baseline "limits"',
            client_time="2026-11-07T10:00:00+05:30",
            client_zone="Asia/Kolkata",
        )
        if preview.get("confirmation_token"):
            body["confirmation_token"] = preview["confirmation_token"]
        bench.ok(
            bench.client.post(
                f"/api/retention/operations/{secrets.token_hex(16)}", json=body
            )
        )
        bench.take_line({"retention-settings"}, since)

    bench.run = run_and_limit
    start_change = None
    original_build = bench.build

    def build():
        nonlocal start_change
        journal = original_build()
        start_change = jj(
            bench.ledger, "log", "-r", "main", "--no-graph", "-T", "commit_id"
        )
        return journal

    bench.build = build
    bench.run()

    capture(bench, start_change, args.out)
    setup_saves(app, bench, args.out / "setup")
    subprocess.run(["rm", "-rf", str(root)], check=True)
    print(f"Format 2 saves recorded in {args.out}")


def setup_saves(app, bench, out):
    from bench_save import Bench

    fresh = Bench(bench.root / "setup", None, 1, None)
    fresh.ledger = fresh.root / "ledger"
    fresh.root.mkdir()
    subprocess.run(
        [
            sys.executable,
            str(app / "scripts/setup/new_ledger.py"),
            "--dir",
            str(fresh.ledger),
            "--name",
            "Fictional baseline",
            "--currency",
            "INR",
            "--vcs",
            "jj",
        ],
        check=True,
    )
    fresh.settings = replace(
        bench.settings,
        ledger=fresh.ledger,
        dashboard_data=fresh.root / "dashboard",
        state_dir=fresh.root / "state",
    )
    start = jj(fresh.ledger, "log", "-r", "main", "--no-graph", "-T", "commit_id")
    checking = dict(kind="bank", label="Fictional Checking", currency="USD")
    with ExitStack() as stack:
        fresh.start(stack)
        for path, body, status, kind in (
            (
                "/api/setup/about",
                dict(name="Fictional setup", currency="USD"),
                200,
                "settings",
            ),
            ("/api/setup/accounts", checking, 201, "settings"),
            (
                "/api/setup/opening",
                dict(
                    start="2026-11-07",
                    operation_id="a" * 32,
                    accounts=[dict(checking, balance="42.00")],
                ),
                200,
                "settings",
            ),
            ("/api/settings/default-currency", dict(currency="EUR"), 200, "settings"),
            (
                "/api/accounts/currency",
                dict(account="Assets:Bank:Fictional Checking", currency="EUR"),
                200,
                "settings",
            ),
            (
                "/api/accounts",
                dict(kind="card", name="Fictional Card", currency="GBP"),
                201,
                "settings",
            ),
            (
                "/api/settings/weekly-review",
                dict(enabled=False, day="Friday", request_id="b" * 32),
                200,
                "weekly-review-schedule",
            ),
        ):
            since = len(fresh.lines)
            fresh.ok(fresh.client.post(path, json=body), status)
            fresh.record(path, 0, {kind}, since)
    capture(fresh, start, out)


def capture(bench, start_change, out):
    from compare_outputs import dashboard_outputs, normalize

    ledger, norm = bench.ledger, Normalizer()
    out.mkdir(parents=True, exist_ok=False)
    template = 'description ++ "\\n----\\n"'
    (out / "messages.txt").write_text(
        norm(
            jj(
                ledger,
                "log",
                "-r",
                f"{start_change}::main ~ {start_change}",
                "--no-graph",
                "--reversed",
                "-T",
                template,
            )
        )
    )
    (out / "phases.json").write_text(
        json.dumps(
            [
                [line["operation"], line["outcome"], sorted(line["steps"])]
                for line in bench.lines
            ],
            indent=1,
        )
        + "\n"
    )
    for path in sorted(ledger.rglob("*")):
        relative = path.relative_to(ledger)
        if (
            path.is_file()
            and relative.parts[0] not in (".jj", ".git", "drafts")
            and path.name != ".lock"
            and path.suffix in (".json", ".jsonl", ".ledger", ".prices")
        ):
            target = out / "ledger" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(norm(path.read_text()))
    for report in REPORTS:
        text = subprocess.check_output(
            ["hledger", "--no-conf", "-f", "expense_ledger.ledger", *report],
            cwd=ledger,
            text=True,
        )
        (
            out / ("hledger-" + "-".join(r.strip("-") for r in report) + ".txt")
        ).write_text(norm(text))
    with ExitStack() as stack:
        scratch = Path(stack.enter_context(tempfile.TemporaryDirectory(dir="/tmp")))
        dashboard = normalize(
            dashboard_outputs(
                ledger, scratch, environment={"DASHBOARD_TODAY": "2026-11-07"}
            ),
            (),
        )
        (out / "dashboard.json").write_text(
            norm(json.dumps(dashboard, indent=1, sort_keys=True, ensure_ascii=False))
            + "\n"
        )


def jj(ledger, *args):
    return subprocess.check_output(
        ["jj", "-R", str(ledger), "--ignore-working-copy", *args], text=True
    ).strip()


if __name__ == "__main__":
    main()
