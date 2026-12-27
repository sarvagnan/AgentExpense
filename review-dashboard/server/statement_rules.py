"""Conservative statement decisions, learned from the actual store's precedents."""

from collections import Counter
from decimal import ROUND_FLOOR, Decimal
import re
from reconcile_statement import (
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

MATCH_RULE_VERSION = 4


def normal(value):
    return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()


def scaled_postings(entry, row, account):
    """Copy the known posting proportions, refusing complex or foreign-currency precedents."""
    currency = next(
        p["commodity"] for p in entry["postings"] if p["account"] == account
    )
    old = card_amount(entry, account)
    if not old or any(
        p["commodity"] != currency or p.get("cost") or p.get("assert") or p.get("date")
        for p in entry["postings"]
    ):
        return None
    total = Decimal(row["amount"]) * (-1 if row["direction"] == "Debit" else 1)
    result = []
    allocated = Decimal(0)
    noncard = [p for p in entry["postings"] if p["account"] != account]
    for i, p in enumerate(noncard):
        amount = (
            -total - allocated
            if i == len(noncard) - 1
            else (Decimal(p["amount"]) * total / old).quantize(Decimal(".01"))
        )
        allocated += amount
        result.append(posting(p["account"], f"{amount:.2f}", currency))
    return result + [posting(account, f"{total:.2f}", currency)]


def fixed_matches(fixed):
    return {
        item["decision"].get("entry_id") or item["entry_id"]
        for item in fixed.values()
        if item["decision"]["action"] in ("match", "conversion")
    }


def saved_choices(session):
    return {
        item["row"]["serial"]: item
        for item in session["plan"]["items"]
        if item.get("decision")
    }


def _card_history(actual, account, end, wanted):
    """Latest eligible entry per requested description or merchant, first on ties."""
    descriptions, merchants = {}, {}
    if not wanted:
        return descriptions, merchants

    def rank(entry):
        return entry["date"], entry["statement"]["end"]

    def remember(index, name, entry):
        if name in wanted:
            # As in max over the full history, keep the first entry on a tie.
            index[name] = max(index[name], entry, key=rank) if name in index else entry

    prefix = "statement merchant: "
    for entry in actual:
        filed = (entry["statement"] or {}).get("end") or "9999"
        if filed >= end or not activity(entry, account):
            continue
        description = entry["description"]
        remember(descriptions, normal(description), entry)
        if " — " in description:
            remember(descriptions, normal(description.rsplit(" — ", 1)[1]), entry)
        for note in entry.get("notes", []):
            if note.startswith(prefix):
                remember(merchants, normal(note.removeprefix(prefix)), entry)
    return descriptions, merchants


def _reversal_sources(rows, names, decisions):
    """First decided debit visible to each credit, in statement order."""
    if not any(
        r["direction"] == "Credit" and r["serial"] not in decisions for r in rows
    ):
        return {}

    # Fixed choices and matches from earlier passes are visible anywhere.
    decided = {}
    for row in rows:
        serial = row["serial"]
        if row["direction"] == "Debit" and serial in decisions:
            decided.setdefault((names[serial], row["amount"]), serial)

    # Every preceding row will have a decision by the time we reach a credit.
    # Even a debit needing review takes precedence over a later matched debit.
    earlier, sources = {}, {}
    for row in rows:
        serial = row["serial"]
        key = names[serial], row["amount"]
        if row["direction"] == "Debit":
            earlier.setdefault(key, serial)
        elif serial not in decisions:
            sources[serial] = earlier.get(key, decided.get(key))
    return sources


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
    names = {r["serial"]: normal(r["description"]) for r in rows}
    wanted = {
        names[r["serial"]]
        for r in rows
        if r["serial"] not in decisions and not r.get("foreignAmount")
    }
    descriptions, merchants = _card_history(
        actual, account, statement["periodEnd"], wanted
    )
    sources = _reversal_sources(rows, names, decisions)
    for row in rows:
        if row["serial"] in decisions:
            continue
        n = names[row["serial"]]
        last = descriptions.get(n)
        if last:
            postings = (
                None
                if row.get("foreignAmount")
                else scaled_postings(last, row, account)
            )
            if postings:
                settle(
                    row,
                    "booked_before",
                    f"Same description as {last['date']}: use its accounts.",
                    postings=postings,
                )
                continue
        # Evidenced reversal of a charge on this very statement, including a
        # charge already recorded before the statement arrived.
        pair = decisions.get(sources.get(row["serial"]))
        if pair and row["direction"] == "Credit":
            template = by_id.get(pair["entry_id"])
            postings = scaled_postings(template, row, account) if template else None
            if postings:
                settle(
                    row,
                    "reversal",
                    "Reverses the same merchant and amount on this statement, using the charge’s accounts.",
                    postings=postings,
                )
                continue
        last = merchants.get(n)
        if last:
            postings = (
                None
                if row.get("foreignAmount")
                else scaled_postings(last, row, account)
            )
            if postings:
                settle(
                    row,
                    "familiar_merchant",
                    f"Statement merchant seen on {last['date']}; use the same posting proportions.",
                    postings=postings,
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
