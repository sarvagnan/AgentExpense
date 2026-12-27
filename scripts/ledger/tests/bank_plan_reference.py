"""Test-only full-scan oracle based on 39b51518, with the bank safeguards.

Keep the original reconcile_bank planner and reconcile_statement.row_candidates
independent of the production search path. The unchanged date solver, posting
and currency helpers are shared. Update only for deliberate rule changes.
"""

from collections import Counter
from datetime import date
from decimal import Decimal
from difflib import SequenceMatcher
from reconcile_statement import merchant_name as normal
from statement_readers import signed, money_text, card_debt
from store import entries, posting
from reconcile_statement import (
    review_conflicts,
    AUTO_MATCH_DAYS,
    DATE_CLEAR,
    EXACT_MATCH,
    FOREIGN_CLEAR,
    activity,
    candidate_usage,
    card_amount,
    date_matches,
    foreign,
    match_question,
)


def row_candidates(row, available, account, currency):
    amount, day = signed(row), date.fromisoformat(row["date"])
    candidates = []
    for entry in available:
        if not any(
            p["account"] == account and p["commodity"] == currency
            for p in entry["postings"]
        ):
            continue
        recorded = card_amount(entry, account)
        assert recorded is not None  # The account posting was found above.
        candidate = dict(
            entryId=entry["id"], date=entry["date"], description=entry["description"]
        )
        if recorded != amount:
            if not row.get("foreignAmount") or (recorded < 0) != (amount < 0):
                continue
            original = foreign(entry, currency)
            if (
                not original
                or original["commodity"] != row["foreignCurrency"]
                or abs(Decimal(original["amount"])) != Decimal(row["foreignAmount"])
            ):
                continue
            candidate["conversion"] = dict(
                old=f"{abs(recorded):.2f}", billed=row["amount"]
            )
        candidate["dayDistance"] = abs((date.fromisoformat(entry["date"]) - day).days)
        candidate["descriptionSimilarity"] = round(
            SequenceMatcher(
                None, entry["description"].casefold(), row["description"].casefold()
            ).ratio(),
            6,
        )
        candidates.append(candidate)
    return sorted(
        candidates,
        key=lambda c: (c["dayDistance"], -c["descriptionSimilarity"], c["entryId"]),
    )


def same_row(one, two):
    if any(
        one.get(k) != two.get(k) for k in ("date", "direction", "description")
    ) or Decimal(one["amount"]) != Decimal(two["amount"]):
        return False
    if one.get("reference") != two.get("reference"):
        return False
    if one.get("balance") is None or two.get("balance") is None:
        return one.get("balance") == two.get("balance")
    return Decimal(one["balance"]) == Decimal(two["balance"])


def possible_overlap(one, two):
    if any(
        one.get(k) != two.get(k) for k in ("date", "direction", "description")
    ) or Decimal(one["amount"]) != Decimal(two["amount"]):
        return False
    if (
        one.get("reference")
        and two.get("reference")
        and one["reference"] != two["reference"]
    ):
        return False
    if (
        one.get("balance") is not None
        and two.get("balance") is not None
        and Decimal(one["balance"]) != Decimal(two["balance"])
    ):
        return False
    return True


def identifiers(entry):
    """The printed reference and statement serial an entry carries (None when absent)."""
    return (
        (entry["references"] or {}).get("reference"),
        (entry["statement"] or {}).get("serial"),
    )


def prior_category(available, row, account, currency):
    name = normal(row["description"])
    amount = signed(row)
    if not name or not amount:
        return None
    categories = set()
    for e in available:
        if (
            e["status"] != "confirmed"
            or e["date"] >= row["date"]
            or normal(e["description"]) != name
        ):
            continue
        try:
            recorded = card_amount(e, account)
        except ValueError:
            return None
        if not recorded or (recorded < 0) != (amount < 0):
            continue
        if len(e["postings"]) != 2 or not all(
            p["commodity"] == currency and not p["cost"] and not p["assert"]
            for p in e["postings"]
        ):
            return None
        categories.update(
            p["account"] for p in e["postings"] if p["account"] != account
        )
    return next(iter(categories)) if len(categories) == 1 else None


def bank_plan(documents, statement, root, start_date=None, *, fixed=None, reserved=()):
    account, rows = statement["account"], statement["rows"]
    actual = {e["id"]: e for e in entries(documents)}
    summaries = [
        s
        for s in documents[root / "data/card-statements.json"]
        if s["account"] == account
    ]
    previous = [m for s in summaries for m in s.get("members", []) if m.get("entry-id")]
    current = {
        m["serial"]: m
        for s in summaries
        if s["end"] == statement["periodEnd"]
        for m in s.get("members", [])
        if m.get("entry-id")
    }
    available = [e for e in actual.values() if activity(e, account)]
    filed_ids = {m["entry-id"] for m in previous}
    currency = documents[root / "data/accounts.json"]["accounts"][account]["currency"]
    fixed = fixed or {}
    used, result = set(reserved), []
    debt = card_debt(statement)
    review_references = set()
    for row in rows:
        if row["serial"] in fixed:
            result.append(fixed[row["serial"]])
            continue
        item = dict(
            row=row,
            rule="needs_you",
            why="No matching entry or precedent. Choose an account, or leave this row pending for Review.",
            entry_id=None,
            entry_description=None,
            postings=None,
            needs_user=True,
            decision=None,
            candidates=[],
        )
        member = current.get(row["serial"])
        if (
            member
            and member["entry-id"] not in used
            and same_row(row, member)
            and card_amount(actual[member["entry-id"]], account) == signed(row)
        ):
            identity = member["entry-id"]
            item.update(
                rule="serial",
                why="Member of this filed statement.",
                entry_id=identity,
                entry_description=actual[identity]["description"],
                needs_user=False,
            )
            used.add(identity)
            result.append(item)
            continue
        if start_date and row["date"] < start_date:
            item.update(
                rule="pre_start",
                why="Covered by opening balances before the ledger start date.",
                needs_user=False,
            )
            result.append(item)
            continue
        overlaps = (
            {m["entry-id"] for m in previous if possible_overlap(row, m)}
            if not debt
            else set()
        )
        exact_overlaps = (
            {m["entry-id"] for m in previous if same_row(row, m)} if not debt else set()
        )
        reference = row.get("reference")
        owners_for_row = set()
        reused = False
        if reference:
            owners_for_row.update(
                m["entry-id"] for m in previous if m.get("reference") == reference
            )
            owners_for_row.update(
                e["id"] for e in available if reference in identifiers(e)
            )
            reused = (
                not reference.strip()
                or len(owners_for_row) > 1
                or sum(r.get("reference") == reference for r in rows) > 1
            )
        if (
            len(overlaps) == 1
            and overlaps == exact_overlaps
            and reference
            and not reused
            and next(iter(overlaps)) not in used
        ):
            identity = next(iter(overlaps))
            entry = actual[identity]
            item.update(
                rule="already_in_ledger",
                why="Already in the ledger from an earlier statement.",
                entry_id=identity,
                entry_description=entry["description"],
                needs_user=False,
            )
            used.add(identity)
            result.append(item)
            continue
        eligible = [
            e
            for e in available
            if (not debt or not (e["statement"] or {}).get("end"))
            and (
                e["id"] not in filed_ids
                or not debt
                and (e["id"] in overlaps or reference and reference in identifiers(e))
            )
        ]
        candidates = row_candidates(row, eligible, account, currency)
        if overlaps:
            item.update(
                rule="overlap",
                why="These rows may overlap. Confirm the earlier entry, or leave the row for Review.",
                duplicate_reason="overlapping-statements",
            )
            candidates = [
                c
                for c in candidates
                if c["entryId"] in overlaps and not c.get("conversion")
            ]
        elif reference:
            for candidate in candidates:
                candidate["reference"] = reference in identifiers(
                    actual[candidate["entryId"]]
                )
            candidates.sort(key=lambda c: not c["reference"])
            # Keep ambiguous rows in the competition for entries, but never let
            # date matching or a precedent settle them after a reference failed.
            if reused or (
                owners_for_row
                and (
                    not owners_for_row.isdisjoint(filed_ids)
                    or not any(
                        c["reference"] and c["dayDistance"] <= AUTO_MATCH_DAYS
                        for c in candidates
                    )
                )
            ):
                review_references.add(row["serial"])
        item["candidates"] = candidates
        result.append(item)

    undecided = [
        i for i in result if i["needs_user"] and i["row"]["serial"] not in fixed
    ]
    ordinary = [i for i in undecided if i["rule"] != "overlap"]
    references = [
        [
            c
            for c in i["candidates"]
            if c.get("reference")
            and not c.get("conversion")
            and c["entryId"] not in used
        ]
        for i in ordinary
    ]
    reference_usage = candidate_usage(references)
    for item, candidates in zip(ordinary, references, strict=False):
        if item["row"]["serial"] in review_references:
            continue
        if len(candidates) == 1 and reference_usage[candidates[0]["entryId"]] == 1:
            candidate = candidates[0]
            item.update(
                rule="serial",
                why="Reference matches this entry.",
                entry_id=candidate["entryId"],
                entry_description=candidate["description"],
                needs_user=False,
                candidates=[c for c in item["candidates"] if not c.get("conversion")],
            )
            used.add(candidate["entryId"])

    unresolved = [i for i in ordinary if i["needs_user"]]
    for item in unresolved:
        item["candidates"] = [c for c in item["candidates"] if c["entryId"] not in used]
    competing = [i for i in undecided if i["needs_user"]]
    tied = set()
    clear = date_matches(
        {i["row"]["serial"]: i["candidates"] for i in competing},
        {i["row"]["serial"]: i["row"]["date"] for i in competing},
        tied=tied,
    )
    for item in unresolved:
        row, candidates = item["row"], item["candidates"]
        if row["serial"] in review_references:
            if candidates:
                match_question(item, candidates)
                if start_date:
                    item["duplicate_reason"] = "imported-after-start"
            item["why"] = (
                "This reference may have been reused. Check the entry or leave the row for Review."
            )
            continue
        if row["serial"] in tied:
            item["tiebreak"] = True
        if item["row"]["serial"] in clear and clear[item["row"]["serial"]].get(
            "conversion"
        ):
            # Balance-style Apply converts on a conversion choice, so the clear match is recorded as one.
            candidate = clear[item["row"]["serial"]]
            item.update(
                rule="foreign_currency",
                why=FOREIGN_CLEAR,
                entry_id=candidate["entryId"],
                entry_description=candidate["description"],
                needs_user=False,
                conversion=candidate["conversion"],
                decision=dict(action="conversion", entry_id=candidate["entryId"]),
            )
            used.add(candidate["entryId"])
        elif item["row"]["serial"] in clear:
            candidate = clear[item["row"]["serial"]]
            item.update(
                rule="exact",
                why=EXACT_MATCH if len(candidates) == 1 else DATE_CLEAR,
                entry_id=candidate["entryId"],
                entry_description=candidate["description"],
                needs_user=False,
            )
            used.add(candidate["entryId"])
        elif candidates:
            match_question(item, candidates)
            if start_date:
                item["duplicate_reason"] = "imported-after-start"
        if not candidates and item["needs_user"] and not row.get("foreignAmount"):
            category = prior_category(available, row, account, currency)
            if category:
                item.update(
                    rule="booked_before",
                    why="Same description as a confirmed earlier entry; use its accounts.",
                    postings=[
                        posting(category, money_text(-signed(row)), currency),
                        posting(account, money_text(signed(row)), currency),
                    ],
                    needs_user=False,
                )
    review_conflicts(result, actual, account, currency, used, fixed)
    # A card's earlier billed purchases are settled by their own statement,
    # whatever their dates; only unbilled entries can be missing from this one.
    billed = (
        filed_ids | {e["id"] for e in available if (e["statement"] or {}).get("end")}
        if debt
        else set()
    )
    return dict(
        items=result,
        unmatched=[
            dict(
                entry_id=e["id"],
                date=e["date"],
                description=e["description"],
                amount=str(card_amount(e, account)),
            )
            for e in available
            if e["id"] not in used
            and e["id"] not in billed
            and e["date"] <= statement["periodEnd"]
        ],
        counts=dict(Counter(i["rule"] for i in result)),
    )
