"""Append-only audit schema, integrity checks and reviewer CLI."""

from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
from jsonschema import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from audit import (
    append,
    audit_path,
    event,
    main,
    missing_entries,
    records,
    review,
    unreviewed,
)
from ledger_lock import ledger_lock
from ledger_manifest import CURRENT_FORMAT
from ledger_writer import LedgerWriter
from sqlite_case import SqliteCase
from store import dump
from test_ledger import rule as new_rule


def draft(**changes):
    return event(
        "draft",
        draft_id="a" * 32,
        outcome="added",
        text="Words\nwith a newline",
        saved_at=None,
        pieces=None,
        files=[
            {
                "original_name": "receipt.png",
                "filed_path": "Bills/2026-10-30/receipt.png",
            }
        ],
        questions=[],
        runs=[],
        proposal=None,
        doubts=["No bank reference"],
        check_errors=[],
        error=None,
        entry_id="b" * 16,
        **changes,
    )


def outcome():
    """A draft that added nothing, so it needs no entry or evidence in the ledger."""
    return {**draft(), "outcome": "not_expense", "files": [], "entry_id": None}


def verdict(line_id):
    return event(
        "review",
        line_id=line_id,
        verdict="ok",
        note="Checked",
        reviewer="Offline reviewer",
    )


def hand_change(**fields):
    return event(
        "change",
        actor="user",
        message="Correct the purchase",
        change_id="k" * 32,
        entries=[
            dict(
                id="0" * 16,
                action="changed",
                changed_fields={"description": dict(before="Old", after="New")},
            )
        ],
        rules=[],
        paths=[dict(path="data/expenses/2026.json", status="modified")],
        **{"commit": None, **fields},
    )


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="expense-audit-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        dump(
            self.root / "ledger.json",
            dict(
                format=CURRENT_FORMAT,
                id="00000000-0000-4000-8000-000000000001",
                name="Offline fixture",
                defaultCurrency="INR",
                extensions={},
            ),
        )

    def add(self, line):
        with ledger_lock(self.root):
            append(self.root, line)

    def test_append_preserves_prior_bytes_and_idempotence(self):
        one = draft()
        self.add(one)
        path = audit_path(self.root, one)
        first = path.read_bytes()
        two = event(
            "review",
            line_id=one["id"],
            verdict="ok",
            note="Checked",
            reviewer="Offline reviewer",
        )
        self.add(two)
        self.assertTrue(path.read_bytes().startswith(first))
        self.assertEqual(len(path.read_bytes().splitlines()), 2)
        self.add(one)
        self.assertEqual(len(records(self.root)), 2)
        changed = {**one, "text": "Changed"}
        with self.assertRaisesRegex(ValueError, "different record"):
            self.add(changed)
        self.assertEqual(missing_entries(self.root, set()), [(one["id"], "b" * 16)])
        self.assertEqual(missing_entries(self.root, {"b" * 16}), [])

    def test_local_save_context_is_optional_and_legacy_lines_are_preserved(self):
        legacy = draft()
        self.add(legacy)
        path = audit_path(self.root, legacy)
        before = path.read_bytes()
        context = dict(
            client_time="2000-01-01T23:30:00-05:00", client_zone="America/Chicago"
        )
        current = draft(**context)
        self.add(current)
        self.assertTrue(path.read_bytes().startswith(before))
        self.assertEqual(records(self.root), [legacy, current])
        for changes in (
            {"client_time": "2000-01-01T00:00:00+14:01"},
            {"client_zone": "UTC\nForged: metadata"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                self.add(draft(**{**context, **changes}))
        with self.assertRaises(ValidationError):
            self.add(draft(client_zone="UTC"))

    def test_a_suggestion_for_several_records_keeps_every_complete_edit(self):
        change = dict(kind="entry", target="b" * 16, version="c" * 64, form={})
        rule = dict(change, kind="rule", target="d" * 16)

        def finding(*changes, **fields):
            suggestion = dict(kind="changes", id="e" * 32, changes=list(changes))
            return {
                **verdict("a" * 32),
                "verdict": "issue",
                "suggestion": {**suggestion, **fields},
            }

        self.add(finding(change, rule))
        for wrong in (
            finding(change),
            finding(*[change] * 11),
            finding(change, dict(rule, kind="entry-choices")),
            finding(change, dict(rule, version="1")),
            finding(change, {k: v for k, v in rule.items() if k != "form"}),
            finding(change, rule, target="b" * 16),
        ):
            with self.subTest(wrong=wrong), self.assertRaises(ValidationError):
                self.add(wrong)
        self.assertEqual(len(records(self.root)), 1)

    def test_review_since_calendar_date_uses_server_local_midnight(self):
        import subprocess

        for zone, expected in [
            ("America/Chicago", "2026-10-30T00:00:00-05:00"),
            ("Europe/Paris", "2026-10-30T00:00:00+01:00"),
        ]:
            code = 'from audit import since_time; print(since_time("2026-10-30").isoformat())'
            result = subprocess.check_output(
                [sys.executable, "-c", code],
                env={
                    **os.environ,
                    "TZ": zone,
                    "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
                },
                text=True,
            )
            self.assertEqual(result.strip(), expected)

    def test_schema_required_types_unique_ids_year_and_duplicate_keys(self):
        base = draft()
        for change in (
            {"version": 2},
            {"kind": "unknown"},
            {"time": "yesterday"},
            {"id": "bad"},
            {"unexpected": True},
            {"outcome": "maybe"},
        ):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                self.add({**base, **change})
        for key in ("draft_id", "outcome", "text", "runs", "entry_id"):
            value = deepcopy(base)
            value.pop(key)
            with self.subTest(key=key), self.assertRaises(ValidationError):
                self.add(value)
        self.add(base)
        path = audit_path(self.root, base)
        valid = path.read_bytes()
        for bad, pattern in [
            (valid + valid, "Duplicate audit ID"),
            (
                valid.replace(b'"version":1', b'"version":1,"version":1'),
                "Duplicate JSON key",
            ),
        ]:
            path.write_bytes(bad)
            with self.assertRaisesRegex(ValueError, pattern):
                records(self.root)
        path.write_bytes(valid)
        path.rename(path.with_name("2000.jsonl"))
        with self.assertRaisesRegex(ValueError, "wrong year"):
            records(self.root)

    def test_a_missing_ledger_is_an_error_not_an_empty_log(self):
        err = io.StringIO()
        missing = str(self.root / "application-worktree/ledger")
        with (
            self.assertRaises(SystemExit),
            redirect_stdout(io.StringIO()),
            redirect_stderr(err),
        ):
            main(["--root", missing, "list", "--unreviewed"])
        self.assertIn("No ledger at", err.getvalue())

    def test_incomplete_log_not_repaired_or_rewritten(self):
        one = draft()
        self.add(one)
        path = audit_path(self.root, one)
        value = path.read_bytes().rstrip(b"\n")
        path.write_bytes(value)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.add(draft())
        self.assertEqual(path.read_bytes(), value)

    def test_check_store_rejects_bad_log_but_warns_about_missing_entry(self):
        from check_store import check

        dump(self.root / "data/accounts.json", {"commodities": ["INR"], "accounts": {}})
        dump(self.root / "data/expenses/2026.json", [])
        dump(self.root / "data/forecast.json", [])
        dump(self.root / "data/card-statements.json", [])
        (self.root / "data/prices").mkdir()
        (self.root / "data/prices/mutual-funds.prices").write_text("; fixture prices\n")
        self.add(draft())
        out = io.StringIO()
        with redirect_stdout(out):
            check(self.root)
        self.assertIn("WARNING: audit", out.getvalue())
        self.assertIn("b" * 16, out.getvalue())
        path = next((self.root / "data/additions").glob("*.jsonl"))
        # Only the schema refuses this line; an ordinary read takes it.
        path.write_text(
            path.read_text().replace('"outcome":"added"', '"outcome":"bad"')
        )
        self.assertEqual(records(self.root)[0]["outcome"], "bad")
        with self.assertRaisesRegex(ValueError, "data/additions"):
            check(self.root)

    def test_unicode_line_separators_round_trip_on_one_physical_line(self):
        line = draft()
        line["text"] = "Tamil: தமிழ்; separators: \u0085 \u2028 \u2029; newline: \n"
        self.add(line)
        data = audit_path(self.root, line).read_text()
        self.assertEqual(len(data.splitlines()), 1)
        self.assertEqual(records(self.root), [line])

    def test_change_lines_hold_exactly_what_a_hand_change_records(self):
        line = hand_change()
        self.add(line)
        path = audit_path(self.root, line)
        before = path.read_bytes()
        for fields in (
            {"actor": "bad"},
            {"commit": "x" * 40},
            {"change_id": "a" * 32},
            {"entries": [dict(id="x", action="added")]},
            {"entries": [dict(id="x", action="changed", changed_fields={})]},
            {
                "entries": [
                    dict(
                        id="x",
                        action="changed",
                        entry={"id": "x"},
                        changed_fields={"x": dict(before=1, after=2)},
                    )
                ]
            },
            {"rules": [dict(id="x", action="made", entry={})]},
            {"paths": [dict(path="Bills/b", status="renamed")]},
            {"paths": [dict(path="Bills/b", status="added", source="Bills/a")]},
            # Fields of the other kinds.
            {"outcome": "added"},
            {"verdict": "ok"},
            {"draft_id": "a" * 32},
            {"baseline": {}},
        ):
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                self.add({**line, "id": "f" * 32, **fields})
        with self.assertRaises(ValidationError):
            self.add({**verdict("a" * 32), "change_id": "k" * 32})
        self.assertEqual(path.read_bytes(), before)

    def test_a_change_recorded_twice_is_refused_on_read(self):
        first = hand_change(commit="a" * 40)
        path = audit_path(self.root, first)
        path.parent.mkdir(parents=True)
        for fields in (
            {"commit": "b" * 40},
            {"change_id": "z" * 32},
        ):
            second = {**first, "id": "f" * 32, **fields}
            path.write_text(json.dumps(first) + "\n" + json.dumps(second) + "\n")
            with (
                self.subTest(fields=fields),
                self.assertRaisesRegex(ValueError, "Duplicate recorded change"),
            ):
                records(self.root)

    def test_a_baseline_line_is_closed_and_only_the_application_writes_it(self):
        line = event(
            "baseline",
            actor="application",
            message="Initialize boundary",
            baseline=dict(
                from_format=2,
                to_format=2,
                checkpoint="a" * 40,
                change_id="k" * 32,
                paths=[dict(path="ledger.json", status="modified")],
            ),
        )
        for value in (
            {k: v for k, v in line.items() if k != "actor"},
            {**line, "actor": "user"},
            {**line, "outcome": "added"},
            {**line, "verdict": "ok"},
            {**line, "reviewer": "Offline"},
            {**verdict("a" * 32), "actor": "application"},
        ):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                self.add(value)
        self.add(line)
        self.assertEqual(records(self.root), [line])


class SqliteAuditTests(SqliteCase):
    """The audit log of a SQLite ledger: `audit.py list` and the reviewer's verdicts."""

    def seed(self, *lines):
        with ledger_lock(self.root):
            for line in lines:
                append(self.root, line)
        self.build()

    def list(self, *arguments):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            main(["--root", str(self.root), "list", *arguments])
        return out.getvalue(), err.getvalue()

    def test_list_shows_the_last_days_or_every_unreviewed_line(self):
        old = {**outcome(), "time": "2000-01-01T00:00:00+00:00"}
        recent, reviewed = outcome(), outcome()
        self.seed(old, recent, reviewed, verdict(reviewed["id"]))
        listed = json.loads(self.list("--since", "7d", "--json")[0])
        self.assertEqual(
            [row["id"] for row in listed[:2]], [recent["id"], reviewed["id"]]
        )
        self.assertEqual([row["kind"] for row in listed], ["draft", "draft", "review"])
        text, _ = self.list("--since", "7d")
        self.assertIn(recent["id"], text)
        self.assertIn("Words", text)
        self.assertNotIn(old["id"], text)
        # An unreviewed line shows whatever its age.
        listed = json.loads(self.list("--unreviewed", "--json")[0])
        self.assertEqual([row["id"] for row in listed], [old["id"], recent["id"]])

    def test_an_unattributed_change_warns_beside_valid_json(self):
        self.seed()
        change = ("a" * 40, "k" * 32, "Fictional hand change\n")
        with mock.patch("format3_review.unattributed", return_value=[change]):
            out, err = self.list("--unreviewed", "--json")
        self.assertEqual(json.loads(out), [])
        self.assertEqual(
            err,
            f"WARNING: unrecorded ledger commit {'a' * 40} (change {'k' * 32}): "
            '"Fictional hand change"\n'
            "Answer Who made this change? for it in the dashboard's Queue, under Needs you.\n",
        )

    def review(self, *verdicts, sources, operation="1" * 32):
        with LedgerWriter(self.root).session() as session:
            return review(
                session,
                list(verdicts),
                "Offline reviewer",
                "Review the week",
                operation=operation,
                marker=event(
                    "weekly-review-run",
                    run_id="9" * 32,
                    trigger="manual",
                    slot=None,
                    started="2026-11-04T12:00:00+00:00",
                    ended="2026-11-04T12:01:00+00:00",
                    batch=1,
                    status="batch",
                    checked=1,
                    issues=0,
                    period=[None, None],
                    adapter="offline",
                    model="fixture",
                    effort="low",
                ),
                rule_sources=sources,
            )

    def test_verdicts_on_lines_and_rules_save_together_and_leave_the_rule(self):
        rule = new_rule(identity="f000000000000001", description="Willow club")
        dump(self.root / "data/forecast.json", [rule])
        line = outcome()
        self.seed(line)
        sources = {rule["id"]: [line["id"]]}
        saved = dict(rule=rule["id"], verdict="confirm", reason="Checked")
        before = self.revision()
        for verdicts, message in (
            ([], "No verdicts given"),
            ([{**saved, "verdict": "remove"}], "must be confirm or propose-removal"),
            ([{**saved, "reason": " "}], "needs a concrete reason"),
            ([saved, saved], "A rule has a verdict more than once"),
        ):
            with (
                self.subTest(message=message),
                self.assertRaisesRegex(ValueError, message),
            ):
                self.review(*verdicts, sources=sources)
            self.assertEqual(self.revision(), before)
        self.review(
            dict(line=line["id"], verdict="ok", note="Checked complete payment"),
            dict(
                rule=rule["id"],
                verdict="propose-removal",
                reason="Covered by another active rule",
            ),
            sources=sources,
        )
        lines = self.audit()
        self.assertEqual(
            [row["kind"] for row in lines],
            ["draft", "review", "rule-review", "weekly-review-run"],
        )
        self.assertEqual(
            (lines[1]["line_id"], lines[1]["note"], lines[1]["reviewer"]),
            (line["id"], "Checked complete payment", "Offline reviewer"),
        )
        self.assertEqual(
            (lines[2]["rule_id"], lines[2]["rule_verdict"], lines[2]["reason"]),
            (rule["id"], "propose-removal", "Covered by another active rule"),
        )
        self.assertEqual(self.messages()[-1], "Review the week")
        self.assertEqual(unreviewed(lines), [])
        self.assertEqual(self.saved("data/forecast.json"), [rule])
