"""Balance-style statement proposals and persistent overlap identity, with no writes."""

from bisect import bisect_left
from collections import Counter, defaultdict
from decimal import Decimal
import re
from statement_readers import signed, money_text, card_debt
from store import entries, posting
from reconcile_statement import (
    DATE_CLEAR,
    EXACT_MATCH,
    FOREIGN_CLEAR,
    activity,
    candidate_usage,
    card_amount,
    date_matches,
    foreign,
    match_question,
    row_candidates,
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


def _overlap_key(row):
    # A missing reference or balance can still match. Check those within the bucket.
    return row["date"], row["direction"], row["description"], Decimal(row["amount"])


def _normal(value):
    return re.sub(r"[\W_]+", " ", value.casefold()).strip()


def _precedents(available):
    # entries() is stable in date order. max(date) used the first entry on ties,
    # even if its postings turn out to be unsuitable for copying.
    history = defaultdict(list)
    for entry in available:
        if entry["status"] == "confirmed" and (key := _normal(entry["description"])):
            group = history[key]
            if not group or group[-1]["date"] != entry["date"]:
                group.append(entry)
    return history


def _candidate_index(available, filed_ids, debt, rows, account, currency):
    """Unfiled entries are open to any row. Filed ones need a matching identifier
    outside of overlaps. Leave scoring and conversion decisions to row_candidates.
    """
    references = {row["reference"] for row in rows if row.get("reference")}
    conversions = any(row.get("foreignAmount") for row in rows)
    index = defaultdict(list)
    for entry in available:
        if debt and (entry["statement"] or {}).get("end"):
            continue
        if entry["id"] in filed_ids:
            if debt or not references:
                continue
            keys = references.intersection(identifiers(entry))
            if not keys:
                continue
        else:
            keys = (None,)
        if not any(
            p["account"] == account and p["commodity"] == currency
            for p in entry["postings"]
        ):
            continue
        amount = card_amount(entry, account)
        assert amount is not None  # The account posting was found above.
        for key in keys:
            index[key, amount].append(entry)
        if conversions and (original := foreign(entry, currency)):
            for key in keys:
                index[
                    key,
                    amount < 0,
                    original["commodity"],
                    abs(Decimal(original["amount"])),
                ].append(entry)
    return index


def _eligible(index, row):
    amount = signed(row)
    reference = row.get("reference")
    # An exact payment can also have the printed foreign amount. Offer it once.
    matches = {}
    for key in (None, reference) if reference else (None,):
        for entry in index.get((key, amount), ()):
            matches[entry["id"]] = entry
        if row.get("foreignAmount"):
            foreign_key = (
                key,
                amount < 0,
                row["foreignCurrency"],
                Decimal(row["foreignAmount"]),
            )
            for entry in index.get(foreign_key, ()):
                matches[entry["id"]] = entry
    return matches.values()


def bank_plan(documents, statement, root, start_date=None, *, fixed=None, reserved=()):
    account, rows = statement["account"], statement["rows"]
    actual = {e["id"]: e for e in entries(documents)}
    summaries = [
        s
        for s in documents[root / "data/card-statements.json"]
        if s["account"] == account
    ]
    debt = card_debt(statement)
    previous = defaultdict(list)
    current = {}
    filed_ids = set()
    for summary in summaries:
        for member in summary.get("members", []):
            if not member.get("entry-id"):
                continue
            filed_ids.add(member["entry-id"])
            if not debt:
                previous[_overlap_key(member)].append(member)
            if summary["end"] == statement["periodEnd"]:
                current[member["serial"]] = member
    available = {k: e for k, e in actual.items() if activity(e, account)}
    currency = documents[root / "data/accounts.json"]["accounts"][account]["currency"]
    fixed = fixed or {}
    used, result = set(reserved), []
    index = history = None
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
        members = previous.get(_overlap_key(row), ())
        overlaps = {m["entry-id"] for m in members if possible_overlap(row, m)}
        distinct = bool(row.get("reference") or row.get("balance") is not None)
        if (
            len(overlaps) == 1
            and distinct
            and any(same_row(row, m) for m in members)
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
        reference = row.get("reference")
        if overlaps:
            eligible = [available[k] for k in overlaps if k in available]
        else:
            if index is None:
                index = _candidate_index(
                    available.values(), filed_ids, debt, rows, account, currency
                )
            eligible = _eligible(index, row)
        candidates = row_candidates(row, eligible, account, currency)
        if overlaps:
            item.update(
                rule="overlap",
                why="Identical overlapping rows have no unique reference or running balance. Confirm the membership, or leave it for Review.",
                duplicate_reason="overlapping-statements",
            )
            candidates = [c for c in candidates if not c.get("conversion")]
        elif reference:
            for candidate in candidates:
                candidate["reference"] = reference in identifiers(
                    actual[candidate["entryId"]]
                )
            candidates.sort(key=lambda c: not c["reference"])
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
    for item, candidates in zip(ordinary, references):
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
            if history is None:
                history = _precedents(available.values())
            group = history.get(_normal(row["description"]), ())
            before = bisect_left(group, row["date"], key=lambda e: e["date"])
            if before:
                template = group[before - 1]
                postings = None
                if len(template["postings"]) == 2 and all(
                    p["commodity"] == currency and not p["cost"] and not p["assert"]
                    for p in template["postings"]
                ):
                    other = next(
                        p for p in template["postings"] if p["account"] != account
                    )
                    postings = [
                        posting(other["account"], money_text(-signed(row)), currency),
                        posting(account, money_text(signed(row)), currency),
                    ]
                if postings:
                    item.update(
                        rule="booked_before",
                        why="Same description as a confirmed earlier entry; use its accounts.",
                        postings=postings,
                        needs_user=False,
                    )
    # A card's earlier billed purchases are settled by their own statement,
    # whatever their dates; only unbilled entries can be missing from this one.
    billed = (
        filed_ids
        | {e["id"] for e in available.values() if (e["statement"] or {}).get("end")}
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
            for e in available.values()
            if e["id"] not in used
            and e["id"] not in billed
            and e["date"] <= statement["periodEnd"]
        ],
        counts=dict(Counter(i["rule"] for i in result)),
    )
