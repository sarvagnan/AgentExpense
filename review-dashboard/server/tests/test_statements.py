"""Synthetic checked statement applications; no model or source writes."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from decimal import Decimal
import io
import json
import secrets
import threading
from unittest.mock import patch
from persona_guard import persona_sensitive
from pypdf import PdfWriter
from support import (
    Fixture,
    ready,
    meta,
    entry as store_entry,
    posting,
)
from statements import StatementTransaction, Statements, fingerprint
from statement_rules import (
    DATE_CLEAR,
    FOREIGN_CLEAR,
    MATCH_RULE_VERSION,
    normal,
    plan,
    rehearsal,
    saved_choices,
)
from statement_pdf import parse_text
from statement_fixtures import TEXT, statement_pdf

CARD = "Liabilities:Plastic:Main"
from store import dump, entries
from audit import records


class StatementTests(Fixture):
    def matching_statement(self):
        documents = self.load()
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
            "ZX-9987",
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

    def test_card_history_keeps_unicode_names_and_ignores_empty_keys(self):
        documents, year, entry, statement, _ = self.matching_statement()
        entry.update(description="दवा", statement=dict(end="2025-12-31"))
        for label in ("रेस्तरां", "!!!", "Café"):
            documents[year].append(
                dict(entry, id=f"{len(documents[year]):016x}", description=label)
            )
        row = statement["rows"][0]
        statement["rows"] = [
            dict(row, serial=str(i), description=name)
            for i, name in enumerate(
                ["दवा", "दव", "दवाई", "रेस्तरां", "???", "!!!", "cafe\u0301", "cafe"]
            )
        ]
        items = plan(documents, statement, self.ledger)["items"]
        self.assertEqual(
            [i["rule"] for i in items],
            [
                "booked_before",
                "needs_you",
                "needs_you",
                "booked_before",
                "needs_you",
                "needs_you",
                "booked_before",
                "needs_you",
            ],
        )

    def test_card_history_prefers_exact_names_and_refuses_conflicting_evidence(self):
        documents, year, entry, statement, _ = self.matching_statement()
        row = statement["rows"][0]
        statement["rows"] = [
            dict(row, serial=str(i), description=name)
            for i, name in enumerate(
                ["Alpha", "Market", "Lunch — Till — Alpha", "Alias"]
            )
        ]
        entry.update(
            description="Alpha", date="2025-12-01", statement=dict(end="2025-12-31")
        )
        other = store_entry(
            "c" * 16,
            "2025-12-02",
            "Lunch — Till — Alpha",
            [posting("Expenses:Travel", "30.00"), posting(CARD, "-30.00")],
            statement=dict(end="2025-12-31"),
            notes=["statement merchant: Alpha", "statement merchant: Alias"],
        )
        documents[year].append(other)

        def suggestions():
            return [
                i["postings"][0]["account"] if i["postings"] else None
                for i in plan(documents, statement, self.ledger)["items"]
            ]

        self.assertEqual(
            suggestions(), ["Expenses:Food", None, "Expenses:Travel", "Expenses:Travel"]
        )
        # Both a same-day tie and older inconsistent history require review.
        for date in ("2025-12-01", "2025-11-30"):
            conflict = dict(
                other,
                id="d" * 16,
                description="Alpha",
                date=date,
                notes=["statement merchant: Market"],
            )
            entry["notes"] = ["statement merchant: Market", "statement merchant: Alias"]
            for order in ([entry, other, conflict], [conflict, other, entry]):
                documents[year][1:] = order
                self.assertEqual(suggestions(), [None, None, "Expenses:Travel", None])

    def test_card_history_never_scales_splits_or_inverts_old_charges(self):
        documents, year, entry, statement, _ = self.matching_statement()
        row, credit = statement["rows"]
        entry.update(description=row["description"], statement=dict(end="2025-12-31"))
        credit.update(description=row["description"], amount=row["amount"])
        items = plan(documents, statement, self.ledger)["items"]
        self.assertEqual([i["rule"] for i in items], ["booked_before", "needs_you"])
        documents[year].append(
            dict(
                entry,
                id="c" * 16,
                postings=[
                    posting("Expenses:Food", "60.00"),
                    posting("Expenses:Travel", "60.00"),
                    posting(CARD, "-120.00"),
                ],
            )
        )
        row["amount"] = "119.99"
        items = plan(documents, statement, self.ledger)["items"]
        self.assertTrue(all(i["needs_user"] and not i["postings"] for i in items))

    def test_card_unique_full_refund_reverses_actual_split_before_history(self):
        documents, year, entry, statement, _ = self.matching_statement()
        charge, credit = statement["rows"]
        entry.update(
            description=charge["description"],
            statement=dict(serial=charge["serial"]),
            postings=[
                posting("Expenses:Food", "19.99"),
                posting("Expenses:Travel", "100.01"),
                posting(CARD, "-120.00"),
            ],
        )
        documents[year].append(
            store_entry(
                "c" * 16,
                "2025-12-02",
                charge["description"],
                [posting("Expenses:Other", "30.00"), posting(CARD, "-30.00")],
                statement=dict(end="2025-12-31"),
            )
        )
        credit.update(description="zx 9987", amount="120.0")
        for rows in ([charge, credit], [credit, charge]):
            statement["rows"] = rows
            items = plan(documents, statement, self.ledger)["items"]
            refund = items[rows.index(credit)]
            self.assertEqual(refund["rule"], "reversal")
            self.assertEqual(
                [(p["account"], Decimal(p["amount"])) for p in refund["postings"]],
                [
                    ("Expenses:Food", Decimal("-19.99")),
                    ("Expenses:Travel", Decimal("-100.01")),
                    (CARD, Decimal("120")),
                ],
            )
        for change in (dict(amount="119.99"), dict(date="2026-01-01")):
            statement["rows"] = [charge, dict(credit, **change)]
            self.assertTrue(
                plan(documents, statement, self.ledger)["items"][1]["needs_user"]
            )

    def test_overriding_the_charge_invalidates_the_automatic_refund(self):
        documents, _, entry, statement, text = self.matching_statement()
        charge, credit = statement["rows"]
        credit.update(description=charge["description"], amount=charge["amount"])
        sessions = Statements(self.settings)
        s = sessions.create(statement_pdf(text), "refund.pdf")
        s.update(
            state="review",
            statement=statement,
            plan=plan(documents, statement, self.ledger),
        )
        self.assertEqual(s["plan"]["items"][1]["rule"], "reversal")
        sessions.put(s)
        updated = sessions.decide(s["id"], charge["serial"], dict(action="pending"))
        refund = updated["plan"]["items"][1]
        self.assertTrue(refund["needs_user"])
        self.assertIsNone(refund["postings"])
        self.assertNotIn("reversal", updated["plan"]["counts"])
        with self.assertRaisesRegex(ValueError, "Decide every row"):
            sessions.queue_apply(s["id"])

    def test_card_duplicate_debits_or_credits_never_choose_a_reversal_by_order(self):
        from itertools import permutations

        documents, _, entry, statement, _ = self.matching_statement()
        charge, credit = statement["rows"]
        entry.update(
            description=charge["description"], statement=dict(serial=charge["serial"])
        )
        credit.update(description="zx 9987", amount="120.00")
        for duplicate in (charge, credit, dict(credit, amount="1.00")):
            extra = dict(duplicate, serial="extra")
            pending = dict(
                row=extra,
                rule="needs_you",
                decision=dict(action="pending"),
                entry_id=None,
                needs_user=True,
            )
            for rows in permutations([charge, credit, extra]):
                statement["rows"] = list(rows)
                for fixed in ({}, {"extra": pending}):
                    items = plan(documents, statement, self.ledger, fixed=fixed)[
                        "items"
                    ]
                    self.assertEqual(items[rows.index(charge)]["rule"], "serial")
                    self.assertTrue(items[rows.index(credit)]["needs_user"])
                    self.assertTrue(items[rows.index(extra)]["needs_user"])

    def test_card_refund_requires_a_matched_charge_and_respects_saved_choice(self):
        documents, year, entry, statement, _ = self.matching_statement()
        charge, credit = statement["rows"]
        entry["description"] = charge["description"]
        documents[year].append(dict(entry, id="c" * 16))
        credit.update(description=charge["description"], amount=charge["amount"])
        first, second = plan(documents, statement, self.ledger)["items"]
        self.assertTrue(first["needs_user"] and second["needs_user"])
        first["decision"] = dict(action="match", entry_id=entry["id"])
        fixed = {charge["serial"]: first}
        result = plan(documents, statement, self.ledger, fixed=fixed)
        self.assertEqual(result["items"][1]["rule"], "reversal")
        first["decision"] = dict(action="pending")
        result = plan(documents, statement, self.ledger, fixed=fixed)
        self.assertTrue(result["items"][1]["needs_user"])

    def test_card_large_history_and_repeated_reversals_normalize_linearly(self):
        documents, year, entry, statement, _ = self.matching_statement()
        documents[year].remove(entry)
        documents[year].extend(
            dict(
                entry,
                id=f"{i:016x}",
                date="2025-12-01",
                statement=dict(end="2025-12-28"),
                description=f"Store {i}",
                notes=[f"statement merchant: Shop {i}"],
            )
            for i in range(10_000)
        )
        row, credit = statement["rows"]
        statement["rows"] = (
            [dict(row, serial=str(i), description=f"Shop {i}") for i in range(150)]
            + [dict(credit, serial=f"C{i}", description="Unknown") for i in range(500)]
            + [
                dict(
                    row, serial=f"D{i}", description="Unknown", amount=credit["amount"]
                )
                for i in range(500)
            ]
        )
        calls = 0

        def counted(value):
            nonlocal calls
            calls += 1
            if calls > 3 * (len(documents[year]) + len(statement["rows"])):
                self.fail("Repeatedly normalizing history or statement rows")
            return normal(value)

        with patch("statement_rules.normal", counted):
            result = plan(documents, statement, self.ledger)
        self.assertEqual(
            result["counts"], {"familiar_merchant": 150, "needs_you": 1000}
        )

    def test_both_planners_keep_conflicting_candidates_for_explicit_review(self):
        documents, year, entry, statement, _ = self.matching_statement()
        debit = statement["rows"][0]
        entry.update(description="दवा", references={"reference": "R-1"})
        entry["original-amount"] = dict(commodity="USD", amount="3.00")
        for kind in ("card", "bank"):
            for change, reason in [
                (dict(foreignCurrency="EUR"), "currency"),
                (dict(foreignAmount="3.01"), "currency"),
            ]:
                with self.subTest(kind=kind, change=change):
                    row = dict(
                        debit,
                        description="दवा",
                        foreignAmount="3.0",
                        foreignCurrency="USD",
                    )
                    statement.update(kind=kind, rows=[row])
                    ok = plan(documents, statement, self.ledger)["items"][0]
                    self.assertEqual(ok["entry_id"], entry["id"])
                    row.update(change)
                    result = plan(documents, statement, self.ledger)
                    item = result["items"][0]
                    self.assertTrue(item["needs_user"])
                    self.assertIn(reason, item["why"])
                    self.assertIsNone(item["entry_id"])
                    self.assertIsNone(item["decision"])
                    self.assertEqual(item["candidates"][0]["entryId"], entry["id"])
                    self.assertIn(
                        entry["id"], [e["entry_id"] for e in result["unmatched"]]
                    )

    def test_the_owners_words_and_references_never_block_a_clear_match(self):
        """0.4.3 asked about nearly every row, because these never equal the bank's."""
        documents, year, entry, statement, _ = self.matching_statement()
        debit = statement["rows"][0]
        purchases = [
            (
                "NOODLECART PVT LTD F01 SAMPLETOWN",
                "Noodle Cart — lunch with Asha",
                None,
            ),
            ("PAY*EXAMPLEFUND SAMPLETOWN", "Monthly donation — credit card", "D-17"),
            ("EXAMPLE HOSPITALITY LLP", "The Blue Door — dinner", "ORDER-1234"),
            ("दवा की दुकान", "Medicines", "90000000099"),
        ]
        statement["rows"], documents[year][:] = (
            [],
            [e for e in documents[year] if e["id"] != entry["id"]],
        )
        for number, (printed, words, reference) in enumerate(purchases, 1):
            amount, day = f"{number}00.00", f"2026-01-{number + 1:02d}"
            serial = f"9000000000{number}"
            statement["rows"].append(
                dict(
                    debit,
                    serial=serial,
                    reference=serial,
                    date=day,
                    amount=amount,
                    description=printed,
                )
            )
            postings = [dict(p) for p in entry["postings"]]
            for p in postings:
                p["amount"] = "-" * p["amount"].startswith("-") + amount
            documents[year].append(
                dict(
                    entry,
                    id=f"{number:016x}",
                    date=day,
                    description=words,
                    references={"reference": reference},
                    postings=postings,
                )
            )
        for kind in ("card", "bank"):
            with self.subTest(kind=kind):
                statement["kind"] = kind
                items = plan(documents, statement, self.ledger)["items"]
                self.assertEqual(
                    [(i["entry_id"], i["needs_user"]) for i in items],
                    [(f"{n:016x}", False) for n in range(1, 5)],
                )

    def test_a_serial_match_under_other_words_supplies_the_refund(self):
        documents, _, entry, statement, _ = self.matching_statement()
        debit, credit = statement["rows"]
        entry.update(description="Trains", statement=dict(serial=debit["serial"]))
        credit.update(amount=debit["amount"], description=debit["description"])
        first, second = plan(documents, statement, self.ledger)["items"]
        self.assertEqual((first["entry_id"], first["needs_user"]), (entry["id"], False))
        self.assertEqual((second["rule"], second["needs_user"]), ("reversal", False))

    def test_automatic_conversion_is_not_a_saved_owner_choice(self):
        decision = dict(action="conversion", entry_id="a" * 16)
        item = dict(row=dict(serial="printed"), decision=decision)
        events = []
        session = dict(plan=dict(items=[item]), decisions=events)
        self.assertEqual(saved_choices(session), {})
        events.append(dict(serial="printed", **decision))
        self.assertEqual(saved_choices(session), {"printed": item})
        events.append(dict(serial="printed", action="reset"))
        self.assertEqual(saved_choices(session), {})

    def test_card_match_uses_signed_amount_and_reciprocal_uniqueness(self):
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
        documents, year, entry, statement, text = self.matching_statement()
        twin = {**entry, "id": "c" * 16, "date": "2026-01-03"}
        documents[year].append(twin)
        dump(year, documents[year])
        sessions = Statements(self.settings)
        s = sessions.create(statement_pdf(text), "pending.pdf")
        s.update(
            state="review",
            statement=statement,
            plan=plan(self.load(), statement, self.ledger),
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

    def test_statement_queue_has_its_own_conditional_representation(self):
        sessions, s, *_ = self.pending_after_choices()
        endpoint = "/api/statements"
        queue = endpoint + "?view=queue-v1"
        with self.client(worker=False) as client:
            full = client.get(endpoint)
            self.assertEqual(
                client.get(endpoint + "?view=queue-v2").json(), full.json()
            )
            session = full.json()["sessions"][0]
            self.assertTrue(session["plan"]["items"])
            response = client.get(
                queue, headers={"If-None-Match": full.headers["etag"]}
            )
            expected = {
                key: session[key]
                for key in ("id", "state", "original_name", "created_at", "error")
            }
            expected["statement"] = {
                key: session["statement"][key]
                for key in ("account", "accountLabel", "currency", "periodEnd")
            }
            self.assertEqual(response.json(), {"sessions": [expected]})
            headers = {"If-None-Match": response.headers["etag"]}
            self.assertEqual(client.get(endpoint, headers=headers).json(), full.json())
            session["plan"]["items"][0]["why"] = "Updated explanation"
            sessions.put(session)
            unchanged = client.get(queue, headers=headers)
            self.assertEqual((unchanged.status_code, unchanged.content), (304, b""))
            self.assertNotEqual(
                client.get(endpoint).headers["etag"], full.headers["etag"]
            )
            detail = client.get(endpoint + "/" + s["id"]).json()
            self.assertEqual(detail["plan"], session["plan"])
            session.update(state="failed", error="Retry reading", duplicate_of="b" * 32)
            sessions.put(session)
            expected.update(
                state="failed", error="Retry reading", duplicate_of="b" * 32
            )
            changed = client.get(queue, headers=headers)
            self.assertEqual(changed.json(), {"sessions": [expected]})
            session["discarded_until"] = "2099-01-01T00:00:00+00:00"
            sessions.put(session)
            removed = client.get(
                queue, headers={"If-None-Match": changed.headers["etag"]}
            )
            self.assertEqual(removed.json(), {"sessions": []})
            recovered = client.get(endpoint).json()["recoverable"][0]
            self.assertEqual(recovered["plan"], session["plan"])

    def change_ledger(self, documents, year, entry, identity="d" * 16):
        """An unrelated payment: every open checklist is now out of date."""
        documents[year].append(
            {
                **entry,
                "id": identity,
                "date": "2026-01-20",
                "description": "Unrelated",
                "postings": [
                    posting("Expenses:Food", "5.00"),
                    posting("Assets:Cash", "-5.00"),
                ],
            }
        )
        dump(year, documents[year])
        self.checkpoint("Change the fictional ledger under the checklist")

    def test_a_save_and_the_list_never_wait_for_a_stale_checklist(self):
        sessions, s, documents, year, entry, statement = self.pending_after_choices()
        self.set_answers({**ready(new=False), "attachment-names": []})
        endpoint = "/api/statements"
        planning, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def held(*args, **kwargs):
            planning.set()
            self.assertTrue(release.wait(20))
            return plan(*args, **kwargs)

        with (
            self.client() as client,
            patch("statements.plan", side_effect=held) as planned,
            ThreadPoolExecutor(1) as pool,
        ):

            def save():
                identity = self.create(client, upload=False)
                saved = client.post(f"/api/drafts/{identity}/save")
                self.assertEqual(saved.status_code, 200, saved.text)
                done = self.wait_condition(
                    client, identity, lambda d: d["state"] not in ("queued", "working")
                )
                self.assertEqual(done["state"], "added", done)

            save()
            for _ in range(2):
                (listed,) = client.get(endpoint).json()["sessions"]
                self.assertTrue(listed["checklist_stale"])
                queue = client.get(endpoint + "?view=queue-v1").json()
                self.assertEqual([x["id"] for x in queue["sessions"]], [s["id"]])
            planned.assert_not_called()

            opened = pool.submit(client.get, f"{endpoint}/{s['id']}")
            self.assertTrue(planning.wait(20))
            # A choice, the list and another save all finish while the rebuild runs.
            serial = statement["rows"][1]["serial"]
            client.app.state.statements.decide(s["id"], serial, dict(action="pending"))
            self.assertTrue(
                client.get(endpoint).json()["sessions"][0]["checklist_stale"]
            )
            save()
            self.assertFalse(opened.done())
            release.set()
            fresh = opened.result(20).json()
            self.assertEqual(fresh["fingerprint"], fingerprint(self.ledger))
            self.assertEqual(
                [i["decision"]["action"] for i in fresh["plan"]["items"]],
                ["match", "pending"],
            )
            (listed,) = client.get(endpoint).json()["sessions"]
            self.assertEqual(listed, fresh)

    def test_a_stale_refusal_says_what_works(self):
        sessions, s, documents, year, entry, _ = self.pending_after_choices()
        sessions.queue_apply(s["id"])
        self.change_ledger(documents, year, entry)
        sessions.work(threading.Event())
        failed = sessions.get(s["id"])
        self.assertEqual(failed["failure_reason"], "stale_checklist")
        self.assertIn("Open this statement again", failed["error"])
        # A checklist that cannot be rebuilt from its rows needs the file again.
        with patch("statements.plan", side_effect=ValueError("Needs a new reading")):
            kept = sessions.replan_pending(failed)
        self.assertEqual(kept["failure_reason"], "stale_checklist")
        with self.assertRaisesRegex(ValueError, "Upload this statement again"):
            sessions.queue_apply(s["id"])
        kept.update(state="review", failure_reason=None)
        kept.pop("replan_kept")
        kept["plan"]["match_rule_version"] = 0
        sessions.put(kept)
        with self.assertRaisesRegex(ValueError, "Open the statement"):
            sessions.queue_apply(s["id"])
        with patch("statements.plan", side_effect=ValueError("Needs a new reading")):
            sessions.replan_pending(kept)
        with self.assertRaisesRegex(ValueError, "Upload this statement again"):
            sessions.queue_apply(s["id"])

    def test_opening_rebuilds_a_checklist_refused_without_a_checklist_change(self):
        """An audit or price change can refuse a save and leave the checklist's pin as it is."""
        sessions, s, *_ = self.pending_after_choices()
        saved = sessions.get(s["id"])
        saved.update(state="failed", failure_reason="stale_checklist", error="Changed")
        sessions.put(saved)
        with self.client(worker=False) as client:
            opened = client.get("/api/statements/" + s["id"]).json()
            self.assertEqual((opened["state"], opened["error"]), ("review", None))
            queued = client.post(
                f"/api/statements/{s['id']}/apply",
                json={"checklist_revision": opened["checklist_revision"]},
            )
            self.assertEqual(queued.status_code, 202, queued.text)

    def test_pending_checklist_replans_against_a_changed_ledger_keeping_choices_that_still_fit(
        self,
    ):
        sessions, s, documents, year, entry, statement = self.pending_after_choices()
        row, credit = statement["rows"]
        documents[year] = [e for e in documents[year] if e["id"] != "c" * 16]
        dump(year, documents[year])
        self.checkpoint("Change the fictional ledger under the checklist")
        with self.client(worker=False) as client:
            updated = client.get("/api/statements/" + s["id"]).json()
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
        sessions, s, documents, year, entry, statement = self.pending_after_choices()
        saved = sessions.get(s["id"])
        saved.update(
            state="failed",
            failure_reason="stale_checklist",
            error="The ledger changed. Open this statement again to rebuild its checklist.",
        )
        sessions.put(saved)
        self.change_ledger(documents, year, entry)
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
        sessions, s, documents, year, entry, statement = self.pending_after_choices()
        endpoint = f"/api/statements/{s['id']}"
        revision = sessions.get(s["id"]).get("checklist_revision")
        documents[year] = [e for e in documents[year] if e["id"] != "c" * 16]
        dump(year, documents[year])
        self.checkpoint("Change the fictional ledger under the checklist")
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
        sessions, s, documents, year, entry, statement = self.pending_after_choices()
        before = sessions.get(s["id"])
        documents[year] = [e for e in documents[year] if e["id"] != "c" * 16]
        dump(year, documents[year])
        self.checkpoint("Change the fictional ledger under the checklist")
        with (
            patch(
                "statements.plan",
                side_effect=ValueError("Only a fresh reading can plan this"),
            ) as planned,
            self.client(worker=False) as client,
        ):
            for _ in range(2):
                opened = client.get("/api/statements/" + s["id"])
                self.assertEqual(opened.status_code, 200)
            self.assertEqual(planned.call_count, 1)
        kept = sessions.get(s["id"])
        self.assertEqual(
            (kept["plan"], kept["fingerprint"], kept["state"]),
            (before["plan"], before["fingerprint"], "review"),
        )
        self.assertNotIn("replanned", kept)

    def test_replan_finds_the_statement_already_filed(self):
        sessions, s, *_ = self.pending_after_choices()
        other = sessions.create(
            (sessions.folder(s["id"]) / "read.pdf").read_bytes(), "same.pdf"
        )
        saved = sessions.get(s["id"])
        other.update(
            {k: saved[k] for k in ("statement", "plan", "fingerprint", "opening")},
            state="review",
            decisions=saved["decisions"],
            extraction="parser",
            runs=[],
        )
        sessions.put(other)
        sessions.queue_apply(other["id"])
        sessions.work(threading.Event())
        applied = sessions.get(other["id"])
        self.assertEqual(applied["state"], "applied", applied.get("error"))
        with (
            patch.object(Statements, "remove_files") as removed,
            self.client(worker=False) as client,
        ):
            queue = client.get("/api/statements?view=queue-v1")
            self.assertEqual(queue.json(), {"sessions": []})
            updated = client.get("/api/statements/" + s["id"]).json()
        self.assertEqual(updated["state"], "already_filed")
        removed.assert_called_once()

    def test_foreign_only_matches_require_selecting_and_confirming_a_conversion(self):
        from statement_commands import matched_id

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

    def test_two_cards_without_identifiers_stop_before_any_agent(self):
        declarations = self.load()[self.ledger / "data/accounts.json"]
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
        declarations = self.load()[self.ledger / "data/accounts.json"]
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
        self.setup_card()
        sessions = Statements(self.settings)
        s = sessions.create(statement_pdf(), "synthetic-statement.pdf")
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
                match_rule_version=MATCH_RULE_VERSION,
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
            for e in entries(self.load())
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
        self.assertTrue(self.ledger_clean())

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
        declarations = self.load()[self.ledger / "data/accounts.json"]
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
        session = sessions.create(statement_pdf(), "Example.pdf")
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
        return identity

    def test_a_failure_after_the_save_keeps_the_statement_applied(self):
        self.setup_card()
        sessions = Statements(self.settings)
        identity = self.queue_card(sessions)
        with patch.object(sessions, "file_others", side_effect=OSError("Disk error")):
            sessions.work(threading.Event())
        saved = sessions.get(identity)
        self.assertEqual(saved["state"], "applied", saved.get("error"))
        self.assertTrue(saved["result"]["commit_id"])
        self.assertIsNone(saved["error"])

    def apply_pending_card(self, documents, year, text, *, choices=None):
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
        if choices:
            with self.assertRaisesRegex(ValueError, "Decide every row"):
                sessions.queue_apply(identity)
            for serial, entry_id in choices.items():
                sessions.decide(
                    identity, serial, dict(action="match", entry_id=entry_id)
                )
        sessions.queue_apply(identity)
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
        self.assertEqual(records(self.view)[-1]["confirmed_entry_ids"], [matched["id"]])
        self.assertIn(
            f"Confirmed: {matched['id']}",
            self.last_change(),
        )
        by_id = {e["id"]: e for e in entries(self.load())}
        self.assertEqual(by_id[matched["id"]]["status"], "confirmed")
        self.assertEqual(by_id[receipt["id"]]["status"], "pending")
        self.assertEqual(by_id[unmatched["id"]], unmatched)

    def test_old_checklist_cannot_be_queued_or_filed_after_upgrade(self):
        self.setup_card()
        sessions = Statements(self.settings)
        identity = self.queue_card(sessions)
        queued = sessions.get(identity)
        queued["plan"]["match_rule_version"] = MATCH_RULE_VERSION - 1
        sessions.put(queued)
        before = self.head()
        sessions.recover_work()
        sessions.work(threading.Event())
        failed = sessions.get(identity)
        self.assertEqual(self.head(), before)
        self.assertEqual(failed["failure_reason"], "stale_checklist")
        failed.update(state="review", failure_reason=None)
        sessions.put(failed)
        with self.assertRaisesRegex(ValueError, "Matching rules changed"):
            sessions.queue_apply(identity)
        fresh = sessions.replan_pending(failed)
        self.assertEqual(fresh["plan"]["match_rule_version"], MATCH_RULE_VERSION)
        self.assertTrue(all(i["decision"] for i in fresh["plan"]["items"]))

    def test_card_apply_requires_explicit_matches_for_ties_and_foreign_conflicts(self):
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
        choices = {
            "EX-001": second["id"],
            "EX-003": first["id"],
            "EX-004": foreign["id"],
        }
        result, items = self.apply_pending_card(documents, year, text, choices=choices)
        for serial, identity in choices.items():
            self.assertTrue(items[serial]["needs_user"])
            self.assertIsNone(items[serial]["entry_id"])
            self.assertIsNone(items[serial]["decision"])
            self.assertIn(identity, [c["entryId"] for c in items[serial]["candidates"]])
        self.assertTrue(items["EX-001"]["tiebreak"])
        kept = {e["id"]: e for e in result["pending_matches"]}
        self.assertEqual(set(kept), {foreign["id"]})
        self.assertEqual(
            kept[foreign["id"]]["reason"], "The foreign amount differs from the entry."
        )
        actual = {e["id"]: e for e in entries(self.load())}
        self.assertEqual(actual[foreign["id"]]["status"], "pending")
        self.assertEqual(
            set(records(self.view)[-1]["confirmed_entry_ids"]),
            {first["id"], second["id"]},
        )
        for serial, identity in choices.items():
            self.assertEqual(actual[identity]["statement"]["serial"], serial)

    def test_format3_card_apply_publishes_and_replays_by_session_and_generation(self):
        self.setup_card()
        with self.client(worker=False) as client:
            sessions = client.app.state.statements
            identity = self.queue_card(sessions)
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
                saved["plan"]["match_rule_version"] = (
                    4  # Receipt replay survives a rule upgrade.
                )
                sessions.put(saved, force=True)
                request.reset_mock()
                sessions.work(threading.Event())
                replayed = sessions.get(identity)
                self.assertEqual(replayed["state"], "applied", replayed.get("error"))
                self.assertEqual(replayed["result"]["commit_id"], revision)
                self.assertEqual(self.head(), revision)
                self.assertEqual(records(self.view), audit)
                request.assert_called_once_with(revision)

    def test_format3_startup_finishes_apply_and_files_other_attempts_from_the_receipt(
        self,
    ):
        class Stop(BaseException):
            """A stop after the receipt: work() handles only Exception."""

        self.setup_card()
        original = StatementTransaction.apply_statement

        def stop_after_commit(transaction):
            original(transaction)
            raise Stop

        with self.client(worker=False) as client:
            sessions = client.app.state.statements
            other = sessions.create(statement_pdf(), "Again.pdf")
            sessions.read(other)
            identity = self.queue_card(sessions)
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

    def test_card_apply_checks_confirmed_balances_after_all_rows(self):
        from store import dump

        self.setup_card()
        year = self.ledger / "data/expenses/2026.json"
        rows = self.load()[year]
        rows.append(
            store_entry(
                "c" * 16,
                "2026-01-20",
                "Card balance confirmed",
                [
                    posting(
                        CARD, "0.00", **{"assert": dict(amount="0.00", commodity="INR")}
                    )
                ],
            )
        )
        dump(year, rows)
        self.checkpoint("Fictional confirmed card balance")
        with self.client(worker=False) as client:
            sessions = client.app.state.statements
            for credit, due in (("60.00", "60.00"), ("120.00", "0.00")):
                with self.subTest(credit=credit):
                    before = self.head()
                    text = (
                        TEXT.replace("2.00 | USD", " | ")
                        .replace("30.00", credit)
                        .replace("Total due: 90.00", f"Total due: {due}")
                        .replace("Minimum due: 9.00", "Minimum due: 0.00")
                        .replace("Payment received", "Fable Shop refund")
                    )
                    session = sessions.create(statement_pdf(text), "Example.pdf")
                    identity = session["id"]
                    sessions.read(session)
                    for serial in ("EX-001", "EX-002"):
                        sessions.decide(
                            identity,
                            serial,
                            dict(action="account", account="Expenses:Food"),
                        )
                    sessions.queue_apply(identity)
                    sessions.work(threading.Event())
                    saved = sessions.get(identity)
                    if credit == "60.00":
                        self.assertEqual(saved["state"], "failed")
                        self.assertIn(
                            "Not saved: a confirmed balance would change",
                            saved["error"],
                        )
                        self.assertEqual(self.head(), before)
                    else:
                        self.assertEqual(saved["state"], "applied", saved.get("error"))
                        self.assertEqual(saved["result"]["added"], 2)
                        self.assertTrue(self.ledger_clean())

    def test_native_statement_failure_preserves_the_checklist_for_apply_again(self):
        self.setup_card()
        with self.client(worker=False) as client:
            sessions = client.app.state.statements
            identity = self.queue_card(sessions)
            before = self.bytes()
            planner = "agentexpense_core.plan_write"
            for diagnostic, failure in (
                (
                    "RuntimeError",
                    patch(
                        planner, side_effect=RuntimeError("Fictional private clinic")
                    ),
                ),
                (
                    "missing_facts",
                    patch(
                        planner,
                        return_value=(
                            None,
                            dict(
                                code="missing_facts",
                                message="Fictional private clinic",
                                details=None,
                            ),
                        ),
                    ),
                ),
            ):
                with self.subTest(diagnostic=diagnostic):
                    with self.assertLogs("write_commands", "WARNING") as log, failure:
                        sessions.work(threading.Event())
                        failed = sessions.get(identity)
                        self.assertEqual(failed["state"], "failed")
                        self.assertEqual(
                            failed["error"], "This was not saved. You can try again."
                        )
                        self.assertFalse(failed["apply_started"])
                    self.assertIn(
                        f"Rust statements planning failed ({diagnostic})", log.output[0]
                    )
                    self.assertNotIn("Fictional private clinic", "\n".join(log.output))
                    self.assertNotIn("Traceback", "\n".join(log.output))
                    self.assertEqual(self.bytes(), before)
                sessions.queue_apply(identity)
            sessions.work(threading.Event())
            saved = sessions.get(identity)
            self.assertEqual(saved["state"], "applied", saved.get("error"))
            self.assertEqual(len(records(self.view)), 1)

    def test_format3_apply_refusals_change_nothing_and_busy_evidence_waits(self):
        from ledger_writer import StoreBusy

        self.setup_card()
        with self.client(worker=False) as client:
            sessions = client.app.state.statements
            stale = self.queue_card(sessions)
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
            identity = self.queue_card(sessions)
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

    def test_unlock_reads_and_decrypts_off_the_event_loop(self):
        import asyncio

        with self.client(worker=False) as client:
            sessions = client.app.state.worker.statements
            s = sessions.create(statement_pdf(password="fictional-secret"), "Card.pdf")
            get, unlock = sessions.get, sessions.unlock

            def off_loop(method, *args, **kwargs):
                with self.assertRaisesRegex(RuntimeError, "no running event loop"):
                    asyncio.get_running_loop()
                return method(*args, **kwargs)

            with (
                patch.object(
                    sessions,
                    "get",
                    side_effect=lambda *a, **kw: off_loop(get, *a, **kw),
                ),
                patch.object(
                    sessions, "unlock", side_effect=lambda *a: off_loop(unlock, *a)
                ),
            ):
                response = client.post(
                    f"/api/statements/{s['id']}/unlock",
                    json=dict(password="fictional-secret"),
                )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["state"], "reading")

    def test_unlock_reports_storage_failure_and_allows_retry(self):
        from errno import ENOSPC
        from pypdf.errors import PdfReadError

        password = "fictional-secret"
        with self.client(worker=False) as client:
            sessions = client.app.state.worker.statements
            s = sessions.create(statement_pdf(password=password), "Card.pdf")
            path = f"/api/statements/{s['id']}/unlock"
            wrong = client.post(path, json=dict(password="incorrect"))
            self.assertEqual(wrong.status_code, 422)
            self.assertIn("didn’t open", wrong.json()["detail"])
            for target in (
                "statements.write_unlocked_pdf",
                "statements.Statements.put",
            ):
                with (
                    self.subTest(target=target),
                    patch(target, side_effect=OSError(ENOSPC, password)),
                ):
                    response = client.post(path, json=dict(password=password))
                    self.assertEqual(response.status_code, 507, response.text)
                    self.assertIn("storage", response.json()["detail"])
                    self.assertNotIn(password, response.text)
                    self.assertEqual(sessions.get(s["id"])["state"], "locked")
            with patch(
                "statements.write_unlocked_pdf",
                side_effect=PdfReadError(f"Invalid object, {password}"),
            ):
                response = client.post(path, json=dict(password=password))
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn("damaged", response.json()["detail"])
                self.assertNotIn(password, response.text)
                self.assertEqual(sessions.get(s["id"])["state"], "locked")
            response = client.post(path, json=dict(password=password))
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["state"], "reading")

    @persona_sensitive
    def test_filed_statement_without_stored_rows_returns_a_clear_404(self):
        from dataclasses import replace
        import shutil
        from support import APPLICATION

        self.ledger = self.base / "asha"
        shutil.copytree(
            APPLICATION / "fixtures/ledgers/asha",
            self.ledger,
            ignore=shutil.ignore_patterns("*-reconciliation.json"),
        )
        self._settings = replace(self._settings, ledger=self.ledger)
        with self.client(worker=False) as client:
            response = client.get(
                "/api/statements/filed/2026-10-28",
                params=dict(account="Liabilities:Credit Cards:Mosaic Card"),
            )
            self.assertEqual(response.status_code, 404, response.text)
            self.assertEqual(
                response.json()["detail"], "This filed statement has no stored rows."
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
        docs = self.load()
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
                self.view, "2026-01-28", CARD, {"label": "Test Card"}
            ).exists()
        )
        self.assertEqual(records(self.view)[0]["kind"], "statement")
        self.assertIn(
            "Reconcile Test Card statement",
            self.last_change(),
        )
        self.assertNotIn("invented-test-password", json.dumps(s))
        self.assertTrue(self.ledger_clean())
