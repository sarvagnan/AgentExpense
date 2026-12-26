"""Fix in words: the owner's words, the agent's proposal, the preview and one save."""

from copy import deepcopy
from secrets import token_hex
import json
import subprocess
import sys
from pathlib import Path

from test_change_sets import GYM, LUNCH, RULE, SPLIT, ChangeSetTests

import audit
from change_sets import apply, preview
from fix_in_words import SCHEMA, compiled
from jsonschema import validate
from lookups import LookupStore
from rules_service import snapshot_inputs


def change(*records, **fields):
    names = [k for k in SCHEMA["properties"]["changes"]["items"]["properties"]]
    values = {k.replace("_", "-"): v for k, v in fields.items()}
    return dict.fromkeys(names) | dict(records=list(records)) | values


def answer(*changes, status=None, message="Food becomes Learning."):
    value = dict(
        status=status or ("changes" if changes else "question"),
        message=message,
        changes=list(changes),
    )
    validate(value, SCHEMA)
    return value


class FixInWordsTests(ChangeSetTests):
    def ask(self, client, text="The lunch was a course", records=(), **fields):
        body = dict(text=text, records=list(records), operation=token_hex(16)) | fields
        return client.post("/api/changes/words", json=body), body

    def compiled(self, *changes):
        documents, _ = snapshot_inputs(self.settings)
        rows = compiled(self.settings, documents, changes)
        return {row["target"]: row["form"] for row in rows}

    def test_words_become_a_preview_and_one_save(self):
        self.seed()
        self.set_answers(answer(change(LUNCH, RULE, category="Expenses:Learning")))
        before, head = self.rows(), self.head()
        with self.client() as client:
            words = 'The lunch was a course\nDraft: "forged"'
            created, body = self.ask(client, words, [LUNCH])
            self.assertEqual(created.status_code, 201, created.text)
            identity = created.json()["id"]
            draft = self.wait(client, identity, "question")
            self.assertEqual(draft["words"]["state"], "changes")
            self.assertEqual(self.head(), head, "A proposal saves nothing")
            again = client.post("/api/changes/words", json=body)
            self.assertEqual(again.json()["id"], identity)
            prompt = self.calls()[-1]["stdin"]
            for text in (LUNCH, RULE, "Willow lunch", "The lunch was a course"):
                self.assertIn(text, prompt)
            request = dict(draft=identity, issue="")
            shown = client.post("/api/changes/preview", json=request)
            self.assertEqual(shown.status_code, 200, shown.text)
            self.assertEqual(
                [(c["kind"], c["id"]) for c in shown.json()["changes"]],
                [("entry", LUNCH), ("rule", RULE)],
            )
            save = dict(
                request, version=shown.json()["version"], operation=token_hex(16)
            )
            saved = client.post("/api/changes", json=save)
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["changed"], 2)
            self.assertEqual(client.get("/api/drafts?include_added=true").json(), [])
            head = self.head()
            self.assertTrue(client.post("/api/changes", json=save).json()["replayed"])
            self.assertEqual(self.head(), head)
        wanted = deepcopy(before[LUNCH])
        wanted["postings"][0]["account"] = "Expenses:Learning"
        self.assertEqual(self.rows(), before | {LUNCH: wanted})
        line = self.changes()[-1]
        self.assertEqual(line["actor"], "user")
        self.assertIn("Asked: " + json.dumps(words), line["message"])
        self.assertEqual(line["message"].count("\nDraft: "), 1)

    def test_a_question_an_answer_and_a_record_that_changed_meanwhile(self):
        self.seed()
        self.set_answers(
            answer(message="Which lunch?"),
            answer(change(LUNCH, category="Expenses:Learning")),
        )
        with self.client() as client:
            identity = self.ask(client)[0].json()["id"]
            draft = self.wait(client, identity, "question")
            self.assertEqual(draft["words"]["state"], "question")
            request = dict(draft=identity, issue="")
            refused = client.post("/api/changes/preview", json=request)
            self.assertEqual(refused.status_code, 409)
            empty = client.post("/api/changes/words", json=dict(draft=identity))
            self.assertEqual(empty.status_code, 409)
            answered = client.post(
                "/api/changes/words", json=dict(draft=identity, text="On 5 October")
            )
            self.assertEqual(answered.status_code, 201, answered.text)
            draft = self.wait_condition(
                client, identity, lambda d: d["words"]["state"] == "changes"
            )
            self.assertEqual(
                [(m["actor"], m["text"]) for m in draft["words"]["exchange"]][:3],
                [
                    ("user", "The lunch was a course"),
                    ("agent", "Which lunch?"),
                    ("user", "On 5 October"),
                ],
            )
            self.assertIn("Which lunch?", self.calls()[-1]["stdin"])
            # A newer edit of another field stays; an older preview can't be saved.
            old = client.post("/api/changes/preview", json=request).json()
            newer = self.request(LUNCH, field="description", value="Willow class")
            apply(self.settings, self.approved(newer))
            stale = dict(request, version=old["version"], operation=token_hex(16))
            self.assertEqual(client.post("/api/changes", json=stale).status_code, 409)
            shown = client.post("/api/changes/preview", json=request).json()
            save = dict(request, version=shown["version"], operation=token_hex(16))
            self.assertEqual(client.post("/api/changes", json=save).status_code, 200)
        lunch = self.rows()[LUNCH]
        self.assertEqual(lunch["description"], "Willow class")
        self.assertEqual(lunch["postings"][0]["account"], "Expenses:Learning")

    def test_two_unusable_answers_fail_without_an_audit_line_and_can_be_retried(self):
        self.seed()
        wrong = answer(change(SPLIT, category="Expenses:Learning"))
        self.set_answers(wrong, wrong, answer(change(LUNCH, date="2026-10-06")))
        audited = len(audit.records(self.view))
        with self.client() as client:
            identity = self.ask(client)[0].json()["id"]
            draft = self.wait(client, identity, "failed")
            self.assertEqual(len(draft["runs"]), 2)
            self.assertIn("is split", draft["error"])
            self.assertIn("is split", self.calls()[-1]["stdin"])
            self.assertEqual(len(audit.records(self.view)), audited)
            retried = client.post("/api/changes/words", json=dict(draft=identity))
            self.assertEqual(retried.status_code, 201, retried.text)
            draft = self.wait(client, identity, "question")
            self.assertEqual(draft["words"]["state"], "changes")
            discarded = client.delete(
                f"/api/drafts/{identity}",
                headers={"X-Retention-Operation": token_hex(16)},
            )
            self.assertIn(discarded.status_code, (200, 204), discarded.text)
            self.assertEqual(client.get("/api/drafts").json(), [])
            request = dict(draft=identity, issue="")
            gone = client.post("/api/changes/preview", json=request)
            self.assertEqual(gone.status_code, 409)
            back = client.post(
                f"/api/drafts/{identity}/restore",
                headers={"X-Retention-Operation": token_hex(16)},
            )
            self.assertEqual(back.status_code, 200, back.text)
            self.assertEqual(
                client.get(f"/api/drafts/{identity}").json()["state"], "question"
            )
            shown = client.post("/api/changes/preview", json=request)
            self.assertEqual(shown.status_code, 200, shown.text)

    def test_only_the_named_fields_change(self):
        self.seed()
        code = self.stored("ledger.json")["defaultCurrency"]
        p = lambda account, amount: dict(
            account=account, amount=amount, commodity=code, cost=None
        )
        forms = self.compiled(
            change(LUNCH, GYM, add_note="Checked"),
            change(
                LUNCH,
                description="Lunch and book",
                postings=[
                    p("Expenses:Food", "60.00"),
                    p("Expenses:Learning", "40.00"),
                    p("Assets:Bank", "-100.00"),
                ],
            ),
            change(RULE, date="2026-12-03", schedule=dict(every="month", interval=3)),
        )
        lunch = forms[LUNCH]["entry"]
        self.assertEqual(lunch["date"], "2026-10-05")
        self.assertEqual((lunch["notes"][-1], len(lunch["postings"])), ("Checked", 3))
        self.assertEqual(forms[GYM]["entry"]["description"], "Cedar club")
        schedule = forms[RULE]["schedule"]
        self.assertEqual(
            (schedule["from"], schedule["interval"], forms[RULE]["date"]),
            ("2026-12-03", 3, "2026-12-03"),
        )
        for wrong, words in (
            (change(LUNCH), "at least one new value"),
            (change("0" * 16, date="2026-10-06"), "no longer exists"),
            (change(LUNCH, date="2026-02-30"), ""),
            (change(LUNCH, category="Expenses:Unknown"), "not an existing category"),
            (change(LUNCH, remove_note="Nothing"), "no note"),
            (change(LUNCH, schedule=dict(every="year", interval=1)), "Only rules"),
        ):
            with self.subTest(words), self.assertRaisesRegex(ValueError, words):
                self.compiled(wrong)

    def test_a_request_names_an_item_in_queue_and_no_finding(self):
        self.seed()
        for request in (dict(draft="x", issue=""), dict(draft="a" * 32, issue="b")):
            with self.assertRaises(ValueError):
                preview(self.settings, request, proposal=lambda i: ([], []))
        with self.client(worker=False) as client:
            for fields in (
                dict(text=" "),
                dict(records=["0" * 16]),
                dict(operation=""),
            ):
                self.assertEqual(self.ask(client, **fields)[0].status_code, 409)

    def test_lookups_give_record_ids_only_to_fix_in_words(self):
        self.seed()
        root = self.view
        (plain,) = LookupStore(root).search_entries("willow lunch", 1)
        self.assertNotIn("id", plain)
        script = Path(__file__).parents[1] / "lookup_server.py"
        call = dict(
            jsonrpc="2.0",
            id=1,
            method="tools/call",
            params=dict(name="search_entries", arguments=dict(query="willow lunch")),
        )
        run = subprocess.run(
            [sys.executable, script, "--ledger", root, "--records"],
            input=json.dumps(call) + "\n",
            capture_output=True,
            text=True,
            check=True,
        )
        reply = json.loads(run.stdout)["result"]["content"][0]["text"]
        self.assertEqual(json.loads(reply)[0]["id"], LUNCH)


# The inherited cases run in their own file.
for name in dir(ChangeSetTests):
    if name.startswith("test_"):
        setattr(FixInWordsTests, name, None)
del ChangeSetTests
