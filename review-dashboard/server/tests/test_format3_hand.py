"""Hand changes: make hand-edit and make commit (scripts/ledger/hand_commit.py)."""

from contextlib import redirect_stdout
from importlib.util import find_spec
import io
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from support import Fixture, entry, posting
from format3_store import pinned_export
from store import dump, read_json
import extension_update
import hand_commit

needs_core = unittest.skipUnless(
    find_spec("agentexpense_core"), "optional core wheel unavailable"
)
LUNCH = "Bills/2026-10-05/fictional-lunch.md"
TEA = "Bills/2025-12-30/fictional-tea.md"


def lunch(**fields):
    return entry(
        "0000000000000001",
        "2026-10-05",
        "Fictional lunch",
        [posting("Expenses:Food", "120.00"), posting("Assets:Cash", "-120.00")],
        **({"evidence": [LUNCH]} | fields),
    )


def comparable(row):
    """A change line without its identity: id, time and the format's own revision fields."""
    drop = ("id", "time", "change_id", "commit", "incarnation", "change_number")
    return {key: value for key, value in row.items() if key not in drop}


@needs_core
class Format3HandTests(Fixture):
    def setUp(self):
        super().setUp()
        (self.ledger / LUNCH).parent.mkdir(parents=True)
        (self.ledger / LUNCH).write_text("Fictional lunch receipt\n")
        (self.ledger / TEA).parent.mkdir(parents=True)
        (self.ledger / TEA).write_text("Older fictional tea note\n")
        dump(self.ledger / "data/expenses/2026.json", [lunch()])
        dump(
            self.ledger / "data/expenses/2025.json",
            [
                entry(
                    "0000000000000002",
                    "2025-12-30",
                    "Fictional tea",
                    [
                        posting("Expenses:Food", "30.00"),
                        posting("Assets:Cash", "-30.00"),
                    ],
                    evidence=[TEA],
                )
            ],
        )
        self.checkpoint("Fictional entries with evidence")

    def run_hand(self, action, *args, message=None, actor=None):
        environment = {}
        if message is not None:
            environment["EXPENSES_COMMIT_MESSAGE"] = message
        if actor is not None:
            environment["EXPENSES_COMMIT_ACTOR"] = actor
        output = io.StringIO()
        with patch.dict(os.environ, environment), redirect_stdout(output):
            hand_commit.main([action, *args, "--root", str(self.ledger)])
        return output.getvalue()

    def open(self):
        self.run_hand("edit")
        return hand_commit.find(self.ledger)

    def export(self):
        from format3_store import pinned_export

        with pinned_export(self.ledger) as export:
            return {
                "2026": read_json(export / "data/expenses/2026.json"),
                "2025": read_json(export / "data/expenses/2025.json"),
                "audit": [
                    json.loads(line)
                    for path in sorted((export / "data/additions").glob("*.jsonl"))
                    for line in path.read_text().splitlines()
                ],
                "changes": json.loads((export / "ledger-format3.json").read_bytes())[
                    "tables"
                ]["changes"],
                "bills": sorted(
                    p.relative_to(export).as_posix()
                    for p in (export / "Bills").rglob("*")
                    if p.is_file()
                ),
            }

    def revision(self):
        from format3_store import revision

        return revision(self.ledger)

    def edit(self, tree, year, change):
        path = tree / f"data/expenses/{year}.json"
        entries = read_json(path)
        change(entries[0])
        dump(path, entries)

    def describe(self, text):
        return lambda item: item.update(description=text)

    def test_native_review_reads_the_granted_change_after_later_edits(self):
        from review_lookup import ReviewLookup, issue_grant, recorded_revision

        self.activate_format3()
        before = self.revision()
        self.edit(self.open(), "2026", self.describe("First correction"))
        self.run_hand("commit", message="Correct the lunch", actor="user")
        saved = self.revision()
        line = self.export()["audit"][-1]
        self.edit(self.open(), "2026", self.describe("Later correction"))
        self.run_hand("commit", message="Correct lunch again", actor="user")
        grant = issue_grant(self.ledger, self.base, self.revision(), [line["id"]])
        review = ReviewLookup(self.ledger, grant)
        self.assertEqual(review.revision("outside")["status"], "outside_grant")
        self.assertEqual(review.revision(line["id"], 1)["status"], "invalid_parent")
        self.assertIsNone(recorded_revision(self.ledger, before, line))
        self.assertIsNone(recorded_revision(self.ledger, saved, dict(line, id="wrong")))
        page = review.revision(line["id"])
        self.assertEqual(page["status"], "available")
        data = json.loads(page["data"])
        self.assertEqual((data["commit"], data["parents"]), (saved, [before]))
        [diff] = json.loads(data["diff"])
        self.assertEqual(diff["before"]["value"]["description"], "Fictional lunch")
        self.assertEqual(diff["after"]["value"]["description"], "First correction")

    def test_file_export_links_exact_labels_across_years_and_opens_for_review(self):
        import openpyxl
        from review_lookup import ReviewLookup, issue_grant

        name = "Imported rows.xlsx"
        for year in ("2025", "2026"):
            self.edit(self.ledger, year, lambda row: row["evidence"].append(name))
        self.checkpoint("Cite an older export by name")
        self.activate_format3()
        book = openpyxl.Workbook()
        book.active.append(["Fictional lunch", "Tea"])
        book.save(self.ledger / name)
        before = self.export()
        self.run_hand("edit", "--file-export", name, "--all-citations")
        self.assertEqual(self.export(), before)
        with self.assertRaisesRegex(ValueError, "open hand edit"):
            self.run_hand("edit", "--file-export", name, "--all-citations")
        self.run_hand("commit", message="File older export", actor="user")
        after = self.export()
        [path] = set(after["bills"]) - set(before["bills"])
        self.assertEqual(
            (self.ledger / path).read_bytes(), (self.ledger / name).read_bytes()
        )
        for year in ("2025", "2026"):
            expected = before[year][0]
            expected["evidence"][-1] = path
            self.assertEqual(after[year], [expected])
        grant = issue_grant(
            self.ledger, self.base, self.revision(), [after["audit"][-1]["id"]]
        )
        [handle] = [h for h, s in grant.evidence.items() if s["path"] == path]
        result = ReviewLookup(self.ledger, grant).evidence(handle)
        self.assertIn("Fictional lunch", json.loads(result["data"])["text"])
        with self.assertRaisesRegex(ValueError, "No entries cite"):
            self.run_hand("edit", "--file-export", name, "--all-citations")
        self.assertIsNone(hand_commit.find(self.ledger))

    def test_scope_export_to_one_pending_decision(self):
        import review
        from secrets import token_hex

        name = "History.csv"
        for year in ("2025", "2026"):
            self.edit(
                self.ledger,
                year,
                lambda row: row.update(
                    status="pending", evidence=[*row["evidence"], name]
                ),
            )
        self.checkpoint("Cite shared export")
        self.activate_format3()
        (self.ledger / name).write_text("Date,Debit\n")
        key = lunch()["id"]
        with pinned_export(self.ledger) as tree:
            snapshot = review.snapshot(tree)
        review.apply(
            self.settings,
            dict(
                action="keep-pending",
                request_id=token_hex(16),
                entry_id=key,
                entry_ids=[key],
                versions={key: snapshot["entries"][key]["version"]},
            ),
        )
        before = self.export()
        number = str(before["audit"][-1]["change_number"])
        output = self.run_hand("edit", "--file-export", name)
        self.assertIn("2 entries cite", output)
        self.assertIn(f"--review-change {number}", output)
        self.assertIsNone(hand_commit.find(self.ledger))
        with self.assertRaisesRegex(ValueError, "no matching pending"):
            self.run_hand("edit", "--file-export", name, "--review-change", "0")
        self.run_hand("edit", "--file-export", name, "--review-change", number)
        self.run_hand("commit", message="File selected export", actor="user")
        after = self.export()
        self.assertEqual(after["2025"], before["2025"])
        self.assertEqual(after["2026"][0]["status"], "pending")
        self.assertNotIn(name, after["2026"][0]["evidence"])
        with pinned_export(self.ledger) as tree:
            self.assertNotIn(key, [i["id"] for i in review.snapshot(tree)["items"]])
        self.edit(self.open(), "2026", self.describe("New details"))
        self.run_hand("commit", message="Change the description", actor="user")
        with pinned_export(self.ledger) as tree:
            self.assertIn(key, [i["id"] for i in review.snapshot(tree)["items"]])

    def test_export_refuses_paths_links_and_uncited_files(self):
        self.edit(self.ledger, "2026", lambda row: row["evidence"].append("link.csv"))
        self.checkpoint("Cite older export")
        self.activate_format3()
        (self.ledger / "link.csv").symlink_to(self.ledger / LUNCH)
        old = self.revision()
        for name in (
            "../link.csv",
            "/tmp/export.csv",
            "link.csv",
            "ledger.json",
            "unknown.csv",
        ):
            with self.assertRaises((ValueError, OSError)):
                self.run_hand("edit", "--file-export", name, "--all-citations")
            self.assertIsNone(hand_commit.find(self.ledger))
        self.assertEqual(self.revision(), old)

    def test_open_copies_evidence_and_a_second_open_names_the_folder(self):
        self.activate_format3()
        tree = self.open()
        self.assertEqual(tree.parent, self.ledger / "drafts/hand")
        base = read_json(tree / "base.json")
        self.assertEqual(base["revision"], self.revision())
        self.assertIn(LUNCH, base["files"])
        self.assertFalse((tree / LUNCH).samefile(self.ledger / LUNCH))
        self.assertFalse((tree / ".format3").exists())
        output = self.run_hand("edit")
        self.assertIn(f"A hand edit is already open in {tree}", output)
        self.assertEqual(list((self.ledger / "drafts/hand").iterdir()), [tree])
        # Editing the copy never changes the live evidence.
        (tree / LUNCH).write_text("Changed in the copy\n")
        self.assertEqual((self.ledger / LUNCH).read_text(), "Fictional lunch receipt\n")
        with self.assertRaisesRegex(ValueError, "never changed in place: " + LUNCH):
            self.run_hand("commit", message="Change a bill", actor="user")
        self.assertIn("Discarded the hand edit", self.run_hand("edit", "--discard"))
        self.assertIsNone(hand_commit.find(self.ledger))

    def test_commit_writes_one_change_line_with_every_path_and_entry(self):
        moved, added = "Bills/2026-10-05/lunch-moved.md", "Bills/2026-10-06/tea.md"

        def hand_edit(root):
            (root / moved).parent.mkdir(parents=True, exist_ok=True)
            (root / LUNCH).rename(root / moved)
            (root / added).parent.mkdir(parents=True, exist_ok=True)
            (root / added).write_text("Fictional tea receipt\n")
            self.edit(
                root,
                "2026",
                lambda item: item.update(
                    description="Fictional lunch, corrected", evidence=[moved, added]
                ),
            )
            (root / TEA).unlink()
            self.edit(root, "2025", lambda item: item.update(evidence=[]))
            prices = root / "data/prices/mutual-funds.prices"
            prices.write_text(prices.read_text() + "; checked by hand\n")

        self.activate_format3()
        before = self.export()
        tree = self.open()
        hand_edit(tree)
        output = self.run_hand("commit", message="Correct the lunch", actor="user")
        self.assertIn("Committed the hand edit as change", output)
        self.assertIsNone(hand_commit.find(self.ledger))
        after = self.export()
        self.assertEqual(len(after["changes"]), len(before["changes"]) + 1)
        self.assertEqual(after["changes"][-1]["message"], "Correct the lunch")
        self.assertEqual(len(after["audit"]), len(before["audit"]) + 1)
        # The same line format 2 wrote for this edit.
        self.assertEqual(
            comparable(after["audit"][-1]),
            dict(
                version=1,
                kind="change",
                actor="user",
                message="Correct the lunch",
                entries=[
                    dict(
                        id="0000000000000001",
                        action="changed",
                        changed_fields=dict(
                            description=dict(
                                before="Fictional lunch",
                                after="Fictional lunch, corrected",
                            ),
                            evidence=dict(before=[LUNCH], after=[moved, added]),
                        ),
                    ),
                    dict(
                        id="0000000000000002",
                        action="changed",
                        changed_fields=dict(evidence=dict(before=[TEA], after=[])),
                    ),
                ],
                rules=[],
                paths=[
                    dict(path=TEA, status="removed"),
                    dict(path=moved, status="renamed", source=LUNCH),
                    dict(path=added, status="added"),
                    dict(path="data/expenses/2025.json", status="modified"),
                    dict(path="data/expenses/2026.json", status="modified"),
                    dict(path="data/prices/mutual-funds.prices", status="modified"),
                ],
            ),
        )
        self.assertEqual(after["2026"][0]["evidence"], [moved, added])
        self.assertEqual(sorted([moved, added]), after["bills"])
        self.assertFalse((self.ledger / LUNCH).exists())
        self.assertFalse((self.ledger / TEA).exists())
        self.assertEqual((self.ledger / added).read_text(), "Fictional tea receipt\n")

    def test_a_stop_after_the_commit_replays_to_one_change(self):
        self.activate_format3()
        before = self.export()
        tree = self.open()
        self.edit(tree, "2026", self.describe("Fictional lunch, once"))
        with patch.object(hand_commit, "finish", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_hand("commit", message="Fix once", actor="user")
        self.assertEqual(hand_commit.find(self.ledger), tree)
        committed = self.revision()
        output = self.run_hand("commit", message="Fix once", actor="user")
        self.assertIn(
            f"already committed (with its first message) as change {committed}", output
        )
        self.assertEqual(self.revision(), committed)
        self.assertIsNone(hand_commit.find(self.ledger))
        after = self.export()
        self.assertEqual(len(after["changes"]), len(before["changes"]) + 1)
        self.assertEqual(len(after["audit"]), len(before["audit"]) + 1)

    def test_a_file_saved_during_the_commit_is_never_lost(self):
        self.activate_format3()
        before = self.revision()
        tree = self.open()
        self.edit(tree, "2026", self.describe("Fictional lunch, first"))
        check = hand_commit.check

        def save_during_checks(folder):
            check(folder)
            self.edit(folder, "2026", self.describe("Fictional lunch, during checks"))

        with patch.object(hand_commit, "check", save_during_checks):
            with self.assertRaisesRegex(
                ValueError,
                r"data/expenses/2026\.json changed in .* nothing was committed",
            ):
                self.run_hand("commit", message="Fix", actor="user")
        self.assertEqual(self.revision(), before)
        self.assertEqual(hand_commit.find(self.ledger), tree)
        finish = hand_commit.finish

        def save_after_apply(folder, *args):
            self.edit(folder, "2026", self.describe("Fictional lunch, after apply"))
            return finish(folder, *args)

        with patch.object(hand_commit, "finish", save_after_apply):
            output = self.run_hand("commit", message="Fix", actor="user")
        self.assertIn("with the earlier version of data/expenses/2026.json", output)
        self.assertEqual(
            self.export()["2026"][0]["description"], "Fictional lunch, during checks"
        )
        self.assertIsNone(hand_commit.find(self.ledger))
        self.assertEqual(
            read_json(tree / "data/expenses/2026.json")[0]["description"],
            "Fictional lunch, after apply",
        )

    def save_between(self, change):
        """Another save while the hand edit is open: a second hand edit that makes `change`."""
        open_tree = hand_commit.find(self.ledger)
        aside = open_tree.with_name(".aside")
        open_tree.rename(aside)
        other = self.open()
        change(other)
        self.run_hand("commit", message="Save in between", actor="agent")
        aside.rename(open_tree)

    def prices(self, folder):
        path = folder / "data/prices/mutual-funds.prices"
        path.write_text(path.read_text() + "; a later price note\n")

    def test_a_save_in_between_refuses_and_rebase_carries_the_edit_over(self):
        self.activate_format3()
        tree = self.open()
        self.edit(tree, "2026", self.describe("Fictional lunch, mine"))
        # A price-only save (as the daily price job makes) refuses an entries-only edit.
        self.save_between(self.prices)
        saved = self.revision()
        with self.assertRaisesRegex(
            ValueError,
            r"saved since: data/prices/mutual-funds\.prices\).*ARGS=--rebase",
        ):
            self.run_hand("commit", message="Mine", actor="user")
        self.assertEqual(self.revision(), saved)
        self.assertEqual(hand_commit.find(self.ledger), tree)
        output = self.run_hand("edit", "--rebase")
        self.assertIn("keeping your changes to data/expenses/2026.json", output)
        self.assertEqual(read_json(tree / "base.json")["revision"], saved)
        self.run_hand("commit", message="Mine", actor="user")
        after = self.export()
        self.assertEqual(after["2026"][0]["description"], "Fictional lunch, mine")
        with pinned_export(self.ledger) as export:
            prices = (export / "data/prices/mutual-funds.prices").read_text()
        self.assertTrue(prices.endswith("; a later price note\n"))

    def test_rebase_refuses_where_both_sides_changed_a_document(self):
        self.activate_format3()
        tree = self.open()
        self.edit(tree, "2026", self.describe("Fictional lunch, mine"))
        self.save_between(
            lambda other: self.edit(
                other, "2026", self.describe("Fictional lunch, theirs")
            )
        )
        base = (tree / "base.json").read_bytes()
        with self.assertRaisesRegex(
            ValueError, r"changed data/expenses/2026\.json; nothing was changed"
        ):
            self.run_hand("edit", "--rebase")
        self.assertEqual((tree / "base.json").read_bytes(), base)
        self.assertEqual(
            read_json(tree / "data/expenses/2026.json")[0]["description"],
            "Fictional lunch, mine",
        )

    def test_refusals_write_nothing_and_keep_the_folder(self):
        self.activate_format3()
        before = self.revision()
        tree = self.open()
        self.assertIn("changes no ledger data", self.run_hand("commit", message="x"))
        unbalanced = read_json(tree / "data/expenses/2026.json")
        unbalanced[0]["postings"][0]["amount"] = "125.00"
        (tree / "data/expenses/2026.json").write_text(json.dumps(unbalanced))
        with self.assertRaisesRegex(ValueError, "by=user or by=agent"):
            self.run_hand("commit", message="Unbalanced")
        with self.assertRaisesRegex(ValueError, "Nothing was committed; .* was kept"):
            self.run_hand("commit", message="Unbalanced", actor="user")
        self.edit(
            tree,
            "2026",
            lambda item: item["postings"][0].update(amount="120.00"),
        )
        audit = tree / "data/additions/2026.jsonl"
        audit.parent.mkdir(parents=True, exist_ok=True)
        with audit.open("a") as log:
            log.write('{"version":1,"kind":"review"}\n')
        with self.assertRaisesRegex(ValueError, "must not touch the audit log"):
            self.run_hand("commit", message="Log edit", actor="user")
        audit.unlink()
        (tree / "notes.txt").write_text("A note to self\n")
        with self.assertRaisesRegex(
            ValueError, "Not part of the ledger store: notes.txt"
        ):
            self.run_hand("commit", message="Note", actor="user")
        self.assertEqual(self.revision(), before)
        self.assertEqual(hand_commit.find(self.ledger), tree)

    def extend(self, tree, name="project", fields=("client",), listed=True):
        """List (or unlist) an extension in a hand edit, typed in an editor's layout."""
        definition = dict(
            name=name,
            description="Fictional project details.",
            fields={
                field: {
                    "type": "text",
                    "filled-by": "agent",
                    "description": f"The {field}.",
                    "journal-tag": f"{name}-{field}",
                }
                for field in fields
            },
        )
        if fields:
            (tree / "extensions").mkdir(exist_ok=True)
            (tree / f"extensions/{name}.json").write_text(json.dumps(definition))
        manifest = json.loads((tree / "ledger.json").read_text())
        manifest["extensions"].pop(name, None)
        if listed:
            manifest["extensions"][name] = {"ask": True}
        (tree / "ledger.json").write_text(json.dumps(manifest))

    def run_extension(self, name="project", actor="user"):
        return extension_update.update(self.ledger, name, actor=actor)

    def groups(self):
        saved = self.export()
        return [saved[year][0]["extensions"] for year in ("2026", "2025")]

    def test_extension_update_saves_the_listing_and_every_entry_as_one_change(self):
        archived = lunch(id="b" * 16, evidence=[])
        item = {
            "id": "c" * 32,
            "entry": archived,
            "reason": "",
            "index": 0,
            "files": [],
            "kept": [],
            "removed-at": "2026-10-02T12:00:00+00:00",
            "added-at": None,
            "rule-changes": [],
            "duplicate-links": {},
        }
        dump(self.ledger / "data/trash.json", [item])
        self.checkpoint("Record fictional Trash")
        self.activate_format3()
        with self.assertRaisesRegex(ValueError, "No hand edit is open"):
            self.run_extension()
        before = self.export()
        self.extend(self.open())
        with self.assertRaisesRegex(ValueError, "by=user or by=agent"):
            self.run_extension(actor=None)
        result = self.run_extension()
        self.assertEqual((result["changed"], result["commit"]), (3, self.revision()))
        self.assertEqual(self.groups(), [{"fuel": None, "project": None}] * 2)
        with pinned_export(self.ledger) as export:
            [kept] = read_json(export / "data/trash.json")
            self.assertEqual(
                kept["entry"]["extensions"], {"fuel": None, "project": None}
            )
        after = self.export()
        self.assertEqual(len(after["changes"]), len(before["changes"]) + 1)
        self.assertEqual(
            after["changes"][-1]["message"].splitlines()[0],
            "Update extension project via make extension-update",
        )
        self.assertEqual(after["audit"][-1]["actor"], "user")
        self.assertIsNone(hand_commit.find(self.ledger))

        # A value blocks removing its field and the extension; the edit stays as typed.
        tree = self.open()
        self.edit(
            tree,
            "2026",
            lambda row: row["extensions"].update(project={"client": "Fable Studio"}),
        )
        self.run_hand("commit", message="Name the client", actor="user")
        held = self.revision()
        for change in (dict(fields=("customer",)), dict(listed=False)):
            tree = self.open()
            self.extend(tree, **change)
            typed = hand_commit.digests(tree)
            with self.assertRaisesRegex(ValueError, "1 entries hold values in"):
                self.run_extension()
            self.assertEqual(hand_commit.digests(tree), typed)
            self.run_hand("edit", "--discard")
        self.assertEqual(self.revision(), held)

        # An added field reaches the entry that has values; once clear, the extension goes.
        self.extend(self.open(), fields=("client", "site"))
        self.assertEqual(self.run_extension()["changed"], 1)
        self.assertEqual(
            self.groups()[0]["project"], {"client": "Fable Studio", "site": None}
        )
        self.edit(
            self.open(), "2026", lambda row: row["extensions"].update(project=None)
        )
        self.run_hand("commit", message="Clear the client", actor="user")
        self.extend(self.open(), fields=(), listed=False)
        self.assertEqual(self.run_extension()["changed"], 3)
        self.assertEqual(self.groups(), [{"fuel": None}] * 2)

    def test_extension_update_refuses_other_changes_and_restores_on_failure(self):
        self.activate_format3()
        before = self.revision()
        tree = self.open()
        entries = tree / "data/expenses/2026.json"
        saved = entries.read_bytes()
        self.edit(tree, "2026", self.describe("Another correction"))
        self.extend(tree)
        typed = hand_commit.digests(tree)
        with self.assertRaisesRegex(ValueError, r"also changes data/expenses/2026"):
            self.run_extension()
        self.assertEqual(hand_commit.digests(tree), typed)
        entries.write_bytes(saved)
        typed = hand_commit.digests(tree)
        with patch.object(hand_commit, "check", side_effect=ValueError("injected")):
            with self.assertRaisesRegex(ValueError, "injected"):
                self.run_extension()
        self.assertEqual(hand_commit.digests(tree), typed)
        self.assertEqual(self.revision(), before)

        # Entries a killed run left in the folder are planned again, and counted.
        for year in ("2025", "2026"):
            self.edit(tree, year, lambda row: row["extensions"].update(project=None))
        self.assertEqual(self.run_extension()["changed"], 2)

    def test_extension_update_after_a_save_in_between_or_a_stop_after_the_commit(self):
        self.activate_format3()
        tree = self.open()
        self.extend(tree)
        self.save_between(self.prices)
        with self.assertRaisesRegex(ValueError, "changed after this hand edit opened"):
            self.run_extension()
        self.run_hand("edit", "--rebase")
        with patch.object(hand_commit, "finish", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_extension()
        committed = self.revision()
        self.assertEqual(hand_commit.find(self.ledger), tree)
        self.assertEqual(self.run_extension()["commit"], committed)
        self.assertEqual(self.revision(), committed)
        self.assertIsNone(hand_commit.find(self.ledger))
        self.assertEqual(self.groups(), [{"fuel": None, "project": None}] * 2)

    def test_extension_update_lists_fuel_with_its_empty_log(self):
        manifest = read_json(self.ledger / "ledger.json")
        dump(self.ledger / "ledger.json", manifest | {"extensions": {}})
        for year in ("2025", "2026"):
            self.edit(self.ledger, year, lambda row: row.update(extensions={}))
        (self.ledger / "data/fuel-log.json").unlink()
        self.checkpoint("A ledger without fuel")
        self.activate_format3()
        self.extend(self.open(), name="fuel", fields=())
        self.assertEqual(self.run_extension("fuel")["changed"], 2)
        self.assertEqual(self.groups(), [{"fuel": None}] * 2)
        with pinned_export(self.ledger) as export:
            self.assertEqual(read_json(export / "data/fuel-log.json"), {"entries": []})

    def test_make_targets(self):
        def make(*args, **values):
            return subprocess.run(
                ["make", "--no-print-directory", *args],
                cwd=self.application,
                env={
                    **os.environ,
                    "LEDGER_DIR": str(self.ledger),
                    "LEDGER_PYTHON": sys.executable,
                    **values,
                },
                capture_output=True,
                text=True,
                timeout=300,
            )

        refused = make("hand-edit")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("make hand-edit is for format 3 ledgers", refused.stderr)
        self.activate_format3()
        opened = make("hand-edit")
        self.assertEqual(opened.returncode, 0, opened.stderr)
        tree = hand_commit.find(self.ledger)
        self.assertIn(str(tree), opened.stdout)
        self.edit(tree, "2026", self.describe("Fictional lunch, by make"))
        path = tree / "data/expenses/2026.json"
        path.write_text(json.dumps(json.loads(path.read_text())))  # An editor's layout.
        formatted = make("format", LEDGER_DIR=str(tree))
        self.assertEqual(formatted.returncode, 0, formatted.stderr)
        saved = make("commit", "m=Fix by make", "by=user")
        self.assertEqual(saved.returncode, 0, saved.stderr)
        self.assertIn("Committed the hand edit", saved.stdout)
        self.assertEqual(self.export()["changes"][-1]["message"], "Fix by make")
        self.extend(self.open())
        extended = make("extension-update", "NAME=project", "by=agent")
        self.assertEqual(extended.returncode, 0, extended.stderr)
        self.assertIn("Extension project: 2 entries updated", extended.stdout)
