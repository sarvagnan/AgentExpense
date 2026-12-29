"""What a hand edit of a SQLite ledger records about entries, rules and prices.

Evidence, refusals and interrupted commits: review-dashboard/server/tests/test_format3_hand.py."""

from sqlite_case import SqliteCase
from store import dump
from test_ledger import entry, rule


class HandChangeTests(SqliteCase):
    def test_added_changed_and_removed_entries_and_rules_are_audited(self):
        removed = entry(identity="0000000000000002", description="Remove me")
        removed_rule = rule(identity="0000000000000012")
        dump(self.year, [entry(), removed])
        dump(
            self.root / "data/forecast.json",
            [rule(identity="0000000000000011"), removed_rule],
        )
        self.build()
        tree = self.hand_edit()
        added = entry(identity="0000000000000003")
        added_rule = rule(identity="0000000000000013")
        dump(
            tree / "data/expenses/2026.json",
            [entry(description="Edited purchase", notes=["Reason"]), added],
        )
        dump(
            tree / "data/forecast.json",
            [
                rule(identity="0000000000000011", description="Edited rule"),
                added_rule,
            ],
        )
        message = "Explain the complete change\n\nEvidence: receipts"
        self.commit(message, "agent")
        self.assertEqual(self.messages()[-1], message)
        (line,) = self.audit()
        self.assertEqual(
            (line["kind"], line["actor"], line["message"]), ("change", "agent", message)
        )
        self.assertEqual(
            line["entries"],
            [
                dict(
                    id="0000000000000001",
                    action="changed",
                    changed_fields={
                        "description": dict(before="Purchase", after="Edited purchase"),
                        "notes": dict(before=[], after=["Reason"]),
                    },
                ),
                dict(id="0000000000000002", action="removed", entry=removed),
                dict(id="0000000000000003", action="added", entry=added),
            ],
        )
        self.assertEqual(
            line["rules"],
            [
                dict(
                    id="0000000000000011",
                    action="edited",
                    changed_fields={
                        "description": dict(before="Purchase", after="Edited rule")
                    },
                ),
                dict(id="0000000000000012", action="removed", entry=removed_rule),
                dict(id="0000000000000013", action="made", entry=added_rule),
            ],
        )
        self.assertEqual(
            line["paths"],
            [
                dict(path="data/expenses/2026.json", status="modified"),
                dict(path="data/forecast.json", status="modified"),
            ],
        )

    def test_a_fuel_log_edit_does_not_audit_unrelated_entries_or_rules(self):
        dump(self.root / "data/forecast.json", [rule(identity="0000000000000011")])
        self.build()
        fuel = self.hand_edit() / "data/fuel-log.json"
        fuel.write_text('{"entries": []}\n')
        self.commit("Record the fuel log", "user")
        (line,) = self.audit()
        self.assertEqual(line["entries"], [])
        self.assertEqual(line["rules"], [])
        self.assertEqual(
            line["paths"], [dict(path="data/fuel-log.json", status="added")]
        )

    def test_an_unknown_actor_is_refused(self):
        self.build()
        before = self.revision()
        dump(
            self.hand_edit() / "data/expenses/2026.json",
            [entry(description="Changed")],
        )
        with self.assertRaisesRegex(ValueError, "by=user or by=agent"):
            self.commit("Invalid", "somebody")
        self.assertEqual(self.revision(), before)

    def test_a_price_only_change_needs_no_actor_and_adds_no_audit_line(self):
        self.build()
        path = self.hand_edit() / "data/prices/mutual-funds.prices"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("; Offline prices\n")
        self.commit("Note the price source")
        self.assertEqual(self.messages()[-1], "Note the price source")
        self.assertEqual(self.audit(), [])
