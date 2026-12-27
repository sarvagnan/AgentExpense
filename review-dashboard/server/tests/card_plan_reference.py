"""Card planner with full scans. legacy=True retains the original 39b51518 rules.

Only the card path and its local helpers are retained. Keep the original scans
independent of statement_rules so a change to its matching logic is observable.
Both planners still use the same ledger and row reconciliation primitives.
"""

from collections import Counter
from decimal import Decimal
import re
import unicodedata
from statement_readers import money_text
from reconcile_statement import (
    review_conflicts,
    DATE_CLEAR,
    EXACT_MATCH,
    FOREIGN_CLEAR,
    activity,
    card_amount,
    date_matches,
    match_question,
    reconcile,
    row_candidates,
    select_account,
)
from store import entries, posting

MATCH_RULE_VERSION = 5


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


def _name(label):
    # Use word boundaries and Unicode marks, independent of the production fast path.
    words = []
    word = ""
    for c in unicodedata.normalize("NFC", label.casefold()):
        if c.isalnum() or (word and unicodedata.category(c)[0] == "M"):
            word += c
        elif word:
            words.append(word)
            word = ""
    return " ".join(words + ([word] if word else []))


def _expenses(entry, account, currency):
    if not entry or entry.get("status") != "confirmed" or entry.get("original-amount"):
        return None
    posts = entry["postings"]
    if any(
        p["commodity"] != currency or p.get("date") or p.get("cost") or p.get("assert")
        for p in posts
    ):
        return None
    other = [p for p in posts if p["account"] != account]
    if not other or len(posts) != len(other) + 1:
        return None
    if any(
        not p["account"].startswith("Expenses:")
        or p["account"] == "Expenses:Uncategorized"
        or Decimal(p["amount"]) <= 0
        for p in other
    ):
        return None
    if sum(Decimal(p["amount"]) for p in posts) != 0:
        return None
    return other


def _scan(row, rows, history, decisions, by_id, account, currency):
    """Re-evaluate the new policy by scanning all peers for each unresolved row."""
    name = _name(row["description"])
    amount = Decimal(row["amount"])
    if not name or not amount:
        return None
    if row["direction"] == "Credit":
        peers = [
            r
            for r in rows
            if r["serial"] != row["serial"]
            and _name(r["description"]) == name
            and Decimal(r["amount"]) == amount
        ]
        if (
            row.get("foreignAmount")
            or any(
                other["direction"] == "Credit"
                and other["serial"] != row["serial"]
                and _name(other["description"]) == name
                and Decimal(other["amount"])
                for other in rows
            )
            or len(peers) != 1
            or peers[0].get("foreignAmount")
            or peers[0]["direction"] != "Debit"
            or peers[0]["date"] > row["date"]
        ):
            return None
        source = decisions.get(peers[0]["serial"])
        if not source:
            return None
        choice = source.get("decision")
        if (
            choice
            and choice["action"] != "match"
            or not choice
            and source["needs_user"]
        ):
            return None
        identity = (choice or {}).get("entry_id") or source["entry_id"]
        charge = by_id.get(identity)
        expenses = _expenses(charge, account, currency)
        if not expenses or card_amount(charge, account) != -amount:
            return None
        return (
            "reversal",
            "Reverses the same merchant and amount on this statement, using the charge’s accounts.",
            [
                posting(p["account"], money_text(-Decimal(p["amount"])), currency)
                for p in expenses
            ]
            + [posting(account, money_text(amount), currency)],
        )
    if row.get("foreignAmount"):
        return None
    matches = [(e, "booked_before") for e in history if _name(e["description"]) == name]
    if not matches:
        for e in history:
            if _name(e["description"].split(" — ")[-1]) == name:
                matches.append((e, "booked_before"))
            if any(
                note.startswith("statement merchant: ")
                and _name(note.removeprefix("statement merchant: ")) == name
                for note in e.get("notes", [])
            ):
                matches.append((e, "familiar_merchant"))
    accounts = set()
    for entry, _ in matches:
        posts = _expenses(entry, account, currency)
        if not posts or len(posts) != 1:
            return None
        accounts.add(posts[0]["account"])
    if len(accounts) != 1:
        return None
    last, rule = max(matches, key=lambda m: (m[0]["date"], m[1] == "booked_before"))
    day = last["date"]
    why = (
        f"Same description as {day}: use its accounts."
        if rule == "booked_before"
        else f"Statement merchant seen on {day}; use the same posting proportions."
    )
    return (
        rule,
        why,
        [
            posting(accounts.pop(), money_text(amount), currency),
            posting(account, money_text(-amount), currency),
        ],
    )


def plan(documents, statement, root, *, fixed=None, legacy=False):
    fixed = fixed or {}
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
    history = [
        e
        for e in actual
        if ((e["statement"] or {}).get("end") or "9999") < statement["periodEnd"]
        and activity(e, account)
    ]
    for row in rows:
        if row["serial"] in decisions:
            continue
        if not legacy:
            result = _scan(row, rows, history, decisions, by_id, account, currency)
            if result:
                rule, why, postings = result
                settle(row, rule, why, postings=postings)
            else:
                settle(
                    row,
                    "needs_you",
                    "No safe precedent. Choose an account, or keep the statement description as pending.",
                )
                decisions[row["serial"]]["needs_user"] = True
            continue
        n = normal(row["description"])
        precedents = [
            e
            for e in history
            if normal(e["description"].split(" — ")[-1]) == n
            or normal(e["description"]) == n
        ]
        if precedents:
            last = max(precedents, key=lambda e: (e["date"], e["statement"]["end"]))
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
        opposite = [
            r
            for r in rows
            if r["serial"] != row["serial"]
            and normal(r["description"]) == n
            and r["amount"] == row["amount"]
            and r["direction"] != row["direction"]
        ]
        pair = next(
            (decisions[r["serial"]] for r in opposite if r["serial"] in decisions), None
        )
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
        merchants = [
            e
            for e in history
            if any(
                note.startswith("statement merchant: ")
                and normal(note.removeprefix("statement merchant: ")) == n
                for note in e.get("notes", [])
            )
        ]
        if merchants:
            last = max(merchants, key=lambda e: (e["date"], e["statement"]["end"]))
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
