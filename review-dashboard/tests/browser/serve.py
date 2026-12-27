"""Disposable browser-test host. Test controls never enter the production app."""

from datetime import datetime, timezone, timedelta
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "server"))
sys.path.insert(1, str(Path(__file__).resolve().parents[3] / "scripts/fixtures"))
from app import create_app
from settings import Settings
from agent import now
from fixture_seed import save_fixture
from format3_snapshot import install_snapshot, publish_snapshot
from format3_store import connect, pinned_export, revision
from ledger_lock import ledger_lock
from store import dump, empty_entry, posting
from account_metadata import complete
from answers import answer_extensions
import uvicorn

settings = Settings.from_env()
assert settings.ledger.resolve().is_relative_to(Path("/tmp").resolve())
assert settings.state_dir.is_relative_to(Path("/tmp").resolve())
assert settings.codex_home.is_relative_to(Path("/tmp").resolve())
assert Path(settings.codex).name == "fake-agent"
add_clock_shift = 0
fixed_add_time = None


def add_time():
    return (fixed_add_time or datetime.now(timezone.utc)) + timedelta(
        seconds=add_clock_shift
    )


app = create_app(
    settings,
    review_clock=lambda: datetime(2026, 11, 1, 12, tzinfo=timezone.utc),
    agent_clock=add_time,
)
from fastapi.responses import Response


# Hold native upload responses in the fixture host. WebKit's intercepted
# route.fetch multipart replay omits file bodies, so it cannot model this race.
upload_hold = None


@app.middleware("http")
async def hold_upload_responses(request, call_next):
    response = await call_next(request)
    held = upload_hold
    if (
        held
        and request.method == "POST"
        and "/api/drafts/" in request.url.path
        and request.url.path.endswith("/files")
    ):
        with held["mutex"]:
            selected = held["seen"] < held["count"]
            if selected:
                held["seen"] += 1
        if selected:
            import asyncio

            await asyncio.to_thread(held["release"].wait)
    return response


@app.post("/__test/hold-uploads")
def hold_uploads(body: dict):
    import threading

    global upload_hold
    if body.get("action") == "hold":
        assert upload_hold is None or upload_hold["release"].is_set()
        upload_hold = dict(
            count=body.get("count", 3),
            seen=0,
            mutex=threading.Lock(),
            release=threading.Event(),
        )
    elif body.get("action") == "release" and upload_hold:
        upload_hold["release"].set()
    return dict(held=upload_hold["seen"] if upload_hold else 0)


def update_settings(*args, **kwargs):
    """Fixture seeding finishes its data before the browser begins the scenario."""
    result = save_fixture(*args, **kwargs)
    assert app.state.data_refresh.wait_idle(120)
    return app.state.data_refresh.result(result)


def fixture_refresh(result):
    """Publish fixture commits made outside the production save service."""
    job = app.state.data_refresh
    job.retry()
    assert job.wait_idle(120)
    return job.result(result)


@app.post("/__test/data-refresh")
def data_refresh_control(body: dict):
    import threading

    job = app.state.data_refresh
    mode = body.get("mode", "status")
    if mode == "hold":
        assert job.wait_idle(120)
        release, entered = threading.Event(), threading.Event()
        original = job.runner

        def held(candidate):
            entered.set()
            assert release.wait(120), "Browser did not release the data rebuild"
            original(candidate)

        job._test_release, job._test_entered, job._test_original = (
            release,
            entered,
            original,
        )
        job.runner = held
    elif mode == "release" and hasattr(job, "_test_release"):
        job.runner = job._test_original
        job._test_release.set()
    elif mode == "retry":
        job.retry()
    elif mode == "fail":
        assert job.wait_idle(120)
        job._test_original = job.runner

        def failed(candidate):
            raise RuntimeError("Injected browser data build failure")

        job.runner = failed
        job.retry()
    elif mode == "wait":
        assert job.wait_idle(120)
    elif mode == "status" and job.runner is not getattr(
        job, "_test_original", job.runner
    ):
        # A save answers before the rebuild thread reaches the hold.
        job._test_entered.wait(30)
    return {
        **job.status(),
        "held": bool(
            getattr(job, "_test_entered", None) and job._test_entered.is_set()
        ),
    }


# Format 2 store and answer values (docs/STORE.md): every key present.
def meta(account, **values):
    """Account metadata written in full for its root."""
    return complete(account, values)


def store_entry(**values):
    return empty_entry(settings.ledger, **values)


def statement_row(**values):
    return {
        "end": None,
        "serial": None,
        "page": None,
        "source-page": None,
        "source-row": None,
        **values,
    }


def store_rule(day, description, postings, **values):
    from recurring import new_rule

    return new_rule(
        date=day,
        description=description,
        postings=postings,
        schedule={"every": "month", "from": day, "interval": 1, "anchor-day": None},
        **values,
    )


def origin(kind, words=None):
    return {"kind": kind, "words": words, "entry-ids": [], "came-back": False}


def card_summary(identity, account, start, end, source, purchases):
    return {
        "kind": "card",
        "id": identity,
        "account": account,
        "start": start,
        "end": end,
        "source": source,
        "previous-balance": "0.00",
        "purchases": purchases,
        "cash-advances": None,
        "credits": "0.00",
        "total-due": purchases,
        "rows": 1,
    }


def bank_member(**values):
    return {
        "reference": None,
        "balance": None,
        "entry-id": None,
        "review-candidates": [],
        **values,
    }


def answer_envelope(
    status="ready", *, question=None, entry=None, names=(), new_accounts=()
):
    """The agent's kebab-case answer."""
    return {
        "status": status,
        "question": question,
        "entry": entry,
        "new-accounts": list(new_accounts),
        "doubts": [],
        "attachment-names": list(names),
        "explanation": None,
    }


def answer_entry(description, postings, day="2026-11-02"):
    """An answer entry with the extensions this ledger asks the agent for."""
    entry = {
        "date": day,
        "status": "confirmed",
        "description": description,
        "references": None,
        "classification": None,
        "original-amount": None,
    }
    extensions = answer_extensions(settings.ledger)
    if extensions is not None:
        entry["extensions"] = extensions
    entry["notes"] = []
    entry["postings"] = [
        dict(
            account=p["account"],
            amount=p["amount"],
            commodity=p["commodity"],
            cost=p.get("cost"),
        )
        for p in postings
    ]
    return entry


config = Path(os.environ["EXPENSES_FAKE_CONFIG"])


def committed_originals():
    """The fixture's starting documents, keyed by path."""
    documents = stored()
    names = ("accounts.json", "card-statements.json", "forecast.json", "ledger.json")
    return {
        path: value
        for path, value in documents.items()
        if path.name in names or path.parent.name == "expenses"
    }


def stored(path=None):
    """Committed documents by absolute path, or one of them."""
    names = None if path is None else [path.relative_to(settings.ledger).as_posix()]
    _, documents = connect(settings.ledger).snapshot(names)
    documents = {settings.ledger / name: value for name, value in documents.items()}
    return documents if path is None else documents[path]


original = committed_originals()
with ledger_lock(settings.ledger):
    # Resets restore the store as it was before the server's first save.
    review_snapshot = publish_snapshot(
        settings.ledger, settings.state_dir / "review-snapshot"
    )


@app.post("/__test/ledger-file")
def ledger_file(path: str):
    """One committed ledger file, or a folder's file names, from an export of the store."""
    from fastapi.responses import Response

    with pinned_export(settings.ledger) as export:
        target = (export / path).resolve()
        assert target.is_relative_to(export.resolve())
        if target.is_dir():
            return sorted(file.name for file in target.iterdir())
        return Response(target.read_bytes(), media_type="application/octet-stream")


@app.post("/__test/last-change")
def last_change():
    """The newest saved change's number and message."""
    store = connect(settings.ledger)
    return store.change(int(revision(settings.ledger).rsplit("-", 1)[1]))


@app.post("/__test/gate")
def gate(body: dict):
    mode = body["state"]
    assert mode in ("ready", "signed out", "paused", "missing", "unavailable")
    # Serialize fixture configuration with the real startup/login checks. The
    # login watcher is exercised in gate unit tests; it must not join an older
    # check while this host changes the fake CLI's capabilities.
    app.state.agent_gate.close()
    app.state.agent_gate.stop.clear()
    program = Path(settings.codex)
    away = program.with_name("uninstalled-agent")
    if mode == "missing":
        program.rename(away)
    elif away.exists():
        away.rename(program)
    answer = answer_envelope("question", question="Which account did you pay from?")
    config.write_text(
        json.dumps(
            dict(
                version=f"9.9.{secrets.randbelow(10**9)}",
                steps=[dict(answer=answer)],
                signed_out=mode == "signed out",
                extra_tool="exec_command" if mode == "paused" else None,
                probe_fail=mode == "unavailable",
            )
        )
    )
    if body.get("check") is False:
        return app.state.agent_gate.status()
    try:
        app.state.agent_gate.require_ready()
    except ValueError:
        pass
    return app.state.agent_gate.status()


def clear_workflow_folders():
    drafts, statements = app.state.drafts, app.state.statements

    def clear():
        # The agent lane's slot: a running agent finishes (and exits) before its folder goes.
        with app.state.worker.agent_slot:
            # Its last commit may have left an audit line after this worker's own flush.
            app.state.worker.flush_audits()
            clear_folders()

    def clear_folders():
        with drafts.mutex, statements.mutex:
            pending = drafts.all(include_discarded=True)
            sessions = statements.all()
            assert not any(item.get("audit_pending") for item in [*pending, *sessions])
            for draft in pending:
                shutil.rmtree(drafts.folder(draft["id"]))
            for session in sessions:
                shutil.rmtree(statements.folder(session["id"]))

    # The FIFO worker flushes audits before picking its next job. Delete on
    # that worker, after any agent run, so runs finish writing outside the store mutexes.
    app.state.worker.call(clear, kind="browser-reset-workflows")


@app.post("/__test/drafts")
def seed_drafts(body: dict):
    clear_workflow_folders()
    drafts, statements = app.state.drafts, app.state.statements
    with drafts.mutex, statements.mutex:
        if body.get("empty"):
            return dict(attention=0, ids=[])
        states = (
            ["question", "failed"]
            if body["persona"] == "asha"
            else ["question"]
            if body["persona"] == "sam"
            else ["question", "question", "failed"]
        )
        ids = []
        for i, state in enumerate([*states, "working"]):
            draft = drafts.create(
                [
                    "Juniper Table · needs charged amount",
                    "Paper Kite Market · payment account",
                    "Cedar Taxi",
                    "Lantern Printworks",
                ][i]
            )
            draft.update(
                state=state,
                saved_at=now(),
                error="Connection interrupted." if state == "failed" else None,
            )
            if state == "question":
                draft["questions"] = [
                    dict(question="Which account did you pay from?", answer=None)
                ]
            if state == "working":
                draft["text"] = "Lantern Printworks · reading receipt"
            drafts.put(draft)
            ids.append(draft["id"])
        if body["persona"] == "jordan":
            statements.put(
                dict(
                    id=secrets.token_hex(16),
                    state="review",
                    original_name="lumen-october.pdf",
                    created_at=now(),
                    error=None,
                    waiting=None,
                    plan=dict(items=[], counts={}, unmatched=[]),
                )
            )
        return dict(attention=len(states) + (body["persona"] == "jordan"), ids=ids)


@app.post("/__test/add-statement-state")
def add_statement_state(body: dict):
    assert body["state"] in ("reading", "found", "applied")
    s = dict(
        id=secrets.token_hex(16),
        state=body["state"],
        original_name="Fictional-statement.csv",
        created_at=now(),
        queued_at=now(),
        waiting="Reading fixture" if body["state"] == "reading" else None,
        error=None,
    )
    app.state.statements.put(s)
    return dict(id=s["id"], type="statement")


@app.post("/__test/add-clock")
def add_clock(body: dict):
    global add_clock_shift, fixed_add_time
    add_clock_shift = body.get("seconds", 0)
    assert add_clock_shift in (0, 1860)
    fixed_add_time = (
        datetime(2026, 11, 2, 12, tzinfo=timezone.utc) if body.get("fixed") else None
    )
    return dict(ok=True)


@app.post("/__test/add-pause")
def add_pause(body: dict):
    if body.get("enabled"):
        app.state.worker.pause.fail("usage_limit", reason="Fictional usage limit")
    else:
        app.state.worker.pause.success()
    return dict(ok=True)


@app.post("/__test/blank-pdf")
def blank_pdf():
    from pypdf import PdfWriter
    import io

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    output = io.BytesIO()
    writer.write(output)
    return Response(output.getvalue(), media_type="application/pdf")


attachment_retry_hold = None


@app.post("/__test/attachment-timeouts")
def attachment_timeouts(body: dict):
    from dataclasses import replace
    import threading

    global attachment_retry_hold
    worker = app.state.worker
    if body.get("action"):
        if body["action"] == "arm":
            attachment_retry_hold["armed"] = True
        if body["action"] == "release":
            attachment_retry_hold["release"].set()
            worker.next_work = attachment_retry_hold["next_work"]
            worker.settings = worker.pause.primary = settings
        return dict(held=attachment_retry_hold["held"].is_set())
    # Each fake child really waits until our one-second deadline kills it.
    # Both the model call and the worker’s failure message need the test deadline.
    worker.settings = worker.pause.primary = replace(settings, timeout=1)
    config.write_text(
        json.dumps(
            {
                "steps": [dict(kind="timeout")] * 4
                + [
                    dict(
                        answer={
                            "status": "not_expense",
                            "question": None,
                            "entry": None,
                            "new-accounts": [],
                            "doubts": [],
                            "attachment-names": [],
                            "explanation": "Fictional offline note",
                        }
                    )
                ]
            }
        )
    )
    config.with_suffix(".count").unlink(missing_ok=True)
    drafts = app.state.drafts
    draft = drafts.create("Fictional document timed out")
    draft.update(state="queued", saved_at=now(), queued_at=now())
    hold = dict(
        armed=False,
        held=threading.Event(),
        release=threading.Event(),
        next_work=worker.next_work,
    )
    attachment_retry_hold = hold

    def next_work(lane):
        # Hold the agent lane as it picks the retry, between the two attempts.
        current = drafts.get(draft["id"])
        if (
            lane != "line"
            and hold["armed"]
            and current["state"] == "queued"
            and current.get("consecutive_timeouts") == 1
        ):
            hold["held"].set()
            assert hold["release"].wait(60), "Browser did not release the held retry"
        return hold["next_work"](lane)

    worker.next_work = next_work
    drafts.put(draft)
    worker.wake.set()
    return dict(id=draft["id"])


@app.post("/__test/attachment-receipt-failed")
def attachment_receipt_failed():
    from PIL import Image
    from replacements import entry_hash
    from corrections import wire_entry
    from copy import deepcopy

    docs = stored(settings.ledger / "data/accounts.json")
    accounts = docs["accounts"]
    currency = stored(settings.ledger / "ledger.json")["defaultCurrency"]
    pay = next(
        a
        for a, m in accounts.items()
        if m.get("kind") in ("bank", "cash", "wallet") and m.get("currency") == currency
    )
    code = accounts[pay]["currency"]
    expense = next(a for a in accounts if a.startswith("Expenses:"))
    entry = store_entry(
        id=secrets.token_hex(8),
        date="2026-10-30",
        status="confirmed",
        description="Fictional saved receipt payment",
        postings=[posting(expense, "100.00", code), posting(pay, "-100.00", code)],
    )
    name = "Bills/Fictional-review-receipt.png"
    entry["evidence"] = [name]
    path = settings.ledger / "data/expenses/2026.json"
    rows = stored(path)
    rows.append(entry)
    rows.sort(key=lambda e: e["date"])
    image = io.BytesIO()
    Image.new("RGB", (32, 32), "white").save(image, format="PNG")
    update_settings(
        settings,
        lambda: {path: rows},
        dict(receipt=True),
        "Fictional saved receipt payment",
        files={settings.ledger / name: image.getvalue()},
    )
    drafts = app.state.drafts
    d = drafts.create(
        "Fictional saved receipt payment",
        pieces=dict(
            fields=dict(
                amount=dict(source="typed", value="100"),
                currency=dict(source="typed", value=code),
            )
        ),
    )
    d.update(
        state="added",
        saved_at=now(),
        completed_at=now(),
        result=dict(entry_id=entry["id"], sources=[name]),
        receipt_reading=dict(
            state="failed",
            entry_id=entry["id"],
            sources=[name],
            consecutive_timeouts=3,
            queued_at=now(),
            message="Your payment is saved; no receipt details were changed.",
        ),
    )
    drafts.put(d)
    fix = drafts.create("Fictional resolved proposal")
    fix.update(
        state="failed",
        error="Old timeout",
        ledger_fix=dict(
            state="resolved", title="Fictional finding", summary="The check passed"
        ),
        correction=dict(
            entry_id=entry["id"],
            version=entry_hash(entry),
            before=deepcopy(entry),
            sources=[name],
            locked=False,
        ),
        hand_form=wire_entry(settings, entry),
    )
    drafts.put(fix)
    return dict(
        id=d["id"], fix=fix["id"], entry_id=entry["id"], entry=entry, evidence=name
    )


@app.post("/__test/edit-intent")
def edit_intent(body: dict):
    with app.state.drafts.mutex:
        draft = app.state.drafts.get(body["id"])
        assert draft.get("correction")
        if body["mode"] == "expire":
            assert draft.get("claim")
            draft["claim"]["expires_at"] = "2000-01-01T00:00:00+00:00"
        else:
            assert body["mode"] == "failed" and draft.get("ledger_fix")
            draft.update(state="failed", error="Fictional proposal timed out")
            draft["ledger_fix"].update(
                state="failed", message="Fictional proposal timed out"
            )
        app.state.drafts.put(draft)
        return dict(id=draft["id"])


@app.post("/__test/add-result")
def add_result(body: dict):
    drafts = app.state.drafts
    with drafts.mutex:
        draft = (
            drafts.get(body["id"])
            if body.get("id")
            else drafts.create(body.get("text", "Copper Finch meal"))
        )
        state = body.get("state", "working")
        assert state in ("working", "added", "question", "failed")
        draft.update(
            state=state,
            saved_at=now(),
            error="The file could not be read. Your draft is kept."
            if state == "failed"
            else None,
        )
        if state == "added":
            currency = stored(settings.ledger / "ledger.json")["defaultCurrency"]
            draft.update(
                completed_at=now(),
                result=dict(
                    outcome="not_expense",
                    description="Copper Finch meal",
                    explanation="This file is a note, with no payment.",
                )
                if body.get("not_expense")
                else dict(
                    outcome="ready",
                    description="Copper Finch meal",
                    total=f"18.60 {currency}",
                ),
            )
        if state == "question":
            draft["questions"] = [
                dict(question="Which account did you pay from?", answer=None)
            ]
        if body.get("prepared"):
            accounts = stored(settings.ledger / "data/accounts.json")["accounts"]
            expense = next(a for a in accounts if a.startswith("Expenses:"))
            account = next(a for a, m in accounts.items() if m.get("kind") == "bank")
            code = accounts[account]["currency"]
            first = answer_entry(
                "Copper Finch meal",
                [posting(expense, "18.60", code), posting(account, "-18.60", code)],
            )
            draft.update(
                state="queued",
                queued_at=now(),
                proposal=answer_envelope(
                    "question",
                    question="Which day was the purchase?",
                    entry=dict(first=first, second=dict(first, date="2026-11-03")),
                ),
            )
            app.state.worker.wake.set()
        if body.get("pending_question"):
            assert state == "working"
            draft["proposal"] = answer_envelope(
                "question", question="Which account did you pay from?"
            )
        drafts.put(draft)
        return dict(id=draft["id"], type="draft")


@app.post("/__test/openings")
def openings(body: dict):
    assert os.environ["BROWSER_PERSONA"] == "empty"
    if body["enabled"]:
        manifest = {**original[settings.ledger / "ledger.json"]}
        accounts = stored(settings.ledger / "data/accounts.json")["accounts"]
        rows = []
        for i, (label, amount) in enumerate(
            [
                ("Alder Checking", "1840.25"),
                ("Meadow Savings", "4650.00"),
                ("Lumen Card", "-337.50"),
            ],
            1,
        ):
            account = next(
                name for name, meta in accounts.items() if meta.get("label") == label
            )
            from decimal import Decimal

            rows.append(
                store_entry(
                    id=f"{i:016x}",
                    date=manifest["startDate"],
                    description=label + " opening balance",
                    postings=[
                        posting(
                            account,
                            amount,
                            "USD",
                            assertion=dict(amount=amount, commodity="USD"),
                        ),
                        posting(
                            "Equity:Opening Balances", str(-Decimal(amount)), "USD"
                        ),
                    ],
                )
            )
        changes = {settings.ledger / "data/expenses/2026.json": rows}
    else:
        changes = original
    return update_settings(
        settings,
        lambda: changes,
        dict(openings=body["enabled"]),
        "Browser fixture opening balances",
    )


@app.post("/__test/scenario")
def scenario(body: dict):

    documents = stored(settings.ledger / "data/accounts.json")
    accounts = documents["accounts"]
    original_card = next(a for a, m in accounts.items() if m.get("kind") == "card")
    currency = accounts[original_card]["currency"]
    account = next(
        (a for a in accounts if a.startswith("Liabilities:Credit Cards:Workflow ")),
        "Liabilities:Credit Cards:Workflow " + secrets.token_hex(4),
    )
    workflow_new = account not in accounts
    accounts[account] = meta(
        account,
        kind="card",
        currency=currency,
        label=accounts[original_card].get("label") or "Workflow Card",
        statement=dict(reader="example-card-pdf", identifier="9001"),
    )
    foreign = "EUR" if currency != "EUR" else "GBP"
    expense = next(a for a in accounts if a.startswith("Expenses:"))
    source = next(a for a, m in accounts.items() if m.get("kind") == "bank")
    destination = next(
        (
            a
            for a, m in accounts.items()
            if m.get("kind") == "bank" and m["currency"] != accounts[source]["currency"]
        ),
        None,
    )
    changed = workflow_new
    for code in (foreign, currency):
        if code not in documents["commodities"]:
            documents["commodities"].append(code)
            changed = True
    if not destination:
        destination = "Assets:Bank:Willow Transfer"
        accounts[destination] = meta(
            destination, kind="bank", currency=foreign, label="Willow Transfer"
        )
        changed = True
    if changed:
        changes = {settings.ledger / "data/accounts.json": documents}
        if workflow_new:
            path = settings.ledger / "data/expenses/2026.json"
            rows = stored(path)
            if not any(
                p["account"] == destination
                for file, rows in stored().items()
                if file.parent.name == "expenses"
                for row in rows
                for p in row["postings"]
            ):
                rows.append(
                    store_entry(
                        id=secrets.token_hex(8),  # A reset retires the last one.
                        date="2026-11-01",
                        description="Workflow destination opening",
                        postings=[
                            posting(
                                destination, "0.00", accounts[destination]["currency"]
                            ),
                            posting(
                                "Equity:Opening Balances",
                                "0.00",
                                accounts[destination]["currency"],
                            ),
                        ],
                    )
                )
            rows.append(
                store_entry(
                    id=secrets.token_hex(8),
                    date="2026-11-01",
                    description="Workflow card opening",
                    postings=[
                        posting(account, "0.00", currency),
                        posting("Equity:Opening Balances", "0.00", currency),
                    ],
                )
            )
            changes[path] = sorted(rows, key=lambda row: row["date"])
        update_settings(
            settings,
            lambda: changes,
            dict(fixture=True),
            "Browser currency workflow accounts",
        )
    answer = answer_envelope(
        names=[body["attachment"] + "-" + account.split()[-1]]
        if body.get("attachment")
        else [],
        entry=answer_entry(
            "Copper Finch Café",
            [posting(expense, "18.60", currency), posting(account, "-18.60", currency)],
        ),
    )
    mode = body["mode"]
    if mode == "missing-kind":
        answer["entry"]["postings"][1]["account"] = "Personal:Travel:Holiday"
        answer["new-accounts"] = ["Personal:Travel:Holiday"]
    if mode == "new-root":
        answer["entry"]["postings"][0]["account"] = "Shared:Accounts Receivable:Finch"
        answer["new-accounts"] = ["Shared:Accounts Receivable:Finch"]
    if mode == "question":
        answer.update(
            status="question", question="Which account did you pay from?", entry=None
        )
    elif mode == "conversion":
        answer.update(status="question", question="How much was charged?")
        answer["entry"].update(
            description="Juniper Table",
            **{"original-amount": dict(amount="46.80", commodity=foreign)},
        )
        answer["entry"]["postings"][0].update(amount="46.80", commodity=foreign)
        answer["entry"]["postings"][1]["amount"] = "0.00"
    elif mode == "transfer":
        answer.update(status="question", question="How much arrived?")
        answer["entry"]["description"] = "Move money between accounts"
        answer["entry"]["postings"] = [
            dict(
                account=source,
                amount="-1000.00",
                commodity=accounts[source]["currency"],
                cost=None,
            ),
            dict(
                account=destination,
                amount="0.00",
                commodity=accounts[destination]["currency"],
                cost=None,
            ),
        ]
    data = json.loads(config.read_text())
    data["steps"] = [dict(kind="exit")] if mode == "failure" else [dict(answer=answer)]
    config.write_text(json.dumps(data))
    config.with_suffix(".count").unlink(missing_ok=True)
    return dict(
        account=account,
        currency=currency,
        foreign=foreign,
        source=source,
        destination=destination,
        sourceLabel=accounts[source].get("label") or source.split(":")[-1],
        destinationLabel=accounts[destination].get("label")
        or destination.split(":")[-1],
        sourceCurrency=accounts[source]["currency"],
        destinationCurrency=accounts[destination]["currency"],
    )


@app.post("/__test/reset-workflows")
def reset_workflows():
    clear_workflow_folders()
    install_store(review_snapshot)
    return fixture_refresh(dict(reset=True))


@app.post("/__test/reset-review")
def reset_review():
    install_store(review_snapshot)
    return fixture_refresh(dict(reset=True))


def install_store(snapshot):
    """Install a store snapshot on the FIFO worker. Its retained store handle closes before the
    database file is replaced and reopens once afterwards, as at startup."""
    import ledger_writer
    from format3_server import initialize

    state = app.state

    def restore():
        assert state.data_refresh.wait_idle(120) and state.ledger_check.wait_idle(120)
        ledger_writer._thread.backend = None
        with ledger_lock(settings.ledger):
            install_snapshot(snapshot, settings.ledger, replacing=True)
        initialize(
            settings.ledger,
            state.drafts,
            retention=state.retention,
            statements=state.statements,
            retain_handle=True,
        )

    state.worker.call(restore, kind="browser-reset-review")
    # The installed store has its own history: its first passing check becomes the last good one.
    state.ledger_check.path.unlink(missing_ok=True)
    state.ledger_check.request("restored store")
    assert state.ledger_check.wait_idle(120)


@app.post("/__test/receipt")
def receipt_file():
    from fastapi.responses import Response
    from PIL import Image
    import io

    output = io.BytesIO()
    Image.new("RGB", (64, 64), "orange").save(output, format="PNG")
    return Response(output.getvalue(), media_type="image/png")


@app.post("/__test/statement")
def statement_file(
    currency: str,
    foreign: str,
    identifier: str = "5678",
    locked: bool = False,
    bad: bool = False,
):
    from fastapi.responses import Response

    sys.path.insert(0, str(settings.application / "review-dashboard/server/tests"))
    from statement_fixtures import statement_pdf

    assert (
        currency.isalpha()
        and len(currency) == 3
        and foreign.isalpha()
        and len(foreign) == 3
    )
    text = f"""Example Card Statement
Statement currency: {currency}
Statement period: 2026-11-01 to 2026-11-28
Card last four digits: {identifier}
Previous balance: 0.00
Purchases: 78.47
Cash advances: 0.00
Credits: 0.00
Total due: 78.47
Minimum due: 7.85
Due date: 2026-12-15
Date | Serial | Description | Amount | Direction | Foreign amount | Currency
2026-11-02 | WF-001 | Juniper Table | 51.62 | Debit | 46.80 | {foreign}
2026-11-03 | WF-002 | Copper Finch Café | 18.60 | Debit | |
2026-11-04 | WF-003 | Cloudberry Music | 8.25 | Debit | |
""".replace("Café", "Cafe")
    if bad:
        text = text.replace("Purchases: 78.47", "Purchases: 79.47")
    content = statement_pdf(text)
    if locked:
        from pypdf import PdfReader, PdfWriter
        import io

        writer = PdfWriter()
        for page in PdfReader(io.BytesIO(content)).pages:
            writer.add_page(page)
        writer.encrypt("fictional-passphrase")
        output = io.BytesIO()
        writer.write(output)
        content = output.getvalue()
    return Response(content, media_type="application/pdf")


@app.post("/__test/reader-scenario")
def reader_scenario(body: dict):
    from decimal import Decimal

    extension = body["extension"]
    assert extension in ("csv", "xlsx", "xls")
    documents = stored(settings.ledger / "data/accounts.json")
    currency = stored(settings.ledger / "ledger.json")["defaultCurrency"]
    tag = body.get("tag", "development")
    assert (
        isinstance(tag, str)
        and len(tag) < 100
        and all(c.isalnum() or c == "-" for c in tag)
    )
    account = "Assets:Bank:Statement Workflow " + tag + " " + extension
    documents["accounts"][account] = meta(
        account,
        kind="bank",
        currency=currency,
        label="Statement Workflow",
        statement=dict(
            reader="generic-csv" if extension == "csv" else "generic-sheet",
            options=dict(
                header_row=2,
                sheet="Activity",
                columns=dict(
                    date="Date",
                    description="Description",
                    debit="Debit",
                    credit="Credit",
                    balance="Balance",
                    reference="Reference",
                ),
                period=dict(start="2026-10-28", end="2026-11-28"),
            ),
        ),
    )
    manifest = stored(settings.ledger / "ledger.json")
    manifest["startDate"] = "2026-11-01"
    changes = {
        settings.ledger / "data/accounts.json": documents,
        settings.ledger / "ledger.json": manifest,
    }
    if body.get("matching"):
        category = "Expenses:Statement Workflow"
        documents["accounts"].setdefault(category, meta(category))
        documents["accounts"].setdefault("Equity:Opening Balances", {})
        year = settings.ledger / "data/expenses/2026.json"
        seed = [
            store_entry(
                id=secrets.token_hex(8),
                date=day,
                description=description,
                postings=[
                    posting(account, amount, currency),
                    posting(other, f"{-Decimal(amount):.2f}", currency),
                ],
            )
            for day, description, amount, other in [
                (
                    "2026-11-01",
                    "Statement opening",
                    "1000.00",
                    "Equity:Opening Balances",
                ),
                ("2026-11-02", "Paper Kite Market", "-24.50", category),
                ("2026-11-06", "Invitations", "-15.00", category),
            ]
        ]
        if body.get("pending_match"):
            seed[1]["status"] = "pending"
        changes[year] = sorted(stored(year) + seed, key=lambda e: e["date"])
    update_settings(
        settings,
        lambda: changes,
        dict(reader=True),
        "Fictional statement reader account",
    )
    return dict(
        account=account,
        currency=currency,
        reader="Generic CSV" if extension == "csv" else "Generic spreadsheet",
    )


@app.post("/__test/reader-file")
def reader_file(extension: str):
    from fastapi.responses import Response
    import io
    import csv

    assert extension in ("csv", "xlsx", "xls")
    rows = [
        ["Fictional account export"],
        ["Date", "Description", "Debit", "Credit", "Balance", "Reference"],
        ["2026-10-31", "Covered Fable purchase", "50.00", "", "1000.00", "WF-BANK-OLD"],
        ["2026-11-02", "Paper Kite Market", "24.50", "", "975.50", "WF-BANK-001"],
        ["2026-11-03", "Lantern Printworks", "15.00", "", "960.50", "WF-BANK-002"],
        ["2026-11-04", "Fable refund", "", "4.50", "965.00", "WF-BANK-003"],
    ]
    if extension == "csv":
        output = io.StringIO()
        csv.writer(output).writerows(rows)
        return Response(output.getvalue().encode(), media_type="text/csv")
    output = io.BytesIO()
    if extension == "xlsx":
        import openpyxl

        book = openpyxl.Workbook()
        sheet = book.active
        sheet.title = "Activity"
        for row in rows:
            sheet.append(row)
        book.save(output)
    else:
        import xlwt

        book = xlwt.Workbook()
        sheet = book.add_sheet("Activity")
        for r, row in enumerate(rows):
            for c, value in enumerate(row):
                sheet.write(r, c, value)
        book.save(output)
    return Response(output.getvalue(), media_type="application/octet-stream")


@app.post("/__test/agent-statement-scenario")
def agent_statement_scenario(body: dict):
    sys.path.insert(0, str(settings.application / "review-dashboard/server/tests"))
    from cited_statement_fixtures import answer

    currency = stored(settings.ledger / "ledger.json")["defaultCurrency"]
    tag = body["tag"]
    assert (
        isinstance(tag, str)
        and len(tag) < 100
        and all(c.isalnum() or c == "-" for c in tag)
    )
    account = "Assets:Deposits:Agent Export " + tag
    documents = stored(settings.ledger / "data/accounts.json")
    documents["accounts"][account] = meta(
        account, kind="bank", currency=currency, label="Agent Export"
    )
    manifest = stored(settings.ledger / "ledger.json")
    manifest["startDate"] = "2026-01-01"
    update_settings(
        settings,
        lambda: {
            settings.ledger / "data/accounts.json": documents,
            settings.ledger / "ledger.json": manifest,
        },
        dict(reader=True),
        "Fictional unmapped statement account",
    )
    data = json.loads(config.read_text())
    data["steps"] = [dict(answer=answer(currency))]
    config.write_text(json.dumps(data))
    config.with_suffix(".count").unlink(missing_ok=True)
    app.state.worker.pause.success()
    return dict(account=account, currency=currency)


@app.post("/__test/agent-statement-file")
def agent_statement_file():
    sys.path.insert(0, str(settings.application / "review-dashboard/server/tests"))
    from cited_statement_fixtures import file_bytes

    currency = stored(settings.ledger / "ledger.json")["defaultCurrency"]
    return Response(file_bytes(currency, "csv"), media_type="text/csv")


@app.post("/__test/early-card-scenario")
def early_card_scenario(body: dict):
    """Disposable card purchases made before their posting period, never a model."""
    import base64
    import csv
    import io

    sys.path.insert(0, str(settings.application / "review-dashboard/server/tests"))
    from statement_fixtures import TEXT, statement_pdf
    from cited_statement_fixtures import table, answer

    currency = stored(settings.ledger / "ledger.json")["defaultCurrency"]
    tag = body["tag"]
    assert (
        isinstance(tag, str)
        and len(tag) < 100
        and all(c.isalnum() or c == "-" for c in tag)
    )
    use_agent = body.get("agent", False)
    account = (
        "Liabilities:Cards:Early Purchases "
        + tag
        + (" agent" if use_agent else " reader")
    )
    documents = stored(settings.ledger / "data/accounts.json")
    documents["accounts"][account] = meta(
        account,
        kind="card",
        currency=currency,
        label="Early Purchases",
        statement=None
        if use_agent
        else dict(reader="example-card-pdf", identifier="9771"),
    )
    update_settings(
        settings,
        lambda: {settings.ledger / "data/accounts.json": documents},
        dict(reader=True),
        "Fictional early card account",
    )
    if use_agent:
        rows = table(currency)
        rows[0][1] = "2026-11-01"
        rows[0][3] = "2026-11-28"
        rows[3][1] = "108.00"
        reading = answer(currency)
        reading["balanceStyle"] = "debt"
        reading["closingBalance"]["value"] = "108.00"
        reading["periodStart"]["value"] = "2026-11-01"
        reading["periodEnd"]["value"] = "2026-11-28"
        for index, (day, balance) in enumerate(
            [("2026-10-31", "110.00"), ("2026-10-29", "108.00")]
        ):
            rows[index + 7][0] = day
            rows[index + 7][3] = balance
            reading["rows"][index]["date"]["value"] = day
            reading["rows"][index]["balance"]["value"] = balance
        output = io.StringIO()
        csv.writer(output).writerows(rows)
        content = output.getvalue().encode()
        data = json.loads(config.read_text())
        data["steps"] = [dict(answer=reading)]
        config.write_text(json.dumps(data))
        config.with_suffix(".count").unlink(missing_ok=True)
        app.state.worker.pause.success()
    else:
        content = statement_pdf(
            TEXT.replace("2026-01-01 to 2026-01-28", "2026-11-01 to 2026-11-28")
            .replace("2026-01-02", "2026-10-31")
            .replace("2026-01-03", "2026-10-29")
            .replace("5678", "9771")
            .replace("2.00 | USD", " | ")
        )
    return dict(
        account=account, currency=currency, content=base64.b64encode(content).decode()
    )


@app.post("/__test/finish")
def finish_controls(body: dict):
    worker = app.state.worker
    if body.get("clear"):
        worker.pause.success()
        worker.wake.set()
        return dict(ok=True)
    worker.pause.fail("usage_limit")
    draft = app.state.drafts.create("Copper Finch Café, finish by hand")
    form = json.loads(config.read_text())["steps"][0]["answer"]
    draft.update(
        state="queued" if body.get("queued") else "failed",
        queued_at=now(),
        saved_at=now(),
        last_proposal=form,
        error="Usage limit",
        failure_kind="usage_limit",
    )
    app.state.drafts.put(draft)
    return dict(id=draft["id"])


def fixture_rules(rules):
    if os.environ.get("BROWSER_LARGE") != "1":
        return rules
    # The generated history already links payments to its rules.
    existing = stored(settings.ledger / "data/forecast.json")
    fixture_ids = {rule["id"] for rule in rules}
    return [*(rule for rule in existing if rule["id"] not in fixture_ids), *rules]


@app.post("/__test/rules")
def recurring_controls(body: dict):
    from copy import deepcopy
    from audit import event

    currency = stored(settings.ledger / "ledger.json")["defaultCurrency"]
    declarations = stored(settings.ledger / "data/accounts.json")
    accounts = declarations["accounts"]
    pay = next(
        a
        for a, m in accounts.items()
        if m.get("kind") == "bank" and m["currency"] == currency
    )
    foreign = (
        "USD" if body.get("plannedReceipt") else "EUR" if currency != "EUR" else "GBP"
    )
    if foreign not in declarations["commodities"]:
        declarations["commodities"].append(foreign)
    accounts["Equity:Rule Unassigned"] = {}
    rules = []
    labels = [
        "Birch rent",
        "Clover music",
        "Clover lessons",
        "Fable support",
        "Lantern journal",
        "Cedar archive",
        "Fern rent",
        "Hawthorn dues",
        "Iris cover",
        "Juniper ended",
    ]
    for i, label in enumerate(labels, 1):
        category = "Expenses:Rule Workflow:" + label
        accounts[category] = meta(category)
        amount = [
            "100.00",
            "40.00",
            "41.00",
            "15.00",
            "10.00",
            "20.00",
            "60.00",
            "30.00",
            "25.00",
            "18.00",
        ][i - 1]
        day = (
            "2026-11-02"
            if i in (1, 8)
            else "2026-11-01"
            if i in (7, 9)
            else "2026-11-15"
        )
        r = store_rule(
            day,
            label,
            [posting(category, amount, currency), posting(pay, "-" + amount, currency)],
            id=f"f00000000000a{i:03x}",
            lifecycle="paused" if i == 6 else "ended" if i == 10 else "active",
            origin=origin("owner"),
        )
        if i == 4:
            r["postings"][-1]["account"] = "Equity:Rule Unassigned"
        if i == 5:
            cost = "1000.00" if body.get("plannedReceipt") else "12.00"
            r["postings"][0].update(
                commodity=foreign,
                cost=dict(amount=cost, commodity=currency, per="total"),
            )
            r["postings"][-1]["amount"] = "-" + cost
        rules.append(r)
    if body.get("investment"):
        destination = "Assets:Rule Reserve"
        accounts[destination] = meta(
            destination,
            kind="investment",
            currency=currency,
            label="Retirement Reserve",
        )
        rules.append(
            store_rule(
                "2026-11-15",
                "SIP contribution",
                [
                    posting(destination, "5000.00", currency),
                    posting(pay, "-5000.00", currency),
                ],
                id="f00000000000b001",
                origin=origin("owner"),
            )
        )
        rules.append(
            store_rule(
                "2026-11-20",
                "Reserve withdrawal",
                [
                    posting(destination, "-200.00", currency),
                    posting(pay, "200.00", currency),
                ],
                id="f00000000000b002",
                origin=origin("owner"),
            )
        )
    path = settings.ledger / "data/expenses/2026.json"
    rows = stored(path)
    stale = rules[6]
    rows.append(
        store_entry(
            id="000000000000a001",
            date="2026-11-01",
            description=stale["description"],
            postings=deepcopy(stale["postings"]),
        )
    )
    # Weak history is a proposal; dismissal must survive reload.
    for tag in ("Mallow workshop", "Olive workshop"):
        category = "Expenses:Rule Workflow:" + tag
        accounts[category] = meta(category)
        for i, day in enumerate(("2026-09-03", "2026-10-22")):
            rows.append(
                store_entry(
                    id=f"000000000000a{(2 if tag.startswith('Mallow') else 4) + i:03x}",
                    date=day,
                    description=tag,
                    postings=[
                        posting(category, "12.00", currency),
                        posting(pay, "-12.00", currency),
                    ],
                )
            )
    rows.sort(key=lambda r: r["date"])
    # A rule made automatically with an outstanding review proposal.
    automatic = rules[8]
    automatic["origin"] = origin("subscription-words", "annual cover subscription")
    proposal = event(
        "rule-review",
        rule_id=automatic["id"],
        rule_verdict="propose-removal",
        reason="The owner should check whether this cover is still needed.",
        reviewer="Offline fixture reviewer",
    )
    forecast = settings.ledger / "data/forecast.json"
    changes = {
        settings.ledger / "data/accounts.json": declarations,
        forecast: fixture_rules(rules),
        path: rows,
    }
    update_settings(
        settings,
        lambda: changes,
        dict(rules=True),
        "Fictional recurring browser rules",
        events=[proposal],
    )
    # Configure only the existing offline fake, with a complete balanced payment.
    mode = body.get("agent", "automatic")
    if mode == "paused":
        template = rules[5]
        description = template["description"]
        postings = deepcopy(template["postings"])
    else:
        category = "Expenses:Rule Workflow:New membership"
        declarations["accounts"][category] = meta(category)
        update_settings(
            settings,
            lambda: {settings.ledger / "data/accounts.json": declarations},
            dict(category=True),
            "Fictional recurring agent category",
        )
        description = "Pine studio"
        postings = [
            posting(category, "22.00", currency),
            posting(pay, "-22.00", currency),
        ]
    answer = answer_envelope(entry=answer_entry(description, postings))
    data = json.loads(config.read_text())
    data["steps"] = [dict(answer=answer)]
    config.write_text(json.dumps(data))
    config.with_suffix(".count").unlink(missing_ok=True)
    return dict(currency=currency, pay=pay, foreign=foreign, rules=rules)


@app.post("/__test/rule-agent")
def rule_agent(body: dict):

    rule = next(
        r
        for r in stored(settings.ledger / "data/forecast.json")
        if r["description"] == "Cedar archive"
    )
    answer = answer_envelope(entry=answer_entry(rule["description"], rule["postings"]))
    data = json.loads(config.read_text())
    data["steps"] = [dict(answer=answer)]
    config.write_text(json.dumps(data))
    config.with_suffix(".count").unlink(missing_ok=True)
    return dict(ok=True)


@app.post("/__test/receipt-answer")
def receipt_answer(body: dict):
    if body.get("release"):
        config.with_suffix(".progress").write_text("finish")
        return dict(released=True)

    currency = (
        body.get("currency")
        or stored(settings.ledger / "ledger.json")["defaultCurrency"]
    )
    answer = dict(
        read_ok=True,
        payment_references=["willow-receipt-reference"],
        merchant_order_ids=None,
        payment_datetime=None,
        payee="Willow recipient",
        date=body.get("date"),
        amount=body.get("amount", "120.00"),
        currency=currency,
        paying_account=None,
        notes=["Printed receipt details"],
    )
    step = dict(answer=answer)
    if body.get("hold"):
        config.with_suffix(".progress").write_text("hold")
        step.update(progress=True, hold_progress=True)
    data = json.loads(config.read_text())
    data["steps"] = [step]
    config.write_text(json.dumps(data))
    config.with_suffix(".count").unlink(missing_ok=True)
    return dict(ok=True)


@app.post("/__test/correction-statement")
def correction_statement(body: dict):

    currency = stored(settings.ledger / "ledger.json")["defaultCurrency"]
    declarations = stored(settings.ledger / "data/accounts.json")
    account = "Liabilities:Correction Card"
    category = "Expenses:Correction Workshop"
    declarations["accounts"].update(
        {
            account: meta(
                account, kind="card", currency=currency, label="Correction Card"
            ),
            category: meta(category),
            "Equity:Opening Balances": {},
        }
    )
    source = "Bills/2026-11-01/Correction-Statement.pdf"
    path = settings.ledger / source
    entry = store_entry(
        id="000000000000d001",
        date="2026-11-01",
        description="Willow statement workshop",
        evidence=[source],
        statement=statement_row(end="2026-11-01", serial="COR-1", page=1),
        postings=[
            posting(category, "10.00", currency),
            posting(account, "-10.00", currency),
        ],
    )
    opening = store_entry(
        id="000000000000d002",
        date="2026-11-01",
        description="Correction card opening",
        postings=[
            posting(account, "0.00", currency),
            posting("Equity:Opening Balances", "0.00", currency),
        ],
    )
    rows = stored(settings.ledger / "data/expenses/2026.json") + [opening, entry]
    rows.sort(key=lambda e: e["date"])
    summaries = stored(settings.ledger / "data/card-statements.json") + [
        card_summary(
            "000000000000d003", account, "2026-11-01", "2026-11-01", source, "10.00"
        )
    ]
    sys.path.insert(0, str(settings.application / "review-dashboard/server/tests"))
    from statement_fixtures import statement_pdf

    documents = {
        settings.ledger / "data/accounts.json": declarations,
        settings.ledger / "data/expenses/2026.json": rows,
        settings.ledger / "data/card-statements.json": summaries,
    }
    update_settings(
        settings,
        lambda: documents,
        dict(seeded=True),
        "Fictional statement correction baseline",
        files={
            path: statement_pdf(
                "Fictional statement: one workshop payment of 10, zero opening."
            )
        },
    )
    return dict(entry_id=entry["id"])


@app.post("/__test/confirmed-balances")
def confirmed_balances(body: dict):
    """Fictional monthly bank statement and usual payment in this persona's currency."""
    from copy import deepcopy

    currency = stored(settings.ledger / "ledger.json")["defaultCurrency"]
    account = "Assets:Bank:Cedar Confirmation"
    # The rule's name needs a distinctive word: 'cedar' names the paying account and 'learning' a category group.
    category = "Expenses:Learning:Cedar Tutoring"
    declarations = stored(settings.ledger / "data/accounts.json")
    declarations["accounts"].update(
        {
            account: meta(
                account, kind="bank", currency=currency, label="Cedar Current"
            ),
            category: meta(category),
            "Equity:Opening Balances": {},
        }
    )
    p = lambda a, n, **extra: posting(a, n, currency, **extra)
    source = "Bills/2026-10-31/cedar-statement.csv"
    opening = store_entry(
        id="000000000000b001",
        date="2026-09-30",
        description="Cedar opening balance",
        postings=[
            p(account, "1000.00", assertion=dict(amount="1000.00", commodity=currency)),
            p("Equity:Opening Balances", "-1000.00"),
        ],
    )
    paid = store_entry(
        id="000000000000b002",
        date="2026-10-29",
        description="Cedar learning payment",
        evidence=[source],
        postings=[p(category, "100.00"), p(account, "-100.00")],
    )
    closing = store_entry(
        id="000000000000b003",
        date="2026-10-31",
        description="Cedar monthly balance",
        evidence=[source],
        postings=[
            p(account, "0.00", assertion=dict(amount="900.00", commodity=currency))
        ],
    )
    summary = {
        "kind": "bank",
        "id": "000000000000b004",
        "account": account,
        "start": "2026-10-01",
        "end": "2026-10-31",
        "source": source,
        "source-balance-style": None,
        "opening-balance": "1000.00",
        "closing-balance": "900.00",
        "debits": "100.00",
        "credits": "0.00",
        "rows": 1,
        "members": [
            bank_member(
                date=paid["date"],
                serial="1",
                description=paid["description"],
                amount="100.00",
                direction="Debit",
                citation=dict(sheet="CSV", row=2),
                disposition="recorded",
                **{"entry-id": paid["id"]},
            )
        ],
        "assertion-id": closing["id"],
        "reader": "generic-csv",
    }
    rows = stored(settings.ledger / "data/expenses/2026.json") + [
        opening,
        paid,
        closing,
    ]
    rows.sort(key=lambda e: e["date"])
    rule = store_rule(
        "2026-11-29",
        "Cedar tutoring",
        deepcopy(paid["postings"]),
        id="f00000000000b001",
    )
    changes = {
        settings.ledger / "data/accounts.json": declarations,
        settings.ledger / "data/expenses/2026.json": rows,
        settings.ledger / "data/card-statements.json": stored(
            settings.ledger / "data/card-statements.json"
        )
        + [summary],
        settings.ledger / "data/forecast.json": fixture_rules([rule]),
    }
    update_settings(
        settings,
        lambda: changes,
        dict(confirmed=True),
        "Fictional monthly bank statement",
        files={
            settings.ledger
            / source: b"Date,Description,Amount\n2026-10-29,Cedar learning payment,-100.00\n"
        },
    )
    from corrections import wire_entry

    proposal = wire_entry(settings, paid)
    proposal["entry"]["date"] = "2026-10-30"
    proposal["attachment-names"] = []
    data = json.loads(config.read_text())
    data["steps"] = [dict(answer=proposal)]
    config.write_text(json.dumps(data))
    config.with_suffix(".count").unlink(missing_ok=True)
    if body.get("review_link"):
        from reconcile_statement import reconciliation_path

        path = reconciliation_path(
            settings.ledger, summary["end"], account, declarations["accounts"][account]
        )
        filed = dict(
            rows=[
                dict(
                    serial="1",
                    date=paid["date"],
                    description=paid["description"],
                    amount="100.00",
                    direction="Debit",
                    citation=dict(sheet="CSV", row=2),
                    page=1,
                )
            ]
        )
        update_settings(
            settings, lambda: {path: filed}, {}, "Fictional stored statement row"
        )
    return dict(
        account=account,
        currency=currency,
        entry_id=paid["id"],
        rule_id=rule["id"],
        proposal=proposal,
    )


@app.post("/__test/confirmed-receipt")
def confirmed_receipt(body: dict):
    from copy import deepcopy
    from replacements import entry_hash

    rows = stored(settings.ledger / "data/expenses/2026.json")
    entry = deepcopy(next(e for e in rows if e["id"] == "000000000000b002"))
    entry.update(id="000000000000b005", date="2026-11-02", evidence=[])
    rows.append(entry)
    rows.sort(key=lambda e: e["date"])
    update_settings(
        settings,
        lambda: {settings.ledger / "data/expenses/2026.json": rows},
        dict(receipt=True),
        "Fictional later bank payment",
    )
    code = entry["postings"][0]["commodity"]
    draft = app.state.drafts.create("Cedar later payment with a receipt")
    answer = dict(
        read_ok=True,
        references=[],
        payment_datetime=None,
        payee=None,
        date="2026-10-30",
        amount=None,
        currency=None,
        paying_account=None,
        notes=[],
    )
    draft.update(
        state="added",
        completed_at=now(),
        result=dict(
            outcome="ready",
            entry_id=entry["id"],
            description=entry["description"],
            total="100.00 " + code,
            payment_account=entry["postings"][1]["account"],
        ),
        receipt_reading=dict(
            state="question",
            entry=entry,
            entry_id=entry["id"],
            version=entry_hash(entry),
            answer=answer,
            operation_id=secrets.token_hex(16),
            entry_totals={code: "100.00"},
        ),
    )
    app.state.drafts.put(draft)
    return dict(id=draft["id"])


@app.post("/__test/varying")
def varying_rules(body: dict):
    from copy import deepcopy

    manifest = stored(settings.ledger / "ledger.json")
    currency = manifest["defaultCurrency"]

    def starting(relative):
        path = settings.ledger / relative
        return stored(path) if body.get("preserve") else deepcopy(original[path])

    declarations = starting("data/accounts.json")
    if os.environ["BROWSER_PERSONA"] == "sam":
        currency = next(
            m["currency"]
            for m in declarations["accounts"].values()
            if m.get("currency") and m["currency"] != currency
        )
    # Two distinctive words, shared with no paying account in any persona, so typing the name proposes the rule.
    pay = "Assets:Bank:Quarry Bills"
    category = "Expenses:Utilities:Hearth Energy"
    declarations["accounts"].update(
        {
            pay: meta(pay, kind="bank", currency=currency, label="Quarry Bills"),
            category: meta(category),
        }
    )
    rule = store_rule(
        "2026-11-15",
        "Hearth Energy",
        [posting(category, "110.00", currency), posting(pay, "-110.00", currency)],
        id="f00000000000e001",
        amount="varies",
        notes=["Keep original rule notes."],
    )
    rows = starting("data/expenses/2026.json")
    for i, (day, value) in enumerate(
        [
            ("2026-07-15", "90.00"),
            ("2026-08-15", "100.00"),
            ("2026-09-15", "600.00"),
            ("2026-10-15", "110.00"),
        ],
        1,
    ):
        postings = [
            dict(p, amount=("-" if p["amount"].startswith("-") else "") + value)
            for p in rule["postings"]
        ]
        rows.append(
            store_entry(
                id=f"000000000000e00{i}",
                date=day,
                description=rule["description"],
                postings=postings,
            )
        )
    rows.sort(key=lambda e: e["date"])
    documents = {
        settings.ledger / "data/accounts.json": declarations,
        settings.ledger / "data/forecast.json": [
            *(
                starting("data/forecast.json")
                if body.get("preserve") or os.environ.get("BROWSER_LARGE") == "1"
                else []
            ),
            rule,
        ],
        settings.ledger / "data/expenses/2026.json": rows,
    }
    update_settings(
        settings,
        lambda: documents,
        dict(varying=True),
        "Fictional varying bill history",
    )
    return dict(rule_id=rule["id"], currency=currency)


@app.post("/__test/retention")
def retention_fixture(body: dict):
    """Wholly fictional retention cases; no source fixture is changed."""
    from store import entries
    from outcomes import draft_event

    root = settings.ledger
    docs = stored()
    declarations = docs[root / "data/accounts.json"]
    accounts = declarations["accounts"]
    code = stored(root / "ledger.json")["defaultCurrency"]
    pay = "Assets:Bank:Willow everyday"
    bank = "Assets:Bank:Willow retention"
    card = "Liabilities:Cards:Willow retention"
    category = "Expenses:Willow retention"
    for account, kind in [(pay, "bank"), (bank, "bank"), (card, "card")]:
        accounts[account] = meta(
            account, kind=kind, currency=code, label=account.split(":")[-1]
        )
    accounts[category] = meta(category)

    def entry(n, description, day="2026-11-01", account=pay, value="12.34"):
        return store_entry(
            id=f"6fc000000000{n:04x}",
            date=day,
            description=description,
            postings=[
                posting(category, value, code),
                posting(account, "-" + value, code),
            ],
        )

    plain = entry(1, "Willow lunch")
    plain["evidence"] = [
        "Bills/2026-11-01/Willow-only.txt",
        "Bills/2026-11-01/Willow-shared.txt",
    ]
    shared = entry(2, "Willow market")
    shared["evidence"] = ["Bills/2026-11-01/Willow-shared.txt"]
    old = entry(3, "Willow older payment")
    old["evidence"] = ["Bills/2026-11-01/Willow-older.txt"]
    locked = entry(4, "Willow bank-confirmed payment", "2026-10-20", bank)
    assertion = store_entry(
        id="6fc0000000000005",
        date="2026-10-31",
        description="Willow monthly bank balance",
        postings=[
            posting(bank, "0.00", code, assertion=dict(amount="-12.34", commodity=code))
        ],
    )
    member = entry(6, "Willow statement payment", "2026-10-20", card)
    member.update(
        statement=statement_row(end="2026-10-31", serial="W-1", page=1),
        evidence=["Bills/2026-10-31/Willow-statement.pdf"],
    )
    summary = card_summary(
        "6fc0000000000007",
        card,
        "2026-10-01",
        "2026-10-31",
        member["evidence"][0],
        "12.34",
    )
    docs[root / "data/card-statements.json"].append(summary)
    docs[root / "data/card-statements.json"].sort(key=lambda s: s["end"])
    accounts.setdefault("Equity:Opening Balances", {})
    opening = store_entry(
        id="6fc0000000000008",
        date="2026-10-01",
        description="Willow card opening",
        postings=[
            posting(card, "0.00", code),
            posting("Equity:Opening Balances", "0.00", code),
        ],
    )
    rows = docs[root / "data/expenses/2026.json"]
    rows.extend([plain, shared, old, locked, assertion, member, opening])
    rows.sort(key=lambda e: e["date"])
    lines = []
    added = []
    for row in (plain, shared, old, locked, member):
        d = app.state.drafts.create(row["description"])
        d.update(
            state="added",
            saved_at=now(),
            completed_at=now(),
            result=dict(
                outcome="ready",
                entry_id=row["id"],
                description=row["description"],
                sources=row["evidence"],
                total="12.34 " + code,
                payment_account=row["postings"][1]["account"],
            ),
        )
        app.state.drafts.put(d)
        record = draft_event(d, "added")
        record["time"] = (
            datetime.now(timezone.utc) - timedelta(days=8 if row is old else 0)
        ).isoformat()
        lines.append(record)
        added.append(d["id"])
    files = {}
    for source in {s for e in [plain, shared, old, member] for s in e["evidence"]}:
        if source.endswith(".pdf"):
            from pypdf import PdfWriter

            writer = PdfWriter()
            writer.add_blank_page(width=200, height=200)
            output = io.BytesIO()
            writer.write(output)
            files[root / source] = output.getvalue()
        else:
            files[root / source] = b"Fictional retention evidence.\n"
    result = update_settings(
        settings,
        lambda: docs,
        dict(seeded=True),
        "Fictional retention browser cases",
        files=files,
        events=lines,
    )
    from retention_service import coverage

    unknown = next(
        (
            e
            for e in entries(docs)
            if e["id"] in app.state.retention.history.initial
            and not any(
                p["account"] == "Equity:Opening Balances" for p in e["postings"]
            )
            and not coverage(docs, root, e)
        ),
        None,
    )
    return dict(
        unknown=unknown["id"] if unknown else None,
        unknown_month=unknown["date"][:7] if unknown else None,
        currency=code,
        plain=plain["id"],
        shared=shared["id"],
        old=old["id"],
        bank=locked["id"],
        card=member["id"],
        added=added[0],
        **result,
    )


@app.post("/__test/retention-queue")
def retention_queue(body: dict):
    drafts = app.state.drafts
    ids = {}
    if body.get("aged"):
        draft = drafts.create("Fictional saved words near expiry")
        draft["updated_at"] = (
            datetime.now(timezone.utc) - timedelta(hours=13)
        ).isoformat()
        drafts.put(draft)
        return dict(editing=draft["id"])
    if body.get("failed"):
        d = drafts.create("Willow interrupted reading")
        d.update(state="failed", error="Fictional connection interrupted")
        drafts.put(d)
        return dict(failed=d["id"])
    metadata = stored(settings.ledger / "data/accounts.json")["accounts"]
    payers = {
        m["currency"]: a
        for a, m in metadata.items()
        if m.get("kind") in ("bank", "card", "cash", "wallet")
    }
    currencies = list(payers)
    for i, (state, text) in enumerate(
        [
            ("question", "Willow question 12"),
            ("working", "Willow reading 14"),
            ("queued", "Willow next 16"),
            ("queued", "Willow second 18"),
            ("queued", "Willow third 20"),
            ("editing", "Willow saved words 22"),
        ]
    ):
        d = drafts.create(
            text,
            pieces=dict(
                pattern="expense",
                fields=dict(
                    what=dict(value="Willow", source="typed"),
                    amount=dict(value=str(12 + i * 2), source="typed"),
                    pay=dict(
                        value=payers[currencies[i % len(currencies)]], source="typed"
                    ),
                    date=dict(value="2026-11-02", source="typed"),
                ),
            ),
        )
        d.update(
            state=state,
            queued_at=(datetime.now(timezone.utc) + timedelta(minutes=i)).isoformat(),
            waiting="Fictional reading in progress" if state == "working" else None,
        )
        if state == "question":
            d["questions"] = [
                dict(question="Which account did you pay from?", answer=None)
            ]
            from PIL import Image
            import io

            image = io.BytesIO()
            Image.new("RGB", (32, 32), "orange").save(image, format="PNG")
            folder = drafts.folder(d["id"]) / "files"
            name = "Willow-receipt.png"
            (folder / name).write_bytes(image.getvalue())
            d["files"] = [
                dict(
                    id="6fc00000000000000000000000000001",
                    name=name,
                    original_name=name,
                    extension=".png",
                    media_type="image/png",
                    size=len(image.getvalue()),
                )
            ]
        drafts.put(d)
        ids[state] = d["id"]
    return ids


@app.post("/__test/retention-confirm")
def retention_confirm(body: dict):
    from decimal import Decimal
    from store import entries

    docs = stored()
    account = "Assets:Bank:Willow everyday"
    code = docs[settings.ledger / "data/accounts.json"]["accounts"][account]["currency"]
    balance = sum(
        (
            Decimal(p["amount"])
            for e in entries(docs)
            for p in e["postings"]
            if p["account"] == account
        ),
        Decimal(0),
    )
    row = store_entry(
        id="6fc0000000000009",
        date="2026-11-01",
        description="Willow newly confirmed bank balance",
        postings=[
            posting(
                account,
                "0.00",
                code,
                assertion=dict(amount=format(balance, "f"), commodity=code),
            )
        ],
    )
    docs[settings.ledger / "data/expenses/2026.json"].append(row)
    docs[settings.ledger / "data/expenses/2026.json"].sort(key=lambda e: e["date"])
    return update_settings(
        settings,
        lambda: docs,
        dict(confirmed=True),
        "Confirm fictional retention balance",
    )


@app.post("/__test/retention-saved-statement")
def retention_saved_statement(body: dict = {}):
    from pypdf import PdfWriter
    import io

    data = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": "Fictional Saved for later statement"})
    writer.write(data)
    statements = app.state.statements
    with statements.mutex:
        session = statements.create(data.getvalue(), "Willow-saved-statement.pdf")
        session.update(
            state="currency_mismatch"
            if body.get("currency_mismatch")
            else "locked"
            if body.get("locked")
            else "saved",
            cancelled=not bool(body.get("currency_mismatch")),
        )
        if body.get("currency_mismatch"):
            session["file_currency"] = body["currency_mismatch"]
        statements.put(session)
    return dict(id=session["id"])


# First run (9-2): the persona ledger becomes a fresh template ledger in its own
# currency and locale, then its complete files are restored afterwards.
first_run_saved = None


ACCOUNT_GROUP_FILES = (
    "Bills/2026-10-08/rowan-card-statement.pdf",
    "Bills/2026-10-20/rowan-everyday-statement.csv",
)


@app.post("/__test/account-groups")
def account_groups(body: dict):
    """Fictional accounts for the Accounts group views, in this persona's main currency:
    a bank with a statement-confirmed balance, a second bank (a transfer between them), a card
    with a filed statement, a prepaid wallet and a person. `restore` puts the baseline back."""
    if body.get("restore"):
        return update_settings(
            settings,
            lambda: original,
            dict(groups=False),
            "Restore browser account groups baseline",
            files={settings.ledger / name: None for name in ACCOUNT_GROUP_FILES},
        )

    currency = stored(settings.ledger / "ledger.json")["defaultCurrency"]
    everyday, reserve, card, wallet, person = (
        "Assets:Bank:Rowan Everyday",
        "Assets:Bank:Rowan Reserve",
        "Liabilities:Credit Cards:Rowan Card",
        "Assets:Wallets:Rowan Wallet",
        "Assets:Reimbursements:Robin Vale",
    )
    supplies = "Expenses:Groups:Rowan Supplies"
    declarations = stored(settings.ledger / "data/accounts.json")
    declarations["accounts"].update(
        {
            everyday: meta(
                everyday, kind="bank", currency=currency, label="Rowan Everyday"
            ),
            reserve: meta(
                reserve,
                kind="bank",
                currency=currency,
                label="Rowan Reserve for the long weekend away fund",
            ),
            card: meta(card, kind="card", currency=currency, label="Rowan Card"),
            wallet: meta(
                wallet, kind="wallet", currency=currency, label="Rowan Wallet"
            ),
            person: meta(person, kind="person", currency=currency, label="Robin Vale"),
            supplies: meta(supplies),
            "Equity:Opening Balances": {},
        }
    )
    pdf, csv = ACCOUNT_GROUP_FILES
    p = lambda a, n, **extra: posting(a, n, currency, **extra)
    e = lambda n, day, text, postings, **extra: store_entry(
        id=f"00000000000c6a{n:02x}",
        date=f"2026-{day}",
        description=text,
        postings=postings,
        **extra,
    )
    rows = [
        e(
            1,
            "09-30",
            "Rowan opening balances",
            [
                p(everyday, "1000.00"),
                p(reserve, "500.00"),
                p(card, "0.00"),
                p(wallet, "50.00"),
                p(person, "0.00"),
                p("Equity:Opening Balances", "-1550.00"),
            ],
        ),
        e(
            2,
            "10-03",
            "Rowan supplies on the card",
            [p(supplies, "40.00"), p(card, "-40.00")],
            evidence=[pdf],
            statement=statement_row(end="2026-10-08", serial="ROWAN-1", page=1),
        ),
        e(
            3,
            "10-12",
            "Rowan Card payment",
            [p(card, "40.00"), p(everyday, "-40.00")],
            evidence=[csv],
        ),
        e(
            4,
            "10-13",
            "Lent to Robin Vale",
            [p(person, "30.00"), p(everyday, "-30.00")],
            evidence=[csv],
        ),
        e(
            5,
            "10-14",
            "Move to Rowan Reserve",
            [p(reserve, "100.00"), p(everyday, "-100.00")],
            evidence=[csv],
        ),
        e(
            6,
            "10-15",
            "Rowan Wallet top-up",
            [p(wallet, "20.00"), p(everyday, "-20.00")],
            evidence=[csv],
        ),
        e(
            7,
            "10-16",
            "Rowan supplies from the wallet",
            [p(supplies, "15.00"), p(wallet, "-15.00")],
        ),
        e(
            8,
            "10-18",
            "Rowan supplies on the card again",
            [p(supplies, "25.50"), p(card, "-25.50")],
        ),
        e(
            9,
            "10-20",
            "Robin Vale paid back",
            [p(everyday, "30.00"), p(person, "-30.00")],
            evidence=[csv],
        ),
        e(
            10,
            "10-20",
            "Rowan Everyday statement balance",
            [p(everyday, "0.00", assertion=dict(amount="840.00", commodity=currency))],
            evidence=[csv],
        ),
        e(
            11,
            "10-31",
            "Rowan supplies from the bank",
            [p(supplies, "10.00"), p(everyday, "-10.00")],
        ),
    ]
    members = [
        bank_member(
            date=row["date"],
            serial=str(i),
            description=row["description"],
            amount=next(
                x["amount"] for x in row["postings"] if x["account"] == everyday
            ).lstrip("-"),
            direction="Credit"
            if not next(
                x["amount"] for x in row["postings"] if x["account"] == everyday
            ).startswith("-")
            else "Debit",
            citation=dict(sheet="CSV", row=i + 1),
            disposition="recorded",
            **{"entry-id": row["id"]},
        )
        for i, row in enumerate([rows[k] for k in (2, 3, 4, 5, 8)], 1)
    ]
    summaries = stored(settings.ledger / "data/card-statements.json") + [
        card_summary(
            "00000000000c6b01", card, "2026-10-01", "2026-10-08", pdf, "40.00"
        ),
        {
            "kind": "bank",
            "id": "00000000000c6b02",
            "account": everyday,
            "start": "2026-10-09",
            "end": "2026-10-20",
            "source": csv,
            "source-balance-style": None,
            "opening-balance": "1000.00",
            "closing-balance": "840.00",
            "debits": "190.00",
            "credits": "30.00",
            "rows": len(members),
            "members": members,
            "assertion-id": rows[9]["id"],
            "reader": "generic-csv",
        },
    ]
    summaries.sort(key=lambda s: s["end"])
    expenses = stored(settings.ledger / "data/expenses/2026.json") + rows
    expenses.sort(key=lambda r: r["date"])
    sys.path.insert(0, str(settings.application / "review-dashboard/server/tests"))
    from statement_fixtures import statement_pdf

    documents = {
        settings.ledger / "data/accounts.json": declarations,
        settings.ledger / "data/expenses/2026.json": expenses,
        settings.ledger / "data/card-statements.json": summaries,
    }
    files = {
        settings.ledger / pdf: statement_pdf(
            "Fictional Rowan Card statement: one supplies purchase of 40, zero opening."
        ),
        settings.ledger / csv: (
            "Date,Description,Amount\n"
            + "".join(
                f"{m['date']},{m['description']},{'-' if m['direction'] == 'Debit' else ''}{m['amount']}\n"
                for m in members
            )
        ).encode(),
    }
    update_settings(
        settings,
        lambda: documents,
        dict(groups=True),
        "Fictional accounts for group views",
        files=files,
    )
    return dict(currency=currency, transfer=rows[4]["id"])


@app.post("/__test/first-run")
def first_run_fixture(body: dict):
    """Swap in a fresh ledger with this one's identity, or bring the saved one back."""
    global first_run_saved
    from ledger_manifest import ordered_manifest
    from sqlite_ledger import build

    root = settings.ledger
    clear_workflow_folders()
    if body.get("restore") and first_run_saved is None:
        return dict(restored=False)
    if first_run_saved is None:
        with ledger_lock(root):
            first_run_saved = publish_snapshot(
                root, settings.state_dir / f"first-run-{secrets.token_hex(4)}"
            )
    if body.get("checkpoint"):
        return dict(checkpoint=True)
    manifest = original[root / "ledger.json"]
    if body.get("restore"):
        install_store(first_run_saved)
        first_run_saved = None
    else:
        template = json.loads(
            (settings.application / "templates/ledger/ledger.json").read_text()
        )
        locale = {"locale": manifest["locale"]} if manifest.get("locale") else {}
        fresh = dict(
            template,
            format=manifest["format"],
            id=manifest["id"],
            name="New ledger",
            defaultCurrency=manifest["defaultCurrency"],
            auditStart={"after": None},
            **locale,
        )
        declarations = {"commodities": [], "accounts": {}}
        work = settings.state_dir / f"fresh-{secrets.token_hex(4)}"
        (work / "ledger/data/expenses").mkdir(parents=True)
        for path, value in {
            "ledger.json": ordered_manifest(fresh),
            "data/accounts.json": declarations,
            "data/forecast.json": [],
            "data/card-statements.json": [],
            "data/expenses/2026.json": [],
        }.items():
            dump(work / "ledger" / path, value)
        shutil.copyfile(root / "AGENTS.md", work / "ledger/AGENTS.md")
        build(work / "ledger", "Fresh fictional ledger for the first run")
        with ledger_lock(work / "ledger"):
            snapshot = publish_snapshot(work / "ledger", work / "snapshot")
        install_store(snapshot)
        sys.path.insert(0, str(settings.application / "review-dashboard/server/tests"))
        from cited_statement_fixtures import answer

        # The agent's reading of the statement file no built-in reader knows.
        currency = body.get("agent_currency") or manifest["defaultCurrency"]
        data = json.loads(config.read_text())
        data["steps"] = [dict(answer=answer(currency))]
        config.write_text(json.dumps(data))
        config.with_suffix(".count").unlink(missing_ok=True)
        app.state.worker.pause.success()
    restored = bool(body.get("restore"))
    # This fixture writes and commits outside the production save service. Seed
    # its ready generation explicitly before opening a browser on the new store.
    return fixture_refresh(dict(fresh=not restored, restored=restored))


@app.post("/__test/first-run-file")
def first_run_file(kind: str, currency: str):
    assert (
        kind in ("card", "bad", "agent") and currency.isalpha() and len(currency) == 3
    )
    sys.path.insert(0, str(settings.application / "review-dashboard/server/tests"))
    if kind == "agent":
        from cited_statement_fixtures import file_bytes

        return Response(file_bytes(currency, "csv"), media_type="text/csv")
    from statement_fixtures import statement_pdf

    prefix = "FB" if kind == "bad" else "FC"
    text = f"""Example Card Statement
Statement currency: {currency}
Statement period: 2026-10-01 to 2026-10-28
Card last four digits: 2468
Previous balance: 0.00
Purchases: {"99.00" if kind == "bad" else "62.75"}
Cash advances: 0.00
Credits: 0.00
Total due: 62.75
Minimum due: 6.00
Due date: 2026-11-15
Date | Serial | Description | Amount | Direction | Foreign amount | Currency
2026-10-03 | {prefix}-001 | Paper Kite Market | 24.15 | Debit | |
2026-10-11 | {prefix}-002 | Copper Finch Cafe | 18.60 | Debit | |
2026-10-19 | {prefix}-003 | Lantern Printworks | 20.00 | Debit | |
"""
    return Response(statement_pdf(text), media_type="application/pdf")


# hledger's background second check, fed by the test (never a broken fixture): the real
# snapshot and journal, with a canned hledger result for the commit it checks.
import threading

ledger_check_state = dict(mode="real", release=None)


def canned_hledger(kind, journal, text, account=None, entry_id=None):
    import second_check

    blocks = [b for b in second_check.blocks(text) if not b["rule"] and b["id"]]
    block = next((b for b in blocks if b["id"] == entry_id), None) if entry_id else None
    block = block or (
        blocks[-1]
        if blocks
        else dict(start=1, end=1, date="2026-11-01", accounts=["Assets:Cash"], id=None)
    )
    account = account or next(
        (
            a
            for a in block["accounts"]
            if not a.startswith(("Expenses:", "Income:", "Equity:"))
        ),
        block["accounts"][0],
    )
    commodity = stored(settings.ledger / "ledger.json")["defaultCurrency"]
    where = f"hledger: Error: {journal}:{block['start']}"
    words = {
        "unbalanced": f"{where}-{block['end']}:\n\nThis transaction is unbalanced.\nThe real postings' sum should be 0 but is: 0.01 {commodity}",
        "conversion": f"{where}-{block['end']}:\n\nThis multi-commodity transaction is unbalanced.\nAutomatic commodity conversion is not enabled.\nThe real postings' sum should be 0 but is: -1.00 {commodity}, 1.00 XAU",
        "assertion": f"{where}:20:\n\nBalance assertion failed in {account}\nIn commodity {commodity} at this point, excluding subaccounts, ignoring costs,\nthe asserted balance is:          50.00 {commodity}\nbut the calculated balance is:   -12.00 {commodity}\n(difference: 62.00 {commodity})",
        "account": f'{where}:\n\nStrict account checking is enabled, and\naccount "{account}" has not been declared.\nConsider adding an account directive.',
        "commodity": f'{where}:\n\nStrict commodity checking is enabled, and\ncommodity "XAU" has not been declared.',
        "dates": f"{where}:\n\nOrdered dates checking is enabled, and this transaction's\ndate ({block['date']}) is out of order with the previous transaction.",
        "parse": f"{where}:33:\n  |\nunexpected '@'\nexpecting ';', '=', end of input",
    }
    return False, words[kind]


@app.post("/__test/ledger-check")
def ledger_check_control(body: dict):
    """mode: real (hledger itself), pass, or fail (kind, account, entry, data: the JSON check
    refuses it too, once: fail only the commit checked now). hold: the next check waits for
    mode release. fix: the fake agent proposes the target entry with a note added."""
    import second_check

    check = app.state.ledger_check
    mode = body["mode"]
    assert mode in ("real", "pass", "fail", "release", "status")
    if mode == "status":
        return check.status()
    if mode == "release":
        if ledger_check_state["release"]:
            ledger_check_state["release"].set()
        return dict(ok=True)
    kind = body.get("kind", "account")
    assert kind in (
        "unbalanced",
        "conversion",
        "assertion",
        "account",
        "commodity",
        "dates",
        "parse",
    )
    failing_commit = (
        second_check.committed(settings.ledger) if body.get("once") else None
    )
    hold = threading.Event() if body.get("hold") else None
    ledger_check_state.update(mode=mode, release=hold)
    target = body.get("entry")
    if mode == "fail" and body.get("fix"):
        from corrections import wire_entry
        from store import entries

        rows = [
            e
            for e in entries(stored())
            if not any(p["assert"] for p in e["postings"]) and len(e["postings"]) == 2
        ]
        chosen = rows[-1]
        target = chosen["id"]
        proposal = wire_entry(settings, chosen)
        proposal["entry"]["notes"] = [
            *proposal["entry"]["notes"],
            "Checked for the ledger check",
        ]
        proposal.update(
            doubts=["Only a note changes; the amounts stay."],
            explanation="Adds a note; the entry already balances.",
        )
        data = json.loads(config.read_text())
        data["steps"] = [dict(answer=proposal)]
        config.write_text(json.dumps(data))
        config.with_suffix(".count").unlink(missing_ok=True)

    def runner(root, commit, base):
        if hold and not hold.is_set():
            hold.wait(300)
        if mode == "real":
            return check.run_snapshot(root, commit, base)
        failing = mode == "fail" and (
            failing_commit is None or commit == failing_commit
        )
        work = Path(os.environ.get("EXPENSES_TEST_TMP", "/tmp")) / (
            "ledger-check-" + secrets.token_hex(6)
        )
        try:
            refused = (
                (lambda target_root: "refused by the JSON check")
                if body.get("data")
                else second_check.json_check
            )
            original, second_check.json_check = second_check.json_check, refused
            try:
                return second_check.check_committed(
                    root,
                    base,
                    "hledger",
                    work,
                    hledger_result=(
                        lambda path, text: canned_hledger(
                            kind, path, text, body.get("account"), target
                        )
                    )
                    if failing
                    else (lambda path, text: (True, "")),
                )
            finally:
                second_check.json_check = original
        finally:
            shutil.rmtree(work, ignore_errors=True)

    check.runner = check.run_snapshot if mode == "real" else runner
    if hold:
        check.runner = runner
    if body.get("check", True):
        check.request("test control")
        if not hold:
            check.wait_idle(120)
    status = check.status()
    return dict(status, target=target)


# Playwright's route.fetch keeps idle connections open indefinitely. Uvicorn's default closes
# them after 5 s, so a reused one can be reset as it is sent (CI, 2026-11-06: ECONNRESET in a
# held route). Keep idle connections longer than any pause in a browser run.


@app.post("/__test/worker-hold")
def hold_worker(body: dict):
    """A controlled FIFO gate, without a sleep or a ledger lock."""
    import threading

    worker = app.state.worker
    if body.get("release"):
        if gate := getattr(worker, "_review_gate", None):
            gate.set()
        return dict(released=True)
    entered, gate = threading.Event(), threading.Event()
    worker._review_gate = gate

    def wait():
        entered.set()
        assert gate.wait(120), "The browser must release its FIFO gate"

    thread = threading.Thread(
        target=lambda: worker.call(wait, kind="browser-controlled-gate"), daemon=True
    )
    thread.start()
    assert entered.wait(10), "The FIFO gate did not start"
    return dict(held=True)


@app.post("/__test/recent-doubts")
def recent_doubts(body: dict | None = None):
    from audit import event
    from store import entries

    documents = stored()
    rows = {e["description"]: e for e in entries(documents)}
    rows["Advance for Dev Sen shared supplies"]["date"] = rows["Dev Sen reimbursement"][
        "date"
    ]
    documents[settings.ledger / "data/expenses/2026.json"].sort(key=lambda e: e["date"])
    checks = {}
    if body and body.get("structured"):
        from review_checks import REPAYMENT, ROUNDING

        # The fixture starts settled. This scenario asks the owner to match an unlinked pair.
        rows["Advance for Dev Sen shared supplies"]["reimbursement"] = None
        rows["Dev Sen reimbursement"]["reimbursement"] = None
        # Split a shared purchase into the owner's expense and the other person's share.
        split = rows["Advance for Dev Sen shared supplies"]["postings"]
        split[1]["amount"] = "-660.00"
        split.append(
            dict(split[0], account="Expenses:Food:Dining & Delivery", amount="20.00")
        )
        checks = {
            "Dev Sen reimbursement": (REPAYMENT, dict(kind="repayment", memo="")),
            "Moss Cafe lunch": (
                ROUNDING,
                dict(
                    kind="rounding",
                    currency="INR",
                    printed="189.00",
                    charged="189.00",
                    components=["180.00", "8.99"],
                ),
            ),
        }
    events = []
    for description, doubt in (
        ("Dev Sen reimbursement", "I couldn't find the original expense."),
        ("Moss Cafe lunch", "The receipt total differs by a rounding adjustment."),
    ):
        entry = rows[description]
        line = event(
            "draft",
            draft_id=secrets.token_hex(16),
            outcome="added",
            entry_id=entry["id"],
            text=description,
            saved_at=None,
            pieces=None,
            files=[],
            questions=[],
            runs=[],
            proposal=None,
            doubts=[doubt],
            check_errors=[],
            error=None,
        )
        if description in checks:
            warning, check = checks[description]
            line.update(
                doubts=[warning],
                proposal={"doubts": [warning], "review-checks": [check]},
            )
        line["time"] = "2026-10-31T12:00:00+00:00"
        events.append(line)
    return update_settings(
        settings, lambda: documents, {}, "Fictional recent doubts", events=events
    )


@app.post("/__test/review-action-scenario")
def review_action_scenario(*, separate=False):
    from store import commodities
    from review import link_pair

    root = settings.ledger
    documents = stored()
    code = stored(root / "ledger.json")["defaultCurrency"]
    declared = documents[root / "data/accounts.json"]
    pay = "Assets:Bank:Willow Review"
    category = "Expenses:Review Coverage"
    declared["accounts"][pay] = meta(
        pay, kind="bank", currency=code, label="Willow Review"
    )
    declared["accounts"][category] = meta(category)
    if code not in commodities(declared):
        declared["commodities"].append(code)
    ids = ["6ab4000000000001", "6ab4000000000002", "6ab4000000000003"]
    made = [
        store_entry(
            id=identity,
            date="2026-10-0" + str(index + 1),
            description=name,
            status="pending" if index == 2 else "confirmed",
            notes=["Waiting for the statement to show the charge."]
            if index == 2
            else [],
            postings=[posting(category, "12.00", code), posting(pay, "-12.00", code)],
        )
        for index, (identity, name) in enumerate(
            zip(
                ids,
                ["Meadow receipt", "Meadow earlier payment", "Willow review decision"],
            )
        )
    ]
    actual = {entry["id"]: entry for entry in made}
    if not separate:
        link_pair(actual, ids[0], ids[1], "dissimilar-name")
    documents.setdefault(root / "data/expenses/2026.json", []).extend(made)
    documents[root / "data/expenses/2026.json"].sort(key=lambda entry: entry["date"])
    return dict(
        ids=ids,
        category=category,
        **update_settings(
            settings,
            lambda: documents,
            dict(seeded=True),
            "Fictional review action cases",
        ),
    )


@app.post("/__test/agent-steps")
def agent_steps(body: dict):
    """The fake agent's next answers. Returns the ones it had, to put back."""
    data = json.loads(config.read_text())
    before = data.get("steps", [])
    data["steps"] = body["steps"]
    config.write_text(json.dumps(data))
    config.with_suffix(".count").unlink(missing_ok=True)
    return dict(steps=before)


@app.post("/__test/change-sets")
def change_sets_scenario():
    """Payments to change together, and interest dated a day off with its balance check,
    twice: one finding has a prepared fix, the other has none."""
    from audit import event
    from corrections import wire_entry
    from replacements import entry_hash

    currency = stored(settings.ledger / "ledger.json")["defaultCurrency"]
    account = "Assets:Bank:Cedar Savings"
    old, new = "Expenses:Learning:Willow Books", "Expenses:Learning:Willow Library"
    declarations = stored(settings.ledger / "data/accounts.json")
    declarations["accounts"].update(
        {
            account: meta(
                account, kind="bank", currency=currency, label="Cedar Savings"
            ),
            old: meta(old),
            new: meta(new),
            "Income:Interest": meta("Income:Interest"),
            "Equity:Opening Balances": {},
        }
    )
    p = lambda a, n, **extra: posting(a, n, currency, **extra)
    row = lambda id, date, description, *postings: store_entry(
        id="000000000000c00" + id, date=date, description=description, postings=postings
    )
    opening = row(
        "1",
        "2026-07-31",
        "Cedar savings opening balance",
        p(account, "900.00", assertion=dict(amount="900.00", commodity=currency)),
        p("Equity:Opening Balances", "-900.00"),
    )
    pairs = [
        (
            row(
                id,
                day,
                "Cedar savings interest",
                p(account, "5.00"),
                p("Income:Interest", "-5.00"),
            ),
            row(
                check_id,
                day,
                "Cedar savings confirmed balance",
                p(account, "0.00", assertion=dict(amount=total, commodity=currency)),
            ),
            credited,
        )
        for id, check_id, day, credited, total in [
            ("2", "3", "2026-09-01", "2026-08-31", "905.00"),
            ("6", "7", "2026-09-30", "2026-10-01", "910.00"),
        ]
    ]
    novel, atlas = (
        row(id, day, words, p(old, amount), p(account, "-" + amount))
        for id, day, words, amount in [
            ("4", "2026-10-12", "Willow novel", "12.00"),
            ("5", "2026-10-13", "Willow atlas", "30.00"),
        ]
    )
    rule = store_rule(
        "2026-11-13", "Willow atlas", atlas["postings"], id="f00000000000c001"
    )
    atlas["rule"] = dict(id=rule["id"], occurrence=atlas["date"])
    path = settings.ledger / "data/expenses/2026.json"
    rows = sorted(
        [
            *stored(path),
            opening,
            *(entry for pair in pairs for entry in pair[:2]),
            novel,
            atlas,
        ],
        key=lambda e: e["date"],
    )
    update_settings(
        settings,
        lambda: {
            settings.ledger / "data/accounts.json": declarations,
            path: rows,
            settings.ledger / "data/forecast.json": fixture_rules([rule]),
        },
        {},
        "Fictional entries to change together",
    )
    saved = {entry["id"]: entry for entry in stored(path)}
    lines, ids = [], []
    for (interest, check, credited), prepared in zip(pairs, (True, False), strict=True):
        suggestion = dict(
            kind="question-only", reason="The proposed edit failed its checks."
        )
        if prepared:
            changes = []
            for entry in (saved[interest["id"]], saved[check["id"]]):
                form = wire_entry(settings, entry)
                form["entry"]["date"] = credited
                changes.append(
                    dict(
                        kind="entry",
                        target=entry["id"],
                        version=entry_hash(entry),
                        form=form,
                    )
                )
            suggestion = dict(kind="changes", id=secrets.token_hex(16), changes=changes)
        source = event(
            "draft",
            draft_id=secrets.token_hex(16),
            outcome="failed",
            entry_id=interest["id"],
            text="Cedar interest",
            saved_at=None,
            pieces=None,
            files=[],
            questions=[],
            runs=[],
            proposal=None,
            doubts=[],
            check_errors=[],
            error=None,
        )
        finding = event(
            "review",
            line_id=source["id"],
            verdict="issue",
            reviewer="Offline fixture reviewer",
            note=f"The bank credited this interest on {credited}.",
            decide=f"Should the interest and its balance check move to {credited}?",
            suggestion=suggestion,
        )
        lines += [source, finding]
        ids.append(finding["id"])
    save_fixture(settings, dict, {}, "Fictional weekly review findings", events=lines)
    fixture_refresh({})
    return dict(prepared=ids[0], unprepared=ids[1])


@app.post("/__test/weekly-review-issue")
def weekly_review_issue(body: dict | None = None):
    from audit import event
    from corrections import wire_entry
    from replacements import entry_hash
    from review_decisions import EDIT_FIELDS
    from rules_service import digest
    from store import entries

    options = body or {}
    entry_id = (
        options.get("entry_id")
        or review_action_scenario(separate=bool(options.get("fact")))["ids"][0]
    )
    entry = next(row for row in entries(stored()) if row["id"] == entry_id)
    if options.get("move_evidence"):
        evidence = f"Bills/{entry['date']}/workshop-receipt.md"
        path = settings.ledger / "data/expenses" / f"{entry['date'][:4]}.json"
        entry["evidence"] = [evidence]
        update_settings(
            settings,
            lambda: {
                path: [
                    entry if item["id"] == entry_id else item for item in stored(path)
                ]
            },
            {},
            "Fictional receipt for review",
            files={settings.ledger / evidence: b"Fictional workshop receipt\n"},
        )
    baseline = wire_entry(settings, entry)
    form = wire_entry(settings, entry)
    if options.get("notes_only") or options.get("with_notes"):
        form["entry"]["notes"].append("The receipt confirms the shop name.")
    if not options.get("notes_only"):
        form["entry"]["description"] = "Paper Kite Workshop"
    if options.get("move_evidence"):
        form["entry"]["date"] = "2026-10-02"
    source = event(
        "draft",
        draft_id=secrets.token_hex(16),
        outcome="failed",
        entry_id=entry_id,
        text="Meadow receipt",
        saved_at=None,
        pieces=None,
        files=[],
        questions=[],
        runs=[],
        proposal=None,
        doubts=[],
        check_errors=[],
        error=None,
    )
    suggestion = dict(
        kind="entry",
        id=secrets.token_hex(16),
        target=entry_id,
        version=entry_hash(entry),
        form=form,
    )
    if options.get("rule"):
        recurring = store_rule(
            "2026-12-01",
            "Meadow standing payment",
            entry["postings"],
            id="000000000000b101",
        )
        path = settings.ledger / "data/forecast.json"
        update_settings(
            settings,
            lambda: {path: [*stored(path), recurring]},
            {},
            "Fictional rule for weekly review",
        )
        source["entry_id"] = None
        source["rule_id"] = recurring["id"]
        suggestion.update(
            kind="rule",
            target=recurring["id"],
            version=digest(recurring),
            form={
                **{key: recurring[key] for key in EDIT_FIELDS},
                "notes": ["The payment repeats each month."],
            },
        )
    if options.get("prepared"):
        from review_decisions import store_choices

        other = wire_entry(settings, entry)
        other["entry"]["description"] = "Paper Kite Cafe"
        suggestion = store_choices(
            settings.ledger,
            suggestion,
            dict(suggestion, id=secrets.token_hex(16), form=other),
        )
    note = "Confirm the shop on the receipt."
    if options.get("legacy_text"):
        note += (
            f" The hand change 12ab34ef moves {entry['description']} {entry_id} and "
            "assertion a67bcd1234567890 to the next day."
        )
    finding = event(
        "review",
        line_id=source["id"],
        verdict="issue",
        reviewer="Offline fixture reviewer",
        note=note,
        decide="Which shop was this?",
        suggestion=suggestion,
        choices=["Keep the recorded shop", "Use the name on the receipt"],
    )
    if options.get("prepared") or options.get("fact"):
        finding.pop("choices")
    if options.get("fact"):
        from review_checks import fact_version

        finding.update(
            note="The receipt and transfer have different dates.",
            decide="Is the saved payment date correct?",
            suggestion=dict(
                kind="question-only",
                confirmation=dict(
                    field="date",
                    target=entry_id,
                    purchase=None,
                    note="The saved payment date is correct (" + entry["date"] + ").",
                    version=fact_version("date", entry_id, None, {entry_id: entry}),
                ),
            ),
        )
    if options.get("confirmation"):
        source = event(
            "review-action",
            action="confirm-pending",
            request_id=secrets.token_hex(16),
            request_hash=secrets.token_hex(32),
            changes=[dict(entry_id=entry_id, before_version="a", after_version="b")],
        )
        finding.update(
            line_id=source["id"],
            suggestion=dict(kind="question-only", reason="The proposed edit failed."),
            choices=[
                "Keep the shop name printed on the original workshop receipt",
                "Check again",
            ],
        )
    rows = [source, finding]
    duplicate = None
    if (body or {}).get("duplicate"):
        later = dict(
            source, id=secrets.token_hex(16), text="Receipt filed the next day"
        )
        duplicate = event(
            "review",
            line_id=later["id"],
            verdict="issue",
            reviewer="Offline fixture reviewer",
            note=f"The receipt linked to {entry_id} shows the next calendar day. "
            "The earlier date may reflect when the order was placed, and the bank posting may "
            "reflect when it cleared. The invoice itself gives no time or payment reference.",
            decide=f"Which date should be recorded for {entry_id}?",
            suggestion={"kind": "question-only"},
        )
        if options.get("same_edit"):
            source["files"] = later["files"] = [
                dict(original_name="receipt.md", filed_path="Bills/receipt.md")
            ]
            duplicate.update(
                note="The order confirms the shop name.",
                decide="Use the shop from the order?",
                suggestion=dict(suggestion, id=secrets.token_hex(16)),
            )
        rows.extend([later, duplicate])
    if (body or {}).get("carried"):
        rows.append(
            event(
                "review-carry-over",
                run_id=secrets.token_hex(16),
                review_issue_id=finding["id"],
                decide=finding["decide"],
                prior_turns=[],
            )
        )
    save_fixture(settings, dict, {}, "Fictional weekly review finding", events=rows)
    return fixture_refresh(
        dict(
            id=finding["id"],
            duplicate=duplicate and duplicate["id"],
            entry_id=entry_id,
            suggestion_id=suggestion["id"],
            target=suggestion["target"],
            saved=baseline["entry"]["description"],
        )
    )


class FixtureControl:
    """Mark this host's own controls, so format 3 admission does not treat them as ledger saves.
    Outermost middleware, so `app` stays the FastAPI app that tests take from uvicorn.run."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and "/__test/" in scope["path"]:
            scope = {**scope, "fixture_control": True}
        await self.inner(scope, receive, send)


app.add_middleware(FixtureControl)
if os.environ.get("BROWSER_TIMING") == "1":
    import logging

    publication_log = logging.getLogger("data_refresh")
    publication_log.setLevel(logging.INFO)
    publication_log.addHandler(logging.StreamHandler())

uvicorn.run(
    app,
    host="127.0.0.1",
    port=settings.port,
    log_level="warning",
    timeout_keep_alive=900,
)
