"""Usage: python save_baseline.py --app TREE --out DIR [--entries 2500]; diff -r two runs to prove format 2 unchanged.

Records a format 2 save baseline to compare one application tree with another.

Runs `bench_save`'s representative saves (Add, Hand add, Edit, Delete, Restore, bill,
statement Apply, review, rename), rule operations and bills, card and bank statement Apply
(confirmations, an early row, a duplicate upload, Continue creating an account), Usual, receipt Continue, corrected amounts, accounts
and evidence, receipt choices, Cancel edit, draft outcomes, Queue and Trash
retention, time limits, a Ledger check fix and reviewer suggestions applied through Edit
and rules on a generated ledger in /tmp. It
also runs first-run and settings saves on a fresh ledger. Both use the real server
from the tree given by --app and fictional data only. The driver writes
normalized commit messages, audit lines, store documents, save timing phase names, evidence bytes,
the journal, four hledger reports and dashboard JSON (without meta.generatedAt).
IDs and clock times are replaced by first-seen placeholders. Compare two runs with
`diff -r`; run the same tree twice first to see that the run itself is stable.

    python save_baseline.py --app /path/to/tree --out /tmp/baseline-before [--entries 2500]

Set EXPENSES_CORE=0 for the Python reference planners. The tool restarts itself with
PYTHONHASHSEED=0 so forms built from sets keep one key order.
"""

import argparse
from contextlib import ExitStack
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile

APPLICATION = Path(__file__).resolve().parents[2]
TOKEN = re.compile(
    r"\b[0-9a-f]{64}\b|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b|\b[0-9a-f]{32}\b|\b[0-9a-f]{16}\b"
    r"|\b[0-9a-f]{40}\b|\b[k-z]{32}\b"
)
TIME = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z| ?[+-]\d{2}:?\d{2})?(?: [A-Za-z_]+/[A-Za-z_]+)?"
)
DURATION = re.compile(r'"duration":[0-9.e-]+')
REPORTS = (("print",), ("bal", "--flat"), ("bal", "--flat", "-B"), ("reg",))


class Normalizer:
    def __init__(self):
        self.names = {}

    def __call__(self, text):
        text = DURATION.sub('"duration":0', TIME.sub("<time>", text))
        return TOKEN.sub(
            lambda m: self.names.setdefault(m[0], f"<id{len(self.names)}>"), text
        )


def main(argv=None):
    if argv is None and os.environ.get("PYTHONHASHSEED") != "0":
        # Some saved forms are built by iterating sets; a fixed seed makes both sides agree.
        os.execve(
            sys.executable,
            [sys.executable, *sys.argv],
            {**os.environ, "PYTHONHASHSEED": "0"},
        )
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--app", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--entries", type=int, default=2500)
    args = parser.parse_args(argv)
    app = args.app.resolve()
    sys.path[:0] = [
        str(app / "review-dashboard/server"),
        str(app / "scripts"),
        str(app / "scripts/ledger"),
    ]
    from bench_save import Bench

    root = Path(tempfile.mkdtemp(prefix="agentexpense-baseline-", dir="/tmp"))
    os.environ["BENCH_SKIP_BILL"] = "0"
    bench = Bench(root, args.entries, 1, None)
    trash_evidence = {}
    original_run = bench.run

    def run_and_limit():
        # Exercise the remaining paths through the same server, after the bench saves.
        original_start = bench.start

        def start(stack):
            original_start(stack)
            stack.callback(suggestion_saves, bench)
            stack.callback(ledger_fix_saves, bench)
            stack.callback(review_saves, bench)
            stack.callback(time_limits)
            stack.callback(add_saves, bench, trash_evidence)
            stack.callback(rule_saves, bench)
            stack.callback(statement_saves, bench)

        bench.start = start
        original_run()

    def time_limits():
        old = aged_draft(bench, "Fictional limits draft", hours=13)
        values = dict(delete_days=30, trash_days=30, saved_hours=12)
        preview = bench.ok(
            bench.client.post("/api/settings/retention-preview", json=values)
        )
        since = len(bench.lines)
        body = dict(
            action="settings",
            limits=values,
            reason='Baseline "limits"',
            client_time="2026-11-07T10:00:00+05:30",
            client_zone="Asia/Kolkata",
        )
        assert [item["id"] for item in preview["move_to_trash"]] == [old]
        body["confirmation_token"] = preview["confirmation_token"]
        bench.ok(
            bench.client.post(
                f"/api/retention/operations/{secrets.token_hex(16)}", json=body
            )
        )
        bench.record("time-limits", 0, {"retention-settings"}, since)
        assert bench.drafts.get(old, include_discarded=True)["trashed_at"]

    bench.run = run_and_limit
    start_change = None
    original_build = bench.build

    def build():
        nonlocal start_change
        journal = original_build()
        start_change = jj(
            bench.ledger, "log", "-r", "main", "--no-graph", "-T", "commit_id"
        )
        return journal

    bench.build = build
    bench.run()

    capture(bench, start_change, args.out)
    for relative, data in trash_evidence.items():
        target = args.out / "trash-evidence" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    setup_saves(app, bench, args.out / "setup")
    print(f"Removing baseline scratch: {root}", flush=True)
    subprocess.run(["rm", "-rf", str(root)], check=True)
    print(f"Format 2 saves recorded in {args.out}")


def rule_saves(bench):
    from copy import deepcopy
    from rules_service import digest, typing_stamp
    from support import png

    def operate(action, *, identity=None, **fields):
        if "rule_id" in fields and "version" not in fields:
            # Send the version the owner sees, as the dashboard does.
            current = bench.documents()[bench.ledger / "data/forecast.json"]
            fields["version"] = digest(
                next(r for r in current if r["id"] == fields["rule_id"])
            )
        since = len(bench.lines)
        result = bench.ok(
            bench.client.post(
                f"/api/rules/operations/{identity or secrets.token_hex(16)}",
                json=dict(action=action, **fields),
            )
        )
        if result.get("commit_id"):
            bench.record(f"rule-{action}", 0, {f"rule-{action}"}, since)
        return result

    rules = bench.documents()[bench.ledger / "data/forecast.json"]
    existing = next(r for r in rules if r["amount"] != "varies")
    new = deepcopy(existing)
    new.update(description="Fictional monthly supplies")
    new.pop("id")
    created = operate("made", rule=new)["changes"][0]["after"]
    postings = deepcopy(created["postings"])
    postings[0].update(account="Expenses:Household", amount="28.00")
    postings[1]["amount"] = "-28.00"
    operate(
        "edited",
        rule_id=created["id"],
        version=digest(created),
        rule=dict(postings=postings),
    )
    for action in ("paused", "resumed", "removed"):
        operate(action, rule_id=created["id"])

    paid = max(
        e["date"]
        for e in bench.actual()
        if (e["rule"] or {}).get("id") == existing["id"]
    )
    operate("edited", rule_id=existing["id"], rule=dict(date=paid))
    assert operate("catch-up", rule_id=existing["id"])["changed"] == 1
    no_op = secrets.token_hex(16)
    assert operate("catch-up", identity=no_op, rule_id=existing["id"])["changed"] == 0
    assert operate("catch-up", identity=no_op, rule_id=existing["id"])["replayed"]

    direct, queued = [r for r in rules if r["amount"] == "varies" and not r["bill"]][:2]
    result = operate(
        "bill-saved",
        rule_id=direct["id"],
        bill={
            "amount": "1.00",
            "received": "2026-11-01",
            "pay-by": None,
            "occurrence": direct["date"],
            "evidence": [],
        },
        text="Fictional low bill",
        amount_anyway=True,
    )
    assert result["outcome"] == "bill"
    identity = bench.ok(
        bench.client.post("/api/drafts", json={"text": "Fictional Queue bill"}), 201
    )["id"]
    path = f"/api/drafts/{identity}"
    bench.ok(
        bench.client.post(
            path + "/files", files={"files": ("bill.png", png(), "image/png")}
        ),
        201,
    )
    draft = bench.ok(bench.client.get(path))
    since = len(bench.lines)
    bench.ok(
        bench.client.post(
            path + "/bill",
            json=dict(
                rule_id=queued["id"],
                version=digest(queued),
                stamp=typing_stamp(bench.ledger),
                amount=queued["postings"][0]["amount"],
                date="2026-11-01",
                file_kinds={file["id"]: "receipt" for file in draft["files"]},
            ),
        )
    )
    saved = bench.wait_draft(identity, lambda d: d["state"] in ("added", "failed"))
    assert saved["state"] == "added", saved.get("error")
    assert saved["result"]["sources"]
    bench.record("queue-bill", 0, {"bill"}, since)


def review_saves(bench):
    """A single-entry Review confirmation, a weekly batch and finish with an issue verdict,
    an owner message whose reviewer turn fails twice and succeeds after Retry, Keep, and
    attributing an unrecorded hand commit. The reviewer is an offline fake."""
    import time
    from unittest.mock import Mock, patch

    import audit
    from adapters.base import Result
    from audit_changes import identity
    from commit import commit
    from ledger_lock import ledger_lock
    from store import dump, read_json

    worker = bench.client.app.state.worker
    weekly = worker.weekly
    with ledger_lock(bench.ledger) as fd:
        path, rows = max(
            (p, rows)
            for p, rows in bench.documents().items()
            if p.parent.name == "expenses"
        )
        entry = next(
            e
            for e in reversed(rows)
            if not (e["statement"] or {}).get("end")
            and not e.get("rule")
            and len(e["postings"]) == 2
            and any(p["account"] == "Assets:Cash" for p in e["postings"])
        )
        entry["status"] = "pending"
        dump(path, rows)
        commit(bench.ledger, "Seed a fictional pending entry", lock_fd=fd, actor="user")
    state = bench.ok(bench.client.get("/api/review/details"))
    item = next(i for i in state["items"] if i["id"] == entry["id"])
    since = len(bench.lines)
    bench.ok(
        bench.client.post(
            "/api/review/actions",
            json=dict(
                action="confirm-pending",
                request_id=secrets.token_hex(16),
                entry_id=item["id"],
                entry_ids=[item["id"]],
                versions={item["id"]: state["entries"][item["id"]]["version"]},
                decision=dict(
                    account="Expenses:Household",
                    label="",
                    notes="",
                    updatedAt="2026-11-07T10:00:00+05:30",
                ),
            ),
        )
    )
    bench.record("review-confirm", 0, {"review-confirm-pending"}, since)

    replies = []

    def review(task):
        call = task.lookups.call
        properties = task.schema["properties"]
        if "text" in properties:
            replies.append(task)
            text = "" if len(replies) <= 2 else "The fictional receipt matches."
            return Result(dict(text=text, suggestion=None))
        pending = call("review_pending", {})
        lines = []
        for row in pending["items"]:
            data = json.loads(call("review_audit_line", {"line_id": row["id"]})["data"])
            for required in row.get("required", []):
                call(required["tool"], required["arguments"])
            if lines:
                lines.append(dict(line=row["id"], verdict="ok", note="Checked"))
                continue
            lines.append(
                dict(
                    line=row["id"],
                    verdict="issue",
                    title="Check the fictional details",
                    points=["Check the fictional details"],
                    decide="Should the fictional details change?",
                    evidence=list(data["evidence"]),
                    suggestion={"kind": "question-only"},
                )
            )
        rules = []
        for rule, requirement in pending.get("rule_requirements", {}).items():
            for required in requirement["required"]:
                call(required["tool"], required["arguments"])
            rules.append(dict(rule=rule, verdict="confirm", reason="Still due"))
        return Result(dict(lines=lines, rules=rules))

    def advance_until(done):
        for _ in range(50):
            if done():
                return
            weekly.advance(weekly.state())
        raise RuntimeError(f"Weekly review stalled: {weekly.state()}")

    def weekly_run():
        run = weekly.action("start", secrets.token_hex(16), None)["run_id"]
        advance_until(lambda: weekly.state()["active"].get("index", 0) >= 1)
        weekly.action("close-partial", secrets.token_hex(16), run)
        advance_until(lambda: weekly.state()["active"] is None)

    def wait(condition, label):
        deadline = time.monotonic() + bench.timeout
        while not condition():
            if time.monotonic() > deadline:
                raise RuntimeError(f"{label} did not finish: {weekly.state()}")
            time.sleep(0.05)
        if not bench.data_refresh.wait_idle(bench.timeout):
            raise RuntimeError("Background data build did not finish")

    def rows(kind):
        return [r for r in audit.records(bench.ledger) if r["kind"] == kind]

    weekly.gate, weekly.ready = Mock(), True
    with patch("adapters.get_adapter", return_value=Mock(run=review)):
        with worker.agent_slot:  # The agent lane must not step the same run.
            worker.call(weekly_run, kind="weekly-review")
        wait(lambda: True, "Weekly finish")
        issue = next(r for r in rows("review") if r["verdict"] == "issue")["id"]
        url = f"/api/review/issues/{issue}"
        bench.ok(
            bench.client.post(
                f"{url}/answer/{secrets.token_hex(16)}",
                json=dict(text="Is this the fictional receipt?"),
            )
        )
        wait(
            lambda: any(
                job.get("error") for job in weekly.state().get("followups", {}).values()
            ),
            "Failing reviewer turn",
        )
        operation = weekly.state()["followups"][issue]["id"]
        bench.ok(bench.client.post(f"{url}/retry/{operation}", json={}))
        wait(
            lambda: any(r["actor"] == "reviewer" for r in rows("review-message")),
            "Reviewer reply",
        )
    bench.ok(
        bench.client.post(
            f"{url}/keep/{secrets.token_hex(16)}", json=dict(note="Fictional keep")
        )
    )

    manifest_path = bench.ledger / "ledger.json"
    with ledger_lock(bench.ledger) as fd:
        manifest = read_json(manifest_path)
        manifest["auditStart"] = {"after": identity(bench.ledger, "main")["commit"]}
        dump(manifest_path, manifest)
        commit(
            bench.ledger, "Begin checking fictional history", lock_fd=fd, actor="user"
        )
        path = next(p for p in bench.documents() if p.parent.name == "expenses")
        expenses = read_json(path)
        expenses[0]["notes"] = [*expenses[0]["notes"], "Fictional hand note"]
        dump(path, expenses)
        for args in (
            ("commit", "-m", "Fictional hand note"),
            ("bookmark", "set", "main", "-r", "@-"),
        ):
            subprocess.run(
                [
                    "jj",
                    "-R",
                    str(bench.ledger),
                    "--config",
                    'user.name="Fictional Owner"',
                    "--config",
                    'user.email="owner@example.invalid"',
                    *args,
                ],
                check=True,
                capture_output=True,
            )
        unattributed = identity(bench.ledger, "main")["commit"]
    bench.ok(
        bench.client.post(
            f"/api/review/unattributed/{unattributed}", json=dict(actor="user")
        )
    )
    wait(lambda: True, "Attribution")


def plain_entry(entry):
    return (
        not (entry["statement"] or {}).get("end")
        and not entry.get("rule")
        and entry["status"] != "pending"
        and len(entry["postings"]) == 2
        and any(p["account"] == "Assets:Cash" for p in entry["postings"])
    )


def ledger_fix_saves(bench):
    """A Ledger check fix proposal, seeded as `LedgerCheck.fix` links it: the fake agent proposes
    the corrected entry, and the owner checks it in Edit and saves it."""
    from agent import now
    from corrections import open_form, wire_entry
    from ledger_writer import revision

    entry = next(e for e in reversed(bench.actual()) if plain_entry(e))
    drafts = bench.drafts
    # A passing check resolves open fix proposals; let the startup check finish first.
    if not bench.client.app.state.ledger_check.wait_idle(bench.timeout):
        raise RuntimeError("The ledger check did not finish")
    title = "An account isn’t declared"
    identity = open_form(bench.settings, drafts, entry["id"])["id"]
    answer = wire_entry(bench.settings, entry)
    answer.update(explanation="Use the fictional fixed description.")
    answer["entry"]["description"] = "Fictional fixed description"
    bench.config.write_text(json.dumps({"steps": [{"answer": answer}]}))
    with drafts.mutex:
        draft = drafts.get(identity)
        draft["correction"]["reason"] = "Ledger check: " + title
        draft.update(
            text="Fix the ledger check: " + title,
            state="queued",
            queued_at=now(),
            ledger_fix=dict(
                state="queued",
                commit=revision(bench.ledger),
                kind="account",
                title=title,
                summary="Fictional finding",
                details="Fictional details",
                entry_id=entry["id"],
                guess=False,
            ),
        )
        drafts.put(draft)
    bench.client.app.state.worker.wake.set()
    draft = bench.wait_draft(identity, lambda d: d["state"] in ("question", "failed"))
    if draft["ledger_fix"]["state"] != "ready":
        raise RuntimeError(
            f"Fix proposal ended {draft['ledger_fix']}: {draft['error']}"
        )
    path = f"/api/drafts/{identity}"
    claim = bench.ok(bench.client.post(path + "/claim", json={}))
    since = len(bench.lines)
    bench.ok(
        bench.client.post(
            f"/api/entries/{entry['id']}/corrections/{secrets.token_hex(16)}",
            json=dict(
                version=draft["correction"]["version"],
                proposal=claim["form"],
                sources=draft["correction"]["sources"],
                approved_accounts=[],
                draft_id=identity,
                reason=draft["correction"]["reason"],
            ),
        )
    )
    bench.record("ledger-fix", 0, {"edit"}, since)
    assert bench.drafts.get(identity)["state"] == "added"


def suggestion_saves(bench):
    """A weekly review whose fake reviewer suggests an entry change and a rule change and proposes
    removing that rule. The owner applies the entry suggestion through Edit and the rule
    suggestion through rules, then keeps the rule against the removal proposal."""
    from copy import deepcopy
    from unittest.mock import Mock, patch

    import audit
    from adapters.base import Result
    from corrections import wire_entry
    from review_decisions import targets
    from rules_service import EDIT_FIELDS, digest, review_proposals

    weekly = bench.client.app.state.worker.weekly
    actual = {e["id"]: e for e in bench.actual()}
    documents = bench.documents()
    declared = documents[bench.ledger / "data/accounts.json"]["accounts"]
    rules = {
        r["id"]: r
        for r in documents[bench.ledger / "data/forecast.json"]
        if r["lifecycle"] == "active"
        and r["amount"] != "varies"
        and not r["bill"]
        # A suggestion must pass the forecast checks, or the review asks a question instead.
        and all(p["account"] in declared for p in r["postings"])
    }
    chosen, asked, made = {}, [], {}

    def suggest(data, requirements):
        entry_ids, rule_ids = targets(data["record"])
        if "entry" not in chosen:
            for identity in sorted(entry_ids):
                if identity in actual and plain_entry(actual[identity]):
                    chosen["entry"] = identity
                    answer = wire_entry(bench.settings, actual[identity])
                    answer["entry"]["description"] = "Fictional reviewed description"
                    return dict(kind="entry", target=identity, answer=answer)
        rule_ids |= {
            actual[e]["rule"]["id"]
            for e in entry_ids
            if (actual.get(e) or {}).get("rule")
        }
        if "rule" not in chosen:
            for identity in sorted(rule_ids & rules.keys() & requirements.keys()):
                chosen["rule"] = identity
                form = {  # In the rule's key order: EDIT_FIELDS is a set.
                    key: deepcopy(value)
                    for key, value in rules[identity].items()
                    if key in EDIT_FIELDS
                }
                form["description"] = "Fictional reviewed rule"
                return dict(kind="rule", target=identity, form=form)
        return None

    def review(task):
        call = task.lookups.call
        if "text" in task.schema["properties"]:
            return Result(dict(text="Fictional reply", suggestion=None))
        items, requirements, cursor = [], {}, None
        while True:
            page = call("review_pending", {"cursor": cursor} if cursor else {})
            items += page["items"]
            requirements.update(page.get("rule_requirements", {}))
            if not (cursor := page.get("next")):
                break
        issued = task.lookups.call.__self__.review.grant.evidence

        def read(tool, arguments):
            # A required lookup counts only once its last page is read.
            chunks, result = [], call(tool, arguments)
            while True:
                chunks.append(
                    result.get("data", "") if isinstance(result, dict) else ""
                )
                if not (isinstance(result, dict) and result.get("next")):
                    return "".join(chunks)
                result = call(tool, {**arguments, "cursor": result["next"]})

        lines = []
        for row in items:
            data = json.loads(read("review_audit_line", {"line_id": row["id"]}))
            for required in row.get("required") or data.get("required") or []:
                read(required["tool"], required["arguments"])
            # Every line gets an issue: an issue needs no lookup coverage.
            asked.append(row["id"])
            if row["id"] not in made:  # A retried batch repeats its first answer.
                made[row["id"]] = suggest(data, requirements) or {
                    "kind": "question-only"
                }
            lines.append(
                dict(
                    line=row["id"],
                    verdict="issue",
                    title="Check the fictional suggestion",
                    points=["Check the fictional suggestion"],
                    decide=f"Should the fictional details change for item {len(asked)}?",
                    # Each issue cites the evidence issued for its own line.
                    evidence=[
                        handle
                        for handle in data["evidence"]
                        if issued[handle].get("line") == row["id"]
                    ],
                    suggestion=made[row["id"]],
                )
            )
        verdicts = []
        for rule, requirement in requirements.items():
            for required in requirement["required"]:
                read(required["tool"], required["arguments"])
            removal = chosen.get("rule") == rule
            verdicts.append(
                dict(
                    rule=rule,
                    verdict="propose-removal" if removal else "confirm",
                    reason="Check the fictional schedule" if removal else "Still due",
                )
            )
        return Result(dict(lines=lines, rules=verdicts))

    def weekly_run():
        weekly.action("start", secrets.token_hex(16), None)
        ready = None
        for _ in range(200):
            state = weekly.state()["active"]
            if state is None:
                return
            if len(chosen) == 2 and ready is None:
                ready = state.get("index", 0)
            # Close once the batch that made the second suggestion has been saved.
            if ready is not None and state.get("index", 0) > ready:
                if not state.get("closing"):
                    weekly.action(
                        "close-partial", secrets.token_hex(16), state["run_id"]
                    )
            weekly.advance(weekly.state())
        raise RuntimeError(f"Weekly review stalled: {weekly.state()}")

    weekly.gate, weekly.ready = Mock(), True
    with patch("adapters.get_adapter", return_value=Mock(run=review)):
        worker = bench.client.app.state.worker
        with worker.agent_slot:  # The agent lane must not step the same run.
            worker.call(weekly_run, kind="weekly-review")
    if not bench.data_refresh.wait_idle(bench.timeout):
        raise RuntimeError("Background data build did not finish")
    rows = audit.records(bench.ledger)
    issues = {
        r["suggestion"]["kind"]: r
        for r in rows
        if r["kind"] == "review" and r.get("suggestion", {}).get("kind") in chosen
    }
    if set(issues) != {"entry", "rule"}:
        raise RuntimeError(f"Reviewer suggestions were not offered: {chosen} {issues}")

    def opened(kind):
        issue = issues[kind]
        link = dict(
            review_issue_id=issue["id"],
            review_suggestion_id=issue["suggestion"]["id"],
        )
        url = f"/api/review/issues/{issue['id']}/suggestion/{issue['suggestion']['id']}"
        return link, bench.ok(bench.client.get(url))

    link, suggestion = opened("entry")
    entry_url = f"/api/entries/{chosen['entry']}"
    draft = bench.ok(bench.client.post(entry_url + "/correction-form", json=link))
    claim = bench.ok(bench.client.post(f"/api/drafts/{draft['id']}/claim", json={}))
    since = len(bench.lines)
    bench.ok(
        bench.client.post(
            f"{entry_url}/corrections/{secrets.token_hex(16)}",
            json=dict(
                link,
                version=suggestion["version"],
                proposal=claim["form"],
                sources=draft["correction"]["sources"],
                approved_accounts=[],
                draft_id=draft["id"],
            ),
        )
    )
    bench.record("review-suggestion-edit", 0, {"edit"}, since)

    link, suggestion = opened("rule")
    since = len(bench.lines)
    bench.ok(
        bench.client.post(
            f"/api/rules/operations/{secrets.token_hex(16)}",
            json=dict(
                link,
                action="edited",
                rule_id=chosen["rule"],
                version=suggestion["version"],
                rule=suggestion["form"],
            ),
        )
    )
    bench.record("review-suggestion-rule", 0, {"rule-edited"}, since)

    proposal = review_proposals(audit.records(bench.ledger))[0][chosen["rule"]]
    current = next(
        r
        for r in bench.documents()[bench.ledger / "data/forecast.json"]
        if r["id"] == chosen["rule"]
    )
    since = len(bench.lines)
    bench.ok(
        bench.client.post(
            f"/api/rules/operations/{secrets.token_hex(16)}",
            json=dict(
                action="kept",
                rule_id=chosen["rule"],
                version=digest(current),
                review_proposal_id=proposal["id"],
            ),
        )
    )
    bench.record("review-proposal-kept", 0, {"rule-kept"}, since)


def statement_inputs(bench):
    """A format 2 hand commit: one pending card entry in the next period and a bank CSV mapping."""
    from account_metadata import complete
    from commit import commit
    from generate_large import CARD, MAIN, add_months
    from ledger_lock import ledger_lock
    from store import dump

    documents = bench.documents()
    filed = max(
        s["end"]
        for s in documents[bench.ledger / "data/card-statements.json"]
        if s["account"] == CARD
    )
    end = add_months(datetime.fromisoformat(filed).date(), 1, 28).isoformat()
    columns = dict(
        date="Date", description="Description", amount="Amount", balance="Balance"
    )
    with ledger_lock(bench.ledger) as fd:
        pending = None
        for path, rows in documents.items():
            if path.parent.name != "expenses":
                continue
            for entry in rows:
                card = [p for p in entry["postings"] if p["account"] == CARD]
                if (
                    pending is None
                    and filed < entry["date"] <= end
                    and len(card) == 1
                    and Decimal(card[0]["amount"]) < 0
                    and all(
                        p["account"] == CARD or p["account"].startswith("Expenses:")
                        for p in entry["postings"]
                    )
                    and not (entry["statement"] or {}).get("end")
                ):
                    entry.update(status="pending", notes=["Fictional, no receipt."])
                    pending = entry["id"]
                    dump(path, rows)
        accounts = documents[bench.ledger / "data/accounts.json"]
        accounts["accounts"][MAIN] = complete(
            MAIN,
            dict(
                accounts["accounts"][MAIN],
                statement=dict(
                    reader="generic-csv",
                    options=dict(
                        columns=columns,
                        period=dict(start="2026-01-01", end="2026-01-28"),
                    ),
                ),
            ),
        )
        dump(bench.ledger / "data/accounts.json", accounts)
        commit(
            bench.ledger, "Seed fictional statement inputs", lock_fd=fd, actor="user"
        )
    assert pending
    return pending


def statement_saves(bench, pending=None):
    """A card Apply that confirms an entry, adds an early row and files a duplicate upload, then
    a Continue whose statement file creates a bank account, and that account's first bank Apply."""
    pending = pending or statement_inputs(bench)
    card = bench.statement(early=[("Fictional early kiosk", "42.00")], duplicate=True)
    assert [e["id"] for e in card["result"]["confirmed"]] == [pending]
    assert card["result"]["added"] == 1

    identity = bench.ok(
        bench.client.post("/api/drafts", json={"text": "Fictional current statement"}),
        201,
    )["id"]
    path = f"/api/drafts/{identity}"
    csv = (
        b"Date,Description,Amount,Balance\n"
        b"2026-01-02,Fictional bakery,-10.00,90.00\n"
        b"2026-01-03,Fictional refund,2.00,92.00\n"
    )
    files = bench.ok(
        bench.client.post(
            path + "/files", files={"files": ("current.csv", csv, "text/csv")}
        ),
        201,
    )["files"]
    choices = {
        files[0]["id"]: dict(new_account=dict(kind="bank", name="Fictional Current"))
    }
    since = len(bench.lines)
    continued = bench.ok(
        bench.client.post(path + "/continue", json=dict(choices=choices))
    )
    if continued["blocked"] or len(continued["statements"]) != 1:
        raise RuntimeError(f"Unexpected Continue result: {continued}")
    bench.record("continue-account", 0, {"intake"}, since)
    session = bench.wait_session(
        continued["statements"][0]["id"], ("found", "review", "failed", "couldnt_read")
    )
    if session["state"] not in ("found", "review"):
        raise RuntimeError(f"Bank reading ended {session['state']}: {session}")
    for item in session["plan"]["items"]:
        if item["needs_user"] and not item["decision"]:
            bench.ok(
                bench.client.patch(
                    f"/api/statements/{session['id']}/rows/{item['row']['serial']}",
                    json=dict(action="account", account="Expenses:Donations"),
                )
            )
    current = bench.ok(bench.client.get(f"/api/statements/{session['id']}"))
    since = len(bench.lines)
    bench.ok(
        bench.client.post(
            f"/api/statements/{session['id']}/apply",
            json={"checklist_revision": current["checklist_revision"]},
        ),
        202,
    )
    session = bench.wait_session(session["id"], ("applied", "failed"))
    if session["state"] != "applied":
        raise RuntimeError(f"Bank Apply ended {session['state']}: {session['error']}")
    bench.record(
        "bank-statement-apply",
        0,
        {"statement-apply"},
        since,
        revision=session["result"]["commit_id"],
    )


def add_saves(bench, trash_evidence):
    from bench_save import answer
    from rules_service import digest, typing_stamp
    from support import png

    def draft(text):
        return bench.ok(bench.client.post("/api/drafts", json={"text": text}), 201)[
            "id"
        ]

    rule = next(
        r
        for r in bench.documents()[bench.ledger / "data/forecast.json"]
        if r["amount"] != "varies" and r["status"] == "confirmed"
    )
    identity = draft("Fictional usual payment")
    since = len(bench.lines)
    bench.ok(
        bench.client.post(
            f"/api/drafts/{identity}/usual",
            json=dict(
                rule_id=rule["id"],
                date=rule["date"],
                version=digest(rule),
                stamp=typing_stamp(bench.ledger),
            ),
        )
    )
    saved = bench.wait_draft(identity, lambda d: d["state"] in ("added", "failed"))
    if saved["state"] != "added":
        raise RuntimeError(f"Usual ended {saved['state']}: {saved.get('error')}")
    bench.record("usual", 0, {"usual"}, since)

    proposal = answer("Fictional produce", "Expenses:Groceries", "30.00")
    proposal["attachment-names"] = ["Fictional-Receipt"]
    bench.config.write_text(json.dumps({"steps": [{"answer": proposal}]}))
    identity = draft("Fictional produce 30 cash")
    path = f"/api/drafts/{identity}"
    bench.ok(
        bench.client.post(
            path + "/files", files={"files": ("produce.png", png(), "image/png")}
        ),
        201,
    )
    since = len(bench.lines)
    continued = bench.ok(bench.client.post(path + "/continue", json={}))
    if continued["blocked"] or continued["statements"] or not continued["drafts"]:
        raise RuntimeError(f"Unexpected Continue result: {continued}")
    saved = bench.wait_draft(
        identity, lambda d: d["state"] in ("added", "failed", "question")
    )
    if saved["state"] != "added":
        raise RuntimeError(f"Continue ended {saved['state']}: {saved.get('error')}")
    bench.record("continue", 0, {"add"}, since)
    edit_saves(bench, saved)
    saved_entry = saved["result"]["entry_id"]

    proposal.update(
        status="not_expense",
        entry=None,
        explanation="A note",
        **{"attachment-names": []},
    )
    bench.config.write_text(json.dumps({"steps": [{"answer": proposal}]}))
    identity = draft("Fictional note")
    bench.ok(bench.client.post(f"/api/drafts/{identity}/save"))
    saved = bench.wait_draft(identity, lambda d: d["state"] in ("added", "failed"))
    if (saved.get("result") or {}).get("outcome") != "not_expense":
        raise RuntimeError(f"Unexpected draft outcome: {saved}")
    bench.wait_draft(identity, lambda d: not d.get("audit_pending"))

    # An expired legacy Queue item records a discarded outcome without a retention save.
    identity = draft("Fictional expired draft")
    with bench.drafts.mutex:
        expired = bench.drafts.get(identity)
        expired["discarded_until"] = (
            datetime.now(timezone.utc) - timedelta(days=1)
        ).isoformat()
        bench.drafts.put(expired)
        bench.drafts.purge()
    bench.client.app.state.worker.wake.set()
    with bench.drafts.changed:
        if not bench.drafts.changed.wait_for(
            lambda: (
                not bench.drafts.get(identity, include_discarded=True).get(
                    "audit_pending"
                )
            ),
            timeout=bench.timeout,
        ):
            raise RuntimeError("Discarded outcome was not recorded")
    if not bench.data_refresh.wait_idle(bench.timeout):
        raise RuntimeError("Outcome publication did not finish")
    retention_saves(bench, saved_entry, trash_evidence)


def aged_draft(bench, label, *, hours):
    identity = bench.ok(bench.client.post("/api/drafts", json={"text": label}), 201)[
        "id"
    ]
    age_draft(bench, identity, hours)
    return identity


def age_draft(bench, identity, hours):
    with bench.drafts.mutex:
        old = bench.drafts.get(identity)
        old["updated_at"] = (
            datetime.now(timezone.utc) - timedelta(hours=hours)
        ).isoformat()
        bench.drafts.put(old)


def retention_saves(bench, entry_id, trash_evidence):
    from commit import commit
    from ledger_lock import ledger_lock
    from store import dump

    # Give the newly added entry one existing shared source as well as its uploads.
    shared = next(
        e["evidence"][0]
        for e in bench.actual()
        if e["id"] != entry_id and e["evidence"]
    )
    with ledger_lock(bench.ledger) as fd:
        for path, rows in bench.documents().items():
            if path.parent.name == "expenses":
                entry = next((e for e in rows if e["id"] == entry_id), None)
                if entry:
                    entry["evidence"].append(shared)
                    dump(path, rows)
                    break
        commit(bench.ledger, "Seed fictional shared evidence", lock_fd=fd, actor="user")

    def operate(action, **fields):
        since = len(bench.lines)
        result = bench.ok(
            bench.client.post(
                f"/api/retention/operations/{secrets.token_hex(16)}",
                json=dict(action=action, **fields),
            )
        )
        bench.record(action, 0, {"retention-" + action}, since)
        return result

    def delete():
        status = bench.ok(bench.client.get(f"/api/entries/{entry_id}/retention"))
        assert status["offered"] and status["files"] and status["kept"]
        return operate("delete", entry_id=entry_id, version=status["version"])[
            "item_id"
        ]

    deleted = delete()
    trash_evidence.update(
        (path.name, path.read_bytes())
        for path in (bench.ledger / "data/trash-files" / deleted).iterdir()
    )
    assert trash_evidence
    bench.restore(entry_id)
    operate("remove", items=[delete()])

    identity = aged_draft(bench, "Fictional expired saved words", hours=25)
    operate("queue-discard", item_id=identity)
    operate("queue-restore", item_id=identity)
    age_draft(bench, identity, hours=25)
    since = len(bench.lines)
    worker = bench.client.app.state.worker
    worker.call(
        lambda: worker.retention.sweep(
            force=True,
            approved=dict(
                move_to_trash=worker.retention.expired_saved(
                    24, datetime.now(timezone.utc)
                ),
            ),
        ),
        kind="retention-sweep",
    )
    bench.record("sweep", 0, {"retention-sweep"}, since)
    assert bench.drafts.get(identity, include_discarded=True)["trashed_at"]


def edit_saves(bench, saved):
    from agent import now
    from support import png

    entry_id = saved["result"]["entry_id"]
    url = f"/api/entries/{entry_id}"

    def open_edit():
        draft = bench.ok(bench.client.post(url + "/correction-form"))
        path = f"/api/drafts/{draft['id']}"
        claim = bench.ok(bench.client.post(path + "/claim", json={}))
        return draft, path, claim

    def save(draft, form, name):
        since = len(bench.lines)
        bench.ok(
            bench.client.post(
                f"{url}/corrections/{secrets.token_hex(16)}",
                json=dict(
                    version=draft["correction"]["version"],
                    sources=draft["correction"]["sources"],
                    approved_accounts=[],
                    draft_id=draft["id"],
                    proposal=form,
                ),
            )
        )
        bench.record(name, 0, {"edit"}, since)

    draft, _, claim = open_edit()
    form = claim["form"]
    expense, payer = form["entry"]["postings"]
    expense.update(account="Expenses:Household", amount="32.00")
    payer["amount"] = "-32.00"
    save(draft, form, "edit-amount-and-account")

    draft, path, claim = open_edit()
    bench.ok(
        bench.client.post(
            path + "/files",
            data=dict(claim_token=claim["claim_token"]),
            files={"files": ("extra.png", png(), "image/png")},
        ),
        201,
    )
    claim["form"]["attachment-names"] = ["Fictional-Extra"]
    save(draft, claim["form"], "edit-add-evidence")

    for amount, choice in (("34.00", "use"), ("36.00", "keep")):
        entry = next(e for e in bench.actual() if e["id"] == entry_id)
        answer = dict(
            read_ok=True,
            payment_references=[f"Fictional reference {choice}"],
            merchant_order_ids=None,
            payment_datetime=None,
            payee=None,
            date=entry["date"],
            amount=amount,
            currency=entry["postings"][0]["commodity"],
            paying_account="Assets:Cash",
            notes=[f"Fictional receipt choice {choice}"],
        )
        bench.config.write_text(json.dumps({"steps": [{"answer": answer}]}))
        with bench.drafts.mutex:
            current = bench.drafts.get(saved["id"])
            current["receipt_reading"] = dict(
                state="queued",
                queued_at=now(),
                entry_id=entry_id,
                sources=entry["evidence"],
            )
            bench.drafts.put(current)
        bench.client.app.state.worker.wake.set()
        questioned = bench.wait_draft(
            saved["id"],
            lambda d: (
                d["receipt_reading"]["state"] in ("question", "unreadable", "failed")
            ),
        )["receipt_reading"]
        if questioned["state"] != "question":
            raise RuntimeError(f"Unexpected receipt reading: {questioned}")
        since = len(bench.lines)
        chosen = bench.ok(
            bench.client.post(
                f"/api/drafts/{saved['id']}/receipt-choice",
                json=dict(choice=choice, version=questioned["version"]),
            )
        )
        if chosen["receipt_reading"]["state"] != "done":
            raise RuntimeError(f"Unexpected receipt choice: {chosen}")
        bench.record(f"receipt-{choice}", 0, {"receipt-choice"}, since)

    _, path, claim = open_edit()
    cancelled = bench.ok(
        bench.client.post(
            path + "/cancel-edit", json=dict(claim_token=claim["claim_token"])
        )
    )
    if not cancelled["cancelled"]:
        raise RuntimeError(f"Unexpected Cancel edit result: {cancelled}")


def setup_saves(app, bench, out):
    from bench_save import Bench

    sys.path.insert(0, str(APPLICATION / "scripts/fixtures"))
    from format2_ledger import write_format2

    fresh = Bench(bench.root / "setup", None, 1, None)
    fresh.ledger = fresh.root / "ledger"
    fresh.root.mkdir()
    write_format2(fresh.ledger, "Fictional baseline", "INR", date.today())
    subprocess.run(["jj", "git", "init", "--colocate", str(fresh.ledger)], check=True)
    jj(fresh.ledger, "commit", "-m", "Create a fictional ledger")
    jj(fresh.ledger, "bookmark", "set", "main", "-r", "@-")
    fresh.settings = replace(
        bench.settings,
        ledger=fresh.ledger,
        dashboard_data=fresh.root / "dashboard",
        state_dir=fresh.root / "state",
    )
    start = jj(fresh.ledger, "log", "-r", "main", "--no-graph", "-T", "commit_id")
    checking = dict(kind="bank", label="Fictional Checking", currency="USD")
    with ExitStack() as stack:
        fresh.start(stack)
        for path, body, status, kind in (
            (
                "/api/setup/about",
                dict(name="Fictional setup", currency="USD"),
                200,
                "settings",
            ),
            ("/api/setup/accounts", checking, 201, "settings"),
            (
                "/api/setup/opening",
                dict(
                    start="2026-11-07",
                    operation_id="a" * 32,
                    accounts=[dict(checking, balance="42.00")],
                ),
                200,
                "settings",
            ),
            ("/api/settings/default-currency", dict(currency="EUR"), 200, "settings"),
            (
                "/api/accounts/currency",
                dict(account="Assets:Bank:Fictional Checking", currency="EUR"),
                200,
                "settings",
            ),
            (
                "/api/accounts",
                dict(kind="card", name="Fictional Card", currency="GBP"),
                201,
                "settings",
            ),
            (
                "/api/settings/weekly-review",
                dict(enabled=False, day="Friday", request_id="b" * 32),
                200,
                "weekly-review-schedule",
            ),
        ):
            since = len(fresh.lines)
            fresh.ok(fresh.client.post(path, json=body), status)
            fresh.record(path, 0, {kind}, since)
    capture(fresh, start, out)


def capture(bench, start_change, out):
    from compare_outputs import dashboard_outputs, normalize

    ledger, norm = bench.ledger, Normalizer()
    out.mkdir(parents=True, exist_ok=False)
    template = 'description ++ "\\n----\\n"'
    (out / "messages.txt").write_text(
        norm(
            jj(
                ledger,
                "log",
                "-r",
                f"{start_change}::main ~ {start_change}",
                "--no-graph",
                "--reversed",
                "-T",
                template,
            )
        )
    )
    (out / "phases.json").write_text(
        json.dumps(
            [
                [line["operation"], line["outcome"], sorted(line["steps"])]
                for line in bench.lines
            ],
            indent=1,
        )
        + "\n"
    )
    for path in sorted(ledger.rglob("*")):
        relative = path.relative_to(ledger)
        if path.is_file() and relative.parts[0] == "Bills":
            target = out / "evidence" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
        if (
            path.is_file()
            and relative.parts[0] not in (".jj", ".git", "drafts")
            and path.name != ".lock"
            and path.suffix in (".json", ".jsonl", ".ledger", ".prices")
        ):
            target = out / "ledger" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(norm(path.read_text()))
    for report in REPORTS:
        text = subprocess.check_output(
            ["hledger", "--no-conf", "-f", "expense_ledger.ledger", *report],
            cwd=ledger,
            text=True,
        )
        (
            out / ("hledger-" + "-".join(r.strip("-") for r in report) + ".txt")
        ).write_text(norm(text))
    with ExitStack() as stack:
        scratch = Path(stack.enter_context(tempfile.TemporaryDirectory(dir="/tmp")))
        dashboard = normalize(
            dashboard_outputs(
                ledger, scratch, environment={"DASHBOARD_TODAY": "2026-11-07"}
            ),
            (),
        )
        (out / "dashboard.json").write_text(
            norm(json.dumps(dashboard, indent=1, sort_keys=True, ensure_ascii=False))
            + "\n"
        )


def jj(ledger, *args):
    return subprocess.check_output(
        ["jj", "-R", str(ledger), "--ignore-working-copy", *args], text=True
    ).strip()


if __name__ == "__main__":
    main()
