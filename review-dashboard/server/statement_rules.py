"""Conservative statement decisions, learned from the actual store's precedents."""

from collections import Counter
from decimal import ROUND_FLOOR, Decimal
import re
from reconcile_statement import merchant_name as normal
from statement_readers import money_text
from reconcile_statement import (
    review_conflicts,
    DATE_CLEAR,
    EXACT_MATCH,
    FOREIGN_CLEAR,
    activity,
    card_amount,
    date_matches,
    foreign,
    match_question,
    reconcile,
    row_candidates,
    select_account,
)
from store import entries, posting

MATCH_RULE_VERSION = 5


def _purchase_expenses(entry, account, currency, *, expected=None):
    """Return the expense side of a plain, balanced purchase."""
    if entry.get("status") != "confirmed" or entry.get("original-amount"):
        return None
    charge, expenses = None, []
    for p in entry["postings"]:
        if (
            p["commodity"] != currency
            or p.get("cost")
            or p.get("assert")
            or p.get("date")
        ):
            return None
        amount = Decimal(p["amount"])
        if p["account"] == account:
            if charge is not None or amount >= 0:
                return None
            charge = -amount
        elif (
            amount > 0
            and p["account"].startswith("Expenses:")
            and p["account"] != "Expenses:Uncategorized"
        ):
            expenses.append(p)
        else:
            return None
    if charge is None or (expected is not None and charge != expected):
        return None
    if sum(Decimal(p["amount"]) for p in expenses) != charge:
        return None
    return expenses


def fixed_matches(fixed):
    return {
        item["decision"].get("entry_id") or item["entry_id"]
        for item in fixed.values()
        if item["decision"]["action"] in ("match", "conversion")
    }


def saved_choices(session):
    # Bank plans also store automatic conversions in "decision". Only carry
    # those forward if the owner actually chose them on the checklist.
    last = {choice["serial"]: choice for choice in session.get("decisions", ())}
    return {
        item["row"]["serial"]: item
        for item in session["plan"]["items"]
        if (choice := item.get("decision"))
        and (
            choice["action"] != "conversion"
            or (
                (event := last.get(item["row"]["serial"], {})).get("action")
                == "conversion"
                and event.get("entry_id") == choice.get("entry_id")
            )
        )
    }


def review_dependent_refund(checklist, charge):
    """A different charge selection invalidates any allocation derived from it."""
    if charge["direction"] != "Debit":
        return
    for item in checklist["items"]:
        if item["rule"] != "reversal":
            continue
        refund = item["row"]
        if Decimal(refund["amount"]) != Decimal(charge["amount"]) or normal(
            refund["description"]
        ) != normal(charge["description"]):
            continue
        item.update(
            rule="needs_you",
            why="The matching charge changed. Check the refund allocation.",
            needs_user=True,
            postings=None,
        )
        checklist["counts"] = dict(Counter(i["rule"] for i in checklist["items"]))
        return


def _card_history(actual, account, currency, end, wanted):
    """A full name outranks aliases. Within either group every purchase must agree."""
    if not wanted:
        return {}
    full, aliases = {}, {}

    def remember(index, name, entry, rule):
        if name not in wanted:
            return
        # Never extrapolate a split. None blocks weaker or older evidence,
        # including conflicts on the same date in either ledger order.
        if len(entry["postings"]) != 2:
            index[name] = None
            return
        expenses = _purchase_expenses(entry, account, currency)
        if not expenses:
            index[name] = None
            return
        category = expenses[0]["account"]
        if name in index:
            previous = index[name]
            if previous is None or previous[0] != category:
                index[name] = None
                return
            _, day, source = previous
            if (
                day > entry["date"]
                or day == entry["date"]
                and source == "booked_before"
            ):
                return
        index[name] = category, entry["date"], rule

    prefix = "statement merchant: "
    for entry in actual:
        filed = (entry["statement"] or {}).get("end")
        if not filed or filed >= end or not activity(entry, account):
            continue
        description = entry["description"]
        remember(full, normal(description), entry, "booked_before")
        if " — " in description:
            remember(
                aliases, normal(description.rsplit(" — ", 1)[1]), entry, "booked_before"
            )
        for note in entry.get("notes", []):
            if note.startswith(prefix):
                remember(
                    aliases,
                    normal(note.removeprefix(prefix)),
                    entry,
                    "familiar_merchant",
                )
    return aliases | full


def _reversal_sources(rows, names, decisions):
    """Require exactly one charge and one refund, including already decided rows."""
    if not any(
        r["direction"] == "Credit" and r["serial"] not in decisions for r in rows
    ):
        return {}
    # Include credits the owner has already resolved. A partial refund
    # alongside a full refund can exceed the same purchase even when their
    # amounts differ. Leave the allocation to the owner in that case.
    debits, credits, credited = {}, {}, {}
    for row in rows:
        name = names[row["serial"]]
        if not name:
            continue
        key = name, Decimal(row["amount"])
        if row["direction"] == "Credit":
            credited[name] = credited.get(name, Decimal(0)) + key[1]
        index = debits if row["direction"] == "Debit" else credits
        index[key] = row if key not in index else None
    return {
        credit["serial"]: debit["serial"]
        for key, credit in credits.items()
        if credit
        and not credit.get("foreignAmount")
        and credited[key[0]] == key[1]
        and (debit := debits.get(key))
        and not debit.get("foreignAmount")
        and debit["date"] <= credit["date"]
    }


def _reversal(pair, by_id, account, currency, amount):
    """Undo a recorded purchase exactly, never scale it for a partial refund."""
    choice = pair.get("decision")
    if choice:
        if choice["action"] != "match":
            return None
        identity = choice.get("entry_id") or pair["entry_id"]
    else:
        if pair["needs_user"]:
            return None
        identity = pair["entry_id"]
    entry = by_id.get(identity)
    if not entry:
        return None
    expenses = _purchase_expenses(entry, account, currency, expected=amount)
    if not expenses:
        return None
    return [
        posting(p["account"], money_text(-Decimal(p["amount"])), currency)
        for p in expenses
    ] + [posting(account, money_text(amount), currency)]


def plan(documents, statement, root, *, fixed=None):
    fixed = fixed or {}
    if statement.get("kind") == "bank":
        from reconcile_bank import bank_plan
        from ledger_manifest import read_manifest

        result = bank_plan(
            documents,
            statement,
            root,
            read_manifest(root).get("startDate"),
            fixed=fixed,
            reserved=fixed_matches(fixed),
        )
        return dict(result, match_rule_version=MATCH_RULE_VERSION)
    account = select_account(
        documents,
        root,
        None if statement.get("accountAssigned") else statement.get("card_last4"),
        statement.get("account"),
    )
    currency = documents[root / "data/accounts.json"]["accounts"][account]["currency"]
    rows = statement["rows"]
    report = reconcile(
        documents,
        rows,
        end=statement["periodEnd"],
        start=statement["periodStart"],
        total_due=statement["totalDue"],
        root=root,
        account=account,
        balance_style=False,
    )
    actual = entries(documents)
    by_id = {e["id"]: e for e in actual}
    available = [
        e
        for e in actual
        if not (e["statement"] or {}).get("end") and activity(e, account)
    ]
    used, decisions = fixed_matches(fixed), dict(fixed)
    buckets = {
        item["row"]["serial"]: item
        for key in ("alreadyMembers", "serialMatches", "candidateRows", "newRows")
        for item in report[key]
    }

    def settle(row, rule, why, entry=None, postings=None):
        item = dict(
            row=row,
            rule=rule,
            why=why,
            entry_id=entry["id"] if entry else None,
            entry_description=entry["description"] if entry else None,
            postings=postings,
            needs_user=False,
            decision=None,
            candidates=[],
        )
        decisions[row["serial"]] = item
        if entry:
            used.add(entry["id"])

    for row in rows:
        bucket = buckets[row["serial"]]
        if (
            row["serial"] not in decisions
            and bucket.get("entryId")
            and not bucket.get("warnings")
            and bucket["entryId"] not in used
        ):
            settle(
                row,
                "serial",
                "The serial and signed account-currency amount match this entry.",
                by_id[bucket["entryId"]],
            )
    candidates_by_row = {}
    for row in rows:
        serial = row["serial"]
        if serial in decisions:
            continue
        bucket = buckets[serial]
        candidates = bucket.get("candidates", [])
        if bucket.get("warnings"):
            candidates = row_candidates(row, available, account, currency)
        candidates_by_row[serial] = [c for c in candidates if c["entryId"] not in used]
    tied = set()
    clear = date_matches(
        candidates_by_row, {row["serial"]: row["date"] for row in rows}, tied=tied
    )
    for row in rows:
        serial = row["serial"]
        candidates = candidates_by_row.get(serial, [])
        if serial in clear and clear[serial].get("conversion"):
            match = clear[serial]
            settle(row, "foreign_currency", FOREIGN_CLEAR, by_id[match["entryId"]])
            decisions[serial].update(
                candidates=candidates, conversion=match["conversion"]
            )
        elif serial in clear:
            match = clear[serial]
            payment = (
                row["direction"] == "Credit"
                and "payment received" in row["description"].casefold()
            )
            alone = len(candidates) == 1
            settle(
                row,
                "payment" if payment else "exact",
                EXACT_MATCH if alone else DATE_CLEAR,
                by_id[match["entryId"]],
            )
            decisions[serial]["candidates"] = candidates
        elif candidates:
            item = dict(
                row=row,
                rule="needs_you",
                entry_id=None,
                entry_description=None,
                postings=None,
                needs_user=True,
                decision=None,
                candidates=candidates,
            )
            match_question(item, candidates)
            decisions[serial] = item
        elif serial not in decisions and buckets[serial].get("warnings"):
            decisions[serial] = dict(
                row=row,
                rule="needs_you",
                why=buckets[serial]["warnings"][0],
                entry_id=None,
                entry_description=None,
                postings=None,
                needs_user=True,
                decision=None,
                candidates=[],
            )
    for serial in tied:
        decisions[serial]["tiebreak"] = True
    review_conflicts(decisions.values(), by_id, account, currency, used, fixed)
    names = {r["serial"]: normal(r["description"]) for r in rows}
    wanted = {
        names[r["serial"]]
        for r in rows
        if r["serial"] not in decisions
        and r["direction"] == "Debit"
        and not r.get("foreignAmount")
    }
    wanted.discard("")
    history = _card_history(actual, account, currency, statement["periodEnd"], wanted)
    sources = _reversal_sources(rows, names, decisions)
    for row in rows:
        serial = row["serial"]
        if serial in decisions:
            continue
        amount = Decimal(row["amount"])
        if row["direction"] == "Credit":
            pair = decisions.get(sources.get(serial))
            postings = (
                _reversal(pair, by_id, account, currency, amount) if pair else None
            )
            if postings:
                settle(
                    row,
                    "reversal",
                    "Reverses the same merchant and amount on this statement, using the charge’s accounts.",
                    postings=postings,
                )
                continue
        elif not row.get("foreignAmount") and amount > 0:
            precedent = history.get(names[serial])
            if precedent:
                category, day, rule = precedent
                settle(
                    row,
                    rule,
                    f"Same description as {day}: use its accounts."
                    if rule == "booked_before"
                    else f"Statement merchant seen on {day}; use the same posting proportions.",
                    postings=[
                        posting(category, money_text(amount), currency),
                        posting(account, money_text(-amount), currency),
                    ],
                )
                continue
        decisions[row["serial"]] = dict(
            row=row,
            rule="needs_you",
            why="No safe precedent. Choose an account, or keep the statement description as pending.",
            entry_id=None,
            entry_description=None,
            postings=None,
            needs_user=True,
            decision=None,
            candidates=[],
        )
    result = [decisions[r["serial"]] for r in rows]
    unmatched = [
        dict(
            entry_id=e["id"],
            date=e["date"],
            description=e["description"],
            amount=str(card_amount(e, account)),
        )
        for e in available
        if e["id"] not in used and e["date"] <= statement["periodEnd"]
    ]
    return dict(
        items=result,
        unmatched=unmatched,
        counts=dict(Counter(i["rule"] for i in result)),
        match_rule_version=MATCH_RULE_VERSION,
    )


def billed_shares(amounts, billed):
    """The billed total split across foreign postings in proportion to their signed amounts.

    Shares are rounded to the billed amount's places with the largest-remainder method,
    so they net to the billed amount exactly (with the sign of the postings' net); each
    keeps its posting's sign. A share that would round to zero or flip sign refuses.
    """
    net = sum(amounts, Decimal(0))
    if net == 0 or billed <= 0:
        raise ValueError(
            "The billed amount can't be split across postings that net to zero. Use Edit entry."
        )
    step = Decimal(1).scaleb(min(billed.as_tuple().exponent, -2))
    exact = [amount * billed / abs(net) / step for amount in amounts]
    floors = [value.to_integral_value(rounding=ROUND_FLOOR) for value in exact]
    target = (billed / step) * (1 if net > 0 else -1)
    missing = int(target - sum(floors, Decimal(0)))
    order = sorted(
        range(len(exact)), key=lambda index: (-(exact[index] - floors[index]), index)
    )
    for index in order[:missing]:
        floors[index] += 1
    shares = [units * step for units in floors]
    if sum(shares, Decimal(0)) != target * step or any(
        share == 0 or (share > 0) != (amount > 0)
        for share, amount in zip(shares, amounts)
    ):
        raise ValueError(
            "The billed amount can't be split across these postings exactly. Use Edit entry."
        )
    return shares


def conversion_allocation(entry, row, account):
    currency = next(
        p["commodity"] for p in entry["postings"] if p["account"] == account
    )
    old = card_amount(entry, account)
    original = foreign(entry, currency)
    if original is None:
        raise ValueError("Original currency is missing")
    foreign_posts = [
        p for p in entry["postings"] if p["commodity"] == row["foreignCurrency"]
    ]
    if abs(sum((Decimal(p["amount"]) for p in foreign_posts), Decimal(0))) != Decimal(
        row["foreignAmount"]
    ):
        raise ValueError("Foreign allocation changed since review")
    shares = billed_shares(
        [Decimal(p["amount"]) for p in foreign_posts], Decimal(row["amount"])
    )
    net = sum((Decimal(p["amount"]) for p in foreign_posts), Decimal(0))
    if (net > 0) != (row["direction"] == "Debit"):
        raise ValueError(
            "The billed amount can't balance these postings: the card charge and the foreign amount point opposite ways. Use Edit entry."
        )
    return currency, old, [format(abs(share), "f") for share in shares]


def convert(entry, row, account):
    currency, old, shares = conversion_allocation(entry, row, account)
    foreign_posts = (
        p for p in entry["postings"] if p["commodity"] == row["foreignCurrency"]
    )
    for p, share in zip(foreign_posts, shares):
        # A total cost is positive; hledger applies the posting's sign.
        p["cost"] = dict(amount=share, commodity=currency, per="total")
    for p in entry["postings"]:
        if p["account"] == account:
            p["amount"] = (
                "-" + row["amount"] if row["direction"] == "Debit" else row["amount"]
            )
    entry["notes"].append(
        f"statement charge: {row['amount']} {currency} for {row['foreignAmount']} {row['foreignCurrency']}; replaces {abs(old):.2f} {currency} prior card posting"
    )


def rehearsal(argv=None):
    """Report only counts from a fresh plan for a saved session."""
    import argparse
    import json
    from pathlib import Path
    from read_cache import committed_inputs

    parser = argparse.ArgumentParser(description=rehearsal.__doc__)
    parser.add_argument("--root", required=True, type=Path, help="Private ledger copy")
    parser.add_argument("--session", required=True, help="Pending statement session ID")
    args = parser.parse_args(argv)
    if not re.fullmatch("[a-f0-9]{32}", args.session):
        parser.error("Expected a 32-character hexadecimal session ID.")
    try:
        root = args.root.resolve()
        session = json.loads(
            (root / "drafts/statements" / args.session / "session.json").read_text()
        )
        _, documents, *_ = committed_inputs(root)
        checklist = plan(
            documents, session["statement"], root, fixed=saved_choices(session)
        )
    except (OSError, ValueError, KeyError):
        parser.exit(
            1,
            "Could not plan the saved statement. Check the ledger copy and session ID.\n",
        )
    asked_as_match = sum(
        i["needs_user"]
        and not i["decision"]
        and bool(i["candidates"] or i.get("conversion"))
        for i in checklist["items"]
    )
    asked = sum(i["needs_user"] and not i["decision"] for i in checklist["items"])
    print(
        json.dumps(
            dict(
                settled=len(checklist["items"]) - asked,
                asked_as_match=asked_as_match,
                asked_as_new=asked - asked_as_match,
            )
        )
    )


if __name__ == "__main__":
    rehearsal()
