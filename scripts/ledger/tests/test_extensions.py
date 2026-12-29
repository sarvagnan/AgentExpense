"""Ledger extensions in fictional ledgers: listing, the journal, verify and make extension-update."""

from contextlib import redirect_stdout
import io
import json

from sqlite_case import SqliteCase
from test_ledger import Fixture, entry, write
from store import dump, load, read_json, validate, is_expense_year
from generate_ledger import render
from extension_update import plan, update

WORK = {
    "name": "work",
    "description": "Expenses for client work.",
    "fields": {
        "client": {
            "type": "text",
            "filled-by": "agent",
            "description": "The client.",
            "journal-tag": "work-client",
        },
        "billable": {
            "type": "yes-no",
            "filled-by": "person",
            "description": "Billed to the client.",
            "journal-tag": "work-billable",
        },
    },
}


class ExtensionTests(Fixture):
    def define(self, definition=WORK, **listed):
        (self.root / "extensions").mkdir(exist_ok=True)
        (self.root / "extensions" / f"{definition['name']}.json").write_text(
            json.dumps(definition)
        )
        if listed:
            dump(
                self.root / "ledger.json",
                {**read_json(self.root / "ledger.json"), "extensions": listed},
            )

    def rows(self):
        return read_json(self.year)

    def plan_and_write(self):
        """The update's entry changes, written to the readable files."""
        documents, summary, message = plan(self.root, "work")
        validate(documents, self.root)
        for path, document in documents.items():
            if is_expense_year(path) or path.name == "trash.json":
                dump(path, document)
        return {**summary, "message": message}

    def test_listing_an_extension_needs_its_groups_until_update_adds_them(self):
        self.define(work={"ask": True})
        with self.assertRaisesRegex(
            ValueError,
            r"1 entries have extension groups that differ from ledger.json; run make extension-update NAME=work",
        ):
            load(self.root)
        result = self.plan_and_write()
        self.assertEqual((result["changed"], result["listed"]), (1, True))
        self.assertEqual(self.rows()[0]["extensions"], {"work": None})
        load(self.root)
        self.assertEqual(self.plan_and_write()["changed"], 0)

    def test_values_print_under_their_tags_in_listing_then_field_order(self):
        self.define(work={"ask": True}, fuel={"ask": False})
        dump(
            self.year,
            [
                entry(
                    extensions={
                        "work": {"client": "Fable Studio", "billable": False},
                        "fuel": {"litres": "8.00", "trip-km": None},
                    },
                    **{
                        "original-amount": {"amount": "1.00", "commodity": "USD"},
                        "reimbursement": {"group": "shared", "label": None},
                    },
                )
            ],
        )
        journal = render(load(self.root), self.root)
        block = journal[journal.index("; id: 0000000000000001") :]
        lines = [line.strip() for line in block.splitlines()[:6]]
        self.assertEqual(
            lines,
            [
                "; id: 0000000000000001",
                "; original amount: 1.00 USD",
                "; work-client: Fable Studio",
                "; work-billable: no",
                "; fuel-filled-litres: 8.00",
                "; reimbursement-group: shared",
            ],
        )

    def test_an_added_field_is_null_and_a_removed_field_with_values_is_refused(self):
        self.define(work={"ask": True})
        self.plan_and_write()
        dump(
            self.year,
            [
                entry(
                    extensions={"work": {"client": "Fable Studio", "billable": None}}
                ),
                entry(identity="0000000000000002", extensions={"work": None}),
            ],
        )
        grown = {
            **WORK,
            "fields": {
                **WORK["fields"],
                "hours": {
                    "type": "decimal",
                    "filled-by": "agent",
                    "description": "Hours.",
                    "journal-tag": "work-hours",
                },
            },
        }
        self.define(grown)
        with self.assertRaises(ValueError):
            load(self.root)
        result = self.plan_and_write()
        self.assertEqual((result["changed"], sorted(result["added"])), (1, ["hours"]))
        self.assertEqual(
            self.rows()[0]["extensions"]["work"],
            {"client": "Fable Studio", "billable": None, "hours": None},
        )
        load(self.root)
        renamed = {
            **WORK,
            "fields": {
                "customer": WORK["fields"]["client"],
                "billable": WORK["fields"]["billable"],
            },
        }
        self.define(renamed)
        before = self.year.read_bytes()
        with self.assertRaisesRegex(
            ValueError, r"Not changed: 1 entries hold values in client"
        ):
            self.plan_and_write()
        self.assertEqual(self.year.read_bytes(), before)
        self.define(grown)
        dump(
            self.year,
            [
                entry(
                    extensions={
                        "work": {"client": None, "billable": True, "hours": None}
                    }
                ),
                entry(identity="0000000000000002", extensions={"work": None}),
            ],
        )
        self.define(renamed)
        result = self.plan_and_write()
        self.assertEqual(sorted(result["removed"]), ["client", "hours"])
        self.assertEqual(
            self.rows()[0]["extensions"]["work"], {"customer": None, "billable": True}
        )
        self.assertIn("Fields removed: client, hours", result["message"])

    def test_removing_a_listed_extension_with_values_fails_verify_with_a_count(self):
        self.define(work={"ask": True})
        self.plan_and_write()
        dump(
            self.year,
            [
                entry(
                    extensions={"work": {"client": "Fable Studio", "billable": None}}
                ),
                entry(identity="0000000000000002", extensions={"work": None}),
            ],
        )
        dump(
            self.root / "ledger.json",
            {**read_json(self.root / "ledger.json"), "extensions": {}},
        )
        with self.assertRaisesRegex(
            ValueError, r'1 entries hold values of the extension "work"'
        ):
            load(self.root)
        with self.assertRaisesRegex(
            ValueError, r"1 entries hold values in \(the extension\)"
        ):
            self.plan_and_write()
        write(
            self.year,
            [
                entry(extensions={"work": None}),
                entry(identity="0000000000000002", extensions={"work": None}),
            ],
        )
        result = self.plan_and_write()
        self.assertEqual((result["changed"], result["listed"]), (2, False))
        self.assertEqual([row["extensions"] for row in self.rows()], [{}, {}])
        load(self.root)

    def test_ask_false_keeps_values_valid_and_out_of_the_answer(self):
        from store import ledger_models

        self.define(work={"ask": False})
        self.plan_and_write()
        dump(
            self.year,
            [entry(extensions={"work": {"client": "Fable Studio", "billable": True}})],
        )
        load(self.root)
        models = ledger_models(self.root)
        self.assertNotIn(
            "extensions",
            models.answer.model_json_schema()["$defs"]["AnswerEntry"]["properties"],
        )
        self.assertIn(
            "work",
            models.form.model_json_schema()["$defs"]["FormExtensions"]["properties"],
        )


class SqliteExtensionTests(SqliteCase):
    """`make extension-update` saves the open hand edit (more: test_format3_hand.py)."""

    def list_work(self, *, ask):
        tree = self.hand_edit()
        (tree / "extensions").mkdir(exist_ok=True)
        (tree / "extensions/work.json").write_text(json.dumps(WORK))
        manifest = read_json(tree / "ledger.json")
        dump(tree / "ledger.json", manifest | {"extensions": {"work": {"ask": ask}}})

    def update(self, *, actor="user"):
        with redirect_stdout(io.StringIO()):
            return update(self.root, "work", actor=actor)

    def test_the_message_says_what_the_update_changed(self):
        self.build()
        self.list_work(ask=True)
        result = self.update(actor="agent")
        self.assertTrue(result["listed"])
        self.assertEqual(result["changed"], 1)
        self.assertEqual(
            self.messages()[-1],
            "Update extension work via make extension-update\n\n"
            "Listed: yes\n"
            "Fields added: none\n"
            "Fields removed: none\n"
            "Entries changed: 1\n"
            "Added-by: agent (extension update)",
        )

    def test_a_listing_is_saved_when_no_entry_changes(self):
        dump(self.year, [])
        self.build()
        for ask in (True, False):
            with self.subTest(ask=ask):
                self.list_work(ask=ask)
                result = self.update()
                self.assertEqual(
                    (result["changed"], result["commit"]), (0, self.revision())
                )
                self.assertIn("Entries changed: 0", self.messages()[-1])
                self.assertEqual(
                    self.saved("ledger.json")["extensions"], {"work": {"ask": ask}}
                )
        self.assertEqual(self.saved("extensions/work.json"), WORK)
        saved = self.revision()
        self.hand_edit()
        self.assertIsNone(self.update()["commit"])
        self.assertEqual(self.revision(), saved)
