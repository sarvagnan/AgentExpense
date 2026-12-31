"""Run the pinned checks and compare their outstanding findings with the baseline."""

from __future__ import annotations

from collections import Counter
from functools import cache
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
PYTHON_BIN = ROOT / "review-dashboard/server/.venv/bin"
NODE_BIN = ROOT / "review-dashboard/node_modules/.bin"
BASELINE = ROOT / "tools/lint-baseline.json"
PYTHON_SOURCES = (
    "scripts",
    "review-dashboard/server",
    "migrations",
    "tools",
    "core/tests",
    "readers",
    "review-dashboard/tests",
)
JS_DIRECTORIES = (
    "review-dashboard/app",
    "review-dashboard/scripts",
    "review-dashboard/tests",
)
ROOT_JS_SOURCES = "scripts/**/*.mjs"


def output(*command, codes=(0, 1)):
    try:
        result = subprocess.run(
            command, cwd=ROOT, capture_output=True, encoding="utf-8", check=False
        )
    except FileNotFoundError as error:
        raise SystemExit(
            f"{error.filename} is missing. Install the locked development dependencies."
        ) from error
    if result.returncode not in codes:
        raise SystemExit(
            result.stderr.strip()
            or result.stdout.strip()
            or f"{command[0]} exited {result.returncode}"
        )
    if result.stderr:
        print(result.stderr.rstrip(), file=sys.stderr)
    return result.stdout


def ruff_findings():
    for row in json.loads(
        output(
            PYTHON_BIN / "ruff",
            "check",
            "--no-cache",
            "--output-format=json",
            *PYTHON_SOURCES,
        )
    ):
        yield row["filename"], row["location"]["row"], row["code"], row["message"]


def ty_findings():
    for row in json.loads(
        output(PYTHON_BIN / "ty", "check", "--no-progress", "--output-format=gitlab")
    ):
        location = row["location"]
        positions = location.get("positions", {})
        yield (
            location["path"],
            positions.get("begin", {}).get("line", 0),
            row["check_name"],
            row["description"],
        )


def oxlint_findings():
    root_scripts = sorted(path.relative_to(ROOT) for path in ROOT.glob(ROOT_JS_SOURCES))
    report = json.loads(
        output(
            NODE_BIN / "oxlint",
            "--report-unused-disable-directives",
            "--format=json",
            *JS_DIRECTORIES,
            *root_scripts,
        )
    )
    for row in report["diagnostics"]:
        labels = row.get("labels", [])
        line = labels[0]["span"]["line"] if labels else 0
        yield (
            row["filename"],
            line,
            row.get("code", "unused-disable-directive"),
            row["message"],
        )


def tsc_findings():
    """Types of the plain JavaScript; the page's TypeScript is checked by its build."""
    report = output(
        NODE_BIN / "tsc",
        "--pretty",
        "false",
        "--project",
        "review-dashboard/tsconfig.scripts.json",
        codes=(0, 1, 2),
    )
    rows = re.findall(r"^(\S.*?)\((\d+),\d+\): error (TS\d+): (.*)", report, re.M)
    if report and not rows:
        raise SystemExit(report.strip())
    for path, line, code, message in rows:
        yield path, int(line), code, message


def knip_findings():
    """Unused files, exports and packages of review-dashboard."""
    report = output(
        NODE_BIN / "knip",
        "--no-progress",
        "--directory",
        "review-dashboard",
        "--reporter",
        "json",
    )
    for row in json.loads(report)["issues"]:
        for kind, issues in row.items():
            for issue in issues if isinstance(issues, list) else ():
                yield (
                    f"review-dashboard/{row['file']}",
                    issue.get("line", 0),
                    kind,
                    f"Unused or undeclared: {issue['name']}",
                )


def digest(value):
    return sha256(json.dumps(value, ensure_ascii=True).encode()).hexdigest()[:24]


@cache
def source(path):
    return (ROOT / path).read_text(encoding="utf-8").split("\n")


def diagnostics(findings):
    for filename, line, rule, message in findings:
        path = (ROOT / filename).relative_to(ROOT).as_posix()
        anchor = source(path)[line - 1].strip() if line else ""
        yield (
            f"{path}:{rule}:{digest((message, anchor))}",
            f"{path}:{line}: {rule}: {message}",
            rule,
        )


def ruff_unformatted():
    report = output(
        PYTHON_BIN / "ruff",
        "format",
        "--no-cache",
        "--check",
        "--output-format=json",
        "--force-exclude",
        *PYTHON_SOURCES,
    )
    return sorted(
        Path(row["filename"]).relative_to(ROOT).as_posix()
        for row in json.loads(report or "[]")
    )


def oxfmt_unformatted():
    report = output(
        NODE_BIN / "oxfmt", "--disable-nested-config", "--list-different", "."
    )
    return sorted(report.splitlines())


def compare(tool, findings, known, write):
    current, rules, new = Counter(), Counter(), 0
    for key, message, rule in findings:
        current[key] += 1
        rules[rule] += 1
        if not write and current[key] > known.get(key, 0):
            print(f"{tool}: {message}", file=sys.stderr)
            new += 1
    details = ", ".join(f"{rule}={amount}" for rule, amount in sorted(rules.items()))
    print(
        f"{tool}: {current.total() - new} existing, {new} new"
        + (f" ({details})" if details else ""),
        flush=True,
    )
    return current, new


def main():
    write = sys.argv[1:] == ["--write-baseline"]
    if sys.argv[1:] and not write:
        raise SystemExit("Usage: scripts/lint.py [--write-baseline]")
    baseline = {} if write else json.loads(BASELINE.read_text(encoding="utf-8"))
    checks = (
        ("ruff", diagnostics(ruff_findings())),
        ("ty", diagnostics(ty_findings())),
        ("oxlint", diagnostics(oxlint_findings())),
        ("tsc", diagnostics(tsc_findings())),
        ("knip", diagnostics(knip_findings())),
    )
    current, failures = {}, 0
    for tool, findings in checks:
        current[tool], new = compare(tool, findings, baseline.get(tool, {}), write)
        failures += new
    for tool, unformatted in (
        ("ruff format", ruff_unformatted),
        ("oxfmt", oxfmt_unformatted),
    ):
        paths = unformatted()
        for path in paths:
            print(f"{tool}: {path}: would be reformatted", file=sys.stderr)
        print(f"{tool}: {len(paths)} unformatted", flush=True)
        failures += len(paths)
    if write:
        BASELINE.write_text(
            json.dumps(current, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
    return bool(failures)


if __name__ == "__main__":
    sys.exit(main())
