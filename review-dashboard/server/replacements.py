"""Checked entry replacements shared by corrections and duplicate merges."""

from copy import deepcopy
from decimal import Decimal
from pathlib import Path

from transactions import ProposalError
from store import entries, validate
from strict_check import StrictCheckError, check as strict_check

_REAL_STRICT_CHECK = strict_check
from confirmed_balances import enforce_locks, enforce_order, raise_failure


def entry_hash(entry):
    from proposal_consent import proposal_hash

    return proposal_hash(entry)


def require_version(entry, expected):
    if not entry or entry_hash(entry) != expected:
        raise ValueError(
            "This entry changed since the form opened. Reopen it and check the saved entry."
        )


_audited_links = None


def audited_links(root):
    """The committed audit lines and the due dates chosen in them, both read-only.

    The latest revision is kept: a change set asks for them once for each payment."""
    global _audited_links
    from read_cache import committed_inputs, revision_signature
    from rules_service import chosen_links

    latest = _audited_links
    if latest and latest[0] == (root, revision_signature(root)):
        return latest[1]
    revision, _, lines, *_ = committed_inputs(root, [], audit=True)
    result = lines, chosen_links(lines)
    _audited_links = (root, revision), result
    return result


def statement_entry_ids(documents, root):
    for statement in documents[root / "data/card-statements.json"]:
        yield statement.get("assertion-id")
        for member in statement.get("members", []):
            yield member.get("entry-id")


def claimed_by_statement(entry, claimed_ids):
    return bool((entry["statement"] or {}).get("end") or entry["id"] in claimed_ids)


def statement_locked(documents, root, entry):
    return claimed_by_statement(entry, statement_entry_ids(documents, root))


def enforce_statement(before, after, documents, root):
    if not statement_locked(documents, root, before):
        return
    old, new = before["postings"], after["postings"]
    accounts = documents[root / "data/accounts.json"]["accounts"]
    if len(old) != len(new) or any(
        any(a.get(k) != b.get(k) for k in ("amount", "commodity", "cost", "assert"))
        or accounts.get(a["account"], {}).get("kind")
        and a["account"] != b["account"]
        for a, b in zip(old, new)
    ):
        raise ValueError(
            "This entry belongs to a filed statement. Amounts, currencies, costs, posting count and paying accounts are locked."
        )


def replace_entry(
    documents,
    root,
    before,
    after,
    *,
    expected,
    remove=None,
    removed_expected=None,
    together=False,
):
    """Pure replacement, retaining identity and checking both sides of a merge.

    ``together``: one of several changes in a save; its confirmed balances are checked
    after all of them (confirmed_balances.enforce_together)."""
    current = next((e for e in entries(documents) if e["id"] == before["id"]), None)
    require_version(current, expected)
    if remove:
        require_version(
            next((e for e in entries(documents) if e["id"] == remove["id"]), None),
            removed_expected,
        )
    after = deepcopy(after)
    after["id"] = before["id"]
    locks = [] if together else enforce_locks(before, after, documents, root)
    enforce_statement(before, after, documents, root)
    old_rows = documents[root / "data/expenses" / f"{before['date'][:4]}.json"]
    old_index = next(i for i, e in enumerate(old_rows) if e["id"] == before["id"])
    old_prefix = old_rows[:old_index]
    affected = {
        root / "data/expenses" / f"{e['date'][:4]}.json" for e in (before, remove) if e
    }
    for path in affected:
        documents[path] = [
            e
            for e in documents[path]
            if e["id"] not in {before["id"], (remove or {}).get("id")}
        ]
    path = root / "data/expenses" / f"{after['date'][:4]}.json"
    rows = documents[path] = list(documents.get(path, []))
    # Preserve same-day order for statement assertions.
    index = next(
        (i for i, e in enumerate(rows) if e["date"] > after["date"]), len(rows)
    )
    if before["date"] == after["date"]:
        index = sum(
            e["id"] not in {before["id"], (remove or {}).get("id")} for e in old_prefix
        )
    rows.insert(index, after)
    enforce_order(before, after, documents, root, locks)
    return after


def check_documents(documents, root, candidate=None, *, manifest=None):
    """The models, then the JSON strict check; a failing confirmed balance is a structured refusal."""
    resolved = Path(root).resolve()
    if resolved != root:
        check_docs = {resolved / p.relative_to(root): v for p, v in documents.items()}
        check_root = resolved
    else:
        check_docs = documents
        check_root = root
    validate(check_docs, check_root, manifest=manifest)
    try:
        strict_check(check_docs, check_root, prices=manifest is None)
    except StrictCheckError as error:
        if error.refusal:
            raise_failure(
                documents,
                root,
                candidate=candidate,
                detail=str(error),
                problems=error.problems,
            )
        raise ProposalError(
            "Proposed correction fails the strict ledger check: " + str(error)
        ) from None


def safe_evidence(root, relative):
    """Refuse every symlink component, traversal and non-evidence path."""
    path = Path(relative)
    if (
        path.is_absolute()
        or not path.parts
        or path.parts[0] != "Bills"
        or ".." in path.parts
    ):
        raise ValueError("Receipt files must be inside the ledger evidence folder")
    target = root
    for part in path.parts:
        target = target / part
        if target.is_symlink():
            raise ValueError("Evidence symlinks are not allowed")
    if (
        not target.resolve().is_relative_to((root / "Bills").resolve())
        or not target.is_file()
    ):
        raise ValueError(
            "Evidence file is missing or outside the ledger evidence folder"
        )
    return target


def cited(value, source):
    if isinstance(value, str):
        return value == source
    if isinstance(value, list):
        return any(cited(v, source) for v in value)
    if isinstance(value, dict):
        return any(cited(v, source) for v in value.values())
    return False


def move_evidence(documents, root, before, after, used=None):
    """Plan exclusive old-date evidence moves; publication journals both ends.
    ``used`` holds the targets of other entries in the same save."""
    moves = []
    used = set() if used is None else used
    if before["date"] == after["date"]:
        return moves
    old_folder = Path("Bills") / before["date"]
    for source in list(after["evidence"]):
        if source not in before["evidence"] or Path(source).parent != old_folder:
            continue
        old = safe_evidence(root, source)
        others = [e for e in entries(documents) if e["id"] != after["id"]]
        others += [v for path, v in documents.items() if path.parent.name != "expenses"]
        if any(cited(v, source) for v in others):
            continue
        folder = root / "Bills" / after["date"]
        target = folder / old.name
        number = 2
        if folder.is_symlink() or not folder.resolve().is_relative_to(
            (root / "Bills").resolve()
        ):
            raise ValueError("Evidence folder escapes the ledger")
        while target.exists() or target.is_symlink() or target in used:
            target = folder / f"{old.stem}-{number}{old.suffix}"
            number += 1
        used.add(target)
        moves.append((old, target))
        after["evidence"][after["evidence"].index(source)] = str(
            target.relative_to(root)
        )
    return moves


def correction_rules(documents, root, before, after):
    from recurring import (
        same_payment,
        advance,
        period_for,
        simple_payment,
        main_postings,
        recompute_estimate,
    )

    rules = documents[root / "data/forecast.json"]
    accounts = documents[root / "data/accounts.json"]["accounts"]
    link = before.get("rule")
    if not link:
        return dict(status="none", description=None, next_due=None)
    rule = next(r for r in rules if r["id"] == link["id"])

    # Match the complete payment, including costs and every allocation leg.
    def signature(entry):
        return sorted(
            (
                p["account"],
                p["commodity"],
                Decimal(p["amount"]),
                (p["cost"]["commodity"], Decimal(p["cost"]["amount"]), p["cost"]["per"])
                if p.get("cost")
                else ("", Decimal(0), ""),
            )
            for p in entry["postings"]
        )

    varying = rule.get("amount") == "varies"
    from rules_commands import correction
    from rules_service import released_due

    lines, links = audited_links(root)
    chosen = {
        e["id"]
        for e in (before, *entries(documents))
        if e["rule"] and links.get(e["id"], (None,))[0] == e["rule"]
    }
    due = released_due(before, rule, links)
    planned = correction(root, documents, before, after, lines, chosen, due)
    if planned is not None:
        return planned
    fixed_occurrence = set(chosen)
    if varying:
        fixed_occurrence |= {
            r.get("entry_id")
            for r in lines
            if r["kind"] == "rule" and r["rule_action"] == "bill-paid"
        }
    # A correction that keeps the payment preserves an explicit one-off match.
    unchanged = (
        before["date"] == after["date"] or before["id"] in chosen
    ) and signature(before) == signature(after)
    kept = (
        unchanged
        or same_payment(after, rule, accounts)
        and (
            simple_payment(after, accounts)
            and main_postings(after, accounts)[0]["commodity"]
            == main_postings(rule, accounts)[0]["commodity"]
            if varying
            else signature(after) == signature(rule)
        )
    )
    if kept:
        after["rule"] = dict(
            id=rule["id"],
            occurrence=link["occurrence"]
            if before["date"] == after["date"] or before["id"] in fixed_occurrence
            else period_for(rule, after["date"]),
        )
    else:
        after["rule"] = None
    actual = [
        e
        for e in entries(documents)
        if (e["rule"] or {}).get("id") == rule["id"] and e["id"] != after["id"]
    ]

    def paid_through(entry):
        return (
            entry["rule"]["occurrence"]
            if entry["id"] in fixed_occurrence
            else max(entry["date"], entry["rule"]["occurrence"])
        )

    def order(entry):
        ordered = varying or entry["id"] in chosen
        return (paid_through(entry) if ordered else entry["date"], entry["id"])

    latest_before = max([before, *actual], key=order)
    # An older correction never shifts the current schedule, nor does one that keeps the
    # payment's date and link: the schedule may hold a day the owner chose for this payment.
    unmoved = kept and (before["date"] == after["date"] or before["id"] in chosen)
    if not kept and due:
        rule["date"] = rule["schedule"]["from"] = due
    elif latest_before["id"] == before["id"] and not unmoved:
        if kept:
            actual.append(after)
        if actual:
            latest = max(actual, key=order)
            start = deepcopy(rule)
            start["date"] = start["schedule"]["from"] = latest["rule"]["occurrence"]
            rules[rules.index(rule)] = rule = advance(start, paid_through(latest))
    if varying:
        from rules_service import ignored_entries

        ignored = ignored_entries(lines)
        recompute_estimate(
            rule,
            [
                e
                for e in entries(documents)
                if e["id"] != after["id"] and e["id"] not in ignored
            ]
            + [after],
            accounts,
        )
    return dict(
        status="kept" if kept else "dropped",
        description=rule["description"],
        next_due=rule["date"],
    )
