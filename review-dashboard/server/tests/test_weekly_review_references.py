"""Scoped payment references and safe rejection diagnostics, without repository reads."""

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase

from support import Fixture
from review_decisions import (
    OwnerProseError,
    check_owner_prose,
    check_review_note,
    safe_review_diagnostics,
)
from review_followup import checked_reply
from review_references import issue_references, owner_references
from weekly_review_batch import SCHEMA, validate
from weekly_review_report import carry_answers


class ReviewReferenceTests(TestCase):
    def setUp(self):
        self.reference = "1234567890123456789"
        self.covered_reference = "A1" * 8
        self.outside = "9876543210987654321"
        self.identity, self.other = "0" * 16, "1" * 16
        self.line, self.covered, self.unrelated = "a" * 32, "b" * 32, "c" * 32
        self.issue = dict(
            id="d" * 32, kind="review", line_id=self.line, verdict="issue"
        )
        rows = [
            dict(id=self.line, kind="draft", entry_id=self.identity),
            dict(
                id=self.covered,
                kind="statement",
                entry_ids=[self.identity],
                statement={"members": [{"entry-id": self.identity}]},
            ),
            dict(id=self.unrelated, kind="draft", entry_id=self.other),
            self.issue,
            dict(
                id="e" * 32,
                kind="review",
                line_id=self.covered,
                verdict="covered",
                review_issue_id=self.issue["id"],
            ),
            dict(
                id="f" * 32,
                kind="correction",
                entry_id=self.identity,
                before={"references": {"reference": self.reference}},
                after={"references": {"reference": None}},
            ),
        ]
        self.review = SimpleNamespace(
            ledger=Path("/fictional"),
            audit_rows=rows,
            lines={row["id"]: row for row in rows[:3]},
            entries_by_id={
                self.identity: {"id": self.identity, "references": {}},
                self.other: {
                    "id": self.other,
                    "references": {"reference": self.outside},
                },
            },
            documents={
                Path("/fictional/data/card-statements.json"): [
                    {
                        "id": "2" * 16,
                        "members": [
                            {
                                "entry-id": self.identity,
                                "reference": self.covered_reference,
                            },
                            {"entry-id": self.other, "reference": self.outside},
                        ],
                    }
                ]
            },
        )
        self.batch = dict(lines=[self.line], rules={})

    def test_history_and_statement_member_only_references_are_scoped(self):
        refs = issue_references(self.issue, self.review)
        self.assertEqual(refs, {self.reference, self.covered_reference.casefold()})
        self.assertNotIn(self.outside, refs)
        self.review.audit_rows.append(
            dict(
                id="9" * 32,
                kind="change",
                entries=[
                    {
                        "id": self.other,
                        "entry": {"references": {"reference": "3" * 19}},
                    },
                    {
                        "id": self.identity,
                        "changed_fields": {
                            "references": {
                                "before": {"order-id": ["D1E2F3A4"]},
                                "after": None,
                            }
                        },
                    },
                ],
            )
        )
        refs = owner_references(self.batch, self.review)
        self.assertIn("d1e2f3a4", refs)
        self.assertNotIn("3" * 19, refs)

    def test_real_ids_win_over_case_insensitive_reference_collisions(self):
        for key in (
            "operation_id",
            "review_issue_id",
            "review_suggestion_id",
            "request_id",
            "run_id",
            "entry_ids",
            "commit",
            "draft_id",
        ):
            with self.subTest(key=key):
                review = deepcopy(self.review)
                length = 16 if key == "entry_ids" else 40 if key == "commit" else 32
                token = ("A1B2C3D4" * 8)[:length]
                review.entries_by_id[self.identity]["references"] = {
                    "order-id": [token]
                }
                review.audit_rows[0][key] = (
                    [token.lower()] if key == "entry_ids" else token.lower()
                )
                self.assertNotIn(token.casefold(), owner_references(self.batch, review))
        self.review.audit_rows.append(
            dict(
                id="9" * 32,
                kind="review-message",
                actor="user",
                text=f"Allow {self.outside}",
            )
        )
        self.assertNotIn(self.outside, owner_references(self.batch, self.review))

    def test_finding_cannot_borrow_another_expenses_reference(self):
        self.review.grant = SimpleNamespace(evidence={})
        batch = dict(lines=[self.line, self.unrelated], rules={})
        issue = dict(
            line=self.line,
            verdict="issue",
            title="Check the payment",
            points=["The amounts are similar."],
            decide=f"Is this a duplicate of payment {self.outside}?",
            evidence=[],
            suggestion={"kind": "question-only"},
        )
        other = dict(line=self.unrelated, verdict="ok", note="Checked the receipt")
        answer = dict(lines=[issue, other], rules=[])
        receipts = Path("/tmp/nonexistent-review-reference-receipts")
        with self.assertRaisesRegex(OwnerProseError, "decide"):
            validate(answer, batch, self.review, {}, receipts, set())
        issue["decide"] = f"Was payment {self.reference} made twice?"
        self.assertTrue(validate(answer, batch, self.review, {}, receipts, set()))

    def test_unusable_choices_keep_required_finding_fields(self):
        from review_lookup import encode

        self.review.grant = SimpleNamespace(evidence={})
        receipts = Path("/tmp/nonexistent-review-reference-receipts")
        issue = dict(
            line=self.line,
            verdict="issue",
            title="Check the payment",
            points=["The dates differ."],
            decide="Which date is correct?",
            evidence=[],
            suggestion={"kind": "question-only"},
        )

        def checked(row):
            return validate(
                dict(lines=[row], rules=[]),
                self.batch,
                self.review,
                {},
                receipts,
                set(),
            )["lines"][0]

        baseline = checked(issue)
        for choices in (
            None,
            [],
            ["One"],
            ["One", "Two", "Three"],
            {"bad": "shape"},
            [True, "Two"],
            ["  ", "Two"],
            ["x" * 61, "Two"],
            ["See Bills/private.pdf", "Two"],
            ["Read ledger.json", "Two"],
            [f"Use {self.identity}", "Two"],
        ):
            with self.subTest(choices=choices):
                self.assertEqual(checked(dict(issue, choices=choices)), baseline)
        self.assertEqual(
            checked(dict(issue, choices=[f" Use {self.reference} ", " Two "]))[
                "choices"
            ],
            [f"Use {self.reference}", "Two"],
        )
        for fields, field in (
            (dict(points=[]), "points"),
            (dict(suggestion={"kind": "unsupported"}), "suggestion"),
            (dict(decide=None), "decide"),
            (dict(evidence=["f" * 32]), "evidence"),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                checked(issue | fields | {"choices": ["One", "Two", "Three"]})
        for row in (
            dict(line=self.line, verdict="ok", note="Checked"),
            dict(line=self.line, verdict="covered", issue_line=self.covered),
        ):
            with self.assertRaisesRegex(ValueError, "can only have"):
                checked(dict(row, choices=None))
        raw = encode(dict(lines=[dict(issue, choices=None)], rules=[]))
        for reply, error in (
            (
                raw.replace('"choices":null', '"choices":["One","\\u200b","Three"]'),
                "invisible",
            ),
            (
                raw.replace('"choices":null', '"choices":{"key":1,"key":2}'),
                "unique keys",
            ),
            (raw.replace('"choices":null', '"choices":[NaN]'), "valid review JSON"),
            (
                raw.replace('"choices":null', '"choices":"' + "x" * (128 * 1024) + '"'),
                "128 KiB",
            ),
        ):
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                validate(reply, self.batch, self.review, {}, receipts, set())

    def test_carry_accepts_posting_date_but_still_rejects_internal_ids(self):
        question = "Should I use the posting date on the statement?"
        carry = carry_answers(
            dict(carry=[dict(issue=self.issue["id"], question=question)]),
            [dict(id=self.issue["id"], turns=[])],
            review=self.review,
        )
        self.assertEqual(carry[0]["question"], question)
        with self.assertRaisesRegex(ValueError, "record or change IDs"):
            check_owner_prose("decide", f"Use the posting date from {self.line}?")

    def test_retry_omits_internal_words_but_preserves_scoped_numbers(self):
        feedback = "decide must use owner language without field paths (character 5)"
        question = f"Does references.order-id match {self.outside} or {self.reference}?"
        expected = f"Does the order number match [ID omitted] or {self.reference}?"
        self.review.grant = SimpleNamespace(evidence={})
        issue = dict(
            line=self.line,
            verdict="issue",
            title="Order number",
            decide=question,
            choices=["First", "Second"],
            points=["The receipt lists two orders."],
            suggestion=dict(kind="entry", target=self.identity, answer={}),
            evidence=[],
        )
        receipts = Path("/tmp/nonexistent-review-reference-receipts")
        answer = dict(lines=[issue], rules=[])
        with self.assertRaises(OwnerProseError):
            validate(answer, self.batch, self.review, {}, receipts, set())
        result = validate(
            answer, self.batch, self.review, {}, receipts, set(), feedback=feedback
        )["lines"][0]
        self.assertEqual(result["decide"], expected)
        self.assertNotIn("choices", result)
        self.assertEqual(result["suggestion"], dict(kind="question-only"))
        carry = carry_answers(
            dict(carry=[dict(issue=self.issue["id"], question=question)]),
            [dict(id=self.issue["id"], turns=[])],
            review=self.review,
            feedback=feedback,
        )
        self.assertEqual(carry[0]["question"], expected)
        schema = dict(
            type="object", properties=dict(text=dict(type="string"), suggestion={})
        )
        reply = checked_reply(
            dict(text=question, suggestion=issue["suggestion"]),
            schema,
            references={self.reference},
            feedback="text must use owner language without record or change IDs (character 10)",
        )
        self.assertEqual(reply, dict(text=expected, suggestion=None))
        for bad in [
            "Can I open data/file.json?",
            "Was it paid? Is it correct?",
        ]:
            with self.assertRaises(ValueError):
                checked_reply(
                    dict(text=bad, suggestion=None),
                    schema,
                    feedback="text must use owner language without field paths (character 2)",
                )

    def test_carry_question_limit_has_safe_guidance(self):
        from review_lookup import review_wire_schema
        from weekly_review_report import CARRY_SCHEMA

        wire = review_wire_schema(CARRY_SCHEMA)
        self.assertIn("at most 3", wire["description"])
        question = wire["items"]["properties"]["question"]
        self.assertNotIn("maxLength", question)
        self.assertIn("at most 600", question["description"])
        items = [dict(id=self.issue["id"], turns=[])]
        with self.assertRaisesRegex(ValueError, "carry 1 question must be at most 600"):
            carry_answers(
                dict(carry=[dict(issue=self.issue["id"], question="x" * 601)]), items
            )

    def test_carry_and_followup_share_issue_scope_even_with_unrelated_batch(self):
        items = [dict(id=self.issue["id"], turns=[])]
        schema = dict(
            type="object",
            properties={
                "text": dict(type="string"),
                "suggestion": {"type": "null"},
            },
            required=["text", "suggestion"],
        )
        original_lines = deepcopy(self.review.lines)
        for word in (self.reference, self.covered_reference.lower()):
            question = f"Which date was payment reference {word} paid?"
            answer = dict(carry=[dict(issue=self.issue["id"], question=question)])
            self.assertEqual(
                carry_answers(answer, items, review=self.review)[0]["question"],
                question,
            )
            self.assertEqual(
                checked_reply(
                    dict(text=question, suggestion=None),
                    schema,
                    references=issue_references(self.issue, self.review),
                )["text"],
                question,
            )
        for text in (self.outside, self.identity, "9912345678901234567"):
            with self.subTest(rejected=text):
                question = f"Check payment reference {text}?"
                with self.assertRaises(ValueError):
                    carry_answers(
                        dict(carry=[dict(issue=self.issue["id"], question=question)]),
                        items,
                        review=self.review,
                    )
                with self.assertRaises(ValueError):
                    checked_reply(
                        dict(text=question, suggestion=None),
                        schema,
                        references=issue_references(self.issue, self.review),
                    )
        self.assertEqual(self.review.lines, original_lines)
        self.review.lines = {}  # Carry-only batch has no issued audit-line reads.
        self.assertIn(self.reference, issue_references(self.issue, self.review))

    def test_receipt_order_number_is_not_a_record_id_or_a_grant(self):
        order = "AB12CD34"
        correction = self.review.audit_rows[-1]
        correction["receipt"] = dict(answer=dict(merchant_order_ids=[order]))
        # Reading a number alone cannot authorize it. Saving it on the
        # expense does, even after a later edit removes it.
        self.assertNotIn(order.lower(), owner_references(self.batch, self.review))
        correction["after"]["references"]["order-id"] = [order]
        refs = issue_references(self.issue, self.review)
        self.assertIn(order.lower(), refs)
        check_review_note("note", f"Invoice matches {order}", references=refs)
        check_owner_prose("title", f"Check invoice {order}", references=refs)
        other = dict(lines=[self.unrelated], rules={})
        self.assertNotIn(order.lower(), owner_references(other, self.review))
        # An actual internal ID still wins, even in a different audit row.
        self.review.audit_rows[0]["operation_id"] = order.lower()
        self.assertNotIn(order.lower(), issue_references(self.issue, self.review))

    def test_note_retry_redacts_only_unknown_ids_and_keeps_all_other_checks(self):
        self.review.grant = SimpleNamespace(evidence={})
        receipts = Path("/tmp/nonexistent-review-reference-receipts")
        note = f"Order {self.reference} matches {self.identity} and {self.line}."
        answer = dict(lines=[dict(line=self.line, verdict="ok", note=note)], rules=[])

        def check(feedback="", **kwargs):
            return validate(
                answer,
                self.batch,
                self.review,
                {},
                receipts,
                set(),
                feedback=feedback,
                **kwargs,
            )

        with self.assertRaises(OwnerProseError) as first:
            check()
        feedback = str(first.exception)
        self.assertNotIn(self.identity, feedback)
        with self.assertRaises(OwnerProseError):
            check(feedback.replace("note", "reason"))
        self.assertEqual(
            check(feedback)["lines"][0]["note"],
            f"Order {self.reference} matches […] and […].",
        )
        with self.assertRaisesRegex(ValueError, "require an issue"):
            check(feedback, concerns={self.line})
        for invalid in (self.identity, "Bills/file.pdf", note + "x" * 600):
            answer["lines"][0]["note"] = invalid
            with self.assertRaises(ValueError):
                check(feedback)

    def test_notes_and_rule_only_reasons_validate_ids_without_owner_language_rules(
        self,
    ):
        self.review.grant = SimpleNamespace(evidence={})
        receipts = Path("/tmp/nonexistent-review-reference-receipts")
        for length in (16, 19, 32, 8, 23, 40, 64):
            token = ("A1B2C3D4" * 8)[:length]
            for field in ("note", "reason"):
                with self.subTest(field=field, length=length):
                    with self.assertRaises(OwnerProseError) as raised:
                        check_review_note(field, f"Checked {token}")
                    self.assertNotIn(token, str(raised.exception))
                    check_review_note(
                        field, f"Checked {token.lower()}", references={token.casefold()}
                    )
        check_review_note("note", "Checked postings, revision and references.order-id")
        for text in ("Read Bills/receipt.pdf", "Read DATA/expenses"):
            with self.assertRaises(OwnerProseError):
                check_review_note("reason", text)
        for field in ("note", "reason"):
            for word in (self.reference, self.identity):
                answer = dict(lines=[], rules=[])
                if field == "note":
                    batch = self.batch
                    answer["lines"] = [
                        dict(line=self.line, verdict="ok", note=f"Checked {word}")
                    ]
                else:
                    batch = dict(lines=[], rules={"4" * 16: [self.line]})
                    answer["rules"] = [
                        dict(
                            rule="4" * 16,
                            verdict="propose-removal",
                            reason=f"Checked {word}",
                        )
                    ]
                with self.subTest(field=field, word=word):
                    if word == self.identity:
                        with self.assertRaises(OwnerProseError):
                            validate(answer, batch, self.review, {}, receipts, set())
                    else:
                        self.assertTrue(
                            validate(answer, batch, self.review, {}, receipts, set())
                        )
        # The schema's length limits remain independent of scoped ID permissions.
        from jsonschema import Draft202012Validator

        self.assertFalse(
            Draft202012Validator(SCHEMA).is_valid(
                dict(
                    lines=[dict(line=self.line, verdict="ok", note="x" * 601)], rules=[]
                )
            )
        )

    def test_rejects_never_echo_raw_tokens_and_legacy_diagnostics_are_scrubbed(self):
        raw = "F1" * 8
        with self.assertRaises(OwnerProseError) as raised:
            check_owner_prose("decide", f"Check {raw}?")
        self.assertNotIn(raw, str(raised.exception))
        self.assertIn("character 7", str(raised.exception))
        legacy = f'decide must use owner language without record or change IDs ("{raw}"). Please describe the expense by date, payee and amount.'
        safe = safe_review_diagnostics(
            dict(
                active={"error": legacy},
                followups={"issue": {"validation_error": legacy}},
            )
        )
        self.assertNotIn(raw, str(safe))
        self.assertNotIn("Please describe", str(safe))
        self.assertEqual(
            safe["active"]["error"],
            "decide must use owner language without record or change IDs",
        )


class ReviewDiagnosticsPersistenceTests(Fixture):
    def test_legacy_diagnostics_are_safe_in_status_and_on_save(self):
        from weekly_review_batch import save
        from worker import Worker
        from drafts import Drafts

        raw = "A1" * 8
        error = f'text must use owner language without record or change IDs ("{raw}"). Please describe the expense by date, payee and amount.'
        self.activate_format3()
        weekly = Worker(self.settings, Drafts(self.ledger)).weekly
        weekly.folder.mkdir(parents=True, exist_ok=True)
        # Simulate an older version's state file rather than passing it through save().
        import json

        weekly.path.write_text(
            json.dumps(
                dict(
                    requests={},
                    active=None,
                    followups={"issue": {"validation_error": error}},
                )
            )
        )
        state = weekly.state()
        self.assertNotIn(raw, str(state))
        self.assertNotIn("Please describe", str(state))
        save(weekly.path, dict(error=error))
        self.assertNotIn(raw, weekly.path.read_text())
        self.assertNotIn("Please describe", weekly.path.read_text())
