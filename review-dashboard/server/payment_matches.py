"""Owner-selected links between saved entries. No agent-supplied posting edits."""

from copy import deepcopy
from datetime import date
from decimal import Decimal
import json
import re

import audit
from audit_changes import entry_changes, rule_changes
from confirmed_balances import enforce_locks
from format3_server import after_commit
from ledger_writer import LedgerWriter
from recurring import (
    active,
    advance,
    main_postings,
    paying,
    payee_match,
    period_for,
    recompute_estimate,
    read_only_pass,
    simple_payment,
)
from rules_service import (
    RuleRecords,
    decimal_text,
    digest,
    ignored_entries,
    policy,
    snapshot_inputs,
)
from setup_ledger import minor_units
from review_checks import automatic_matches, checks_for, possible_duplicates, settled
from store import dump, entries, load
from transactions import Transaction

STALE = "The payment or its matches changed. Reopen the match and check the details."


def repayment(entry, accounts):
    """Only match a confirmed, unallocated receipt from a single person."""
    if entry["status"] != "confirmed" or entry["reimbursement"] or entry["rule"]:
        return None
    posts = entry["postings"]
    if len(posts) != 2 or any(p["cost"] for p in posts):
        return None
    person, received = sorted(posts, key=lambda p: Decimal(p["amount"]))
    if (
        accounts.get(person["account"], {}).get("kind") == "person"
        and accounts.get(received["account"], {}).get("kind")
        in ("bank", "cash", "card", "wallet")
        and person["commodity"] == received["commodity"]
        and -Decimal(person["amount"]) == Decimal(received["amount"]) > 0
    ):
        return person
    return None


def purchases(receipt, person, actual, accounts):
    code = person["commodity"]
    for e in reversed(actual):
        if (
            e["date"] > receipt["date"]
            or e["reimbursement"]
            or e["rule"]
            or e["status"] != "confirmed"
        ):
            continue
        payer = paying(e, accounts)
        if not payer or payer["commodity"] != code or payer["cost"]:
            continue
        parts = []
        for index, p in enumerate(e["postings"]):
            if p is payer:
                continue
            if (
                not p["account"].startswith("Expenses:")
                or p["commodity"] != code
                or p["cost"]
                or p["assert"]
                or Decimal(p["amount"]) <= 0
            ):
                break
            parts.append(dict(index=index, account=p["account"], amount=p["amount"]))
        else:
            if parts:
                yield dict(
                    id=e["id"],
                    date=e["date"],
                    description=e["description"],
                    account=payer["account"],
                    parts=parts,
                    amount=str(-Decimal(payer["amount"])),
                )


def rule_candidates(rule, actual, accounts):
    """Require a plausible occurrence and merchant or destination. Never auto-link."""
    if not active(rule) or rule["bill"]:
        return []
    due = rule["date"]
    link = dict(id=rule["id"], occurrence=due)
    expected = paying(rule, accounts)
    main = {p["account"] for p in main_postings(rule, accounts)}
    if not main or not expected or any(e["rule"] == link for e in actual):
        return []
    found = []
    for e in actual:
        if e["rule"] or e["reimbursement"] or e["status"] != "confirmed":
            continue
        gap = abs((date.fromisoformat(e["date"]) - date.fromisoformat(due)).days)
        if gap > 14 or period_for(rule, e["date"]) != due:
            continue
        paid = paying(e, accounts)
        if not paid or paid["commodity"] != expected["commodity"]:
            continue
        destinations = {p["account"] for p in main_postings(e, accounts)}
        merchant = payee_match(e, rule)
        same_amount = Decimal(paid["amount"]) == Decimal(expected["amount"])
        overlap = bool(main & destinations)
        # A shared generic word or category alone is far too broad.
        if not destinations or not (
            merchant
            and (overlap or same_amount or gap == 0)
            or overlap
            and same_amount
            and gap <= 3
        ):
            continue
        if rule["amount"] == "varies" and (
            not simple_payment(e, accounts) or not merchant
        ):
            continue
        changes = []
        if Decimal(paid["amount"]) != Decimal(expected["amount"]):
            changes.append("amount")
        if paid["account"] != expected["account"]:
            changes.append("paying account")
        if main != destinations:
            changes.append("categories")
        if gap:
            changes.append("date")
        found.append(
            dict(
                id=e["id"],
                description=e["description"],
                date=e["date"],
                amount=str(-Decimal(paid["amount"])),
                account=paid["account"],
                changes=changes,
                rank=(not merchant, not bool(main & destinations), gap),
            )
        )
    return sorted(found, key=lambda e: e["rank"])


def rule_option(rule, actual, accounts):
    candidates = rule_candidates(rule, actual, accounts)
    if not candidates:
        return None
    expected = paying(rule, accounts)
    return dict(
        kind="rule",
        target=rule["id"],
        description=rule["description"],
        date=rule["date"],
        currency=expected["commodity"],
        amount=str(-Decimal(expected["amount"])),
        account=expected["account"],
        next_due=advance(rule, rule["date"])["date"],
        candidates=candidates,
    )


def combined_options(choice, rule, rules, actual, accounts):
    """An exact sum can explain a combined debit. The owner still chooses both."""
    if rule["amount"] == "varies":
        return
    for candidate in choice["candidates"]:
        rest = Decimal(candidate["amount"]) - Decimal(choice["amount"])
        if rest <= 0:
            continue
        for other in rules:
            if (
                other["id"] == rule["id"]
                or other["date"] != rule["date"]
                or other["amount"] == "varies"
                or not (payer := paying(other, accounts))
                or -Decimal(payer["amount"]) != rest
                or payer["commodity"] != choice["currency"]
            ):
                continue
            if any(
                c["id"] == candidate["id"]
                for c in rule_candidates(other, actual, accounts)
            ):
                candidate.setdefault("also", []).append(
                    dict(
                        id=other["id"],
                        description=other["description"],
                        amount=str(rest),
                        next_due=advance(other, other["date"])["date"],
                        version=digest(other),
                    )
                )


def options(root, docs, lines, target="", issue="", payment=""):
    accounts = docs[root / "data/accounts.json"]["accounts"]
    ignored = ignored_entries(lines)
    actual = [e for e in entries(docs) if e["id"] not in ignored]
    rules = docs[root / "data/forecast.json"]
    blocked = possible_duplicates(actual, docs[root / "data/card-statements.json"])
    actual = [e for e in actual if e["id"] not in blocked or e["rule"]]
    if not target:
        if issue:
            raise ValueError(STALE)
        results = []
        if payment:
            actual = [e for e in actual if e["rule"] or e["id"] == payment]
        for rule in rules:
            choice = rule_option(rule, actual, accounts)
            if choice and (
                not payment or any(c["id"] == payment for c in choice["candidates"])
            ):
                results.append(
                    {
                        k: choice[k]
                        for k in ("target", "date", "description", "currency", "amount")
                    }
                )
        return dict(rules=results)
    rule = next((r for r in rules if r["id"] == target), None)
    entry = next((e for e in actual if e["id"] == target), None)
    if issue:
        from review_decisions import entry_issues, open_issues

        if (
            not entry
            or issue not in entry_issues(lines).get(target, set())
            or issue not in open_issues(lines)
        ):
            raise ValueError(STALE)
    result: dict | None
    if entry and (person := repayment(entry, accounts)):
        by_id = {e["id"]: e for e in actual}
        confirmed = settled(lines, by_id)
        confirmed.update(
            automatic_matches(by_id, accounts, blocked, checks_for(lines), confirmed)
        )
        if target in confirmed.values():
            raise ValueError(
                "Check for a possible duplicate or an existing repayment decision first."
            )
        actual = [
            e for e in actual if e["id"] not in blocked and e["id"] not in confirmed
        ]
        result = dict(
            kind="repayment",
            target=target,
            description=entry["description"],
            date=entry["date"],
            currency=person["commodity"],
            amount=str(-Decimal(person["amount"])),
            account=person["account"],
            candidates=list(purchases(entry, person, actual, accounts)),
        )
    elif rule and not issue:
        result = rule_option(rule, actual, accounts)
        if result:
            combined_options(result, rule, rules, actual, accounts)
    else:
        result = None
    if not result:
        raise ValueError(
            "No eligible matches. Check for a saved link, bill or changed payment."
        )
    result["places"] = minor_units(result["currency"])
    relevant = {target, *(c["id"] for c in result["candidates"])}
    result["version"] = digest(
        [
            result,
            rule,
            [e for e in actual if e["id"] in relevant],
            [r for r in lines if issue and r.get("review_issue_id") == issue],
        ]
    )
    return result


def preview(settings, target="", issue="", payment=""):
    inputs = snapshot_inputs(settings)
    with read_only_pass():
        return options(settings.ledger, *inputs, target, issue, payment)


def allocate(choice, selected, by_id):
    if not isinstance(selected, list) or not 1 <= len(selected) <= 100:
        raise ValueError("Select the purchases this payment covered.")
    limits = {
        (c["id"], p["index"]): Decimal(p["amount"])
        for c in choice["candidates"]
        for p in c["parts"]
    }
    splits = {}
    for part in selected:
        if (
            not isinstance(part, dict)
            or set(part) != {"id", "index", "amount"}
            or not isinstance(part["id"], str)
            or type(part["index"]) is not int
        ):
            raise ValueError(STALE)
        key = (part["id"], part["index"])
        value = part["amount"]
        if (
            key not in limits
            or key in splits
            or not isinstance(value, str)
            or not re.fullmatch(r"[0-9]{1,18}(?:\.[0-9]{1,8})?", value)
            or len(value.partition(".")[2].rstrip("0")) > choice["places"]
            or not 0 < Decimal(value) <= limits[key]
        ):
            raise ValueError("Check the reimbursed amount for each item.")
        splits[key] = Decimal(value)
    if sum(splits.values()) != Decimal(choice["amount"]):
        raise ValueError("The selected shares must add up to the repayment.")
    receipt = by_id[choice["target"]]
    group = dict(group="repayment-" + receipt["id"], label=receipt["description"])
    if any(
        (e["reimbursement"] or {}).get("group") == group["group"]
        for e in by_id.values()
    ):
        raise ValueError(STALE)
    receipt["reimbursement"] = group
    for (identity, index), amount in splits.items():
        e = by_id[identity]
        e["reimbursement"] = group
        p = e["postings"][index]
        remainder = Decimal(p["amount"]) - amount
        if remainder:
            p["amount"] = decimal_text(format(remainder, "f"))
            e["postings"].append(
                dict(
                    p,
                    account=choice["account"],
                    amount=decimal_text(format(amount, "f")),
                    notes=[],
                )
            )
        else:
            p["account"] = choice["account"]


def prepare(root, docs, lines, body):
    target, issue = body["target"], body.get("issue", "")
    if not target or not isinstance(target, str) or not isinstance(issue, str):
        raise ValueError(STALE)
    with read_only_pass():
        choice = options(root, docs, lines, target, issue)
    if body["version"] != choice["version"]:
        raise ValueError(STALE)
    actual = entries(docs)
    by_id = {e["id"]: e for e in actual}
    rules = docs[root / "data/forecast.json"]
    if choice["kind"] == "repayment":
        allocate(choice, body["selection"], by_id)
        return "Match repayment to earlier purchases"
    identity = body["selection"]
    second = None
    if isinstance(identity, dict) and set(identity) == {"payment", "also"}:
        second = identity["also"]
        identity = identity["payment"]
        if not isinstance(second, str) or not second:
            raise ValueError(STALE)
    candidate = next((c for c in choice["candidates"] if c["id"] == identity), None)
    if not candidate:
        raise ValueError(STALE)
    rule = next(r for r in rules if r["id"] == target)
    if second:
        if not any(r["id"] == second for r in candidate.get("also", [])):
            raise ValueError(STALE)
        other = next(r for r in rules if r["id"] == second)
        other.update(advance(other, other["date"]))
    by_id[identity]["rule"] = dict(id=target, occurrence=rule["date"])
    rule.update(advance(rule, rule["date"]))
    if rule["amount"] == "varies":
        ignored = ignored_entries(lines)
        recompute_estimate(
            rule,
            [e for e in actual if e["id"] not in ignored],
            docs[root / "data/accounts.json"]["accounts"],
        )
    if second:
        return "Match one combined payment to two recurring expenses"
    return "Link saved payment to one forecast occurrence"


def publish_files(tx, fd, changes, events, message, result):
    root = tx.root
    tx.drafts.put(tx.draft)
    paths = {audit.audit_path(root, row) for row in events}
    journal = tx.snapshot([*changes, *paths, root / "expense_ledger.ledger"])
    try:
        for path, value in changes.items():
            dump(path, value)
        events[0]["change_id"] = journal["change_id"]
        for row in events:
            audit.append(root, row)
        journal["result"] = result
        tx.save_journal(journal)
        result["commit_id"] = tx.verified_commit(fd, message)
    except BaseException:
        tx.rollback(journal)
        raise
    tx.save_result(result)
    tx.finish_commit()
    return result


def file_transaction(settings, operation, key):
    store = RuleRecords(settings.ledger)
    for folder in store.root.iterdir():
        if (folder / "transaction.json").exists():
            pending = json.loads((folder / "record.json").read_text())
            tx = Transaction(settings, store, pending)
            tx.marker = pending.get("marker", "Rule operation: " + pending["id"])
            tx.recover()
    record = store.folder(operation) / "record.json"
    if record.exists():
        old = json.loads(record.read_text())
        if old.get("request_hash") != key:
            raise ValueError(STALE)
        if old.get("committed_result"):
            return None, dict(old["committed_result"], replayed=True)
    draft = dict(id=operation, request_hash=key, marker="Payment match: " + operation)
    tx = Transaction(settings, store, draft)
    tx.marker = draft["marker"]
    if not tx.clean(on_main=True):
        raise ValueError("Finish the outstanding ledger changes before matching.")
    return tx, None


def apply(settings, body):
    from confirmed_balances import raise_failure
    from check_store import check_card_statements

    root = settings.ledger
    if (
        set(body)
        != {
            "operation",
            "target",
            "version",
            "selection",
            "issue",
        }
        or not isinstance(body["operation"], str)
        or not re.fullmatch("[0-9a-f]{32}", body["operation"])
    ):
        raise ValueError("Supply the selected payment and its current version.")
    operation = body["operation"]
    key = digest(body)
    with LedgerWriter(root, post_commit=(after_commit(settings),)).session() as session:
        if session.format3:
            if saved := session.prior(operation, key):
                return session.committed(dict(saved, replayed=True))
            docs = session.absolute_documents()
            lines = audit.records(session.export())
        else:
            tx, saved = file_transaction(settings, operation, key)
            if saved:
                return saved
            docs = load(root)
            lines = audit.records(root)
        policy(settings)
        # Keep the writer’s pinned snapshot intact for the native before/after check.
        before, docs = docs, deepcopy(docs)
        message = prepare(root, docs, lines, body)
        changes = {path: v for path, v in docs.items() if before[path] != v}
        if not changes:
            raise ValueError(STALE)
        old = {e["id"]: e for e in entries(before)}
        new = {e["id"]: e for e in entries(docs)}
        for identity, e in new.items():
            if old[identity] != e:
                enforce_locks(old[identity], e, before, root)
        raise_failure(docs, root)
        view = session.export()
        check_card_statements(
            {view / p.relative_to(root): v for p, v in docs.items()}, view
        )

        def rules(snapshot):
            return {r["id"]: r for r in snapshot[root / "data/forecast.json"]}

        paths = [
            dict(path=path.relative_to(root).as_posix(), status="modified")
            for path in sorted(changes)
        ]
        change = audit.event(
            "change",
            actor="user",
            message=message,
            change_id="",
            commit=None,
            entries=entry_changes(dict(before=old, after=new)),
            rules=rule_changes(dict(before=rules(before), after=rules(docs))),
            paths=paths,
        )
        if len(change["rules"]) == 2:
            change["note"] = "Combined recurring payment"
        events = [change]
        if body["issue"]:
            events.append(
                audit.event(
                    "review-resolution",
                    actor="user",
                    review_issue_id=body["issue"],
                    operation_id=operation,
                    note="Matched this repayment to the selected purchases. The full repayment is accounted for.",
                )
            )
        result = dict(audit_id=change["id"])
        if not session.format3:
            return publish_files(
                tx, session.fd, changes, events, message + "\n\n" + tx.marker, result
            )
        session.validate_documents(docs)
        documents = {p.relative_to(root).as_posix(): v for p, v in changes.items()}

        def check_match(plan):
            if plan["audit"] != events or plan["documents"] != documents:
                raise ValueError(STALE)

        return session.plan(
            "setup",
            dict(
                action="match_payment",
                description=message,
                documents=documents,
                resolution=events[1] if body["issue"] else None,
            ),
            lambda: dict(
                versions=session.versions("ledger"),
                documents=session.documents(*documents),
            ),
            lambda: dict(
                actor="user",
                operation_id=operation,
                audit_id=change["id"],
                time=change["time"],
            ),
            key=key,
            checks=(check_match,),
        )()
