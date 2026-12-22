"""Account-currency changes relabel opening balances, never convert transactions."""

from decimal import Decimal
from pathlib import Path
import re
from store import commodities, load, read_json
from setup_writes import documents_at, plan_setup


CURRENCY_CODE = re.compile(r"[A-Z]{3}")


def check_code(code):
    if not isinstance(code, str) or not CURRENCY_CODE.fullmatch(code):
        raise ValueError("Currency must be a three-letter uppercase code")


def _opening_delta(postings, old):
    delta = Decimal(0)
    for posting in postings:
        if posting["commodity"] == old:
            delta += Decimal(posting["amount"])
        elif (posting.get("cost") or {}).get("commodity") == old:
            cost = posting["cost"]
            quantity = Decimal(posting["amount"])
            value = abs(Decimal(cost["amount"])) * (
                abs(quantity) if cost["per"] == "unit" else 1
            )
            delta += value * (-1 if quantity < 0 else 1)
    return delta


def _check_account_currency(documents, root, manifest, account, code):
    """Validate an account currency change without copying or mutating documents.

    Returns the paths whose opening-balance entries touch ``account``.
    """
    declared = documents[root / "data/accounts.json"]
    metadata = declared["accounts"].get(account)
    if not metadata or not metadata.get("currency"):
        raise ValueError("Choose a declared balance-sheet account")
    if metadata["kind"] == "points":
        raise ValueError("The programme code is fixed for a points account.")
    check_code(code)
    old = metadata["currency"]
    start_date = manifest.get("startDate")
    touched = []
    for path, rows in documents.items():
        if path.name != "forecast.json" and path.parent.name != "expenses":
            continue
        is_expenses = path.parent.name == "expenses"
        file_touched = False
        for entry in rows:
            entry_postings = entry["postings"]
            postings = [p for p in entry_postings if p["account"] == account]
            if not postings:
                continue
            opening = is_expenses and (
                any(p["account"] == "Equity:Opening Balances" for p in entry_postings)
                or (
                    entry["date"] == start_date
                    and all(
                        p.get("assert") and p["amount"].strip("-0.") == ""
                        for p in entry_postings
                    )
                )
            )
            if not opening:
                raise ValueError(
                    f"{account}: currency is fixed by transaction {entry['id']} on {entry['date']}"
                )
            delta = _opening_delta(postings, old)
            if delta and not any(
                p["account"] == "Equity:Opening Balances"
                and p["commodity"] == old
                and not p.get("cost")
                for p in entry_postings
            ):
                raise ValueError(
                    f"{account}: opening balance has no matching equity currency {old}"
                )
            file_touched = True
        if file_touched:
            touched.append(path)
    if any(
        s["account"] == account for s in documents[root / "data/card-statements.json"]
    ):
        raise ValueError(f"{account}: currency is fixed by a filed statement")
    return touched


def can_change_currency(documents, root, account, *, manifest=None):
    """Read-only eligibility check returning ``(editable, reason)`` with no deepcopy."""
    root = Path(root)
    if manifest is None:
        manifest_path = root / "ledger.json"
        manifest = (
            documents[manifest_path]
            if manifest_path in documents
            else read_json(manifest_path)
        )
    metadata = documents[root / "data/accounts.json"]["accounts"].get(account)
    code = metadata.get("currency") if metadata else None
    try:
        _check_account_currency(documents, root, manifest, account, code)
    except ValueError as exc:
        return False, str(exc)
    return True, None


def currency_changes(root, code, account=None, *, session=None):
    """The changed documents, or None when the currency is already `code`."""
    if account is None:
        check_code(code)
    path = root / "ledger.json"
    if session:
        documents = (
            session.absolute_documents("ledger.json")
            if account is None
            else session.absolute_documents()
        )
        manifest = documents[path]
    else:
        documents, manifest = load(root), read_json(path)
    current = (
        manifest["defaultCurrency"]
        if account is None
        else (
            documents[root / "data/accounts.json"]["accounts"]
            .get(account, {})
            .get("currency")
        )
    )
    if current is not None and code == current:
        return None
    snapshot = {path: manifest}
    if account is not None:
        snapshot.update(documents)
        snapshot[Path("commodity_symbols")] = sorted(
            commodities(documents[root / "data/accounts.json"])
        )
    return documents_at(
        root,
        plan_setup(
            root, "currency", snapshot, session=session, code=code, account=account
        ),
    )
