"""Owner-selected links between saved entries. No agent-supplied posting edits."""

from copy import deepcopy
from datetime import date
from decimal import Decimal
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
    occurrence,
    paying,
    payee_match,
    period_for,
    recompute_estimate,
    read_only_pass,
    same_payment,
    simple_payment,
    step_months,
)
from rules_service import (
    chosen_links,
    combined_payments,
    decimal_text,
    digest,
    ignored_entries,
    policy,
    released_due,
    snapshot_inputs,
)
from setup_ledger import minor_units
from review_checks import automatic_matches, checks_for, possible_duplicates, settled
from store import entries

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


def plausible(rule, e, accounts, due):
    """The payment's details when it could be this rule's payment for that due date."""
    if e["reimbursement"] or e["status"] != "confirmed":
        return None
    paid, expected = paying(e, accounts), paying(rule, accounts)
    if not paid or not expected or paid["commodity"] != expected["commodity"]:
        return None
    gap = days_apart(e["date"], due)
    main = {p["account"] for p in main_postings(rule, accounts)}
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
        return None
    if rule["amount"] == "varies" and (not simple_payment(e, accounts) or not merchant):
        return None
    changes = []
    if not same_amount:
        changes.append("amount")
    if paid["account"] != expected["account"]:
        changes.append("paying account")
    if main != destinations:
        changes.append("categories")
    if gap:
        changes.append("date")
    return dict(
        id=e["id"],
        description=e["description"],
        date=e["date"],
        amount=str(-Decimal(paid["amount"])),
        account=paid["account"],
        changes=changes,
        rank=(not merchant, not overlap, gap),
    )


def days_apart(one, two):
    return abs((date.fromisoformat(one) - date.fromisoformat(two)).days)


def matchable(rule, accounts):
    return bool(
        active(rule)
        and not rule["bill"]
        and paying(rule, accounts)
        and main_postings(rule, accounts)
    )


def rule_candidates(rule, actual, accounts):
    """Payments offered without asking: near the current due date. Never auto-link."""
    due = rule["date"]
    if not matchable(rule, accounts) or any(
        e["rule"] == dict(id=rule["id"], occurrence=due) for e in actual
    ):
        return []
    found = [
        plausible(rule, e, accounts, due)
        for e in actual
        if not e["rule"]
        and days_apart(e["date"], due) <= 14
        and period_for(rule, e["date"]) == due
    ]
    return sorted((c for c in found if c), key=lambda c: c["rank"])


# A payment can cover a due date up to two months away, within a year of the current one.
PAYMENT_DAYS, RULE_DAYS = 62, 366


def due_choices(rule, actual, accounts, lines):
    """Every payment the owner can match, with the unpaid due dates each could cover."""
    if not matchable(rule, accounts):
        return []
    current = rule["date"]
    combined = combined_payments(lines)
    chosen = chosen_links(lines)
    paid = {}
    for e in actual:
        extra = combined.get(e["id"])
        for link in (e["rule"], extra[1] if extra and extra[0] == e["rule"] else None):
            if link and link["id"] == rule["id"]:
                paid[e["id"]] = link["occurrence"]
    billed = {
        r.get("entry_id")
        for r in lines
        if r["kind"] == "rule" and r["rule_action"] == "bill-paid"
    }
    # A matching payment without a link already counts for its nearest due date.
    unlinked = {
        e["id"]: period_for(rule, e["date"])
        for e in actual
        if not e["rule"]
        and e["status"] == "confirmed"
        and same_payment(e, rule, accounts)
        and payee_match(e, rule)
    }
    anchor = rule["schedule"]["anchor-day"] or date.fromisoformat(current).day
    anchored = dict(rule, schedule=dict(rule["schedule"], **{"anchor-day": anchor}))
    found = []
    for e in actual:
        day, previous = e["date"], paid.get(e["id"])
        if days_apart(day, current) > (PAYMENT_DAYS if previous else RULE_DAYS):
            continue
        if e["rule"] and (
            e["rule"]["id"] != rule["id"] or e["id"] in combined or e["id"] in billed
        ):
            continue
        usual = period_for(rule, day)
        candidate = plausible(rule, e, accounts, usual)
        if not candidate:
            continue
        taken = {day for i, day in paid.items() if i != e["id"]}
        # A rule whose day changed keeps its older links on the older day.
        months = {day[:7] for day in taken}
        counted = {day for i, day in unlinked.items() if i != e["id"]}

        def unpaid(due, taken=taken, months=months):
            return due not in taken and (due >= current or due[:7] not in months)

        base = anchored
        if previous:
            # Moving a payment first gives back the due date it covered.
            returned = released_due(e, rule, chosen) or min(current, previous)
            base = at(base, returned)
            base = at(base, occurrence(base))
        reach = 3 // step_months(rule) + 1
        months_away = (int(day[:4]) - int(current[:4])) * 12 + (
            int(day[5:7]) - int(current[5:7])
        )
        nearest = months_away // step_months(rule)
        due_dates = []
        for index in range(nearest - reach, nearest + reach + 1):
            due = occurrence(anchored, index)
            if (
                due == previous
                or not unpaid(due)
                or days_apart(due, current) > RULE_DAYS
                or due != usual
                and (days_apart(due, day) > PAYMENT_DAYS or due in counted)
            ):
                continue
            after, skipped = base, []
            if due >= base["date"]:
                while after["date"] < due:
                    if unpaid(after["date"]):
                        skipped.append(after["date"])
                    after = advance(after, after["date"])
                after = advance(after, due)
            if due >= base["date"] or previous:
                while not unpaid(after["date"]):
                    after = advance(after, after["date"])
            due_dates.append(dict(date=due, next_due=after["date"], skipped=skipped))
        if not due_dates:
            continue
        near = usual == current and days_apart(day, current) <= 14
        candidate.update(
            due_dates=due_dates,
            linked=previous,
            suggested=usual
            if not previous and any(d["date"] == usual for d in due_dates)
            else None,
            rank=(
                bool(previous),
                not near,
                candidate["rank"] if near else (),
                -date.fromisoformat(day).toordinal(),
            ),
        )
        found.append(candidate)
    return sorted(found, key=lambda c: c["rank"])


def at(rule, day):
    return dict(rule, date=day, schedule=dict(rule["schedule"], **{"from": day}))


def rule_option(rule, candidates, accounts):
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
        candidates=candidates,
    )


def combined_options(choice, rule, rules, actual, accounts):
    """An exact sum can explain a combined debit. The owner still chooses both."""
    if rule["amount"] == "varies":
        return
    for candidate in choice["candidates"]:
        if candidate["linked"] or choice["date"] not in (
            d["date"] for d in candidate["due_dates"]
        ):
            continue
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
            choice = rule_option(
                rule, rule_candidates(rule, actual, accounts), accounts
            )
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
        result = rule_option(rule, due_choices(rule, actual, accounts, lines), accounts)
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


def preview(settings, target="", issue="", payment="", *, inputs=None):
    if inputs is None:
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
    selection = body["selection"]
    if not isinstance(selection, dict) or not (
        {"payment", "due_date"} <= set(selection) <= {"payment", "due_date", "also"}
    ):
        raise ValueError(STALE)
    identity, second = selection["payment"], selection.get("also")
    candidate = next((c for c in choice["candidates"] if c["id"] == identity), None)
    due = next(
        (
            d
            for d in (candidate or {}).get("due_dates", [])
            if d["date"] == selection["due_date"]
        ),
        None,
    )
    if not candidate or not due:
        raise ValueError(STALE)
    rule = next(r for r in rules if r["id"] == target)
    if second:
        if due["date"] != rule["date"] or not any(
            r["id"] == second for r in candidate.get("also", [])
        ):
            raise ValueError(STALE)
        other = next(r for r in rules if r["id"] == second)
        other.update(advance(other, other["date"]))
    by_id[identity]["rule"] = dict(id=target, occurrence=due["date"])
    if due["next_due"] != rule["date"]:
        schedule = rule["schedule"]
        schedule["anchor-day"] = (
            schedule["anchor-day"] or date.fromisoformat(rule["date"]).day
        )
        rule["date"] = schedule["from"] = due["next_due"]
    if rule["amount"] == "varies":
        ignored = ignored_entries(lines)
        recompute_estimate(
            rule,
            [e for e in actual if e["id"] not in ignored],
            docs[root / "data/accounts.json"]["accounts"],
        )
    if second:
        return "Match one combined payment to two recurring expenses"
    if candidate["linked"]:
        return "Change which due date a saved payment covers"
    return "Link saved payment to one forecast occurrence"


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
        if saved := session.prior(operation, key):
            return session.committed(dict(saved, replayed=True))
        docs = session.absolute_documents()
        lines = session.audit_lines()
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
        check_card_statements(docs, root)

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
