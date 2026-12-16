"""Append-only operation and hand-change audit records and weekly review commands."""

from __future__ import annotations
import argparse
from collections import OrderedDict
from datetime import date, datetime, timedelta, timezone
import json
import hashlib
import math
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
import unicodedata
from typing import Any
from contextvars import ContextVar
from dataclasses import dataclass
from jsonschema import Draft202012Validator, FormatChecker, ValidationError
from store import ROOT, read_json, _unique_object
from ledger_lock import ledger_lock
from proposal_consent import validate_consent

_DEFAULT_SCHEMA = Path(__file__).resolve().parents[2] / "schema/additions.schema.json"
SCHEMA = _DEFAULT_SCHEMA
FORMATS = FormatChecker()

_DATETIME_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})"
)
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_HEX16_RE = re.compile(r"[0-9a-f]{16}")
_HEX32_RE = re.compile(r"[0-9a-f]{32}")
_HEX40_RE = re.compile(r"[0-9a-f]{40}")
_HEX64_RE = re.compile(r"[0-9a-f]{64}")
_CHANGE_ID_RE = re.compile(r"[k-z]{32}")
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_CLIENT_TIME_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?[+-](?:(?:0\d|1[0-3]):[0-5]\d|14:00)"
)
_CLIENT_ZONE_RE = re.compile(r"[A-Za-z0-9_+/-]+")
_EVIDENCE_REV_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-fA-F-]{36}-[0-9]{20})")
_MSG_EVIDENCE_PATH_RE = re.compile(
    r"Bills/Reviews/[0-9a-f]{32}/[0-9a-f]{32}/[0-9a-f]{32}\.(?:pdf|png|jpg|webp|csv|xls|xlsx)"
)
_BILL_AMOUNT_RE = re.compile(r"(?:0|[1-9][0-9]*)\.[0-9]+")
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


_VALIDATOR_LOCK = threading.RLock()
_CACHED_SCHEMA: tuple[Path, dict, bytes, Any] | None = None
_FAST_VALIDATOR_IDS: dict[int, bool] = {}

_AUDIT_CACHE_LOCK = threading.RLock()
_AUDIT_CACHE: OrderedDict[Path, tuple[tuple, tuple[dict, ...]]] = OrderedDict()
_AUDIT_CACHE_MAX = 8


def _schema_bundle():
    global _CACHED_SCHEMA
    path = Path(SCHEMA)
    with _VALIDATOR_LOCK:
        if _CACHED_SCHEMA is not None and _CACHED_SCHEMA[0] == path:
            return _CACHED_SCHEMA[1], _CACHED_SCHEMA[2], _CACHED_SCHEMA[3]
        schema = read_json(path)
        digest = hashlib.sha256(json.dumps(schema).encode()).digest()
        validator = Draft202012Validator(schema, format_checker=FORMATS)
        _CACHED_SCHEMA = (path, schema, digest, validator)
        _FAST_VALIDATOR_IDS.clear()
        if path == _DEFAULT_SCHEMA:
            _FAST_VALIDATOR_IDS[id(validator)] = True
        return schema, digest, validator


def _validator_matches_default(validator):
    if Path(SCHEMA) != _DEFAULT_SCHEMA:
        return False
    vid = id(validator)
    matched = _FAST_VALIDATOR_IDS.get(vid)
    if matched is not None:
        return matched
    schema, _, _ = _schema_bundle()
    matched = validator.schema == schema
    if len(_FAST_VALIDATOR_IDS) > 64:
        _FAST_VALIDATOR_IDS.clear()
    _FAST_VALIDATOR_IDS[vid] = matched
    return matched


def _is_date(value):
    if type(value) is not str or not _DATE_RE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def _is_dt(value):
    return type(value) is str and valid_timestamp(value)


def _is_hex16(value):
    return type(value) is str and bool(_HEX16_RE.fullmatch(value))


def _is_hex32(value):
    return type(value) is str and bool(_HEX32_RE.fullmatch(value))


def _is_hex40(value):
    return type(value) is str and bool(_HEX40_RE.fullmatch(value))


def _is_hex64(value):
    return type(value) is str and bool(_HEX64_RE.fullmatch(value))


def _is_change_id(value):
    return type(value) is str and bool(_CHANGE_ID_RE.fullmatch(value))


def _is_uuid(value):
    return type(value) is str and bool(_UUID_RE.fullmatch(value))


def _is_review_text(value):
    return type(value) is str and 1 <= len(value) <= 600


def _is_str_list(value, *, unique=False):
    if type(value) is not list:
        return False
    for item in value:
        if type(item) is not str:
            return False
    return not unique or len(set(value)) == len(value)


def _is_hex32_list(value, *, min_items=0, max_items=None):
    if type(value) is not list:
        return False
    n = len(value)
    if n < min_items or (max_items is not None and n > max_items):
        return False
    for item in value:
        if not _is_hex32(item):
            return False
    return len(set(value)) == n


_KINDS = frozenset(
    {
        "draft",
        "statement",
        "review",
        "review-action",
        "rule",
        "rule-review",
        "correction",
        "retention",
        "change",
        "baseline",
        "weekly-review-run",
        "review-resolution",
        "review-message",
        "review-carry-over",
        "weekly-review-summary",
    }
)
_OUTCOMES = frozenset({"added", "failed", "not_expense", "discarded"})
_EXTRACTIONS = frozenset({"parser", "agent", "reader"})
_VERDICTS = frozenset({"ok", "issue", "covered"})
_REVIEW_ACTIONS = frozenset(
    {
        "resolve",
        "followup",
        "acknowledge",
        "separate",
        "undo-separate",
        "merge",
        "import",
        "keep-pending",
        "confirm-pending",
    }
)
_RULE_ACTIONS = frozenset(
    {
        "made",
        "edited",
        "paused",
        "resumed",
        "ended",
        "restored",
        "removed",
        "kept",
        "undone",
        "catch-up",
        "backfill",
        "bill-saved",
        "bill-removed",
        "bill-paid",
    }
)
_BILL_RULE_ACTIONS = frozenset({"bill-saved", "bill-removed", "bill-paid"})
_RETENTION_ACTIONS = frozenset(
    {
        "deleted",
        "restored",
        "restore-refused",
        "removed-for-good",
        "queue-trashed",
        "queue-restored",
        "settings-changed",
    }
)
_FAILURE_KINDS = frozenset(
    {"usage_limit", "auth", "transient", "timeout", "invalid_schema", "bad_answer"}
)
_REASONS = frozenset(
    {
        "amount-date-gap",
        "dissimilar-name",
        "several-candidates",
        "overlapping-statements",
        "imported-after-start",
    }
)
_PATH_STATUSES = frozenset({"added", "modified", "removed", "renamed", "copied"})
_RUN_REQ = frozenset(
    {"model", "effort", "start", "end", "outcome", "usage", "lookups", "error"}
)
_RUN_ALLOWED = _RUN_REQ | frozenset(
    {
        "question",
        "doubts",
        "duration",
        "adapter",
        "errors",
        "failure_kind",
        "reset_at",
        "stderr_tail",
        "normalisations",
    }
)
_CHANGE_ITEM_ALLOWED = frozenset(
    {
        "entry_id",
        "other_id",
        "match_version",
        "before_version",
        "after_version",
        "decision",
        "reason",
        "undoes",
        "kept_id",
        "removed_id",
        "sources",
        "notes",
        "original",
    }
)
_DECISION_REQ = frozenset({"status", "account", "label", "notes", "updatedAt"})
_DECISION_ALLOWED = _DECISION_REQ | frozenset({"postingTarget", "noteEdits"})
_REFUSAL_REQ = frozenset(
    {
        "kind",
        "account",
        "account_label",
        "date",
        "entry_id",
        "source",
        "commodity",
        "asserted",
        "calculated",
        "difference",
        "possible_duplicates",
        "detail",
    }
)
_REFUSAL_ALLOWED = _REFUSAL_REQ | frozenset({"other_problems", "restriction"})

_CARRY_OVER_KEYS = frozenset(
    {
        "version",
        "id",
        "kind",
        "time",
        "run_id",
        "review_issue_id",
        "decide",
        "prior_turns",
        "incarnation",
        "change_number",
    }
)
_SUMMARY_KEYS = frozenset(
    {
        "version",
        "id",
        "kind",
        "time",
        "run_id",
        "report",
        "incarnation",
        "change_number",
    }
)
_MESSAGE_KEYS = frozenset(
    {
        "version",
        "id",
        "kind",
        "time",
        "operation_id",
        "review_issue_id",
        "actor",
        "reply_to",
        "text",
        "request_hash",
        "draft_id",
        "message_evidence",
        "suggestion",
        "incarnation",
        "change_number",
    }
)
_RESOLUTION_KEYS = frozenset(
    {
        "version",
        "id",
        "kind",
        "time",
        "operation_id",
        "review_issue_id",
        "actor",
        "note",
        "incarnation",
        "change_number",
    }
)
_CHANGE_KEYS = frozenset(
    {
        "version",
        "id",
        "kind",
        "time",
        "note",
        "actor",
        "message",
        "change_id",
        "commit",
        "incarnation",
        "change_number",
        "entries",
        "rules",
        "paths",
    }
)
_BASELINE_KEYS = frozenset(
    {
        "version",
        "id",
        "kind",
        "time",
        "actor",
        "message",
        "baseline",
        "incarnation",
        "change_number",
    }
)
_NON_CHANGE_KEYS = frozenset(
    {
        "version",
        "id",
        "kind",
        "time",
        "draft_id",
        "outcome",
        "text",
        "saved_at",
        "pieces",
        "files",
        "questions",
        "runs",
        "proposal",
        "doubts",
        "check_errors",
        "error",
        "entry_id",
        "statement",
        "counts",
        "decisions",
        "entry_ids",
        "confirmed_entry_ids",
        "extraction",
        "line_id",
        "verdict",
        "note",
        "reviewer",
        "client_time",
        "client_zone",
        "action",
        "request_id",
        "request_hash",
        "changes",
        "refused_entries",
        "finished_by",
        "account_consent",
        "usual_payment",
        "rule_changes",
        "rule_id",
        "rule_action",
        "undoes",
        "reversal_id",
        "rule_verdict",
        "reason",
        "operation_id",
        "before",
        "after",
        "changed_fields",
        "actor",
        "result",
        "receipt",
        "refusal",
        "bill",
        "amount_check",
        "retention_action",
        "selected",
        "details",
        "message",
        "legacy",
        "baseline",
        "run_id",
        "batch",
        "trigger",
        "slot",
        "started",
        "ended",
        "adapter",
        "model",
        "effort",
        "period",
        "checked",
        "issues",
        "status",
        "rule_sources",
        "decide",
        "title",
        "points",
        "evidence",
        "choices",
        "suggestion",
        "evidence_refs",
        "review_issue_id",
        "review_suggestion_id",
        "review_suggestion_edited",
        "review_proposal_id",
        "reply_to",
        "message_evidence",
        "prior_turns",
        "report",
        "incarnation",
        "change_number",
    }
)
_ALL_TOP_KEYS = _NON_CHANGE_KEYS | _CHANGE_KEYS

_DRAFT_REQ = (
    "draft_id",
    "outcome",
    "text",
    "saved_at",
    "pieces",
    "files",
    "questions",
    "runs",
    "proposal",
    "doubts",
    "check_errors",
    "error",
    "entry_id",
)
_STATEMENT_REQ = ("statement", "counts", "decisions", "entry_ids", "extraction")
_REVIEW_REQ = ("line_id", "verdict", "note", "reviewer")
_REVIEW_ACTION_REQ = ("action", "request_id", "request_hash", "changes")
_RULE_REVIEW_REQ = ("rule_id", "rule_verdict", "reason", "reviewer")
_CORRECTION_REQ = (
    "entry_id",
    "operation_id",
    "before",
    "after",
    "changed_fields",
    "reason",
    "actor",
)
_RETENTION_REQ = (
    "retention_action",
    "operation_id",
    "request_hash",
    "selected",
    "details",
    "result",
    "client_time",
    "client_zone",
)
_WEEKLY_RUN_REQ = (
    "run_id",
    "trigger",
    "slot",
    "started",
    "ended",
    "adapter",
    "model",
    "effort",
    "period",
    "checked",
    "issues",
    "status",
)


def _valid_files(value):
    if type(value) is not list:
        return False
    for item in value:
        if type(item) is not dict or "original_name" not in item:
            return False
        if type(item["original_name"]) is not str:
            return False
        for k, v in item.items():
            if k == "original_name":
                continue
            if k == "filed_path":
                if type(v) is not str:
                    return False
            else:
                return False
    return True


def _valid_questions(value):
    if type(value) is not list:
        return False
    for item in value:
        if type(item) is not dict:
            return False
        if not (
            "question" in item
            and "answer" in item
            and "asked_at" in item
            and type(item["question"]) is str
            and (item["answer"] is None or type(item["answer"]) is str)
            and _is_dt(item["asked_at"])
        ):
            return False
        n = len(item)
        if n == 3:
            continue
        if n == 4 and "answered_at" in item and _is_dt(item["answered_at"]):
            continue
        return False
    return True


def _valid_runs(value):
    if type(value) is not list:
        return False
    for run in value:
        if type(run) is not dict:
            return False
        keys = run.keys()
        if not (_RUN_REQ <= keys <= _RUN_ALLOWED):
            return False
        if (
            type(run["model"]) is not str
            or type(run["effort"]) is not str
            or not _is_dt(run["start"])
            or not (run["end"] is None or _is_dt(run["end"]))
            or not (run["outcome"] is None or type(run["outcome"]) is str)
            or type(run["usage"]) is not dict
            or type(run["lookups"]) is not list
            or not all(type(x) is dict for x in run["lookups"])
            or not (run["error"] is None or type(run["error"]) is str)
        ):
            return False
        if "question" in run and not (
            run["question"] is None or type(run["question"]) is str
        ):
            return False
        if "doubts" in run and not _is_str_list(run["doubts"]):
            return False
        if "duration" in run:
            dur = run["duration"]
            if not (
                dur is None
                or type(dur) is int
                or (type(dur) is float and math.isfinite(dur))
            ):
                return False
        if "adapter" in run and type(run["adapter"]) is not str:
            return False
        if "errors" in run and not _is_str_list(run["errors"]):
            return False
        if "failure_kind" in run and not (
            type(run["failure_kind"]) is str and run["failure_kind"] in _FAILURE_KINDS
        ):
            return False
        if "reset_at" in run and not (
            run["reset_at"] is None or _is_dt(run["reset_at"])
        ):
            return False
        if "stderr_tail" in run and not (
            type(run["stderr_tail"]) is str and len(run["stderr_tail"]) <= 4000
        ):
            return False
        if "normalisations" in run and not _is_str_list(run["normalisations"]):
            return False
    return True


def _valid_decision(d):
    if type(d) is not dict or not (_DECISION_REQ <= d.keys() <= _DECISION_ALLOWED):
        return False
    if (
        d["status"] not in ("resolved", "followup")
        or type(d["account"]) is not str
        or type(d["label"]) is not str
        or type(d["notes"]) is not str
        or type(d["updatedAt"]) is not str
    ):
        return False
    if "postingTarget" in d:
        pt = d["postingTarget"]
        if (
            type(pt) is not dict
            or pt.keys() != {"account", "indexes"}
            or type(pt["account"]) is not str
            or len(pt["account"]) < 1
            or type(pt["indexes"]) is not list
            or len(pt["indexes"]) < 1
            or not all(type(i) is int and i >= 0 for i in pt["indexes"])
            or len(set(pt["indexes"])) != len(pt["indexes"])
        ):
            return False
    if "noteEdits" in d:
        ne = d["noteEdits"]
        if type(ne) is not list:
            return False
        for row in ne:
            if (
                type(row) is not dict
                or row.keys() != {"index", "before", "after"}
                or type(row["index"]) is not int
                or row["index"] < 0
                or type(row["before"]) is not str
                or type(row["after"]) is not str
                or len(row["after"]) < 1
            ):
                return False
    return True


def _valid_changes(value):
    if type(value) is not list or len(value) < 1:
        return False
    for item in value:
        if type(item) is not dict:
            return False
        keys = item.keys()
        if not (
            {"entry_id", "before_version", "after_version"}
            <= keys
            <= _CHANGE_ITEM_ALLOWED
        ):
            return False
        if (
            not _is_hex16(item["entry_id"])
            or type(item["before_version"]) is not str
            or type(item["after_version"]) is not str
        ):
            return False
        if "match_version" in item and (
            not _is_hex64(item["match_version"]) or not {"other_id", "decision"} <= keys
        ):
            return False
        if "other_id" in item and not _is_hex16(item["other_id"]):
            return False
        if "decision" in item and not _valid_decision(item["decision"]):
            return False
        if "reason" in item and not (
            type(item["reason"]) is str and item["reason"] in _REASONS
        ):
            return False
        if "undoes" in item and not _is_hex32(item["undoes"]):
            return False
        if "kept_id" in item and type(item["kept_id"]) is not str:
            return False
        if "removed_id" in item and type(item["removed_id"]) is not str:
            return False
        if "sources" in item and not _is_str_list(item["sources"]):
            return False
        if "notes" in item and not _is_str_list(item["notes"]):
            return False
        if "original" in item and type(item["original"]) is not dict:
            return False
    return True


def _valid_refusal(value):
    if type(value) is not dict or not (
        _REFUSAL_REQ <= value.keys() <= _REFUSAL_ALLOWED
    ):
        return False
    if value["kind"] != "confirmed_balance":
        return False
    for k in (
        "account",
        "account_label",
        "date",
        "entry_id",
        "commodity",
        "asserted",
        "calculated",
        "difference",
        "detail",
    ):
        if type(value[k]) is not str:
            return False
    src = value["source"]
    if type(src) is not dict or not (
        {"kind", "label", "date"} <= src.keys() <= {"kind", "label", "date", "path"}
    ):
        return False
    if (
        src["kind"] not in ("statement", "balance")
        or type(src["label"]) is not str
        or type(src["date"]) is not str
        or ("path" in src and type(src["path"]) is not str)
    ):
        return False
    dups = value["possible_duplicates"]
    if type(dups) is not list:
        return False
    for d in dups:
        if (
            type(d) is not dict
            or d.keys() != {"entry_id", "date", "description", "amount", "commodity"}
            or not all(type(x) is str for x in d.values())
        ):
            return False
    if "other_problems" in value and not _is_str_list(value["other_problems"]):
        return False
    if "restriction" in value and value["restriction"] not in (
        "locked_posting",
        "date_window",
        "same_day_order",
    ):
        return False
    return True


def _valid_bill(value):
    if type(value) is not dict:
        return False
    keys = value.keys()
    if (
        {"amount", "received", "occurrence", "sources"}
        <= keys
        <= {
            "amount",
            "received",
            "pay_by",
            "occurrence",
            "sources",
        }
    ):
        if (
            type(value["amount"]) is str
            and _BILL_AMOUNT_RE.fullmatch(value["amount"])
            and _is_date(value["received"])
            and _is_date(value["occurrence"])
            and ("pay_by" not in value or _is_date(value["pay_by"]))
            and _is_str_list(value["sources"], unique=True)
            and all(
                len(s) >= 1 and "\r" not in s and "\n" not in s
                for s in value["sources"]
            )
        ):
            return True
    if keys == {"amount", "received", "pay-by", "occurrence", "evidence"}:
        if (
            type(value["amount"]) is str
            and _BILL_AMOUNT_RE.fullmatch(value["amount"])
            and _is_date(value["received"])
            and _is_date(value["occurrence"])
            and (value["pay-by"] is None or _is_date(value["pay-by"]))
            and _is_str_list(value["evidence"], unique=True)
            and all(
                len(s) >= 1 and "\r" not in s and "\n" not in s
                for s in value["evidence"]
            )
        ):
            return True
    return False


def _valid_paths(value):
    if type(value) is not list:
        return False
    for item in value:
        if type(item) is not dict:
            return False
        keys = item.keys()
        if not ({"path", "status"} <= keys <= {"path", "status", "source"}):
            return False
        if (
            type(item["path"]) is not str
            or len(item["path"]) < 1
            or type(item["status"]) is not str
            or item["status"] not in _PATH_STATUSES
        ):
            return False
        if item["status"] in ("renamed", "copied"):
            if (
                "source" not in item
                or type(item["source"]) is not str
                or len(item["source"]) < 1
            ):
                return False
        elif "source" in item:
            return False
    return True


def _valid_change_items(value, actions, diff_action):
    if type(value) is not list:
        return False
    for item in value:
        if type(item) is not dict:
            return False
        keys = item.keys()
        if not (
            {"id", "action"} <= keys <= {"id", "action", "entry", "changed_fields"}
        ):
            return False
        if (
            type(item["id"]) is not str
            or type(item["action"]) is not str
            or item["action"] not in actions
        ):
            return False
        if item["action"] == diff_action:
            if "changed_fields" not in item or "entry" in item:
                return False
            cf = item["changed_fields"]
            if type(cf) is not dict or len(cf) < 1:
                return False
            for v in cf.values():
                if type(v) is not dict or v.keys() != {"before", "after"}:
                    return False
        else:
            if "entry" not in item or "changed_fields" in item:
                return False
            e = item["entry"]
            if type(e) is not dict or "id" not in e or type(e["id"]) is not str:
                return False
    return True


def _valid_baseline(value):
    if type(value) is not dict or value.keys() != {
        "from_format",
        "to_format",
        "checkpoint",
        "change_id",
        "paths",
    }:
        return False
    return (
        type(value["from_format"]) is int
        and value["from_format"] >= 0
        and type(value["to_format"]) is int
        and value["to_format"] >= 0
        and _is_hex40(value["checkpoint"])
        and (value["change_id"] is None or _is_change_id(value["change_id"]))
        and _valid_paths(value["paths"])
    )


def _valid_weekly_report(value):
    if type(value) is not dict or value.keys() != {"fine", "decisions", "patterns"}:
        return False
    fine = value["fine"]
    if type(fine) is not list or len(fine) > 200:
        return False
    for row in fine:
        if (
            type(row) is not dict
            or row.keys() != {"reason", "lines"}
            or not _is_review_text(row["reason"])
            or not _is_hex32_list(row["lines"], min_items=1, max_items=3200)
        ):
            return False
    if not _is_hex32_list(value["decisions"], max_items=3200):
        return False
    patterns = value["patterns"]
    if type(patterns) is not list or len(patterns) > 20:
        return False
    for row in patterns:
        if (
            type(row) is not dict
            or row.keys() != {"note", "citations", "suggested_change"}
            or not _is_review_text(row["note"])
            or not _is_hex32_list(row["citations"], min_items=1, max_items=20)
            or not (
                row["suggested_change"] is None
                or _is_review_text(row["suggested_change"])
            )
        ):
            return False
    return True


def _valid_suggestion(value):
    if type(value) is not dict or "kind" not in value:
        return False
    k = value["kind"]
    if k == "question-only":
        if "confirmation" in value:
            fact = value["confirmation"]
            return (
                value.keys() == {"kind", "confirmation"}
                and isinstance(fact, dict)
                and fact.keys() == {"field", "target", "purchase", "version", "note"}
                and fact["field"] in ("date", "reference", "repayment")
                and _is_hex16(fact["target"])
                and (
                    _is_hex16(fact["purchase"])
                    if fact["field"] == "repayment"
                    else fact["purchase"] is None
                )
                and _is_hex64(fact["version"])
                and _is_review_text(fact["note"])
            )
        if "outcome" in value:
            return value.keys() == {"kind", "outcome"} and value["outcome"] in (
                "confirmed",
                "question",
                "evidence",
                "manual",
                "undecided",
            )
        return value.keys() <= {"kind", "reason"} and (
            "reason" not in value or _is_review_text(value["reason"])
        )
    if k in ("entry", "rule"):
        return (
            value.keys() == {"kind", "id", "target", "version", "form"}
            and _is_hex32(value["id"])
            and _is_hex16(value["target"])
            and _is_hex64(value["version"])
            and type(value["form"]) is dict
        )
    return False


def _valid_evidence_refs(value):
    if type(value) is not list:
        return False
    seen = set()
    for item in value:
        if type(item) is not dict or item.keys() != {"id", "path", "revision"}:
            return False
        eid, path, rev = item["id"], item["path"], item["revision"]
        if (
            not _is_hex32(eid)
            or type(path) is not str
            or not path.startswith("Bills/")
            or type(rev) is not str
            or not _EVIDENCE_REV_RE.fullmatch(rev)
        ):
            return False
        sig = (eid, path, rev)
        if sig in seen:
            return False
        seen.add(sig)
    return True


def _valid_message_evidence(value):
    if type(value) is not list or not (1 <= len(value) <= 50):
        return False
    seen = set()
    for item in value:
        if type(item) is not dict or item.keys() != {"path", "size", "digest"}:
            return False
        path, size, digest = item["path"], item["size"], item["digest"]
        if (
            type(path) is not str
            or not _MSG_EVIDENCE_PATH_RE.fullmatch(path)
            or type(size) is not int
            or not (1 <= size <= 26214400)
            or not _is_hex64(digest)
        ):
            return False
        sig = (path, size, digest)
        if sig in seen:
            return False
        seen.add(sig)
    return True


def _valid_property(key, value):
    if key == "version":
        return type(value) is int and value == 1
    if key in (
        "id",
        "run_id",
        "review_issue_id",
        "reply_to",
        "review_suggestion_id",
        "review_proposal_id",
        "line_id",
        "request_id",
        "undoes",
        "operation_id",
    ):
        return _is_hex32(value)
    if key == "kind":
        return type(value) is str and value in _KINDS
    if key in ("time", "started", "ended"):
        return _is_dt(value)
    if key == "prior_turns":
        return _is_hex32_list(value, max_items=6)
    if key == "report":
        return _valid_weekly_report(value)
    if key in ("batch", "change_number"):
        return type(value) is int and value >= 1
    if key == "trigger":
        return value in ("manual", "scheduled")
    if key == "slot":
        return value is None or _is_date(value)
    if key in ("adapter", "model", "effort", "actor"):
        return type(value) is str and len(value) >= 1
    if key == "period":
        return (
            type(value) is list
            and len(value) == 2
            and all(x is None or _is_dt(x) for x in value)
        )
    if key in ("checked", "issues"):
        return type(value) is int and value >= 0
    if key == "status":
        return type(value) is str and value in (
            "batch",
            "completed",
            "empty",
            "partial",
        )
    if key == "rule_sources":
        return _is_hex32_list(value, min_items=1)
    if key == "decide":
        return _is_review_text(value)
    if key == "title":
        return type(value) is str and 1 <= len(value) <= 60
    if key == "points":
        return (
            type(value) is list
            and 1 <= len(value) <= 3
            and all(type(x) is str and 1 <= len(x) <= 160 for x in value)
        )
    if key == "evidence":
        return _is_hex32_list(value)
    if key == "evidence_refs":
        return _valid_evidence_refs(value)
    if key == "message_evidence":
        return _valid_message_evidence(value)
    if key == "review_suggestion_edited":
        return type(value) is bool
    if key == "choices":
        return (
            type(value) is list
            and len(value) == 2
            and _is_review_text(value[0])
            and _is_review_text(value[1])
        )
    if key == "suggestion":
        return _valid_suggestion(value)
    if key in ("draft_id", "text", "note", "reviewer", "reason", "message"):
        return type(value) is str
    if key == "outcome":
        return type(value) is str and value in _OUTCOMES
    if key == "saved_at":
        return value is None or _is_dt(value)
    if key in ("pieces", "proposal"):
        return value is None or type(value) is dict
    if key == "files":
        return _valid_files(value)
    if key == "questions":
        return _valid_questions(value)
    if key == "runs":
        return _valid_runs(value)
    if key in ("doubts", "check_errors", "selected"):
        return _is_str_list(value)
    if key in ("error", "entry_id"):
        return value is None or type(value) is str
    if key == "statement":
        return (
            type(value) is dict
            and "periodStart" in value
            and "periodEnd" in value
            and "source" in value
            and _is_date(value["periodStart"])
            and _is_date(value["periodEnd"])
            and type(value["source"]) is str
        )
    if key == "counts":
        return type(value) is dict and all(
            type(v) is int and v >= 0 for v in value.values()
        )
    if key == "decisions":
        return type(value) is list and all(type(x) is dict for x in value)
    if key in ("entry_ids", "changed_fields"):
        return _is_str_list(value, unique=True)
    if key == "confirmed_entry_ids":
        return (
            type(value) is list
            and all(_is_hex16(x) for x in value)
            and len(set(value)) == len(value)
        )
    if key == "extraction":
        return type(value) is str and value in _EXTRACTIONS
    if key == "verdict":
        return type(value) is str and value in _VERDICTS
    if key == "client_time":
        return _is_dt(value) and bool(_CLIENT_TIME_RE.fullmatch(value))
    if key == "client_zone":
        return (
            type(value) is str
            and len(value) >= 1
            and bool(_CLIENT_ZONE_RE.fullmatch(value))
        )
    if key == "action":
        return type(value) is str and value in _REVIEW_ACTIONS
    if key == "refused_entries":
        return type(value) is dict and all(
            _is_hex16(k) and type(v) is str for k, v in value.items()
        )
    if key == "request_hash":
        return _is_hex64(value)
    if key == "changes":
        return _valid_changes(value)
    if key == "finished_by":
        return (
            type(value) is dict
            and value.keys() == {"actor", "reason"}
            and value["actor"] == "user"
            and type(value["reason"]) is str
        )
    if key == "account_consent":
        return (
            type(value) is dict
            and value.keys() == {"proposal_hash", "accounts", "method"}
            and _is_hex64(value["proposal_hash"])
            and _is_str_list(value["accounts"], unique=True)
            and value["method"] in ("create-and-add", "hand-ticks")
        )
    if key == "usual_payment":
        return (
            type(value) is dict
            and value.keys()
            == {
                "rule_id",
                "occurrence",
                "request_hash",
                "estimated",
                "update_rule",
                "another_anyway",
                "remember_account",
            }
            and _is_hex16(value["rule_id"])
            and _is_date(value["occurrence"])
            and _is_hex64(value["request_hash"])
            and type(value["estimated"]) is bool
            and type(value["update_rule"]) is bool
            and type(value["another_anyway"]) is bool
            and type(value["remember_account"]) is bool
        )
    if key == "rule_changes":
        return type(value) is list and all(
            type(x) is dict
            and x.keys() == {"id", "before", "after"}
            and _is_hex16(x["id"])
            and (x["before"] is None or type(x["before"]) is dict)
            and (x["after"] is None or type(x["after"]) is dict)
            for x in value
        )
    if key in ("rule_id", "reversal_id"):
        return _is_hex16(value)
    if key == "rule_action":
        return type(value) is str and value in _RULE_ACTIONS
    if key == "rule_verdict":
        return type(value) is str and value in ("confirm", "propose-removal")
    if key in ("before", "after", "result", "receipt", "details"):
        return type(value) is dict
    if key == "refusal":
        return _valid_refusal(value)
    if key == "bill":
        return _valid_bill(value)
    if key == "amount_check":
        return (
            type(value) is dict
            and value.keys() == {"amount", "min", "max", "currency"}
            and all(type(v) is str for v in value.values())
        )
    if key == "retention_action":
        return type(value) is str and value in _RETENTION_ACTIONS
    if key == "legacy":
        return type(value) is dict and len(value) >= 1
    if key == "incarnation":
        return _is_uuid(value)
    if key == "change_id":
        return _is_change_id(value)
    if key == "commit":
        return value is None or _is_hex40(value)
    if key == "entries":
        return _valid_change_items(value, ("added", "changed", "removed"), "changed")
    if key == "rules":
        return _valid_change_items(value, ("made", "edited", "removed"), "edited")
    if key == "paths":
        return _valid_paths(value)
    if key == "baseline":
        return _valid_baseline(value)
    return False


def _fast_validate_record(record):
    """Exact fast-path check for schema/additions.schema.json.

    Returns True iff ``record`` satisfies every schema constraint. Returns False
    on any violation so callers fall back to Draft202012Validator for identical
    error messages and ValidationError/UnknownAuditField paths.
    """
    if type(record) is not dict:
        return False
    keys = record.keys()
    if not ({"version", "id", "kind", "time"} <= keys <= _ALL_TOP_KEYS):
        return False
    for k, v in record.items():
        if not _valid_property(k, v):
            return False

    # dependentRequired
    if ("incarnation" in record) != ("change_number" in record):
        return False
    if ("client_time" in record) != ("client_zone" in record):
        return False

    kind = record["kind"]

    # Field-triggered allOf constraints
    if "prior_turns" in record and kind != "review-carry-over":
        return False
    if "report" in record and kind != "weekly-review-summary":
        return False
    if (
        "reply_to" in record or "message_evidence" in record
    ) and kind != "review-message":
        return False
    if "review_issue_id" in record and kind not in (
        "review",
        "review-message",
        "review-carry-over",
        "review-resolution",
        "correction",
        "rule",
    ):
        return False
    if ("review_issue_id" in record and kind == "review") or record.get(
        "verdict"
    ) == "covered":
        if not (
            kind == "review"
            and record.get("verdict") == "covered"
            and "run_id" in record
            and "review_issue_id" in record
        ):
            return False
    if "title" in record or "points" in record:
        if not (
            kind == "review"
            and record.get("verdict") == "issue"
            and "run_id" in record
            and "title" in record
            and "points" in record
        ):
            return False
    if "evidence_refs" in record:
        if not (
            kind == "review"
            and record.get("verdict") == "issue"
            and "evidence" in record
            and "run_id" in record
        ):
            return False
    if (
        "review_suggestion_id" in record
        or "review_suggestion_edited" in record
        or ("review_issue_id" in record and kind in ("correction", "rule"))
    ):
        if not (
            kind in ("correction", "rule")
            and "review_issue_id" in record
            and "review_suggestion_id" in record
            and "review_suggestion_edited" in record
        ):
            return False
    if "review_proposal_id" in record:
        if not (
            kind == "rule"
            and "rule_id" in record
            and record.get("rule_action") in ("removed", "kept")
        ):
            return False
    if "actor" in record and record["actor"] == "application" and kind != "baseline":
        return False
    if kind != "baseline" and "baseline" in record:
        return False
    if kind not in ("change", "baseline") and "message" in record:
        return False

    # Kind-specific allOf constraints
    if kind == "change":
        if not (keys <= _CHANGE_KEYS):
            return False
        for req in ("actor", "message", "entries", "rules", "paths"):
            if req not in record:
                return False
        if record["actor"] not in ("user", "agent"):
            return False
        has_jj = (
            "change_id" in record
            and "commit" in record
            and "change_number" not in record
        )
        has_f3 = (
            "incarnation" in record
            and "change_number" in record
            and "change_id" not in record
            and "commit" not in record
        )
        if has_jj == has_f3:
            return False
        return True

    if not (keys <= _NON_CHANGE_KEYS):
        return False

    if kind == "draft":
        return all(req in record for req in _DRAFT_REQ)
    if kind == "statement":
        return all(req in record for req in _STATEMENT_REQ)
    if kind == "review":
        if not all(req in record for req in _REVIEW_REQ):
            return False
        if "run_id" in record:
            if "batch" not in record or not _is_review_text(record["note"]):
                return False
            if record["verdict"] == "issue" and not (
                "decide" in record and "evidence" in record and "suggestion" in record
            ):
                return False
        return True
    if kind == "review-action":
        return all(req in record for req in _REVIEW_ACTION_REQ)
    if kind == "rule":
        if "rule_action" not in record or "rule_changes" not in record:
            return False
        if "legacy" not in record and not (
            "request_id" in record and "request_hash" in record
        ):
            return False
        if record["rule_action"] in _BILL_RULE_ACTIONS:
            for req in ("rule_id", "bill", "text", "files", "doubts"):
                if req not in record:
                    return False
        return True
    if kind == "rule-review":
        if not all(req in record for req in _RULE_REVIEW_REQ):
            return False
        if len(record["reason"]) < 1:
            return False
        if "run_id" in record:
            if (
                "batch" not in record
                or "rule_sources" not in record
                or not _is_review_text(record["reason"])
            ):
                return False
        return True
    if kind == "correction":
        if not all(req in record for req in _CORRECTION_REQ):
            return False
        has_legacy_cf = "legacy" in record and "changed_fields" in record["legacy"]
        if not has_legacy_cf and not ("request_hash" in record and "result" in record):
            return False
        return True
    if kind == "retention":
        return all(req in record for req in _RETENTION_REQ)
    if kind == "baseline":
        return (
            keys <= _BASELINE_KEYS
            and "baseline" in record
            and "message" in record
            and "actor" in record
            and record["actor"] == "application"
        )
    if kind == "weekly-review-run":
        if not all(req in record for req in _WEEKLY_RUN_REQ):
            return False
        if record["status"] == "batch":
            return "batch" in record
        return "batch" not in record
    if kind == "review-carry-over":
        return (
            keys <= _CARRY_OVER_KEYS
            and "run_id" in record
            and "review_issue_id" in record
            and "decide" in record
            and "prior_turns" in record
        )
    if kind == "weekly-review-summary":
        return keys <= _SUMMARY_KEYS and "run_id" in record and "report" in record
    if kind == "review-message":
        if not (
            keys <= _MESSAGE_KEYS
            and "operation_id" in record
            and "review_issue_id" in record
            and "actor" in record
            and "reply_to" in record
            and "text" in record
        ):
            return False
        if record["actor"] == "user":
            return (
                "request_hash" in record
                and len(record["text"]) <= 2000
                and "suggestion" not in record
            )
        if record["actor"] == "reviewer":
            return (
                len(record["text"]) <= 4000
                and "request_hash" not in record
                and "draft_id" not in record
                and "message_evidence" not in record
            )
        return False
    if kind == "review-resolution":
        return (
            keys <= _RESOLUTION_KEYS
            and "operation_id" in record
            and "review_issue_id" in record
            and "actor" in record
            and record["actor"] == "user"
            and ("note" not in record or len(record["note"]) <= 2000)
        )
    return False


def _clone_value(value):
    t = type(value)
    if t is dict:
        return {k: _clone_value(v) for k, v in value.items()}
    if t is list:
        return [_clone_value(v) for v in value]
    return value


def audit_signature(root=ROOT):
    """Cheap stat signature of a ledger's audit JSONL files."""
    folder = Path(root) / "data/additions"
    if not folder.is_dir():
        return ()
    entries = []
    for path in sorted(folder.glob("*.jsonl")):
        try:
            s = os.stat(path)
            followed = True
        except OSError:
            s = os.lstat(path)
            followed = False
        entries.append(
            (
                path.name,
                followed,
                s.st_dev,
                s.st_ino,
                s.st_size,
                s.st_mtime_ns,
                s.st_ctime_ns,
                s.st_mode,
            )
        )
    return tuple(entries)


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


def validate_event(validator, record):
    if not (_validator_matches_default(validator) and _fast_validate_record(record)):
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


def decode_record(line):
    return _older_audit_view(json.loads(line, object_pairs_hook=_unique_object))


def records(root=ROOT, *, captured=None):
    from store import _model_memos, require_live

    root = Path(root)
    resolved = root.resolve()
    fast_ok = Path(SCHEMA) == _DEFAULT_SCHEMA
    sig = None
    if captured is None:
        require_live(root / "data/additions")
        if fast_ok:
            sig = audit_signature(root)
            with _AUDIT_CACHE_LOCK:
                hit = _AUDIT_CACHE.get(resolved)
                if hit is not None and hit[0] == sig:
                    _AUDIT_CACHE.move_to_end(resolved)
                    return [_clone_value(r) for r in hit[1]]
        captured = (
            (path, None) for path in sorted((root / "data/additions").glob("*.jsonl"))
        )
    memo = _model_memos.get(resolved)
    schema_key = _schema_bundle()[1] if memo else None
    validator = None if fast_ok else _schema_bundle()[2]
    used = set()
    changes, commits = set(), set()
    result = []
    for path, raw in captured:
        if not _YEAR_JSONL_RE.fullmatch(path.name):
            raise ValueError(f"Invalid audit year file: {path.name}")
        expected_year = int(path.stem)
        text = path.read_text() if raw is None else raw.decode("utf-8")
        for number, line in enumerate(text.splitlines(), 1):
            try:
                record = decode_record(line)
                key = (
                    (schema_key, hashlib.sha256(line.encode()).digest())
                    if memo
                    else None
                )
                if memo is not None:
                    with memo.lock:
                        checked = key in memo.audit_lines
                else:
                    checked = False
                if not checked:
                    if fast_ok and _fast_validate_record(record):
                        validate_consent(record)
                        if record["kind"] in (
                            "review-carry-over",
                            "weekly-review-summary",
                        ):
                            reject_invisible(record, record["kind"], allow=TEXT)
                    else:
                        if validator is None:
                            validator = _schema_bundle()[2]
                        validate_event(validator, record)
                    if memo is not None:
                        with memo.lock:
                            if len(memo.audit_lines) > 100000:
                                memo.audit_lines.clear()
                            memo.audit_lines.add(key)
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
    if sig is not None and audit_signature(root) == sig:
        frozen = tuple(result)
        with _AUDIT_CACHE_LOCK:
            _AUDIT_CACHE[resolved] = (sig, frozen)
            _AUDIT_CACHE.move_to_end(resolved)
            while len(_AUDIT_CACHE) > _AUDIT_CACHE_MAX:
                _AUDIT_CACHE.popitem(last=False)
        return [_clone_value(r) for r in frozen]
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
    validate_event(_schema_bundle()[2], record)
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
    offset = path.stat().st_size if path.exists() else 0
    with path.open("ab") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    with _AUDIT_CACHE_LOCK:
        _AUDIT_CACHE.pop(Path(root).resolve(), None)
    if lines is not None:
        lines.append(record)
    key = str(Path(root).resolve())
    operation, receipts = _APPENDS.get().get(key, (None, ()))
    receipt = AppendReceipt(
        Path(root).resolve(),
        operation,
        path.resolve(),
        offset,
        data,
        _receipt_stamp(path),
    )
    _APPENDS.set({**_APPENDS.get(), key: (operation, (*receipts, receipt))})
    return receipt


@dataclass(frozen=True)
class AppendReceipt:
    root: Path
    operation: str
    path: Path
    offset: int
    data: bytes
    stamp: tuple


_APPENDS = ContextVar("validated_audit_appends", default={})


def reset_appends(root, operation):
    _APPENDS.set({**_APPENDS.get(), str(Path(root).resolve()): (operation, ())})


def take_appends(root):
    key = str(Path(root).resolve())
    state = _APPENDS.get()
    operation, receipts = state.get(key, (None, ()))
    _APPENDS.set({name: value for name, value in state.items() if name != key})
    return receipts


def _receipt_stamp(path):
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def validate_appends(root, operation, receipts):
    """Validate sealed, in-process appends using only their new byte ranges."""
    if not receipts:
        return False
    root = Path(root).resolve()
    last = {}
    for receipt in receipts:
        if (
            not isinstance(receipt, AppendReceipt)
            or receipt.root != root
            or receipt.operation != operation
        ):
            raise ValueError(
                "Audit append receipt belongs to another locked transaction"
            )
        if receipt.path in last and receipt.offset != last[receipt.path].offset + len(
            last[receipt.path].data
        ):
            raise ValueError("Audit append receipts do not form a contiguous append")
        if receipt.path.is_symlink():
            raise ValueError("Audit log must not be a symlink")
        with receipt.path.open("rb") as handle:
            handle.seek(receipt.offset)
            if handle.read(len(receipt.data)) != receipt.data:
                raise ValueError("Validated audit append changed before commit")
        last[receipt.path] = receipt
    if any(_receipt_stamp(path) != receipt.stamp for path, receipt in last.items()):
        raise ValueError("Audit file changed after its validated append")
    return True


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


def ledger_clean(root):
    from audit_changes import require_repository

    require_repository(root)
    # A writer's explicit cleanliness check snapshots; history readers never do.
    return not subprocess.check_output(
        ["jj", "-R", str(root), "diff", "--summary"], cwd=root, text=True
    ).strip()


def make_commit(
    root, message, lock_fd, *, snapshot=None, audit_before=None, operation=None
):
    from commit import commit

    return commit(
        root,
        message,
        lock_fd=lock_fd,
        carries_audit=True,
        snapshot=snapshot,
        audit_before=audit_before,
        rollback_operation=operation,
        audit_receipts=take_appends(root),
    )


def _append_commit(root, additions, message, fd, callback, *, inputs=None):
    """Restore this append batch in memory on failure; kills leave a clear refusal."""
    from commit import jj
    from audit_changes import identity

    before = {
        path: path.read_bytes() if path.exists() else None
        for path in {audit_path(root, line) for line in additions}
    }
    snapshot, operation = None, None
    if callback is make_commit:
        jj(root, "status")
        snapshot = identity(root, "@")
        operation = jj(root, "op", "log", "--limit", "1", "--no-graph", "-T", "id")
        reset_appends(root, operation)
    if inputs:
        inputs.check()
    try:
        for line in additions:
            append(root, line)
        result = (
            callback(
                root,
                message,
                fd,
                snapshot=snapshot,
                audit_before=before,
                operation=operation,
            )
            if callback is make_commit
            else callback(root, message, fd)
        )
        return result, [line["id"] for line in additions]
    except BaseException:
        for path, data in before.items():
            if data is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(data)
        raise


def require_lock(root, fd):
    held, expected = os.fstat(fd), (root / ".lock").stat()
    if (held.st_dev, held.st_ino) != (expected.st_dev, expected.st_ino):
        raise ValueError("This operation requires the held ledger lock")


def record(
    root, changes, *, commit=make_commit, lock_fd=None, publish=None, inputs=None
):
    """Backfill one or more ancestors of main as one atomic, record-only commit."""
    from contextlib import nullcontext
    from audit_changes import (
        identity,
        main_history,
        change_fields,
        own_lines,
        audit_restore_hint,
    )
    from review_write import audit_key, plan_review
    from write_commands import pin_ledger, working_copy

    with ledger_lock(root) if lock_fd is None else nullcontext(lock_fd) as fd:
        if lock_fd is not None:
            require_lock(root, fd)
        if not isinstance(changes, list) or not changes:
            raise ValueError(
                "Changes must be a nonempty JSON list of {commit, actor, note?}."
            )
        from audit_changes import require_repository

        require_repository(root)
        if inputs is None:
            revision = working_copy(root)
            if not revision["empty"]:
                raise ValueError(
                    "The ledger has uncommitted changes; record requires a clean working copy."
                    + audit_restore_hint(root)
                )
            inputs = pin_ledger(root, revision)
        lines = records(root)
        history = main_history(root)
        order = {row["commit"]: position for position, row in enumerate(history)}
        known_changes = {r["change_id"] for r in lines if r["kind"] == "change"}
        known_commits = {
            r["commit"] for r in lines if r["kind"] == "change" and r["commit"]
        }
        candidates = []
        for item in changes:
            if (
                not isinstance(item, dict)
                or not {"commit", "actor"} <= item.keys()
                or item.keys() - {"commit", "actor", "note"}
                or not isinstance(item["commit"], str)
                or not re.fullmatch("[0-9a-f]{4,40}|[k-z]{4,32}", item["commit"])
                or item["actor"] not in ("user", "agent")
                or "note" in item
                and not isinstance(item["note"], str)
            ):
                raise ValueError(
                    "Each change needs commit, actor user|agent and optional text note."
                )
            info = identity(root, item["commit"])
            if info["commit"] not in order:
                raise ValueError("The commit is not on main.")
            if info["change_id"] in known_changes or info["commit"] in known_commits:
                raise ValueError(
                    "The change is already recorded (or repeated in this request)."
                )
            if len(info["parents"]) == 1 and own_lines(root, info):
                raise ValueError("The commit already carries its own audit line.")
            fields = change_fields(
                root,
                info["commit"],
                item["actor"],
                recorded=True,
                note=item.get("note"),
            )
            candidates.append(
                dict(
                    key=audit_key(event("change")),
                    position=order[info["commit"]],
                    fields=fields,
                )
            )
            known_changes.add(info["change_id"])
            known_commits.add(info["commit"])
        command = dict(
            action="record",
            changes=[
                dict(key=item["key"], position=item["position"], **item["fields"])
                for item in candidates
            ],
        )

        def apply(lines, message):
            if publish:
                inputs.check()
                return publish(lines, message, fd)
            return _append_commit(root, lines, message, fd, commit, inputs=inputs)

        if planned := plan_review(
            command, inputs=inputs, key=candidates[0]["key"], actor=changes[0]["actor"]
        ):
            return planned(lambda plan: apply(plan["audit"], plan["message"]))
        additions = [
            dict(
                version=1,
                id=item["key"]["id"],
                kind="change",
                time=item["key"]["time"],
                **item["fields"],
            )
            for item in sorted(candidates, key=lambda item: item["position"])
        ]
        return apply(additions, "Record earlier hand changes in the audit log")


def warn_unrecorded(root, lines):
    from audit_changes import unrecorded, HistoryUnavailable

    try:
        missing = unrecorded(root, lines)
    except (HistoryUnavailable, ValueError, OSError) as exc:
        print(f"WARNING: couldn't check unrecorded commits: {exc}", file=sys.stderr)
        return
    import shlex

    for info in missing:
        if info.get("reason"):
            print(
                f"WARNING: ledger commit {info['commit']} (change {info['change_id']}): {info['reason']}",
                file=sys.stderr,
            )
            continue
        print(
            f"WARNING: unrecorded ledger commit {info['commit']} (change {info['change_id']}): "
            + json.dumps(info["message"].rstrip("\n")),
            file=sys.stderr,
        )
        print(
            "Ask the owner who made it; use --actor agent instead if they identify an agent. Then run:",
            file=sys.stderr,
        )
        print(
            "uv run --locked --project review-dashboard/server python "
            f"scripts/ledger/audit.py --root {shlex.quote(str(root))} record --commit {info['commit']} --actor user",
            file=sys.stderr,
        )


def warn_unattributed(root, _lines):
    """Format 3: legacy commits imported without an actor; the store records the answer."""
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


# audit.py writes format 2 audit files; format 3 saves these through the store.
FORMAT3_WRITES = dict(
    record="audit.py record writes format 2 ledgers only. On format 3, make hand-edit and "
    "make commit record their own change line, and an earlier commit without an actor "
    "is attributed by answering Who made this change? in the dashboard's Queue.",
    review="audit.py review writes format 2 ledgers only. On format 3, the server's weekly "
    "review records verdicts (review-dashboard/server/WEEKLY-REVIEW.md).",
)


def review(
    root,
    verdicts,
    reviewer,
    message,
    *,
    clean=ledger_clean,
    commit=make_commit,
    lock_fd=None,
    marker=None,
    rule_sources=None,
    publish=None,
    carry=(),
    inputs=None,
    session=None,
    operation="",
):
    """Validate verdicts, using the caller's audit-only transaction for weekly batches.

    Format 3 passes the held seam `session` and the batch's intake key as `operation`."""
    if lock_fd is None:
        with ledger_lock(root) as fd:
            return review(
                root,
                verdicts,
                reviewer,
                message,
                clean=clean,
                commit=commit,
                lock_fd=fd,
            )
    if marker:
        require_lock(root, lock_fd)
        if publish is None and session is None:
            raise ValueError(
                "Weekly review requires the held ledger lock and an audit transaction"
            )
    if not verdicts and not (marker and carry):
        raise ValueError("No verdicts given")
    if not reviewer.strip():
        raise ValueError("The reviewer must be named")
    if session is not None:
        root = session.export()
    elif inputs is None and (root / ".jj").is_dir():
        from write_commands import pin_ledger

        inputs = pin_ledger(root)
    lines = records(root)
    sources = {r["id"] for r in lines if r["kind"] not in REVIEW_INTERNAL}

    def publish_verdicts(additions, description, seen):
        if not clean(root):
            from audit_changes import audit_restore_hint

            raise ValueError(
                "The ledger has uncommitted changes; review requires a clean working copy."
                + audit_restore_hint(root)
            )
        if any(row["kind"] == "review" and row["line_id"] in seen for row in lines):
            raise ValueError("The audit line already has a verdict")
        if marker:
            return publish(additions, description, lock_fd)
        return _append_commit(
            root, additions, description, lock_fd, commit, inputs=inputs
        )

    from review_write import audit_key, plan_review, save_format3

    keys = []
    if session is not None or (os.environ.get("EXPENSES_CORE") != "0" and inputs):
        # Preserve the original verdict order and reuse allocated IDs if planning fails.
        keys = [audit_key(event("review")) for item in verdicts]
        command = dict(
            action="verdicts",
            reviewer=reviewer,
            message=message,
            verdicts=[
                dict(
                    item=item,
                    line_display=str(item.get("line"))
                    if isinstance(item, dict)
                    else "",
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
        first_key = audit_key(marker) if marker else keys[0]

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

        if session is not None:

            def unseen(plan):
                seen = {
                    row["line_id"] for row in plan["audit"] if row["kind"] == "review"
                }
                if any(
                    row["kind"] == "review" and row["line_id"] in seen for row in lines
                ):
                    raise ValueError("The audit line already has a verdict")

            return save_format3(
                session,
                command,
                key=operation,
                operation=operation,
                row=first_key,
                state=state,
                checks=(unseen,),
            )
        if planned := plan_review(command, inputs=inputs, key=first_key, state=state):
            return planned(
                lambda plan: publish_verdicts(
                    plan["audit"],
                    plan["message"],
                    {
                        row["line_id"]
                        for row in plan["audit"]
                        if row["kind"] == "review"
                    },
                )
            )

    additions, seen = [], set()
    linkage = {key: marker[key] for key in ("run_id", "batch")} if marker else {}

    def verdict_event(kind, **fields):
        key = keys[len(additions)] if keys else None
        return (
            dict(version=1, id=key["id"], kind=kind, time=key["time"], **fields)
            if key
            else event(kind, **fields)
        )

    for item in verdicts:
        if isinstance(item, dict) and set(item) == {"rule", "verdict", "reason"}:
            rule_id = item["rule"]
            if (
                not isinstance(rule_id, str)
                or not re.fullmatch("[0-9a-f]{16}", rule_id)
                or not any(
                    r["id"] == rule_id for r in read_json(root / "data/forecast.json")
                )
            ):
                raise ValueError("A rule verdict must identify an existing rule")
            if ("rule", rule_id) in seen:
                raise ValueError("A rule has a verdict more than once: " + rule_id)
            if item["verdict"] not in ("confirm", "propose-removal"):
                raise ValueError("A rule verdict must be confirm or propose-removal")
            if not isinstance(item["reason"], str) or not item["reason"].strip():
                raise ValueError("A rule verdict needs a concrete reason")
            seen.add(("rule", rule_id))
            additions.append(
                verdict_event(
                    "rule-review",
                    rule_id=rule_id,
                    rule_verdict=item["verdict"],
                    reason=item["reason"],
                    reviewer=reviewer,
                    **(dict(rule_sources=rule_sources[rule_id]) if marker else {}),
                    **linkage,
                )
            )
            continue
        details = {
            k: item[k]
            for k in (
                "decide",
                "evidence",
                "evidence_refs",
                "choices",
                "suggestion",
                "title",
                "points",
                "entry_id",
            )
            if marker and isinstance(item, dict) and k in item
        }
        covered = marker and isinstance(item, dict) and item.get("verdict") == "covered"
        if not isinstance(item, dict) or item.keys() - details.keys() != {
            "line",
            "verdict",
            "issue_line" if covered else "note",
        }:
            raise ValueError(
                "Each outcome verdict needs exactly line, verdict and note; a rule verdict needs rule, verdict and reason"
            )
        if not isinstance(item["line"], str) or item["line"] not in sources:
            raise ValueError(
                "--line must identify a draft or statement audit line, or a rule operation: "
                + str(item["line"])
            )
        if item["line"] in seen:
            raise ValueError("A line has a verdict more than once: " + item["line"])
        if not covered and item["verdict"] not in ("ok", "issue"):
            raise ValueError("A verdict must be ok or issue")
        if not covered and (
            not isinstance(item["note"], str) or not item["note"].strip()
        ):
            raise ValueError("Each verdict needs a note")
        seen.add(item["line"])
        note = "Covered by the linked review issue." if covered else item["note"]
        additions.append(
            verdict_event(
                "review",
                line_id=item["line"],
                verdict=item["verdict"],
                note=note,
                reviewer=reviewer,
                **details,
                **linkage,
                **({"issue_line": item["issue_line"]} if covered else {}),
            )
        )
    issues = {
        row["line_id"]: row["id"] for row in additions if row.get("verdict") == "issue"
    }
    for row in additions:
        if row.get("verdict") == "covered":
            target = row.pop("issue_line")
            if target not in issues:
                raise ValueError(
                    "A covered verdict needs a linked issue in the same batch"
                )
            row["review_issue_id"] = issues[target]
    return publish_verdicts(
        [*additions, *carry, marker] if marker else additions, message, seen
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
    reviewing = sub.add_parser(
        "review",
        help="record every verdict and commit them together, or change nothing",
    )
    reviewing.add_argument(
        "--verdicts",
        type=Path,
        required=True,
        help="JSON list of outcome {line,verdict,note} and/or rule {rule,verdict,reason} verdicts",
    )
    reviewing.add_argument("--reviewer", required=True)
    reviewing.add_argument("--message", default="Review the dashboard audit log")
    recording = sub.add_parser(
        "record", help="record earlier hand commits together, or change nothing"
    )
    choice = recording.add_mutually_exclusive_group(required=True)
    choice.add_argument("--commit")
    choice.add_argument(
        "--changes", type=Path, help="JSON list of {commit, actor, note?}"
    )
    recording.add_argument("--actor", choices=("user", "agent"))
    recording.add_argument("--note")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    from ledger_manifest import activated, read_manifest, sqlite_identity

    format3 = activated(root)
    # A checkout without the ledger (such as an application worktree) must not read as an empty log.
    if not format3 and not (root / "data").is_dir():
        parser.error(
            f"No ledger at {root}: run from the project root, or set LEDGER_DIR"
        )
    if format3 and args.command != "list":
        parser.error(FORMAT3_WRITES[args.command])
    try:
        sqlite_identity(root) if format3 else read_manifest(root)
    except ValueError as exc:
        parser.error(str(exc))
    if args.command == "list":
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
            (warn_unattributed if format3 else warn_unrecorded)(root, lines)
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
                            r.get(
                                "verdict", r.get("statement", {}).get("periodEnd", "")
                            ),
                        ),
                    )
                )
                if r["kind"] == "change":
                    summary = f"{r['actor']}: {summary} ({len(r['entries'])} entries, {len(r['rules'])} rules, {len(r['paths'])} paths)"
                print(f"{r['time']} {r['id']} {r['kind']} {summary}")
                print(json.dumps(r, ensure_ascii=False, indent=2))
    elif args.command == "record":
        try:
            if args.changes:
                if args.actor is not None or args.note is not None:
                    raise ValueError(
                        "--actor and --note belong with --commit, not --changes."
                    )
                changes = json.loads(
                    args.changes.read_text(), object_pairs_hook=_unique_object
                )
            else:
                if args.actor is None:
                    raise ValueError("--commit requires --actor user|agent.")
                changes = [
                    dict(
                        commit=args.commit,
                        actor=args.actor,
                        **({"note": args.note} if args.note is not None else {}),
                    )
                ]
            commit_id, ids = record(root, changes)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        print(f"Committed {len(ids)} change records as {commit_id}")
    else:
        try:
            verdicts = json.loads(
                args.verdicts.read_text(), object_pairs_hook=_unique_object
            )
            if not isinstance(verdicts, list):
                raise ValueError("--verdicts must hold a JSON list")
            commit_id, ids = review(root, verdicts, args.reviewer, args.message)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        print(f"Committed {len(ids)} verdicts as {commit_id}")


if __name__ == "__main__":
    main()
