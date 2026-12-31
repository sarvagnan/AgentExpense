"""Re-evaluate typed Add observations using the saved ledger, never draft amounts."""

from datetime import datetime, timedelta
from decimal import Decimal
import re

MONEY = {"bank", "card", "cash", "wallet"}
REPAYMENT = "Which purchase did this payment repay?"
ROUNDING = "Check the receipt components against the payment."


def credits_person(entry, accounts):
    return any(
        accounts.get(p["account"], {}).get("kind") == "person"
        and Decimal(p["amount"]) < 0
        for p in entry["postings"]
    )


def balanced_rounding(check, entry, accounts):
    from setup_ledger import minor_units

    code = check.get("currency")
    parts = check.get("components")
    if (
        not isinstance(code, str)
        or not isinstance(parts, list)
        or not 2 <= len(parts) <= 128
    ):
        return False
    numbers = [check.get("printed"), check.get("charged"), *parts]
    if not all(
        isinstance(v, str) and re.fullmatch(r"-?[0-9]{1,15}(?:\.[0-9]{1,6})?", v)
        for v in numbers
    ):
        return False
    printed, charged, *components = map(Decimal, numbers)
    rows = entry["postings"]
    paid = [p for p in rows if accounts.get(p["account"], {}).get("kind") in MONEY]
    return (
        printed == charged > 0
        and len(paid) == 1
        and -Decimal(paid[0]["amount"]) == printed
        and all(p["commodity"] == code and not p.get("cost") for p in rows)
        and sum(Decimal(p["amount"]) for p in rows) == 0
        and abs(sum(components) - printed) == Decimal(1).scaleb(-minor_units(code))
    )


def share(entry, accounts):
    if entry["status"] != "confirmed" or entry.get("possible-duplicate-of"):
        return None
    people = [
        p
        for p in entry["postings"]
        if accounts.get(p["account"], {}).get("kind") == "person"
    ]
    if len(people) != 1 or people[0].get("cost"):
        return None
    person = people[0]
    value = Decimal(person["amount"])
    if value < 0:
        money = [
            p
            for p in entry["postings"]
            if accounts.get(p["account"], {}).get("kind") in MONEY
        ]
        if (
            len(entry["postings"]) != 2
            or len(money) != 1
            or money[0].get("cost")
            or money[0]["commodity"] != person["commodity"]
            or Decimal(money[0]["amount"]) != -value
        ):
            return None
    return person["account"], person["commodity"], value


def fact_version(field, target, purchase, actual):
    """Note-only edits have no bearing on a payment's identity or evidence."""
    from review import digest

    def facts(identity):
        entry = actual.get(identity)
        return {k: v for k, v in entry.items() if k != "notes"} if entry else None

    return digest([field, facts(target), facts(purchase)])


def confirmations(lines):
    """Replay the exact fact that was on screen at the time of each decision."""
    findings = {}
    questions = {}
    for row in lines:
        if row["kind"] == "review-action" and row.get("action") == "acknowledge":
            for c in row["changes"]:
                if "other_id" in c and "decision" in c and "match_version" in c:
                    yield (
                        row,
                        dict(
                            field="repayment",
                            target=c["entry_id"],
                            purchase=c["other_id"],
                            version=c["match_version"],
                            note=c["decision"]["notes"],
                        ),
                        "Which purchase did this payment repay?",
                    )
        if row["kind"] in ("review", "review-message"):
            issue = row.get("review_issue_id", row["id"])
            findings[issue] = (row.get("suggestion") or {}).get("confirmation")
            if row.get("decide") or row.get("text"):
                questions[issue] = row.get("decide") or row["text"]
        if row["kind"] == "review-resolution":
            issue = row["review_issue_id"]
            fact = findings.get(issue)
            if fact and row.get("note") == fact["note"]:
                yield row, fact, questions.get(issue)


def still_applies(fact, actual):
    return fact["version"] == fact_version(
        fact["field"], fact["target"], fact["purchase"], actual
    )


def settled(lines, actual=None):
    return {
        fact["purchase"]: fact["target"]
        for _, fact, _ in confirmations(lines)
        if fact["purchase"] and (actual is None or still_applies(fact, actual))
    }


def already_confirmed(proposal, review, line):
    if (
        proposal.get("kind") != "confirmation"
        or review.lines[line].get("entry_id") != proposal["target"]
    ):
        return False
    return any(
        all(fact[k] == proposal[k] for k in ("field", "target", "purchase"))
        and still_applies(fact, review.entries_by_id)
        for _, fact, _ in confirmations(review.audit_rows)
    )


def settled_group(entry, actual, accounts):
    """Recheck every member. A shared label by itself cannot settle a debt."""
    group = entry and entry.get("reimbursement")
    if not group:
        return None
    members = [
        e
        for e in actual
        if (e.get("reimbursement") or {}).get("group") == group["group"]
    ]
    people = set()
    amounts = []
    for e in members:
        if e["status"] != "confirmed" or e.get("possible-duplicate-of"):
            return None
        parts = [
            p
            for p in e["postings"]
            if accounts.get(p["account"], {}).get("kind") == "person"
        ]
        if not parts or any(p["cost"] for p in parts):
            return None
        people.update((p["account"], p["commodity"]) for p in parts)
        amounts.append(sum(Decimal(p["amount"]) for p in parts))
    if len(people) == 1 and any(a > 0 for a in amounts) and not sum(amounts):
        return dict(
            purchases=sum(a > 0 for a in amounts),
            payments=sum(a < 0 for a in amounts),
            outstanding="0",
        )
    return None


def candidates(payment, actual, accounts, used, paired=()):
    value = share(payment, accounts)
    if (
        not value
        or value[2] >= 0
        or payment.get("reimbursement")
        or payment["id"] in paired
        or payment["id"] in used.values()
    ):
        return []
    person, code, amount = value
    return [
        purchase
        for purchase in actual
        if purchase["id"] not in paired
        and not purchase.get("reimbursement")
        and purchase["id"] not in used
        and purchase["date"] <= payment["date"]
        and share(purchase, accounts) == (person, code, -amount)
        and any(p["account"].startswith("Expenses:") for p in purchase["postings"])
    ]


def owner_named_purchase(draft, phrase):
    text = draft.get("text", "").casefold()
    if phrase in text:
        return True
    # A standalone answer can name the purchase. Never borrow the question,
    # extract a name from a longer reply or ignore a subsequent correction.
    questions = draft.get("questions") or []
    if not questions:
        return False
    answer = questions[-1].get("answer")
    return (
        isinstance(answer, str)
        and answer.strip().removesuffix(".").casefold() == phrase
        and not re.search(
            r"\b(no|not|never|maybe|possibly|unsure|either|or)\b|\?", phrase
        )
    )


def exact_memo(memo, payment, purchase, source, original):
    # Only verbatim owner text on both submissions can corroborate a match.
    if not isinstance(memo, str) or not original:
        return False
    phrase = memo.strip().casefold()
    words = {word for word in re.findall(r"[^\W\d_]+", phrase) if len(word) > 2}
    if (
        len(
            words
            - {"for", "repayment", "share", "payment", "paid", "the", "from", "with"}
        )
        < 2
    ):
        return False
    return (
        payment["date"] == purchase["date"]
        and phrase in purchase["description"].casefold()
        and owner_named_purchase(source, phrase)
        and owner_named_purchase(original, phrase)
    )


def possible_duplicates(actual, statements):
    paired = {
        key
        for s in statements
        for row in s.get("members", [])
        if row["disposition"] == "overlap-pending"
        for key in row["review-candidates"]
    }
    for item in actual:
        for link in item.get("possible-duplicate-of", []):
            paired.update((item["id"], link["id"]))
    return paired


def checks_for(lines):
    return {
        r["entry_id"]: r
        for r in lines
        if r["kind"] == "draft" and r.get("outcome") == "added" and r.get("entry_id")
    }


def typed_checks(source):
    checks = (source.get("proposal") or {}).get("review-checks")
    return (
        [check for check in checks if isinstance(check, dict)]
        if isinstance(checks, list)
        else []
    )


def automatic_matches(actual, accounts, paired, added, used):
    """Rebuild matches from the saved inputs, independently of the seven-day badge."""
    from collections import Counter

    matches = {}
    counts = None
    for key, source in added.items():
        entry = actual.get(key)
        checks = [c for c in typed_checks(source) if c.get("kind") == "repayment"]
        if not entry or len(checks) != 1 or not checks[0].get("memo"):
            continue
        check = checks[0]
        choices = candidates(entry, actual.values(), accounts, used, paired)
        if len(choices) != 1:
            continue
        purchase = choices[0]
        original = added.get(purchase["id"])
        if not original or (
            check.get("pending") and check["pending"] != original.get("draft_id")
        ):
            continue
        if not exact_memo(check["memo"], entry, purchase, source, original):
            continue
        if counts is None:
            counts = Counter(share(e, accounts) for e in actual.values())
        if counts[share(entry, accounts)] == 1:
            matches[purchase["id"]] = key
    return matches


def available(payment, actual, accounts, lines, paired):
    used = settled(lines, actual)
    used.update(automatic_matches(actual, accounts, paired, checks_for(lines), used))
    return candidates(payment, actual.values(), accounts, used, paired)


def observations(items, actual, accounts, paired, lines, at, *, pending=None):
    from review import version, decision_state

    added = checks_for(lines)
    if not any(typed_checks(r) for r in added.values()):
        return []
    decisions, touched = decision_state(lines)
    by_id = {e["id"]: e for e in actual}
    used = settled(lines, by_id)
    automatic = automatic_matches(by_id, accounts, paired, added, used)
    used.update(automatic)
    matched = {payment: purchase for purchase, payment in automatic.items()}
    cards = {c["id"]: c for c in items if c["kind"] == "doubt"}
    history = []
    for key, source in added.items():
        entry = by_id.get(key)
        checks = typed_checks(source)
        if not checks or not entry or entry["status"] != "confirmed" or key in paired:
            continue
        card = cards.get(key)
        doubts = list(card["doubts"]) if card else []
        for check in checks:
            detail = None
            if check.get("kind") == "rounding" and balanced_rounding(
                check, entry, accounts
            ):
                if ROUNDING in doubts:
                    doubts.remove(ROUNDING)
                detail = "Printed total matches the payment. Only the components differ by one minor unit."
            if check.get("kind") == "repayment" and credits_person(entry, accounts):
                if settled_group(entry, actual, accounts):
                    detail = "The linked purchases and repayment balance in full."
                    if REPAYMENT in doubts:
                        doubts.remove(REPAYMENT)
                elif key in matched:
                    detail = (
                        "Matched the transfer memo to "
                        + by_id[matched[key]]["description"]
                        + "."
                    )
                if REPAYMENT in doubts:
                    wait = check.get("pending")
                    decision = decisions.get(key, {})
                    sent = (
                        decision.get("status") == "followup"
                        and decision.get("label") == "Repayment details"
                        and decision.get("notes")
                    )
                    if (
                        sent
                        or key in used.values()
                        or (
                            isinstance(wait, str)
                            and pending
                            and at
                            < datetime.fromisoformat(source["time"]) + timedelta(days=1)
                            and not any(
                                r.get("draft_id") == wait for r in added.values()
                            )
                            and pending(wait)
                        )
                    ):
                        doubts.remove(REPAYMENT)
                    elif (
                        card is not None
                        and len(doubts) == 1
                        and (facts := share(entry, accounts))
                        and facts[2] < 0
                    ):
                        card["matches"] = [
                            dict(
                                id=e["id"],
                                date=e["date"],
                                description=e["description"],
                                version=version(e, touched),
                            )
                            for e in candidates(entry, actual, accounts, used, paired)
                        ]
            if detail:
                history.append(
                    dict(entry=entry["description"], time=source["time"], detail=detail)
                )
        if card:
            if doubts:
                card["doubts"] = doubts
            else:
                items.remove(card)
    return history[::-1]
