"""Synthetic checked statement applications; no model or source writes."""

from collections import Counter
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tarfile
import threading
import time
from unittest import skipUnless
from unittest.mock import patch
from pypdf import PdfReader, PdfWriter
from support import (
    FORMAT3,
    Fixture,
    ready,
    meta,
    entry as store_entry,
    posting,
    format2_only,
)
from statements import Statements, StatementTransaction
from statement_pdf import parse_text
from statement_fixtures import TEXT, statement_pdf, statement_answer

CARD = "Liabilities:Plastic:Main"
from store import load, entries
from audit import records
from transactions import clean


class StatementTests(Fixture):
    def matching_statement(self):
        from store import dump

        documents = load(self.ledger)
        accounts = documents[self.ledger / "data/accounts.json"]["accounts"]
        accounts.update(
            {
                CARD: meta(
                    kind="card",
                    currency="INR",
                    statement=dict(reader="example-card-pdf", identifier="5678"),
                ),
                "Equity:Opening Balances": {},
            }
        )
        opening = store_entry(
            "a" * 16,
            "2026-01-01",
            "Opening",
            [posting(CARD, "0.00"), posting("Equity:Opening Balances", "0.00")],
        )
        entry = store_entry(
            "b" * 16,
            "2026-01-02",
            "Weekly groceries",
            [posting("Expenses:Food", "120.00"), posting(CARD, "-120.00")],
        )
        year = self.ledger / "data/expenses/2026.json"
        documents[year] = [opening, entry]
        for path in (year, self.ledger / "data/accounts.json"):
            dump(path, documents[path])
        text = TEXT.replace("2.00 | USD", " | ").replace("Fable Shop", "ZX-9987")
        statement = parse_text(text)
        statement.update(account=CARD, accountLabel="Main")
        return documents, year, entry, statement, text

    def test_card_match_uses_signed_amount_and_reciprocal_uniqueness(self):
        from statement_rules import plan

        documents, year, entry, statement, _ = self.matching_statement()
        row, credit = statement["rows"]
        items = plan(documents, statement, self.ledger)["items"]
        self.assertEqual(
            (items[0]["entry_id"], items[0]["needs_user"]), (entry["id"], False)
        )
        self.assertTrue(items[1]["needs_user"])
        self.assertEqual(items[1]["candidates"], [])
        documents[year].append({**entry, "id": "c" * 16, "date": "2026-01-03"})
        ambiguous = plan(documents, statement, self.ledger)["items"][0]
        self.assertTrue(ambiguous["needs_user"])
        self.assertEqual(
            [c["entryId"] for c in ambiguous["candidates"]], ["b" * 16, "c" * 16]
        )
        documents[year].pop()
        statement["rows"] = [
            row,
            {**row, "date": "2026-01-06", "serial": credit["serial"]},
        ]
        items = plan(documents, statement, self.ledger)["items"]
        # One entry on the first row's day: the dates settle it; the later row has no candidate left.
        self.assertEqual(
            (items[0]["entry_id"], items[0]["needs_user"]), (entry["id"], False)
        )
        self.assertTrue(items[1]["needs_user"])
        statement["rows"][1]["date"] = "2026-01-04"
        items = plan(documents, statement, self.ledger)["items"]
        self.assertTrue(
            all(
                i["needs_user"] and i["candidates"][0]["entryId"] == entry["id"]
                for i in items
            )
        )
        statement["rows"].pop(0)
        statement["rows"][0]["date"] = "2026-01-05"
        delayed = plan(documents, statement, self.ledger)["items"][0]
        self.assertTrue(delayed["needs_user"])
        self.assertEqual(delayed["candidates"][0]["dayDistance"], 3)
        delayed["decision"] = dict(action="match", entry_id=entry["id"])
        statement["rows"].insert(0, row)
        items = plan(
            documents, statement, self.ledger, fixed={delayed["row"]["serial"]: delayed}
        )["items"]
        self.assertEqual(items[0]["candidates"], [])
        self.assertEqual(items[1]["decision"], delayed["decision"])

    def test_dates_settle_the_clear_match_and_ask_only_when_dates_do_not_decide(self):
        from statement_rules import plan, DATE_CLEAR, FOREIGN_CLEAR

        documents, year, entry, statement, _ = self.matching_statement()
        row, credit = statement["rows"]
        statement["rows"] = [row]
        later = {**entry, "id": "c" * 16, "date": "2026-01-06"}
        month = {**entry, "id": "d" * 16, "date": "2026-02-02"}
        documents[year] += [later, month]
        item = plan(documents, statement, self.ledger)["items"][0]
        self.assertEqual(
            (item["entry_id"], item["needs_user"], item["why"]),
            (entry["id"], False, DATE_CLEAR),
        )
        documents[year].append({**entry, "id": "e" * 16, "date": "2026-01-03"})
        item = plan(documents, statement, self.ledger)["items"][0]
        self.assertTrue(item["needs_user"])  # a day apart: the dates do not decide
        self.assertEqual(
            [c["entryId"] for c in item["candidates"]][:2], [entry["id"], "e" * 16]
        )
        # Two same-amount rows and two entries a day apart pair in date order.
        statement["rows"] = [
            {**row, "serial": "EX-101", "date": "2026-01-03"},
            {**row, "serial": "EX-100", "date": "2026-01-02"},
        ]
        documents[year] = [
            e for e in documents[year] if e["id"] in (entry["id"], "e" * 16, "a" * 16)
        ]
        items = {
            i["row"]["serial"]: i
            for i in plan(documents, statement, self.ledger)["items"]
        }
        self.assertEqual(
            {serial: (i["entry_id"], i["needs_user"]) for serial, i in items.items()},
            {"EX-100": (entry["id"], False), "EX-101": ("e" * 16, False)},
        )

    def test_one_clear_foreign_amount_match_converts_without_asking(self):
        from statement_rules import plan, FOREIGN_CLEAR

        documents, year, entry, statement, _ = self.matching_statement()
        entry["postings"] = [
            posting(
                "Expenses:Food",
                "2.00",
                "USD",
                cost=dict(amount="119.00", commodity="INR", per="total"),
            ),
            posting(CARD, "-119.00"),
        ]
        documents[year].append({**entry, "id": "c" * 16, "date": "2026-02-01"})
        statement["rows"][0].update(foreignAmount="2.00", foreignCurrency="USD")
        item = plan(documents, statement, self.ledger)["items"][0]
        self.assertEqual(
            (item["rule"], item["entry_id"], item["needs_user"], item["why"]),
            ("foreign_currency", entry["id"], False, FOREIGN_CLEAR),
        )
        self.assertEqual(item["conversion"], dict(old="119.00", billed="120.00"))

    def test_pending_old_checklist_replans_on_start_or_open_with_choices_kept(self):
        from contextlib import redirect_stdout
        from ledger_manifest import activated
        from statement_rules import rehearsal
        from statements import fingerprint

        _, _, entry, statement, text = self.matching_statement()
        for trigger in ("startup", "open"):
            with self.subTest(trigger=trigger):
                sessions = Statements(self.settings)
                s = sessions.create(statement_pdf(text), f"{trigger}.pdf")
                row, credit = statement["rows"]
                choice = dict(action="account", account="Assets:Cash")
                old_item = dict(
                    rule="needs_you",
                    why="Old rule",
                    entry_id=None,
                    entry_description=None,
                    postings=None,
                    needs_user=True,
                    candidates=[],
                )
                s.update(
                    state="review",
                    statement=statement,
                    fingerprint=fingerprint(self.ledger),
                    plan=dict(
                        items=[
                            dict(old_item, row=row, decision=None),
                            dict(old_item, row=credit, decision=choice),
                        ]
                    ),
                    decisions=[
                        dict(
                            serial=credit["serial"],
                            time="2026-01-28T00:00:00+00:00",
                            **choice,
                        )
                    ],
                )
                sessions.put(s)
                path = sessions.folder(s["id"]) / "session.json"
                before = path.read_bytes()
                # The rehearsal CLI reads format 2 files: an activated ledger (format 3 tests) skips it.
                if not activated(self.ledger):
                    with redirect_stdout(io.StringIO()) as output:
                        rehearsal(["--root", str(self.ledger), "--session", s["id"]])
                    self.assertEqual(
                        json.loads(output.getvalue()),
                        dict(settled=2, asked_as_match=0, asked_as_new=0),
                    )
                    self.assertEqual(path.read_bytes(), before)
                with self.client(worker=trigger == "startup") as client:
                    if trigger == "startup":
                        self.assertEqual(
                            sessions.get(s["id"])["plan"]["items"][0]["entry_id"],
                            entry["id"],
                        )
                    else:
                        self.assertEqual(path.read_bytes(), before)
                    response = client.get("/api/statements/" + s["id"])
                    self.assertEqual(response.status_code, 200)
                    updated = response.json()
                    self.assertEqual(
                        updated["plan"]["items"][0]["entry_id"], entry["id"]
                    )
                    self.assertEqual(updated["plan"]["items"][1]["decision"], choice)
                    self.assertEqual(updated["decisions"], s["decisions"])
                    # Replanning records the current pin (format 3: domain tokens, not file hashes).
                    self.assertEqual(updated["fingerprint"], fingerprint(self.ledger))

    def pending_after_choices(self):
        """A read checklist with a match chosen between two candidates and an account chosen."""
        from store import dump
        from statement_rules import plan
        from statements import fingerprint

        documents, year, entry, statement, text = self.matching_statement()
        twin = {**entry, "id": "c" * 16, "date": "2026-01-03"}
        documents[year].append(twin)
        dump(year, documents[year])
        sessions = Statements(self.settings)
        s = sessions.create(statement_pdf(text), "pending.pdf")
        s.update(
            state="review",
            statement=statement,
            plan=plan(load(self.ledger), statement, self.ledger),
            fingerprint=fingerprint(self.ledger),
            opening=None,
        )
        sessions.put(s)
        row, credit = statement["rows"]
        sessions.decide(
            s["id"], row["serial"], dict(action="match", entry_id=twin["id"])
        )
        sessions.decide(
            s["id"], credit["serial"], dict(action="account", account="Assets:Cash")
        )
        return sessions, s, documents, year, entry, statement

    def test_pending_checklist_replans_against_a_changed_ledger_keeping_choices_that_still_fit(
        self,
    ):
        from store import dump
        from statements import fingerprint

        sessions, s, documents, year, entry, statement = self.pending_after_choices()
        row, credit = statement["rows"]
        documents[year] = [e for e in documents[year] if e["id"] != "c" * 16]
        dump(year, documents[year])
        with self.client(worker=False) as client:
            listed = client.get("/api/statements").json()["sessions"]
            updated = next(x for x in listed if x["id"] == s["id"])
        items = {i["row"]["serial"]: i for i in updated["plan"]["items"]}
        self.assertEqual(updated["state"], "review")
        self.assertEqual(updated["fingerprint"], fingerprint(self.ledger))
        # The chosen twin is gone: the row now settles with the only remaining entry.
        self.assertEqual(
            (
                items[row["serial"]]["entry_id"],
                items[row["serial"]]["needs_user"],
                items[row["serial"]]["decision"],
            ),
            (entry["id"], False, None),
        )
        self.assertEqual(
            items[credit["serial"]]["decision"],
            dict(action="account", account="Assets:Cash"),
        )
        self.assertEqual(updated["replanned"]["reset"], 1)
        self.assertEqual(
            updated["decisions"][-1] | dict(time=None),
            dict(serial=row["serial"], time=None, action="reset", by="ledger changed"),
        )
        sessions.decide(s["id"], credit["serial"], dict(action="pending"))
        self.assertNotIn("replanned", sessions.get(s["id"]))

    def test_stale_apply_failure_rebuilds_instead_of_asking_for_the_file_again(self):
        from store import dump

        sessions, s, documents, year, entry, statement = self.pending_after_choices()
        saved = sessions.get(s["id"])
        saved.update(
            state="failed",
            failure_reason="stale_checklist",
            error="The ledger changed. Upload this statement again to rebuild the checklist.",
        )
        sessions.put(saved)
        documents[year].append(
            {
                **entry,
                "id": "d" * 16,
                "date": "2026-01-20",
                "description": "Unrelated",
                "postings": [
                    posting("Expenses:Food", "5.00"),
                    posting("Assets:Cash", "-5.00"),
                ],
            }
        )
        dump(year, documents[year])
        with self.client(worker=False) as client:
            updated = client.get("/api/statements/" + s["id"]).json()
        self.assertEqual(
            (updated["state"], updated.get("failure_reason"), updated["error"]),
            ("review", None, None),
        )
        self.assertEqual(updated["replanned"]["reset"], 0)
        self.assertEqual(
            [i["decision"] for i in updated["plan"]["items"]],
            [
                dict(action="match", entry_id="c" * 16),
                dict(action="account", account="Assets:Cash"),
            ],
        )

    def test_apply_refuses_once_when_the_checklist_was_rebuilt(self):
        from store import dump

        sessions, s, documents, year, entry, statement = self.pending_after_choices()
        endpoint = f"/api/statements/{s['id']}"
        revision = sessions.get(s["id"]).get("checklist_revision")
        documents[year] = [e for e in documents[year] if e["id"] != "c" * 16]
        dump(year, documents[year])
        with self.client(worker=False) as client:
            fresh = client.get(endpoint).json()
            refused = client.post(
                endpoint + "/apply", json={"checklist_revision": revision}
            )
            self.assertEqual(refused.status_code, 409)
            self.assertNotEqual(revision, fresh.get("checklist_revision"))
            self.assertIn(
                "The checklist changed. Review it again", refused.json()["detail"]
            )
            self.assertNotEqual(sessions.get(s["id"])["state"], "applying")
            self.assertEqual(
                client.post(
                    endpoint + "/apply",
                    json={"checklist_revision": fresh["checklist_revision"]},
                ).status_code,
                202,
            )

    def test_a_checklist_that_cannot_be_rebuilt_is_kept_and_not_retried_on_every_poll(
        self,
    ):
        from store import dump

        sessions, s, documents, year, entry, statement = self.pending_after_choices()
        before = sessions.get(s["id"])
        documents[year] = [e for e in documents[year] if e["id"] != "c" * 16]
        dump(year, documents[year])
        with (
            patch(
                "statements.plan",
                side_effect=ValueError("Only a fresh reading can plan this"),
            ) as planned,
            self.client(worker=False) as client,
        ):
            self.assertEqual(client.get("/api/statements").status_code, 200)
            self.assertEqual(client.get("/api/statements/" + s["id"]).status_code, 200)
            self.assertEqual(planned.call_count, 1)
        kept = sessions.get(s["id"])
        self.assertEqual(
            (kept["plan"], kept["fingerprint"], kept["state"]),
            (before["plan"], before["fingerprint"], "review"),
        )
        self.assertNotIn("replanned", kept)

    # The seed files a statement without members, which the full checks at activation refuse.
    @format2_only("format2-reseed")
    def test_replan_finds_the_statement_already_filed(self):
        from store import dump

        sessions, s, documents, year, entry, statement = self.pending_after_choices()
        path = self.ledger / "data/card-statements.json"
        filed = documents[path] + [
            dict(
                kind="card",
                id="0" * 15 + "9",
                account=CARD,
                start=statement["periodStart"],
                end=statement["periodEnd"],
                source="Bills/statement.pdf",
                **{
                    "previous-balance": "0.00",
                    "purchases": "120.00",
                    "cash-advances": None,
                    "credits": "30.00",
                    "total-due": "90.00",
                    "rows": 2,
                },
            )
        ]
        dump(path, filed)
        with (
            patch.object(Statements, "remove_files") as removed,
            self.client(worker=False) as client,
        ):
            updated = client.get("/api/statements/" + s["id"]).json()
        self.assertEqual(updated["state"], "already_filed")
        removed.assert_called_once()

    def test_foreign_only_matches_require_selecting_and_confirming_a_conversion(self):
        from statement_commands import matched_id
        from statement_rules import plan

        documents, year, entry, statement, text = self.matching_statement()
        entry["postings"] = [
            posting(
                "Expenses:Food",
                "2.00",
                "USD",
                cost=dict(amount="119.00", commodity="INR", per="total"),
            ),
            posting(CARD, "-119.00"),
        ]
        documents[year].append({**entry, "id": "c" * 16, "date": "2026-01-03"})
        statement["rows"][0].update(foreignAmount="2.00", foreignCurrency="USD")
        checklist = plan(documents, statement, self.ledger)
        row = checklist["items"][0]
        self.assertTrue(row["needs_user"])
        self.assertEqual(
            [c["entryId"] for c in row["candidates"]], ["b" * 16, "c" * 16]
        )
        sessions = Statements(self.settings)
        s = sessions.create(statement_pdf(text), "conversion.pdf")
        s.update(state="review", statement=statement, plan=checklist)
        sessions.put(s)
        serial = row["row"]["serial"]
        with self.assertRaisesRegex(ValueError, "Choose a currency estimate"):
            sessions.decide(s["id"], serial, dict(action="conversion"))
        with self.assertRaisesRegex(ValueError, "candidate entries"):
            sessions.decide(s["id"], serial, dict(action="match", entry_id=entry["id"]))
        saved = sessions.decide(
            s["id"], serial, dict(action="conversion", entry_id=entry["id"])
        )
        self.assertEqual(matched_id(saved["plan"]["items"][0]), entry["id"])

    def wait_statement(self, client, identity, states):
        sessions = client.app.state.statements
        with sessions.changed:
            reached = sessions.changed.wait_for(
                lambda: sessions.get(identity).get("state") in states, timeout=180
            )
            last = sessions.get(identity)
        self.assertTrue(reached, last)
        return client.get("/api/statements/" + identity).json()

    def test_two_cards_without_identifiers_stop_before_any_agent(self):
        from store import dump

        declarations = load(self.ledger)[self.ledger / "data/accounts.json"]
        declarations["accounts"].update(
            {
                name: meta(
                    kind="card",
                    currency="INR",
                    statement=dict(reader="example-card-pdf"),
                )
                for name in (CARD, "Borrowed:Travel")
            }
        )
        dump(self.ledger / "data/accounts.json", declarations)
        sessions = Statements(self.settings)
        session = sessions.create(statement_pdf(), "Statement.pdf")
        with patch("agent.run") as run:
            with self.assertRaisesRegex(
                ValueError, "Set statement.identifier on the card accounts"
            ):
                sessions.read(session)
            run.assert_not_called()

    def test_printed_identifier_selects_one_of_two_unconventional_cards(self):
        from store import dump

        declarations = load(self.ledger)[self.ledger / "data/accounts.json"]
        declarations["accounts"].update(
            {
                CARD: meta(
                    kind="card",
                    currency="INR",
                    label="Travel",
                    statement=dict(reader="example-card-pdf", identifier="5678"),
                ),
                "Borrowed:Other": meta(
                    kind="card",
                    currency="INR",
                    label="Other",
                    statement=dict(reader="example-card-pdf", identifier="1234"),
                ),
                "Equity:Opening Balances": {},
            }
        )
        dump(self.ledger / "data/accounts.json", declarations)
        dump(
            self.ledger / "data/expenses/2026.json",
            [
                store_entry(
                    "a" * 16,
                    "2026-01-01",
                    "Opening",
                    [posting(CARD, "0.00"), posting("Equity:Opening Balances", "0.00")],
                )
            ],
        )
        sessions = Statements(self.settings)
        session = sessions.create(statement_pdf(), "Statement.pdf")
        with patch("agent.run") as run:
            sessions.read(session)
            run.assert_not_called()
        result = sessions.get(session["id"])
        self.assertEqual(result["statement"]["account"], CARD)
        self.assertEqual(result["statement"]["accountLabel"], "Travel")
        self.assertEqual(result["state"], "found")

    def test_new_pending_foreign_row_preserves_currency_and_billed_cost(self):
        from store import dump
        from statements import fingerprint

        declarations = load(self.ledger)[self.ledger / "data/accounts.json"]
        declarations["accounts"].update(
            {
                CARD: meta(
                    kind="card",
                    currency="INR",
                    label="Test Card",
                    statement=dict(reader="example-card-pdf", identifier="5678"),
                ),
                "Equity:Opening Balances": {},
            }
        )
        dump(self.ledger / "data/accounts.json", declarations)
        dump(
            self.ledger / "data/expenses/2026.json",
            [
                store_entry(
                    "a" * 16,
                    "2026-09-01",
                    "Fixture card opening",
                    [posting(CARD, "0.00"), posting("Equity:Opening Balances", "0.00")],
                )
            ],
        )
        self.checkpoint("Foreign row fixture baseline")
        sessions = Statements(self.settings)
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        output = io.BytesIO()
        writer.write(output)
        s = sessions.create(output.getvalue(), "synthetic-statement.pdf")
        text = (
            TEXT.replace("2026-01-01 to 2026-01-28", "2026-09-29 to 2026-10-28")
            .replace("2026-01-02", "2026-10-01")
            .replace("120.00", "900.00")
            .replace("Credits: 30.00", "Credits: 0.00")
            .replace("Total due: 90.00", "Total due: 900.00")
            .replace("2.00 | USD", "10.00 | USD")
            .split("2026-01-03 |")[0]
        )
        statement = parse_text(text)
        statement.update(account=CARD, accountLabel="Test Card")
        row = statement["rows"][0]
        s.update(
            state="review",
            fingerprint=fingerprint(self.ledger),
            extraction="parser",
            statement=statement,
            plan=dict(
                items=[
                    dict(
                        row=row,
                        rule="needs_you",
                        entry_id=None,
                        postings=None,
                        needs_user=True,
                        decision=dict(
                            action="pending", account="Expenses:Uncategorized"
                        ),
                    )
                ],
                counts=dict(needs_you=1),
            ),
        )
        sessions.put(s)
        sessions.queue_apply(s["id"])
        sessions.work(threading.Event())
        self.assertEqual(
            sessions.get(s["id"])["state"],
            "applied",
            sessions.get(s["id"]).get("error"),
        )
        added = next(
            e
            for e in entries(load(self.ledger))
            if (e["statement"] or {}).get("serial") == row["serial"]
        )
        self.assertEqual(added["status"], "pending")
        self.assertEqual(
            added["original-amount"], dict(amount="10.00", commodity="USD")
        )
        self.assertEqual(
            added["postings"][0],
            posting(
                "Expenses:Uncategorized",
                "10.00",
                "USD",
                cost=dict(amount="900.00", commodity="INR", per="total"),
            ),
        )
        self.assertEqual(added["postings"][1]["amount"], "-900.00")
        self.assertTrue(clean(self.ledger))

    def test_agent_statement_answer_preserves_file_for_handover(self):
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        output = io.BytesIO()
        writer.write(output)
        answer = ready()
        answer.update(
            status="not_expense",
            entry=None,
            explanation="This is a card statement, not one expense.",
        )
        self.set_answers(answer)
        with self.client() as client:
            identity = self.create(client, "Unclear scanned document", upload=False)
            r = client.post(
                f"/api/drafts/{identity}/files",
                files={"files": ("scan.pdf", output.getvalue(), "application/pdf")},
            )
            self.assertEqual(r.status_code, 201)
            self.save(client, identity)
            draft = self.wait(client, identity, "added")
            self.assertEqual(len(self.calls()), 1)
            self.assertTrue(draft["statement_file"])
            self.assertTrue(
                (client.app.state.drafts.folder(identity) / "files").is_dir()
            )
            response = client.post(f"/api/drafts/{identity}/statements")
            self.assertEqual(response.status_code, 201, response.text)
            self.assertEqual(response.json()["handover_draft"], identity)
            self.assertEqual(
                client.get(f"/api/drafts/{identity}").json()["handover_session"],
                response.json()["id"],
            )
            self.assertEqual(
                json.loads((self.view / "data/expenses/2026.json").read_text()), []
            )

    def setup_card(self):
        from store import dump

        declarations = load(self.ledger)[self.ledger / "data/accounts.json"]
        declarations["accounts"].update(
            {
                CARD: meta(
                    kind="card",
                    currency="INR",
                    label="Test Card",
                    statement=dict(reader="example-card-pdf", identifier="5678"),
                ),
                "Assets:Bank:Savings Account": meta(kind="bank", currency="INR"),
                "Equity:Opening Balances": {},
            }
        )
        dump(self.ledger / "data/accounts.json", declarations)
        dump(
            self.ledger / "data/expenses/2026.json",
            [
                store_entry(
                    "a" * 16,
                    "2026-01-01",
                    "Example opening",
                    [posting(CARD, "0.00"), posting("Equity:Opening Balances", "0.00")],
                )
            ],
        )
        self.checkpoint("Example card baseline")

    def queue_card(self, sessions):
        pdf = statement_pdf()
        session = sessions.create(pdf, "Example.pdf")
        identity = session["id"]
        sessions.read(session)
        sessions.decide(
            identity, "EX-001", dict(action="account", account="Expenses:Food")
        )
        sessions.decide(
            identity,
            "EX-002",
            dict(action="account", account="Assets:Bank:Savings Account"),
        )
        sessions.queue_apply(identity)
        return identity, pdf

    def apply_pending_card(self, documents, year, text, *, older=False):
        from store import dump

        dump(year, documents[year])
        declarations_path = self.ledger / "data/accounts.json"
        declarations = documents[declarations_path]
        declarations["accounts"]["Assets:Bank:Savings Account"] = meta(
            kind="bank", currency="INR"
        )
        dump(declarations_path, declarations)
        self.checkpoint("Fictional pending card entries")
        sessions = Statements(self.settings)
        session = sessions.create(statement_pdf(text), "Example.pdf")
        identity = session["id"]
        sessions.read(session)
        checklist = sessions.get(identity)["plan"]["items"]
        sessions.decide(
            identity,
            "EX-002",
            dict(
                action="account",
                account="Assets:Bank:Savings Account",
            ),
        )
        queued = sessions.queue_apply(identity)
        if older:
            from statement_rules import MATCH_RULE_VERSION

            queued["plan"]["match_rule_version"] = MATCH_RULE_VERSION - 1
            for item in queued["plan"]["items"]:
                item.pop("tiebreak", None)
            sessions.put(queued)
            sessions.recover_work()
        with patch("transactions._refresh", side_effect=lambda _, result: result):
            sessions.work(threading.Event())
        saved = sessions.get(identity)
        self.assertEqual(saved["state"], "applied", saved.get("error"))
        return saved["result"], {i["row"]["serial"]: i for i in checklist}

    def test_card_apply_confirms_only_pending_entries_matched_by_checklist(self):
        documents, year, matched, _, text = self.matching_statement()
        matched["status"] = "pending"
        matched["notes"] = ["No need for a receipt."]
        unmatched = deepcopy(matched)
        unmatched.update(id="c" * 16, description="Other groceries", date="2026-02-02")
        receipt = store_entry(
            "d" * 16,
            "2026-01-06",
            matched["description"],
            [posting("Expenses:Food", "50.00"), posting(CARD, "-50.00")],
            status="pending",
            notes=["Waiting for a receipt, statement already filed."],
        )
        documents[year].extend([receipt, unmatched])
        text = (
            text.replace("Purchases: 120.00", "Purchases: 170.00").replace(
                "Total due: 90.00", "Total due: 140.00"
            )
            + "2026-01-06 | EX-003 | ZX-9987 | 50.00 | Debit | |\n"
        )
        result, items = self.apply_pending_card(documents, year, text)
        self.assertEqual(items["EX-001"]["entry_id"], matched["id"])
        self.assertEqual(
            result["confirmed"],
            [
                dict(
                    id=matched["id"],
                    description=matched["description"],
                    date="2026-01-02",
                    amount="120.00",
                    currency="INR",
                )
            ],
        )
        self.assertEqual(
            [(e["id"], e["reason"]) for e in result["pending_matches"]],
            [(receipt["id"], "Waiting for a receipt.")],
        )
        self.assertEqual(
            records(self.ledger)[-1]["confirmed_entry_ids"], [matched["id"]]
        )
        self.assertIn(
            f"Confirmed: {matched['id']}",
            self.jj("log", "-r", "main", "--no-graph", "-T", "description"),
        )
        by_id = {e["id"]: e for e in entries(load(self.ledger))}
        self.assertEqual(by_id[matched["id"]]["status"], "confirmed")
        self.assertEqual(by_id[receipt["id"]]["status"], "pending")
        self.assertEqual(by_id[unmatched["id"]], unmatched)

    def test_older_queued_card_checklist_files_without_confirming(self):
        documents, year, matched, _, text = self.matching_statement()
        matched["status"] = "pending"
        second = {**deepcopy(matched), "id": "c" * 16}
        documents[year].append(second)
        text = (
            text.replace("Purchases: 120.00", "Purchases: 240.00").replace(
                "Total due: 90.00", "Total due: 210.00"
            )
            + "2026-01-02 | EX-003 | ZX-9987 | 120.00 | Debit | |\n"
        )
        result, items = self.apply_pending_card(documents, year, text, older=True)
        self.assertTrue(items["EX-001"]["tiebreak"])
        self.assertEqual(result["changed"], 2)
        self.assertNotIn("confirmed", result)
        actual = {e["id"]: e for e in entries(load(self.ledger))}
        for entry in (matched, second):
            saved = actual[entry["id"]]
            self.assertEqual(saved["status"], "pending")
            self.assertEqual(saved["statement"]["end"], "2026-01-28")

    def test_card_apply_leaves_tiebreak_and_foreign_mismatch_pending(self):
        documents, year, first, _, text = self.matching_statement()
        first["status"] = "pending"
        second = deepcopy(first)
        second["id"] = "c" * 16
        foreign = store_entry(
            "d" * 16,
            "2026-01-06",
            first["description"],
            [posting("Expenses:Food", "50.00"), posting(CARD, "-50.00")],
            status="pending",
        )
        foreign["original-amount"] = dict(amount="3.00", commodity="USD")
        documents[year].extend([second, foreign])
        text = (
            text.replace("Purchases: 120.00", "Purchases: 290.00").replace(
                "Total due: 90.00", "Total due: 260.00"
            )
            + "2026-01-02 | EX-003 | ZX-9987 | 120.00 | Debit | |\n"
            + "2026-01-06 | EX-004 | ZX-9987 | 50.00 | Debit | 2.00 | USD\n"
        )
        result, items = self.apply_pending_card(documents, year, text)
        for serial, entry in (
            ("EX-001", first),
            ("EX-003", second),
            ("EX-004", foreign),
        ):
            self.assertEqual(items[serial]["entry_id"], entry["id"])
        kept = {e["id"]: e for e in result["pending_matches"]}
        self.assertEqual(set(kept), {first["id"], second["id"], foreign["id"]})
        for entry in (first, second):
            self.assertEqual(
                kept[entry["id"]]["reason"], "Other entries matched equally well."
            )
        self.assertEqual(
            kept[foreign["id"]]["reason"], "The foreign amount differs from the entry."
        )
        self.assertEqual(
            (kept[foreign["id"]]["date"], kept[foreign["id"]]["amount"]),
            ("2026-01-06", "50.00"),
        )
        actual = {e["id"]: e for e in entries(load(self.ledger))}
        self.assertTrue(
            all(actual[entry_id]["status"] == "pending" for entry_id in kept)
        )
        self.assertNotIn("confirmed_entry_ids", records(self.ledger)[-1])
        self.assertIn(
            "Confirmed: none",
            self.jj("log", "-r", "main", "--no-graph", "-T", "description"),
        )

    @skipUnless(FORMAT3, "requires format 3's durable statement receipt")
    def test_format3_card_apply_publishes_and_replays_by_session_and_generation(self):
        self.setup_card()
        with self.client(worker=False) as client:
            sessions = client.app.state.statements
            identity, _ = self.queue_card(sessions)
            # An audit-only change (a Queue discard) keeps the checklist: no upload again.
            uploaded = self.head()
            draft = self.create(client, "Fictional note", upload=False)
            discarded = client.post(
                "/api/retention/operations/" + secrets.token_hex(16),
                json=dict(action="queue-discard", item_id=draft),
            )
            self.assertEqual(discarded.status_code, 200, discarded.text)
            before = self.head()
            self.assertNotEqual(before, uploaded)
            refresh = client.app.state.data_refresh
            self.assertTrue(refresh.wait_idle(30))
            with patch.object(refresh, "request", wraps=refresh.request) as request:
                sessions.work(threading.Event())
                saved = sessions.get(identity)
                self.assertEqual(saved["state"], "applied", saved.get("error"))
                revision = saved["result"]["commit_id"]
                self.assertEqual(revision, self.head())
                self.assertNotEqual(revision, before)
                request.assert_called_once_with(revision)
                audit = records(self.view)
                self.assertEqual(audit[-1]["id"], saved["result"]["audit_id"])
                # A stop after the receipt and before the session update replays the same key.
                saved.update(state="applying", apply_started=True, result=None)
                sessions.put(saved, force=True)
                request.reset_mock()
                sessions.work(threading.Event())
                replayed = sessions.get(identity)
                self.assertEqual(replayed["state"], "applied", replayed.get("error"))
                self.assertEqual(replayed["result"]["commit_id"], revision)
                self.assertEqual(self.head(), revision)
                self.assertEqual(records(self.view), audit)
                request.assert_called_once_with(revision)

    @skipUnless(FORMAT3, "requires format 3's durable statement receipt")
    def test_format3_startup_finishes_apply_and_files_other_attempts_from_the_receipt(
        self,
    ):
        class Stop(BaseException):
            """A stop after the receipt: work() handles only Exception."""

        self.setup_card()
        original = StatementTransaction.apply_statement

        def stop_after_commit(transaction, fd):
            original(transaction, fd)
            raise Stop

        with self.client(worker=False) as client:
            sessions = client.app.state.statements
            other = sessions.create(statement_pdf(), "Again.pdf")
            sessions.read(other)
            identity, _ = self.queue_card(sessions)
            with (
                patch.object(
                    StatementTransaction, "apply_statement", stop_after_commit
                ),
                self.assertRaises(Stop),
            ):
                sessions.work(threading.Event())
            self.assertEqual(sessions.get(identity)["state"], "applying")
            self.assertNotEqual(sessions.get(other["id"])["state"], "already_filed")
            revision = self.head()
        with self.client(worker=False) as client:
            sessions = client.app.state.statements
            saved = sessions.get(identity)
            self.assertEqual(saved["state"], "applied", saved.get("error"))
            self.assertEqual(saved["result"]["commit_id"], revision)
            filed = sessions.get(other["id"])
            self.assertEqual(filed["state"], "already_filed")
            self.assertFalse((sessions.folder(other["id"]) / "read.pdf").exists())
            self.assertFalse((sessions.folder(identity) / "read.pdf").exists())
            self.assertEqual(self.head(), revision)

    @skipUnless(FORMAT3, "requires format 3's checked native write")
    def test_format3_apply_refusals_change_nothing_and_busy_evidence_waits(self):
        from ledger_writer import StoreBusy

        self.setup_card()
        with self.client(worker=False) as client:
            sessions = client.app.state.statements
            stale, _ = self.queue_card(sessions)
            added = client.post(
                "/api/accounts",
                json=dict(kind="card", name="Willow Card", currency="INR"),
            )
            self.assertEqual(added.status_code, 201, added.text)
            before, audit = self.head(), records(self.view)
            sessions.work(threading.Event())
            refused = sessions.get(stale)
            self.assertEqual(refused["failure_reason"], "stale_checklist")
            self.assertIn("The ledger changed.", refused["error"])
            identity, _ = self.queue_card(sessions)
            with patch(
                "statement_commands.check_card_additions",
                side_effect=ValueError("Injected check refusal"),
            ):
                sessions.work(threading.Event())
            refused = sessions.get(identity)
            self.assertEqual(refused["error"], "Injected check refusal")
            self.assertEqual((self.head(), records(self.view)), (before, audit))
            self.assertFalse(
                (self.ledger / "Bills").exists()
                and any((self.ledger / "Bills").rglob("*.pdf"))
            )
            sessions.queue_apply(identity)
            with patch.object(
                StatementTransaction,
                "apply_statement",
                side_effect=StoreBusy("Evidence files are busy."),
            ):
                sessions.work(threading.Event())
            waiting = sessions.get(identity)
            self.assertEqual(waiting["state"], "applying")
            self.assertFalse(waiting["apply_started"])
            self.assertTrue(waiting["waiting"])
            self.assertEqual(self.head(), before)
            waiting["last_check"] = 0
            sessions.put(waiting)
            sessions.work(threading.Event())
            saved = sessions.get(identity)
            self.assertEqual(saved["state"], "applied", saved.get("error"))
            self.assertEqual(saved["result"]["commit_id"], self.head())

    @format2_only("format2-transaction")
    def test_card_apply_receipt_survives_journal_cleanup_failure(self):
        self.setup_card()
        before = self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
        with self.client(worker=False) as client:
            sessions = client.app.state.statements
            identity, pdf = self.queue_card(sessions)
            folder = sessions.folder(identity)
            journal = folder / "transaction.json"
            filed_pdf = (folder / "read.pdf").read_bytes()
            unlink = Path.unlink

            def fail_cleanup(path, *args, **kwargs):
                if path == journal and sessions.get(identity).get("committed_result"):
                    raise OSError("Injected statement journal cleanup failure")
                return unlink(path, *args, **kwargs)

            with patch.object(Path, "unlink", fail_cleanup):
                sessions.work(threading.Event())
                commit = self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
                self.assertNotEqual(commit, before)
                saved = sessions.get(identity)
                self.assertEqual(saved["state"], "applied", saved.get("error"))
                self.assertEqual(saved["result"]["commit_id"], commit)
                evidence = self.ledger / saved["result"]["source"]
                self.assertEqual(evidence.read_bytes(), filed_pdf)
                with patch("statements.datetime", wraps=datetime) as clock:
                    clock.now.return_value = datetime.now(timezone.utc) + timedelta(
                        hours=25
                    )
                    sessions.purge()
                self.assertEqual((folder / "original.pdf").read_bytes(), pdf)
                self.assertEqual((folder / "read.pdf").read_bytes(), filed_pdf)
                self.assertTrue(journal.exists())

            client.app.state.worker.cleanup_saved_journals()
            self.assertFalse(journal.exists())
            self.assertFalse((folder / "original.pdf").exists())
            self.assertFalse((folder / "read.pdf").exists())
            self.assertEqual(evidence.read_bytes(), filed_pdf)
            self.assertEqual(
                self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id"), commit
            )
            self.assertEqual(
                [r["id"] for r in records(self.ledger)], [saved["result"]["audit_id"]]
            )
            data = client.app.state.data_refresh
            self.assertTrue(data.wait_idle(30))
            self.assertFalse(data.status()["data_stale"])

    def test_card_apply_plans_new_rows_before_a_checked_apply_fault(self):
        try:
            import agentexpense_core
        except ModuleNotFoundError:
            if os.environ.get("AGENTEXPENSE_REQUIRE_CORE") == "1":
                raise
            self.skipTest("Rust wheel is missing")

        self.setup_card()
        sessions = Statements(self.settings)
        identity, pdf = self.queue_card(sessions)
        folder = sessions.folder(identity)
        before = self.bytes()
        main = self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
        planner = agentexpense_core.plan_write
        from statement_commands import check_card_additions

        def capture(command, *args):
            self.assertEqual(command, dict(family="statements", command="apply"))
            self.assertEqual(self.bytes(), before)
            self.assertFalse((folder / "transaction.json").exists())
            return planner(command, *args)

        def fault(root, old, candidate, result):
            self.assertEqual(result["added"], 2)
            self.assertEqual(len(entries(candidate)), len(entries(old)) + 2)
            self.assertEqual(self.bytes(), before)
            raise RuntimeError("Injected checked statement plan fault")

        with (
            patch.dict(os.environ, EXPENSES_CORE="1"),
            patch.object(
                agentexpense_core, "plan_write", side_effect=capture
            ) as planned,
            patch(
                "statement_commands.check_card_additions", side_effect=fault
            ) as checked,
            patch("transactions._refresh", side_effect=lambda _, result: result),
        ):
            sessions.work(threading.Event())
            saved = sessions.get(identity)
            self.assertEqual(saved["state"], "failed", saved.get("error"))
            self.assertIn("Injected checked statement plan fault", saved["error"])
            self.assertEqual(self.bytes(), before)
            self.assertEqual(
                self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id"), main
            )
            self.assertEqual((folder / "original.pdf").read_bytes(), pdf)
            self.assertFalse((folder / "transaction.json").exists())
            checked.assert_called_once()
            checked.side_effect = check_card_additions
            sessions.queue_apply(identity)
            sessions.work(threading.Event())

        self.assertEqual(planned.call_count, 2)
        saved = sessions.get(identity)
        self.assertEqual(saved["state"], "applied", saved.get("error"))
        self.assertEqual(len(records(self.ledger)[-1]["entry_ids"]), 2)

    def test_statement_session_and_upload_are_pinned_before_loading(self):
        self.setup_card()
        for mode in ("0", "1"):
            for changed in ("generation", "source"):
                with self.subTest(core=mode, changed=changed):
                    sessions = Statements(self.settings)
                    identity, _ = self.queue_card(sessions)
                    session = sessions.get(identity)
                    tx = StatementTransaction(self.settings, sessions, session)
                    before = self.bytes()

                    def edit(root):
                        documents = load(root)
                        if changed == "generation":
                            latest = sessions.get(identity)
                            latest["generation"] = latest.get("generation", 0) + 1
                            sessions.put(latest, force=True)
                        else:
                            path = sessions.folder(identity) / "read.pdf"
                            path.write_bytes(
                                path.read_bytes() + b"Fictional source change"
                            )
                        return documents

                    from ledger_lock import ledger_lock

                    with (
                        patch.dict(os.environ, EXPENSES_CORE=mode),
                        patch("statements.load", side_effect=edit),
                        ledger_lock(self.ledger) as fd,
                        self.assertRaisesRegex(ValueError, "changed"),
                    ):
                        tx.apply_statement(fd)
                    self.assertEqual(self.bytes(), before)
                    self.assertFalse(tx.journal.exists())

    def test_first_run_does_not_retry_a_changed_upload_with_the_old_checklist(self):
        self.setup_card()
        for mode in ("0", "1"):
            with self.subTest(core=mode):
                sessions = Statements(self.settings)
                identity, _ = self.queue_card(sessions)
                session = sessions.get(identity)
                session["first_run"] = True
                sessions.put(session)
                before = self.bytes()

                def replace_source(root):
                    documents = load(root)
                    path = sessions.folder(identity) / "read.pdf"
                    path.write_bytes(path.read_bytes() + b"Fictional source change")
                    return documents

                with (
                    patch.dict(os.environ, EXPENSES_CORE=mode),
                    patch("statements.load", side_effect=replace_source),
                ):
                    self.assertTrue(sessions.work(threading.Event()))
                saved = sessions.get(identity)
                self.assertEqual(saved["state"], "failed", saved.get("error"))
                self.assertEqual(saved["failure_reason"], "stale_checklist")
                self.assertFalse(sessions.work(threading.Event()))
                self.assertEqual(self.bytes(), before)

    def test_card_apply_receipt_write_failure_rolls_back_and_can_retry(self):
        self.setup_card()
        sessions = Statements(self.settings)
        identity, pdf = self.queue_card(sessions)
        before = self.bytes()
        main = self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id")
        put = sessions.put

        def fail_receipt(session, **kwargs):
            if session.get("committed_result") and session["state"] == "applying":
                raise OSError("Injected statement receipt write failure")
            return put(session, **kwargs)

        with patch.object(sessions, "put", fail_receipt):
            sessions.work(threading.Event())
        saved = sessions.get(identity)
        self.assertEqual(saved["state"], "failed")
        self.assertIn("Injected statement receipt write failure", saved["error"])
        self.assertNotIn("committed_result", saved)
        self.assertEqual(
            self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id"), main
        )
        self.assertEqual(self.bytes(), before)
        self.assertTrue(clean(self.ledger))
        self.assertEqual((sessions.folder(identity) / "original.pdf").read_bytes(), pdf)
        self.assertFalse((sessions.folder(identity) / "transaction.json").exists())

        sessions.queue_apply(identity)
        sessions.work(threading.Event())
        saved = sessions.get(identity)
        self.assertEqual(saved["state"], "applied", saved.get("error"))
        self.assertEqual(
            saved["result"]["commit_id"],
            self.jj("log", "-r", "main", "--no-graph", "-T", "commit_id"),
        )
        self.assertEqual(
            [r["id"] for r in records(self.ledger)], [saved["result"]["audit_id"]]
        )

    def test_locked_example_pdf_is_checked_decided_filed_and_audited(self):
        self.setup_card()
        sessions = Statements(self.settings)
        pdf = statement_pdf(password="invented-test-password")
        s = sessions.create(pdf, "CardStatement-2026-01-28.pdf")
        self.assertEqual(s["state"], "locked")
        with self.assertRaisesRegex(ValueError, "password"):
            sessions.unlock(s["id"], "incorrect")
        s = sessions.unlock(s["id"], "invented-test-password")
        with patch("agent.run") as run:
            sessions.read(s)
            run.assert_not_called()
        s = sessions.get(s["id"])
        self.assertEqual(s["state"], "found", s.get("error"))
        self.assertTrue(all(c["ok"] for c in s["checks"]))
        expected = {
            **parse_text(TEXT),
            "currency": "INR",
            "account": CARD,
            "accountLabel": "Test Card",
            "reader": "example-card-pdf",
            "readerName": "Example card PDF",
            "readerPersonal": False,
            "declaredChecks": ["printed_totals"],
        }
        for line, row in enumerate(expected["rows"], 12):
            row["citation"] = dict(page=1, line=line)
        self.assertEqual(s["statement"], expected)
        sessions.decide(
            s["id"], "EX-001", dict(action="account", account="Expenses:Food")
        )
        sessions.decide(
            s["id"],
            "EX-002",
            dict(action="account", account="Assets:Bank:Savings Account"),
        )
        sessions.queue_apply(s["id"])
        sessions.work(threading.Event())
        s = sessions.get(s["id"])
        self.assertEqual(s["state"], "applied", s.get("error"))
        self.assertTrue((self.ledger / s["result"]["source"]).exists())
        docs = load(self.ledger)
        self.assertEqual(
            docs[self.ledger / "data/card-statements.json"][0]["account"], CARD
        )
        self.assertEqual(
            len(
                [
                    e
                    for e in entries(docs)
                    if (e["statement"] or {}).get("end") == "2026-01-28"
                ]
            ),
            2,
        )
        from reconcile_statement import reconciliation_path

        self.assertTrue(
            reconciliation_path(
                self.ledger, "2026-01-28", CARD, {"label": "Test Card"}
            ).exists()
        )
        self.assertEqual(records(self.ledger)[0]["kind"], "statement")
        self.assertIn(
            "Reconcile Test Card statement",
            self.jj("log", "-r", "@-", "--no-graph", "-T", "description"),
        )
        self.assertNotIn("invented-test-password", json.dumps(s))
        self.assertTrue(clean(self.ledger))

    def test_totals_failure_cannot_reach_reconciliation_rules(self):
        from store import dump

        declarations = load(self.ledger)[self.ledger / "data/accounts.json"]
        declarations["accounts"][CARD] = meta(
            kind="card",
            currency="INR",
            statement=dict(reader="example-card-pdf", identifier="5678"),
        )
        dump(self.ledger / "data/accounts.json", declarations)
        sessions = Statements(self.settings)
        s = sessions.create(
            statement_pdf(TEXT.replace("Purchases: 120.00", "Purchases: 121.00")),
            "CardStatement-2026-01-28.pdf",
        )
        answer = statement_answer()
        answer["purchases"] = "121.00"
        with (
            patch(
                "agent.run", return_value=(answer, dict(model="fake", effort="offline"))
            ) as agent,
            patch("statements.plan") as rules,
        ):
            sessions.read(s)
            self.assertEqual(sessions.get(s["id"])["state"], "couldnt_read")
            self.assertIn(
                "The printed totals don't add up, so nothing was saved",
                sessions.get(s["id"])["error"],
            )
            agent.assert_not_called()
            rules.assert_not_called()
        self.assertEqual(load(self.ledger)[self.ledger / "data/expenses/2026.json"], [])
