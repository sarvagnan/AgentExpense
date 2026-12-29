"""hledger as the second check: its strict check of an exported journal, in plain words.

The JSON strict check (`strict_check.py`) is the gate every save waits for. hledger is
optional. When it is installed it checks the exported journal a second time:

- `make verify`, `make verify-data` and `make commit` run it at once (`verify` below) and
  stop on a failure, unless EXPENSES_HLEDGER_CHECK=background;
- the server checks each save in the background (`check_committed`, called by
  `review-dashboard/server/ledger_check.py`).

`finding()` reads hledger's error text and says what it found in plain words, with the
entry and accounts it names. `verify_store` checks a leased export of the store.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

ENV = "EXPENSES_HLEDGER_CHECK"
COMMAND = ("check", "-s", "ordereddates")
JOURNAL = "expense_ledger.ledger"
# How long hledger may take on one journal before the check counts as failed.
TIMEOUT = 120

TITLES = {
    "unbalanced": "An entry doesn’t balance",
    "conversion": "An entry mixes currencies without a conversion",
    "assertion": "A confirmed balance doesn’t hold",
    "account": "An account isn’t declared",
    "commodity": "A currency isn’t declared",
    "dates": "Entries are out of date order",
    "parse": "hledger couldn’t read the ledger",
    "other": "hledger found a problem",
}
APP_PROBLEM = (
    "AgentExpense’s own check passed this ledger, but hledger refused it, so the app and hledger "
    "disagree. This is a problem in AgentExpense, not in your entries. Copy the details and report it."
)


def find_hledger(environ=None) -> str | None:
    """The hledger to run, or None when it isn't installed (it is optional)."""
    environ = os.environ if environ is None else environ
    for name in ("HLEDGER_BIN", "HLEDGER"):
        value = environ.get(name)
        if value and (
            shutil.which(value, path=environ.get("PATH"))
            or (Path(value).is_file() and os.access(value, os.X_OK))
        ):
            return shutil.which(value, path=environ.get("PATH")) or value
    return shutil.which("hledger", path=environ.get("PATH"))


def run_hledger(hledger: str, journal: Path) -> tuple[bool, str]:
    """hledger's strict check of one journal: passed, and its error text."""
    try:
        done = subprocess.run(
            [hledger, "-f", str(journal), *COMMAND],
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return False, f"hledger did not finish within {TIMEOUT} seconds."
    except OSError as exc:
        return False, f"hledger could not start: {exc}"
    return done.returncode == 0, (done.stderr or done.stdout).strip()


LOCATION = re.compile(
    r"^hledger: Error: (?P<path>.+?):(?P<line>\d+)(?:-(?P<end>\d+))?(?::(?P<column>\d+))?:\s*$",
    re.M,
)
HEADER = re.compile(r"^(?P<date>\d{4}-\d{2}-\d{2})\s")


def blocks(journal_text: str) -> list[dict]:
    """Each transaction or rule in a journal: first and last line, date, id and posting accounts."""
    found, current = [], None
    for number, line in enumerate(journal_text.splitlines(), 1):
        if line and not line[0].isspace():
            current = None
            if HEADER.match(line) or line.startswith("~ "):
                match = HEADER.match(line)
                current = dict(
                    start=number,
                    end=number,
                    date=match["date"] if match else None,
                    id=None,
                    accounts=[],
                    rule=line.startswith("~ "),
                    description=line.split(" ", 2)[2]
                    if match and line.count(" ") >= 2
                    else None,
                )
                found.append(current)
            continue
        if current is None:
            continue
        if not line.strip():
            current = None
            continue
        current["end"] = number
        text = line.strip()
        if text.startswith(";"):
            tag = re.match(r";\s*id:\s*(\S+)", text)
            if tag and current["id"] is None:
                current["id"] = tag.group(1)
            continue
        account = re.split(r"\s{2,}|\t", text, maxsplit=1)[0]
        if account and account not in current["accounts"]:
            current["accounts"].append(account)
    return found


def finding(output: str, journal_text: str = "", journal: str | None = None) -> dict:
    """What hledger found, in plain words, with the entry, accounts and commodity it names."""
    text = output or ""
    location = LOCATION.search(text)
    line = int(location["line"]) if location else None
    in_journal = bool(location) and (
        journal is None or Path(location["path"]).name == Path(journal).name
    )
    block = None
    if line and in_journal:
        block = next(
            (b for b in blocks(journal_text) if b["start"] <= line <= b["end"]), None
        )
    value = dict(
        kind="other",
        title=TITLES["other"],
        summary="hledger’s strict check failed. Details has its own words.",
        line=line if in_journal else None,
        file=None if in_journal or not location else Path(location["path"]).name,
        entry_id=None,
        rule_id=None,
        date=None,
        description=None,
        accounts=[],
        account=None,
        commodity=None,
    )
    if block:
        value.update(
            date=block["date"],
            description=block["description"],
            accounts=list(block["accounts"]),
            **(
                {"rule_id": block["id"]} if block["rule"] else {"entry_id": block["id"]}
            ),
        )
    if re.search(r"multi-commodity transaction is unbalanced", text):
        value.update(
            kind="conversion",
            title=TITLES["conversion"],
            summary="An entry has amounts in different currencies and no cost that converts one into the other, so it doesn’t balance.",
        )
    elif re.search(r"transaction is unbalanced", text):
        residue = re.search(r"sum should be 0 but is:? (.+)", text)
        value.update(
            kind="unbalanced",
            title=TITLES["unbalanced"],
            summary="An entry doesn’t add up to zero"
            + (f": it is off by {residue.group(1).strip()}." if residue else "."),
        )
    elif match := re.search(r"Balance assertion failed in (.+)", text):
        account = match.group(1).strip()
        asserted = re.search(r"asserted balance is:\s+(.+)", text)
        calculated = re.search(r"calculated balance is:\s+(.+)", text)
        commodity = re.search(r"In commodity (\S+)", text)
        value.update(
            kind="assertion",
            title=TITLES["assertion"],
            account=account,
            commodity=commodity.group(1) if commodity else None,
            accounts=[account, *[a for a in value["accounts"] if a != account]],
            summary=f"The confirmed balance of {account} doesn’t match the entries before it"
            + (
                f": confirmed {asserted.group(1).strip()}, calculated {calculated.group(1).strip()}."
                if asserted and calculated
                else "."
            ),
        )
    elif match := re.search(r'account "(.+?)" has not been declared', text):
        account = match.group(1)
        value.update(
            kind="account",
            title=TITLES["account"],
            account=account,
            accounts=[account, *[a for a in value["accounts"] if a != account]],
            summary=f"An entry uses {account}, which isn’t in the ledger’s list of accounts.",
        )
    elif match := re.search(r'commodity "(.+?)" has not been declared', text):
        value.update(
            kind="commodity",
            title=TITLES["commodity"],
            commodity=match.group(1),
            summary=f"{match.group(1)} is used{' by an entry' if block else ''} but isn’t in the ledger’s list of currencies.",
        )
    elif re.search(r"out of order with the previous transaction", text):
        value.update(
            kind="dates",
            title=TITLES["dates"],
            summary="An entry comes after a later-dated entry in the ledger file, so the dates are out of order.",
        )
    elif location:
        where_line = (
            f"line {line} of {value['file']}"
            if value["file"]
            else f"line {line} of the exported ledger"
        )
        value.update(
            kind="parse",
            title=TITLES["parse"],
            summary=f"hledger couldn’t read {where_line}"
            + (", in an entry" if block else "")
            + ".",
        )
    return value


def describe(found: dict) -> str:
    """Plain words for a terminal: the title, the summary and what to do."""
    lines = [f"hledger second check failed: {found['title']}.", found["summary"]]
    if found["entry_id"]:
        lines.append(f"Entry: {found['entry_id']}")
    return "\n".join(lines)


def verify(root: Path, hledger: str | None) -> int:
    """`make verify-data`'s hledger step: run now, unless saves deferred it to the background."""
    if os.environ.get(ENV) == "background":
        print(
            "hledger second check: in the background (the server checks each commit; make verify-data runs it now)"
        )
        return 0
    if not hledger:
        print(
            "hledger is not installed: the second check is skipped (it is optional; see make doctor)"
        )
        return 0
    journal = root / JOURNAL
    ok, output = run_hledger(hledger, journal)
    if ok:
        print("hledger second check: passed")
        return 0
    text = journal.read_text(encoding="utf-8") if journal.is_file() else ""
    print(describe(finding(output, text, str(journal))), file=sys.stderr)
    print("\nhledger said:\n" + output, file=sys.stderr)
    return 1


def verify_files(root: Path, hledger: str | None) -> int:
    """The full JSON checks and hledger on a folder of store files: an export, a hand edit
    or a fixture."""
    from check_store import check
    from generate_ledger import render
    from store import entries, load

    documents = load(root)
    (root / JOURNAL).write_text(render(documents, root), encoding="utf-8")
    forecast = documents[root / "data/forecast.json"]
    print(
        f"Generated {len(entries(documents))} entries and {len(forecast)} forecast rules"
    )
    check(root)
    return verify(root, hledger)


def verify_store(root: Path, hledger: str | None) -> int:
    """`make verify-data` on a ledger: the store's own validation, then the full JSON checks and
    hledger on a leased export of the committed store, never the frozen root files."""
    from check_store import check
    from format3_store import connect, pinned_export
    from store import entries, load

    store = connect(root)
    # The store refuses a missing filed file without naming it: name it first.
    for path, document in store.snapshot()[1].items():
        if path.startswith("data/expenses/") or path == "data/card-statements.json":
            for entry in document:
                bill = (entry.get("bill") or {}).get("evidence", [])
                for source in (
                    [entry["source"]]
                    if "source" in entry
                    else [
                        *entry["evidence"],
                        *bill,
                    ]
                ):
                    if source.startswith("Bills/") and not (root / source).is_file():
                        raise ValueError(
                            f"{entry['id']}: missing or invalid evidence path {source!r}"
                        )
    store.validate()
    with pinned_export(root) as export:
        documents = load(export)
        forecast = documents[export / "data/forecast.json"]
        print(
            f"Generated {len(entries(documents))} entries and {len(forecast)} forecast rules"
        )
        check(export)
        return verify(export, hledger)


def committed(root: Path) -> str | None:
    """The ledger's committed revision, or None for a folder of files."""
    from format3_store import revision

    return revision(root)


def json_check(target: Path) -> str | None:
    """The JSON strict check of the snapshot: None when it passes, else its reason."""
    from store import load
    from strict_check import check

    try:
        check(load(target), target)
    except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
        return str(exc).splitlines()[0] if str(exc) else type(exc).__name__
    return None


def sqlite_changed_entries(target, base):
    from format3_store import GENERATION

    if not base or not GENERATION.fullmatch(base):
        return None
    incarnation, _, number = base.rpartition("-")
    current, _, latest = target.name.rpartition("-")
    number = int(number)
    if incarnation != current or not 1 <= number <= int(latest):
        return None
    tables = json.loads((target / "ledger-format3.json").read_bytes())["tables"]
    before = {}
    for change in tables["change_items"]:
        if change["change_number"] <= number or change["object_kind"] not in (
            "entry",
            "trash",
        ):
            continue
        original = change["before"]
        if original and original["path"].startswith("data/expenses/"):
            before.setdefault(change["object_id"], original["value"])
        else:
            before.setdefault(change["object_id"], None)
    changed = []
    # The table's own rows keep postings, notes and evidence in other tables.
    for entry in [
        entry
        for path in sorted((target / "data/expenses").glob("*.json"))
        for entry in json.loads(path.read_text(encoding="utf-8"))
    ]:
        identity = entry["id"]
        if identity in before and before[identity] != entry:
            changed.append(
                dict(
                    id=identity,
                    date=entry["date"],
                    description=entry["description"],
                    accounts=sorted({p["account"] for p in entry["postings"]}),
                    added=before[identity] is None,
                )
            )
    return sorted(changed, key=lambda e: (e["date"], e["id"]), reverse=True)


def check_committed(
    root: Path, base: str | None, hledger: str, work: Path, *, hledger_result=None
) -> dict:
    """Export the committed store and run hledger on its journal.

    `hledger_result(journal_path, journal_text)` replaces the hledger run (a test hook
    that feeds a result). On a failure the JSON strict check runs on the same export:
    when it passes, the app and hledger disagree (an app problem)."""
    from format3_store import connect
    from time import perf_counter

    start = perf_counter()
    work.mkdir(parents=True, exist_ok=True)
    # A new folder each time: publishing again into one trusts the export already there.
    with tempfile.TemporaryDirectory(prefix="export-", dir=work) as export:
        target = Path(connect(root).publish(Path(export), include_evidence=False))
        journal = target / JOURNAL
        ok, output = (
            hledger_result(journal, journal.read_text())
            if hledger_result
            else run_hledger(hledger, journal)
        )
        result = dict(
            commit=target.name,
            ok=ok,
            output=output,
            seconds=round(perf_counter() - start, 3),
        )
        if not ok:
            changed = sqlite_changed_entries(target, base)
            reason = json_check(target)
            result.update(
                finding=finding(output, journal.read_text(), str(journal)),
                app_problem=reason is None,
                changed=changed,
                base_missing=base is not None and changed is None,
            )
        return result


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser(
        "verify",
        help="hledger strict check of the ledger journal now (make verify-data)",
    )
    check.add_argument("--root", type=Path)
    check.add_argument("--hledger")
    snap = commands.add_parser(
        "snapshot", help="check the committed store; prints the result as JSON"
    )
    snap.add_argument("--root", type=Path, required=True)
    snap.add_argument("--base")
    snap.add_argument("--hledger", required=True)
    snap.add_argument("--work", type=Path, required=True)
    args = parser.parse_args(argv)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    if args.command == "verify":
        from ledger_manifest import activated
        from project_paths import ledger_root

        root = (args.root or ledger_root()).resolve()
        return (verify_store if activated(root) else verify_files)(
            root,
            find_hledger(
                {
                    **os.environ,
                    "HLEDGER_BIN": args.hledger or os.environ.get("HLEDGER_BIN", ""),
                }
            ),
        )
    print(
        json.dumps(
            check_committed(args.root.resolve(), args.base, args.hledger, args.work)
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
