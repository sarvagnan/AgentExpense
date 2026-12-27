"""Read-only account-row reconciliation proposals; never mutate the store or evidence."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
import unicodedata

from store import ROOT, empty_entry, entries, load, posting, read_json
from statement_readers import signed

READER = "example-card-pdf"
AUTO_MATCH_DAYS = 2
EXACT_MATCH = "Unique signed amount in this account, within two days."
DATE_CLEAR = (
    "The dates make this entry the clear match: same signed amount in this account."
)
FOREIGN_CLEAR = "Same foreign amount, and the dates make this entry the clear match; the billed amount replaces your estimate."


def statement_accounts(documents, root, reader=READER):
    return {
        account: meta
        for account, meta in documents[root / "data/accounts.json"]["accounts"].items()
        if meta.get("kind") in (("card",) if reader == READER else ("card", "bank"))
        and (reader is None or (meta.get("statement") or {}).get("reader") == reader)
    }


def select_account(documents, root, identifier=None, account=None):
    if account is not None:
        metadata = documents[root / "data/accounts.json"]["accounts"].get(account, {})
        if metadata.get("kind") not in ("bank", "card") or not metadata.get("currency"):
            raise ValueError(
                "Choose a declared bank or card account for this statement."
            )
        if identifier and (
            not (metadata.get("statement") or {}).get("reader")
            or (metadata.get("statement") or {}).get("identifier")
            not in (None, identifier)
        ):
            raise ValueError(
                "The printed identifier does not match the selected account."
            )
        return account
    candidates = statement_accounts(documents, root)
    if identifier:
        exact = {
            a: m
            for a, m in candidates.items()
            if m["statement"].get("identifier") == identifier
        }
        candidates = exact or {
            a: m for a, m in candidates.items() if not m["statement"].get("identifier")
        }
    if len(candidates) != 1:
        raise ValueError(
            "Set statement.identifier on the card accounts to select exactly one account for this statement (example-card-pdf)."
        )
    return next(iter(candidates))


def reconciliation_path(root, end, account, metadata):
    label = metadata.get("label") or account.split(":")[-1]
    slug = re.sub(r"[^\w.-]+", "-", label, flags=re.UNICODE).strip(".-") or "Card"
    # Account identity prevents collisions when two cards have the same label.
    import hashlib

    suffix = hashlib.sha256(account.encode()).hexdigest()[:8]
    month = datetime.fromisoformat(end).strftime("%B%Y")
    folder = root / "data/statements"
    existing = []
    for path in folder.glob(f"{month}-*-{suffix}-reconciliation.json"):
        if f"-{end}-" in path.name or read_json(path).get("periodEnd") == end:
            existing.append(path)
    if len(existing) > 1:
        raise ValueError(
            "Several reconciliation files exist for this account and period."
        )
    return (
        existing[0]
        if existing
        else folder / f"{month}-{end}-{slug[:80]}-{suffix}-reconciliation.json"
    )


DECIMAL = re.compile(r"^(0|[1-9][0-9]*)(\.[0-9]+)?$")


def validate_rows(rows: list) -> list[dict]:
    if not isinstance(rows, list):
        raise ValueError("Rows must be a JSON array")
    serials = set()
    for row in rows:
        if not isinstance(row["date"], str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}", row["date"]
        ):
            raise ValueError("Row date must be YYYY-MM-DD")
        date.fromisoformat(row["date"])
        if (
            not isinstance(row["serial"], str)
            or not row["serial"]
            or row["serial"] in serials
        ):
            raise ValueError("Missing or duplicate row serial")
        serials.add(row["serial"])
        if not isinstance(row["description"], str) or not row["description"]:
            raise ValueError("Missing row description")
        if not isinstance(row["amount"], str) or not DECIMAL.fullmatch(row["amount"]):
            raise ValueError("Row amount must be a nonnegative decimal string")
        foreign, currency = row.get("foreignAmount"), row.get("foreignCurrency")
        if bool(foreign) != bool(currency) or (
            currency and not re.fullmatch(r"[A-Z]{3}", currency)
        ):
            raise ValueError("Foreign amount needs an explicit currency")
        if foreign is not None and (
            not isinstance(foreign, str) or not DECIMAL.fullmatch(foreign)
        ):
            raise ValueError("Foreign amount must be a nonnegative decimal string")
        if row["direction"] not in ("Debit", "Credit"):
            raise ValueError("Row direction must be Debit or Credit")
        if type(row["page"]) is not int or row["page"] < 1:
            raise ValueError("Row page must be a positive integer")
    return rows


def extract_rows(
    root: Path, end: str, account: str | None = None
) -> tuple[list[dict], dict]:
    filed = (
        root
        / f"data/statements/{datetime.fromisoformat(end).strftime('%B%Y')}-card-reconciliation.json"
    )
    if account is None:
        documents = load(root)
        filed_accounts = [
            s["account"]
            for s in documents[root / "data/card-statements.json"]
            if s["end"] == end
        ]
        candidates = statement_accounts(documents, root)
        if len(filed_accounts) == 1:
            account = filed_accounts[0]
        elif len(candidates) == 1:
            account = next(iter(candidates))
    if account:
        metadata = read_json(root / "data/accounts.json")["accounts"][account]
        selected = reconciliation_path(root, end, account, metadata)
        if selected.exists():
            filed = selected
    if filed.exists():
        data = read_json(filed)
        return validate_rows(data["rows"]), dict(
            source=data["source"],
            start=data["periodStart"],
            identifier=data.get("card_last4"),
            account=data.get("account", account),
        )
    data = read_json(root / "data/statements/extracted.json")
    statements = [s for s in data["statements"] if s["periodEnd"][:10] == end]
    if account and len(statements) > 1:
        documents = load(root)
        statements = [
            s
            for s in statements
            if select_account(documents, root, s.get("card_last4")) == account
        ]
    if len(statements) != 1:
        raise ValueError(
            f"Expected one extracted statement for {end}, found {len(statements)}"
        )
    statement = statements[0]
    account = select_account(load(root), root, statement.get("card_last4"), account)
    currency = read_json(root / "data/accounts.json")["accounts"][account]["currency"]
    if statement.get("currency") and statement["currency"] != currency:
        raise ValueError(
            f"Statement currency {statement['currency']} differs from account currency {currency}"
        )
    # Accept both decimal strings and older numeric extracts without float arithmetic.
    rows = [
        dict(
            date=r["date"][:10],
            serial=r["serialNumber"],
            description=r["description"],
            amount=format(
                Decimal(str(r["amount"] if "amount" in r else r["amountInr"])), ".2f"
            ),
            direction=r["direction"],
            page=r["pageNumber"],
        )
        for r in data["transactions"]
        if r["statementEnd"][:10] == end and r["sourceFile"] == statement["sourceFile"]
    ]
    return validate_rows(rows), dict(
        source=statement["sourceFile"],
        start=statement["periodStart"][:10],
        identifier=statement.get("card_last4"),
        account=account,
    )


def filed_details(root, documents, summary):
    end = summary["end"]
    month = datetime.fromisoformat(end).strftime("%B%Y")
    path = reconciliation_path(
        root,
        end,
        summary["account"],
        documents[root / "data/accounts.json"]["accounts"][summary["account"]],
    )
    legacy = root / f"data/statements/{month}-card-reconciliation.json"
    if not path.is_file() and legacy.is_file():
        path = legacy
    if path.is_file():
        rows = read_json(path)["rows"]
    else:
        rows, _ = extract_rows(root, end, summary["account"])
    members = {
        (e["statement"] or {}).get("serial"): e
        for e in entries(documents)
        if (e["statement"] or {}).get("end") == end
        and any(p["account"] == summary["account"] for p in e["postings"])
    }
    if summary.get("kind") == "bank":
        actual = {e["id"]: e for e in entries(documents)}
        membership = {m["serial"]: m for m in summary["members"]}
        return dict(
            summary=summary,
            rows=[
                {
                    **r,
                    "disposition": membership[r["serial"]]["disposition"],
                    **(
                        {
                            "entry_id": membership[r["serial"]]["entry-id"],
                            "entry_description": actual[
                                membership[r["serial"]]["entry-id"]
                            ]["description"],
                        }
                        if membership[r["serial"]].get("entry-id")
                        else {}
                    ),
                }
                for r in rows
            ],
        )
    return dict(
        summary=summary,
        rows=[
            {
                **r,
                "entry_id": members[r["serial"]]["id"],
                "entry_description": members[r["serial"]]["description"],
                "conversion_notes": [
                    n
                    for n in members[r["serial"]].get("notes", [])
                    if "replaces" in n and "statement charge:" in n
                ],
            }
            if r["serial"] in members
            else r
            for r in rows
        ],
    )


def card_amount(entry: dict, account: str) -> Decimal | None:
    postings = [p for p in entry["postings"] if p["account"] == account]
    if not postings:
        return None
    if len(postings) != 1:
        raise ValueError(
            f"{entry['id']}: reconciliation needs exactly one card posting"
        )
    return Decimal(postings[0]["amount"])


def foreign(entry, currency):
    if entry.get("original-amount"):
        return entry["original-amount"]
    totals = {}
    for p in entry["postings"]:
        if (
            p["commodity"] != currency
            and (p.get("cost") or {}).get("commodity") == currency
        ):
            totals[p["commodity"]] = totals.get(p["commodity"], Decimal(0)) + Decimal(
                p["amount"]
            )
    if len(totals) == 1:
        commodity, amount = next(iter(totals.items()))
        return dict(commodity=commodity, amount=str(amount))
    return None


def foreign_mismatch(entry, row, currency):
    original = foreign(entry, currency) if row.get("foreignAmount") else None
    return bool(original) and (
        original["commodity"] != row["foreignCurrency"]
        or abs(Decimal(original["amount"])) != abs(Decimal(row["foreignAmount"]))
    )


def merchant_name(value):
    """Retain letters, digits and their combining marks across writing systems."""
    if value.isascii():
        return re.sub(r"[^a-z0-9]+", " ", value.casefold()).strip()
    chars = []
    for char in unicodedata.normalize("NFC", value.casefold()):
        if char.isalnum():
            chars.append(char)
        elif chars and chars[-1] != " ":
            chars.append(char if unicodedata.category(char).startswith("M") else " ")
    return "".join(chars).rstrip()


def match_conflict(row, entry, currency, *, tied=False):
    """Veto a proposed match without hiding candidates or making rivals look unique."""
    printed = row.get("reference")
    recorded = (entry.get("references") or {}).get("reference")
    if printed and recorded and printed != recorded:
        return "The printed and recorded references differ. Check the transaction."
    if foreign_mismatch(entry, row, currency):
        return "The original currency or foreign amount differs. Check the transaction."
    if tied:
        return (
            "Several assignments fit the dates equally well. Choose the correct entry."
        )
    name = merchant_name(row["description"])
    recorded_name = merchant_name(entry["description"])
    # A statement may append a payment label. Require the entire merchant
    # name so that a shared word or a branch number cannot settle the match.
    if recorded_name and name in (recorded_name, recorded_name + " payment"):
        return None
    prefix = "statement merchant: "
    if name and any(
        note.startswith(prefix) and name == merchant_name(note[len(prefix) :])
        for note in entry.get("notes") or ()
    ):
        return None
    return "The merchant names do not match. Check the transaction."


def review_conflicts(items, actual, account, currency, used, fixed):
    """Run after competition, before projecting refunds or counting unmatched entries."""
    for item in items:
        row, identity = item["row"], item.get("entry_id")
        if not identity or row["serial"] in fixed or item["needs_user"]:
            continue
        entry = actual[identity]
        why = match_conflict(row, entry, currency, tied=item.get("tiebreak", False))
        if not why:
            continue
        # A direct serial match may have bypassed candidate generation entirely.
        if not item["candidates"]:
            item["candidates"] = row_candidates(row, [entry], account, currency)
        used.discard(identity)
        item.pop("conversion", None)
        if item["rule"] == "already_in_ledger":
            # Keep the overlap route so pending review cannot book a second movement.
            rule = "overlap"
            item["duplicate_reason"] = "overlapping-statements"
        elif any(c.get("conversion") for c in item["candidates"]):
            rule = "foreign_currency"
        else:
            rule = "needs_you"
        item.update(
            needs_user=True,
            rule=rule,
            why=why,
            entry_id=None,
            entry_description=None,
            decision=None,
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


def candidate_usage(groups):
    """Count competing rows before any amount-only matches are assigned."""
    return Counter(c["entryId"] for candidates in groups for c in candidates)


def unique_amount_match(candidates, usage):
    return (
        len(candidates) == 1
        and not candidates[0].get("conversion")
        and candidates[0]["dayDistance"] <= AUTO_MATCH_DAYS
        and usage[candidates[0]["entryId"]] == 1
    )


DATE_MARGIN = 3
GROUP_LIMIT = 6


def date_matches(groups, row_dates, *, conversions=True, tied=None):
    """Rows whose entry the dates make clear, keyed like ``groups`` (row key → candidates;
    ``row_dates`` gives each row key's printed date).

    A row settles with its nearest candidate when that entry is within two days and
    every other candidate of the row, and every other row listing that entry, is at
    least three days farther away. Then, among the rows and entries still open, a
    group linked only by candidates within two days, with as many rows as entries,
    pairs up when nothing outside the group is as close (the pairing with the smallest total day difference,
    date order breaking a tie). A foreign-amount candidate takes part only with
    ``conversions``. Everything else stays a question. When supplied, ``tied`` records
    rows whose selected entry differed across equally cheap pairings.
    """
    edges = {
        key: [c for c in candidates if conversions or "conversion" not in c]
        for key, candidates in groups.items()
    }
    chosen, taken = {}, set()

    def open_candidates(key):
        return [c for c in edges[key] if c["entryId"] not in taken]

    def rivals(entry, besides):
        return [
            c["dayDistance"]
            for key in edges
            if key not in chosen and key not in besides
            for c in open_candidates(key)
            if c["entryId"] == entry
        ]

    changed = True
    while changed:
        changed = False
        for key in sorted(edges):
            if key in chosen or not (candidates := open_candidates(key)):
                continue
            best, distance = candidates[0], candidates[0]["dayDistance"]
            if distance > AUTO_MATCH_DAYS or any(
                c["dayDistance"] < distance + DATE_MARGIN for c in candidates[1:]
            ):
                continue
            if any(
                other < distance + DATE_MARGIN
                for other in rivals(best["entryId"], {key})
            ):
                continue
            chosen[key] = best
            taken.add(best["entryId"])
            changed = True
        if changed:
            continue
        # Groups of close rows and entries: when there are as many rows as entries, take
        # the pairing with the smallest total day difference if exactly one has it (date
        # order breaks a tie), and only if nothing outside the group is as close.
        near = {
            key: [
                c for c in open_candidates(key) if c["dayDistance"] <= AUTO_MATCH_DAYS
            ]
            for key in edges
            if key not in chosen
        }
        seen = set()
        for start in sorted(near):
            if start in seen or not near[start]:
                continue
            keys, entries, queue = {start}, set(), [start]
            while queue:
                key = queue.pop()
                for c in near[key]:
                    if c["entryId"] not in entries:
                        entries.add(c["entryId"])
                        for other in near:
                            if other not in keys and any(
                                d["entryId"] == c["entryId"] for d in near[other]
                            ):
                                keys.add(other)
                                queue.append(other)
            seen |= keys
            if len(keys) != len(entries) or len(keys) < 2 or len(keys) > GROUP_LIMIT:
                continue
            ordered = sorted(keys, key=lambda k: (row_dates[k], k))
            dates = {
                c["entryId"]: (c["date"], c["entryId"])
                for key in keys
                for c in near[key]
            }
            pairings = []

            def pair(index, used, chosen_pairs, total):
                if index == len(ordered):
                    pairings.append((total, chosen_pairs))
                    return
                for c in near[ordered[index]]:
                    if c["entryId"] not in used:
                        pair(
                            index + 1,
                            used | {c["entryId"]},
                            chosen_pairs + [(ordered[index], c)],
                            total + c["dayDistance"],
                        )

            pair(0, frozenset(), [], 0)
            if not pairings:
                continue
            best = min(total for total, _ in pairings)
            cheapest = [pairs for total, pairs in pairings if total == best]
            in_order = [
                pairs
                for pairs in cheapest
                if [dates[c["entryId"]] for _, c in pairs]
                == sorted(dates[c["entryId"]] for _, c in pairs)
            ]
            pairs = (
                cheapest[0]
                if len(cheapest) == 1
                else in_order[0]
                if len(in_order) == 1
                else None
            )
            if pairs is None:
                continue
            if any(
                any(
                    c["entryId"] not in entries
                    and c["dayDistance"] < match["dayDistance"] + DATE_MARGIN
                    for c in open_candidates(key)
                )
                or any(
                    other < match["dayDistance"] + DATE_MARGIN
                    for other in rivals(match["entryId"], keys)
                )
                for key, match in pairs
            ):
                continue
            for key, match in pairs:
                if tied is not None and any(
                    dict(alternative)[key]["entryId"] != match["entryId"]
                    for alternative in cheapest
                ):
                    tied.add(key)
                chosen[key] = match
                taken.add(match["entryId"])
            changed = True
            break
    return chosen


def match_question(item, candidates):
    if any(c.get("conversion") for c in candidates):
        item.update(
            rule="foreign_currency",
            why="Confirm the existing entry and the billed amount.",
        )
        if len(candidates) == 1:
            item["conversion"] = candidates[0]["conversion"]
    elif len(candidates) > 1:
        item["why"] = "Several entries have the same signed amount."
    elif candidates[0]["dayDistance"] > AUTO_MATCH_DAYS:
        item["why"] = (
            f"The recorded and printed dates are {candidates[0]['dayDistance']} days apart."
        )
    else:
        item["why"] = "Another statement row also has this entry as a candidate."


def activity(entry: dict, account: str) -> bool:
    return (
        any(p["account"] == account for p in entry["postings"])
        and not any(
            p["account"].startswith("Equity:Opening Balances")
            for p in entry["postings"]
        )
        and not all(
            Decimal(p["amount"]) == 0 and p["assert"] for p in entry["postings"]
        )
    )


def reconcile(
    documents: dict,
    rows: list,
    *,
    end: str,
    start: str,
    account: str | None = None,
    identifier: str | None = None,
    total_due: str | None = None,
    source: str | None = None,
    root: Path = ROOT,
    balance_style: bool | None = None,
) -> dict:
    account = select_account(documents, root, identifier, account)
    currency = documents[root / "data/accounts.json"]["accounts"][account]["currency"]
    validate_rows(rows)
    date.fromisoformat(start)
    date.fromisoformat(end)
    if start > end:
        raise ValueError("Statement start is after end")
    from statement_readers import check_row_date, card_debt

    filed_summaries = [
        s
        for s in documents[root / "data/card-statements.json"]
        if s["account"] == account and s["end"] <= end
    ]
    latest = max(filed_summaries, key=lambda s: s["end"]) if filed_summaries else None
    inferred_balance = balance_style is None and latest and latest.get("kind") == "bank"
    use_balance = (
        balance_style is True
        or balance_style is None
        and (
            inferred_balance
            or documents[root / "data/accounts.json"]["accounts"][account].get("kind")
            == "bank"
        )
    )
    debt = bool(card_debt(latest) if inferred_balance else not use_balance)
    for row in rows:
        check_row_date(row, start, end, debt=debt)
    if use_balance:
        from reconcile_bank import bank_plan
        from ledger_manifest import read_manifest

        result = bank_plan(
            documents,
            dict(
                kind="bank",
                sourceBalanceStyle="debt" if debt else "account",
                account=account,
                periodStart=start,
                periodEnd=end,
                rows=rows,
            ),
            root,
            read_manifest(root).get("startDate"),
        )
        return dict(
            kind="bank",
            **result,
            notes=[
                "Read-only proposals; file checks and closing-balance verification run in the statement import pipeline."
            ],
        )
    date.fromisoformat(start)
    date.fromisoformat(end)
    if start > end:
        raise ValueError("Statement start is after end")
    if total_due is not None and not DECIMAL.fullmatch(total_due):
        raise ValueError("Total due must be a nonnegative decimal string")
    actuals = entries(documents)
    statements = [
        s
        for s in documents[root / "data/card-statements.json"]
        if s["account"] == account
    ]
    filed = next((s for s in statements if s["end"] == end), None)
    source = source or (filed["source"] if filed else None)
    previous_statements = [s for s in statements if s["end"] < end]
    if previous_statements:
        previous = Decimal(
            max(previous_statements, key=lambda s: s["end"])["total-due"]
        )
    else:
        openings = [
            e
            for e in actuals
            if e["date"] <= start
            and any(
                p["account"].startswith("Equity:Opening Balances")
                for p in e["postings"]
            )
            and any(p["account"] == account for p in e["postings"])
        ]
        if len(openings) != 1:
            raise ValueError(
                "No unique previous statement or opening balance for draft"
            )
        previous = -card_amount(openings[0], account)
    serials = {}
    for entry in actuals:
        serial = (entry["statement"] or {}).get("serial")
        if serial:
            serials.setdefault(serial, []).append(entry)
    unbilled = [
        e
        for e in actuals
        if not (e["statement"] or {}).get("end") and activity(e, account)
    ]
    matched_ids = set()
    serial_ids = set()
    result = dict(
        alreadyMembers=[], serialMatches=[], candidateRows=[], newRows=[], warnings=[]
    )
    rest = []
    for row in rows:
        row_amount = signed(row)
        matches = [e for e in serials.get(row["serial"], []) if activity(e, account)]
        if len(matches) > 1:
            raise ValueError(f"Ambiguous store serial: {row['serial']}")
        fields = {"end": end, "serial": row["serial"], "page": row["page"]}
        if not matches:
            rest.append((row, row_amount, fields))
            continue
        entry = matches[0]
        matched_ids.add(entry["id"])
        serial_ids.add(entry["id"])
        proposal = dict(
            row=row, entryId=entry["id"], fields=fields, statementSource=source
        )
        problems = []
        if card_amount(entry, account) != row_amount or not any(
            p["account"] == account and p["commodity"] == currency
            for p in entry["postings"]
        ):
            problems.append(
                "Serial matches but amount/direction differs; do not apply membership"
            )
        if (entry["statement"] or {}).get("end") == end:
            if entry["statement"]["page"] != row["page"]:
                problems.append("Stored statement.page differs from extracted row")
            if source and source not in entry["evidence"]:
                problems.append("Stored member is missing the statement PDF source")
            bucket = "alreadyMembers"
        else:
            bucket = "serialMatches"
            if (entry["statement"] or {}).get("end"):
                proposal["existingStatementEnd"] = entry["statement"]["end"]
                problems.append("Different statement membership requires owner review")
        if not problems and (reason := match_conflict(row, entry, currency)):
            proposal["matchConflict"] = reason
            result["warnings"].append(f"{row['serial']}: {reason}")
        if problems:
            proposal["warnings"] = problems
            result["warnings"].extend(
                f"{row['serial']}: {problem}" for problem in problems
            )
        result[bucket].append(proposal)
    # Reserve every serial match before amount/date matching. Never reuse an entry silently.
    available = [entry for entry in unbilled if entry["id"] not in serial_ids]
    for row, amount, fields in rest:
        candidates = row_candidates(row, available, account, currency)
        if candidates:
            result["candidateRows"].append(
                dict(
                    row=row,
                    fields=fields,
                    statementSource=source,
                    candidates=candidates,
                    uniqueMatch=False,
                )
            )
        else:
            expense_amount = format(-amount, "f")
            amount = format(amount, "f")
            # Posting amounts require a decimal point; retain all supplied precision.
            amount += "" if "." in amount else ".00"
            expense_amount += "" if "." in expense_amount else ".00"
            proposal = empty_entry(
                root,
                date=row["date"],
                status="pending",
                description=row["description"],
                statement={**fields, "source-page": None, "source-row": None},
                evidence=[source] if source else [],
                notes=[
                    "Pending classification from statement row; allocate an id and cite the filed PDF before adding."
                ],
                postings=[
                    posting("Expenses:Uncategorized", expense_amount, currency),
                    posting(account, amount, currency),
                ],
            )
            result["newRows"].append(dict(row=row, proposedEntry=proposal))
    by_identity = {entry["id"]: entry for entry in available}
    usage = candidate_usage(item["candidates"] for item in result["candidateRows"])
    for item in result["candidateRows"]:
        if unique_amount_match(item["candidates"], usage) and not match_conflict(
            item["row"], by_identity[item["candidates"][0]["entryId"]], currency
        ):
            item["uniqueMatch"] = True
            matched_ids.add(item["candidates"][0]["entryId"])
    result["unmatchedUnbilled"] = [
        dict(
            entryId=e["id"],
            date=e["date"],
            description=e["description"],
            amount=str(card_amount(e, account)),
        )
        for e in unbilled
        if e["date"] <= end and e["id"] not in matched_ids
    ]
    purchases = sum(
        (Decimal(r["amount"]) for r in rows if r["direction"] == "Debit"), Decimal(0)
    )
    credits = sum(
        (Decimal(r["amount"]) for r in rows if r["direction"] == "Credit"), Decimal(0)
    )
    result["draftStatement"] = dict(
        account=account,
        start=start,
        end=end,
        source=source,
        **{
            "previous-balance": str(previous),
            "purchases": str(purchases),
            "credits": str(credits),
            "total-due": total_due
            if total_due is not None
            else str(previous + purchases - credits),
            "rows": len(rows),
        },
    )
    result["draftNotes"] = ["Allocate a fresh id only when accepting this draft."]
    if total_due is None:
        result["draftNotes"].append(
            "total-due is computed; check it against the statement, including any cash advances."
        )
    if source is None:
        result["draftNotes"].append(
            "source is missing; supply the filed statement PDF path before accepting."
        )
    return result


def text_report(report: dict) -> str:
    if report.get("kind") == "bank":
        return "\n".join(
            [
                *(json.dumps(item, ensure_ascii=False) for item in report["items"]),
                *report["notes"],
            ]
        )
    labels = [
        ("alreadyMembers", "Already members"),
        ("serialMatches", "Serial matches: propose membership fields"),
        (
            "candidateRows",
            "Amount/direction/date candidates (ranked; uniqueMatch is conservative)",
        ),
        ("newRows", "No candidate: propose pending entries"),
        ("unmatchedUnbilled", "Unmatched unbilled entries through statement end"),
    ]
    lines = []
    for key, label in labels:
        lines.append(f"{label}: {len(report[key])}")
        lines.extend(
            "  " + json.dumps(item, ensure_ascii=False) for item in report[key]
        )
    lines.extend(
        [
            "Draft card-statements.json object:",
            json.dumps(report["draftStatement"], ensure_ascii=False, indent=2),
        ]
    )
    lines.extend(report["draftNotes"])
    lines.extend("WARNING: " + warning for warning in report["warnings"])
    return "\n".join(lines)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--rows", type=Path)
    inputs.add_argument("--from-extract", metavar="END")
    parser.add_argument("--end")
    parser.add_argument("--start")
    parser.add_argument("--account", help="Declared bank or card account")
    parser.add_argument("--identifier", help="Printed statement identifier")
    parser.add_argument("--total-due")
    parser.add_argument(
        "--source", help="Filed statement PDF path for a new statement draft"
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--root", type=Path, default=ROOT, help="Ledger repository root"
    )
    args = parser.parse_args(argv)
    try:
        metadata = {}
        if args.from_extract:
            rows, metadata = extract_rows(args.root, args.from_extract, args.account)
            if args.end and args.end != args.from_extract:
                raise ValueError("--end differs from --from-extract")
        else:
            rows = read_json(args.rows)
        end, start = args.end or args.from_extract, args.start or metadata.get("start")
        if not start or not end:
            raise ValueError("--start and --end are required for --rows")
        report = reconcile(
            load(args.root),
            rows,
            end=end,
            start=start,
            account=args.account or metadata.get("account"),
            identifier=args.identifier or metadata.get("identifier"),
            total_due=args.total_due,
            source=args.source or metadata.get("source"),
            root=args.root,
        )
    except (ValueError, KeyError, TypeError, OSError) as error:
        parser.exit(1, f"{error}\n")
    print(
        json.dumps(report, ensure_ascii=False, indent=2)
        if args.json
        else text_report(report)
    )


if __name__ == "__main__":
    main()
