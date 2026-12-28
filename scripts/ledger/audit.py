"""Append-only operation and hand-change audit records and weekly review commands."""

from __future__ import annotations
import argparse
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import secrets
import sys
import unicodedata
from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from store import ROOT, read_json, _unique_object
from proposal_consent import validate_consent

SCHEMA = Path(__file__).resolve().parents[2] / "schema/additions.schema.json"
FORMATS = FormatChecker()

_DATETIME_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})"
)
_YEAR_JSONL_RE = re.compile(r"\d{4}\.jsonl")


@FORMATS.checks("date-time")
def valid_timestamp(value):
    if not isinstance(value, str):
        return True
    try:
        return (
            bool(_DATETIME_RE.fullmatch(value))
            and datetime.fromisoformat(value.replace("z", "Z")).tzinfo is not None
        )
    except ValueError:
        return False


def stamp():
    return datetime.now(timezone.utc).isoformat()


def event(kind, **fields):
    return dict(version=1, id=secrets.token_hex(16), kind=kind, time=stamp(), **fields)


# Free text (notes, messages, reports) may hold paragraphs; names and identifiers may not.
TEXT = "\n"


def reject_invisible(
    value,
    field="answer",
    *,
    error=ValueError,
    allow="",
    text_fields=(),
    strict_lines=False,
):
    """Refuse hidden characters (zero-width, direction overrides, escapes) that make text read differently."""
    allowed = TEXT if field in text_fields else allow
    # New form and agent inputs also refuse Unicode line separators. Historic audit checks keep their original scope.
    controls = ("Cc", "Cf", "Zl", "Zp") if strict_lines else ("Cc", "Cf")
    if isinstance(value, str) and any(
        unicodedata.category(c) in controls and c not in allowed for c in value
    ):
        raise error(f"{field}: invisible or control character")
    if isinstance(value, dict):
        for key, item in value.items():
            reject_invisible(
                item,
                f"{field}.{key}",
                error=error,
                allow=allow,
                text_fields=text_fields,
                strict_lines=strict_lines,
            )
    elif isinstance(value, list):
        for item in value:
            reject_invisible(
                item,
                field,
                error=error,
                allow=allow,
                text_fields=text_fields,
                strict_lines=strict_lines,
            )


@lru_cache(maxsize=1)
def audit_validator():
    return Draft202012Validator(read_json(SCHEMA), format_checker=FORMATS)


def validate_event(validator, record):
    validator.validate(record)
    validate_consent(record)
    if record["kind"] in ("review-carry-over", "weekly-review-summary"):
        reject_invisible(record, record["kind"], allow=TEXT)


class UnknownAuditField(ValueError):
    """An unsupported field whose name and location can be shown during upgrade."""


def _older_audit_view(record):
    """Read old audit facts in the current shape, leaving the original JSONL intact."""
    if not isinstance(record, dict):
        return record
    if "legacy" in record:
        raise UnknownAuditField(
            "Unexpected audit field 'legacy'; it is reserved for the read view"
        )
    kind = record.get("kind")
    legacy = {}
    if kind in ("draft", "correction"):
        fields = (
            ("declined_rules", "rule_events", "usual")
            if kind == "draft"
            else ("rule_note", "receipt_details")
        )
        legacy.update((field, record.pop(field)) for field in fields if field in record)
        consent = record.get("account_consent")
        if (
            isinstance(consent, dict)
            and "method" not in consent
            and {"source", "time"} & consent.keys()
        ):
            legacy["account_consent"] = record.pop("account_consent")
        runs = record.get("runs")
        if isinstance(runs, list):
            errors = {
                str(index): run.pop("error_events")
                for index, run in enumerate(runs)
                if isinstance(run, dict) and "error_events" in run
            }
            if errors:
                legacy["run_error_events"] = errors
    if "rule_events" in legacy:
        record.setdefault(
            "rule_changes",
            [
                dict(id=row["rule_id"], before=row["before"], after=row["after"])
                for row in legacy["rule_events"]
            ],
        )
    if kind == "correction" and isinstance(record.get("changed_fields"), dict):
        legacy["changed_fields"] = record["changed_fields"]
        record["changed_fields"] = list(record["changed_fields"])
    receipt = legacy.get("receipt_details")
    if isinstance(receipt, dict) and isinstance(receipt.get("answer"), dict):
        answer = dict(receipt["answer"])
        if "commodity" in answer and "currency" not in answer:
            answer["currency"] = answer.pop("commodity")
        record.setdefault("receipt", dict(receipt, answer=answer))
    if (
        kind == "rule"
        and "rule_action" not in record
        and record.get("action") in ("edited", "undone", "made")
    ):
        legacy["action"] = record["rule_action"] = record.pop("action")
        snapshots = {key: record.pop(key) for key in ("before", "after")}
        if "rule_changes" in record:
            legacy.update(snapshots)
        else:
            record["rule_changes"] = [dict(id=record["rule_id"], **snapshots)]
    if kind == "review" and record.get("verdict") == "confirm":
        record["verdict"] = "ok"
    if kind == "review" and record.get("verdict") == "propose removal":
        # The older app's reviewer proposed removing the added entry: an issue, with the original verdict kept.
        legacy["verdict"] = record["verdict"]
        record["verdict"] = "issue"
    if legacy:
        record["legacy"] = legacy
    return record


def older_bill(value):
    """A bill in an audit line, whose older lines name its evidence and pay-by date differently."""
    if value is None or "evidence" in value:
        return deepcopy(value)
    return {
        "amount": value["amount"],
        "received": value["received"],
        "pay-by": value.get("pay_by"),
        "occurrence": value["occurrence"],
        "evidence": list(value["sources"]),
    }


def decode_record(line):
    return _older_audit_view(json.loads(line, object_pairs_hook=_unique_object))


def records(root=ROOT, *, check=False):
    """Audit lines in order. Each was checked against the schema when it was saved and
    never changes; `check` checks them again, for `make verify-data`."""
    from store import require_live

    root = Path(root)
    require_live(root / "data/additions")
    used = set()
    changes, commits = set(), set()
    result = []
    for path in sorted((root / "data/additions").glob("*.jsonl")):
        if not _YEAR_JSONL_RE.fullmatch(path.name):
            raise ValueError(f"Invalid audit year file: {path.name}")
        expected_year = int(path.stem)
        for number, line in enumerate(path.read_text().splitlines(), 1):
            try:
                record = decode_record(line)
                if check:
                    validate_event(audit_validator(), record)
                if record["kind"] == "change" and "change_id" in record:
                    if (
                        record["change_id"] in changes
                        or record["commit"]
                        and record["commit"] in commits
                    ):
                        raise ValueError("Duplicate recorded change")
                    changes.add(record["change_id"])
                    if record["commit"]:
                        commits.add(record["commit"])
                if record["id"] in used:
                    raise ValueError("Duplicate audit ID " + record["id"])
                if int(record["time"][:4]) != expected_year:
                    raise ValueError("Audit event is in the wrong year")
            except ValidationError as exc:
                if exc.validator == "additionalProperties":
                    raise UnknownAuditField(
                        f"{path.relative_to(root)}:{number}: {exc.json_path}: {exc.message}"
                    ) from None
                raise ValueError(f"{path.relative_to(root)}:{number}: {exc}") from exc
            except UnknownAuditField as exc:
                raise UnknownAuditField(
                    f"{path.relative_to(root)}:{number}: {exc}"
                ) from None
            except Exception as exc:
                raise ValueError(f"{path.relative_to(root)}:{number}: {exc}") from exc
            used.add(record["id"])
            result.append(record)
    return result


def audit_path(root, record):
    return root / "data/additions" / (record["time"][:4] + ".jsonl")


def line_bytes(record):
    return (
        json.dumps(record, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
        + "\n"
    ).encode()


def append(root, record, *, lines=None):
    """Caller holds the lock; optional lines are its current locked audit snapshot."""
    if isinstance(record, dict) and "legacy" in record:
        raise ValidationError("'legacy' is reserved for the older audit read view")
    validate_event(audit_validator(), record)
    current = records(root) if lines is None else lines
    if record["kind"] == "change" and any(
        r["kind"] == "change"
        and r["id"] != record["id"]
        and (
            r["change_id"] == record["change_id"]
            or record["commit"]
            and r["commit"] == record["commit"]
        )
        for r in current
    ):
        raise ValueError("Duplicate recorded change")
    existing = next((r for r in current if r["id"] == record["id"]), None)
    if existing:
        if existing != record:
            raise ValueError("Audit ID already contains a different record")
        return
    path = audit_path(root, record)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("Audit log must not be a symlink")
    if path.exists() and path.stat().st_size and not path.read_bytes().endswith(b"\n"):
        raise ValueError("Audit log has an incomplete final line")
    data = line_bytes(record)
    with path.open("ab") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    if lines is not None:
        lines.append(record)


def missing_entries(root, entry_ids, *, lines=None):
    return [
        (r["id"], identity)
        for r in (records(root) if lines is None else lines)
        for identity in (
            [r["entry_id"]]
            if r["kind"] == "draft" and r.get("entry_id")
            else r.get("entry_ids", [])
            if r["kind"] == "statement"
            else []
        )
        if identity not in entry_ids
    ]


REVIEW_INTERNAL = {
    "review",
    "rule-review",
    "weekly-review-run",
    "weekly-review-summary",
    "review-message",
    "review-carry-over",
    "review-resolution",
}


def unreviewed(lines):
    reviewed = {r["line_id"] for r in lines if r["kind"] == "review"}
    return [
        r for r in lines if r["kind"] not in REVIEW_INTERNAL and r["id"] not in reviewed
    ]


def warn_unattributed(root):
    """Commits from before the switch imported without an actor; the store records the answer."""
    from format3_review import unattributed

    try:
        missing = unattributed(root)
    except (ValueError, OSError) as exc:
        print(f"WARNING: couldn't check unrecorded commits: {exc}", file=sys.stderr)
        return
    for commit, change, message in missing:
        print(
            f"WARNING: unrecorded ledger commit {commit} (change {change or 'unknown'}): "
            + json.dumps(message.rstrip("\n")),
            file=sys.stderr,
        )
        print(
            "Answer Who made this change? for it in the dashboard's Queue, under Needs you.",
            file=sys.stderr,
        )


def review(
    session,
    verdicts,
    reviewer,
    message,
    *,
    operation,
    marker=None,
    rule_sources=None,
    carry=(),
):
    """Save one batch of verdicts in the held ledger session.

    `operation` is the batch's intake key; `marker` and `carry` are the weekly review's."""
    from review_write import audit_key, save_format3

    if not verdicts and not (marker and carry):
        raise ValueError("No verdicts given")
    if not reviewer.strip():
        raise ValueError("The reviewer must be named")
    root = session.export()
    lines = records(root)
    sources = {r["id"] for r in lines if r["kind"] not in REVIEW_INTERNAL}
    keys = [audit_key(event("review")) for item in verdicts]
    command = dict(
        action="verdicts",
        reviewer=reviewer,
        message=message,
        verdicts=[
            dict(
                item=item,
                line_display=str(item.get("line")) if isinstance(item, dict) else "",
                key=key,
            )
            for item, key in zip(verdicts, keys)
        ],
    )
    if marker:
        command["batch"] = dict(
            **{
                k: v
                for k, v in marker.items()
                if k not in ("version", "id", "kind", "time", "status")
            },
            carry=[
                dict(
                    key=audit_key(row),
                    review_issue_id=row["review_issue_id"],
                    decide=row["decide"],
                    prior_turns=row["prior_turns"],
                )
                for row in carry
            ],
            rule_sources=rule_sources or {},
        )

    def state():
        candidates = {
            item["rule"]
            for item in verdicts
            if isinstance(item, dict)
            and set(item) == {"rule", "verdict", "reason"}
            and isinstance(item["rule"], str)
            and re.fullmatch("[0-9a-f]{16}", item["rule"])
        }
        rules = (
            [
                r["id"]
                for r in read_json(root / "data/forecast.json")
                if r["id"] in candidates
            ]
            if candidates
            else []
        )
        return dict(sources=list(sources), rules=rules)

    def unseen(plan):
        seen = {row["line_id"] for row in plan["audit"] if row["kind"] == "review"}
        if any(row["kind"] == "review" and row["line_id"] in seen for row in lines):
            raise ValueError("The audit line already has a verdict")

    return save_format3(
        session,
        command,
        key=operation,
        operation=operation,
        row=audit_key(marker) if marker else keys[0],
        state=state,
        checks=(unseen,),
    )


def since_time(value, at=None):
    at = at or datetime.now().astimezone()
    if re.fullmatch(r"\d+d", value):
        return at - timedelta(days=int(value[:-1]))
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.astimezone()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    sub = parser.add_subparsers(dest="command", required=True)
    listing = sub.add_parser("list")
    listing.add_argument("--since", help="7d by default, unless --unreviewed")
    listing.add_argument(
        "--unreviewed",
        action="store_true",
        help="operation and hand-change lines without a verdict, of any age",
    )
    listing.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    from ledger_manifest import activated, read_manifest, sqlite_identity

    format3 = activated(root)
    # A checkout without the ledger (such as an application worktree) must not read as an empty log.
    if not format3 and not (root / "data").is_dir():
        parser.error(
            f"No ledger at {root}: run from the project root, or set LEDGER_DIR"
        )
    try:
        sqlite_identity(root) if format3 else read_manifest(root)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        if format3:  # The committed store, read as format 2 files.
            from format3_store import pinned_export

            with pinned_export(root) as export:
                lines = records(export)
        else:
            lines = records(root)
    except (ValueError, OSError) as exc:
        print("WARNING: cannot read audit records: " + str(exc), file=sys.stderr)
        if args.json:
            print("[]")
        return
    if args.unreviewed:
        if format3:
            warn_unattributed(root)
        lines = unreviewed(lines)
    if args.since or not args.unreviewed:
        lines = [
            r
            for r in lines
            if datetime.fromisoformat(r["time"]) >= since_time(args.since or "7d")
        ]
    if args.json:
        print(json.dumps(lines, ensure_ascii=False, indent=2))
    else:
        for r in lines:
            summary = (
                r["message"].splitlines()[0]
                if r.get("message")
                else r.get(
                    "action",
                    r.get(
                        "outcome",
                        r.get("verdict", r.get("statement", {}).get("periodEnd", "")),
                    ),
                )
            )
            if r["kind"] == "change":
                summary = f"{r['actor']}: {summary} ({len(r['entries'])} entries, {len(r['rules'])} rules, {len(r['paths'])} paths)"
            print(f"{r['time']} {r['id']} {r['kind']} {summary}")
            print(json.dumps(r, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
