"""Account-currency changes relabel opening balances, never convert transactions."""

from decimal import Decimal
from copy import deepcopy
from pathlib import Path
import re
from subprocess import CalledProcessError
from store import commodities, commodity_directive, load, read_json
from setup_writes import documents_at, plan_setup
from write_commands import store_versions, working_copy
from write_format2 import WriteInputs, planner


CURRENCY_CODE = re.compile(r"[A-Z]{3}")


def check_code(code):
    if not isinstance(code, str) or not CURRENCY_CODE.fullmatch(code):
        raise ValueError("Currency must be a three-letter uppercase code")


def can_skip_currency_change(root, baseline=None):
    """Check for a clean published baseline under the ledger lock."""
    if baseline is None:
        repository = root / ".jj"
        if not repository.is_dir() or repository.is_symlink():
            return False
        try:
            baseline = working_copy(root)
        except (OSError, ValueError, CalledProcessError):
            return False
    if not baseline["empty"] or baseline["parents"] != [baseline["main"]]:
        return False
    drafts = root / "drafts"
    journals = (
        "*/transaction.json",
        "*/audit-*.json",
        "corrections/*/transaction.json",
        "retention/*/transaction.json",
        "review/*/transaction.json",
        "rules/*/transaction.json",
        "settings/*/transaction.json",
        "statements/*/transaction.json",
        "weekly-review/owner-transaction.json",
        "weekly-review/*/*/transaction.json",
    )
    return not any(path for pattern in journals for path in drafts.glob(pattern))


def currency_changes(
    root,
    code,
    account=None,
    *,
    native=True,
    inputs=None,
    session=None,
    skip_unchanged=False,
    documents=None,
):
    """Return changed documents, or None for an unchanged settings request."""
    if account is None:
        check_code(code)
    path = root / "ledger.json"
    if session is None and inputs is None and native and planner():
        inputs = WriteInputs(lambda: store_versions(root))
    if session:
        documents = (
            session.absolute_documents("ledger.json")
            if account is None
            else session.absolute_documents()
        )
    if documents is None:
        documents = load(root)
        manifest = read_json(path)
    else:
        manifest = documents[path]
    if session or skip_unchanged:
        current = (
            manifest["defaultCurrency"]
            if account is None
            else (
                documents[root / "data/accounts.json"]["accounts"]
                .get(account, {})
                .get("currency")
            )
        )
        if (
            current is not None
            and code == current
            and (session or CURRENCY_CODE.fullmatch(current))
        ):
            return None
    if session or (inputs and native and planner()):
        snapshot = {path: manifest}
        if account is not None:
            snapshot.update(documents)
            snapshot[Path("commodity_symbols")] = sorted(
                commodities(documents[root / "data/accounts.json"])
            )
        native = plan_setup(
            root,
            "currency",
            snapshot,
            inputs=inputs,
            session=session,
            code=code,
            account=account,
        )
        if native:
            return native(lambda plan: documents_at(root, plan))
    documents = deepcopy(documents)
    if account is None:
        manifest["defaultCurrency"] = code
        return {root / "ledger.json": manifest}
    declared = documents[root / "data/accounts.json"]
    metadata = declared["accounts"].get(account)
    if not metadata or not metadata.get("currency"):
        raise ValueError("Choose a declared balance-sheet account")
    if metadata["kind"] == "points":
        raise ValueError("The programme code is fixed for a points account.")
    check_code(code)
    old = metadata["currency"]
    changed = {}
    for path, rows in documents.items():
        if path.name not in ("forecast.json",) and path.parent.name != "expenses":
            continue
        for entry in rows:
            postings = [p for p in entry["postings"] if p["account"] == account]
            if not postings:
                continue
            opening = path.parent.name == "expenses" and (
                any(
                    p["account"] == "Equity:Opening Balances" for p in entry["postings"]
                )
                or (
                    entry["date"] == manifest.get("startDate")
                    and all(
                        p.get("assert") and p["amount"].strip("-0.") == ""
                        for p in entry["postings"]
                    )
                )
            )
            if not opening:
                raise ValueError(
                    f"{account}: currency is fixed by transaction {entry['id']} on {entry['date']}"
                )
            equity = [
                p
                for p in entry["postings"]
                if p["account"] == "Equity:Opening Balances"
                and p["commodity"] == old
                and not p.get("cost")
            ]
            delta = Decimal(0)
            for posting in postings:
                if posting["commodity"] == old:
                    delta += Decimal(posting["amount"])
                    posting["commodity"] = code
                elif (posting.get("cost") or {}).get("commodity") == old:
                    cost = posting["cost"]
                    quantity = Decimal(posting["amount"])
                    value = abs(Decimal(cost["amount"])) * (
                        abs(quantity) if cost["per"] == "unit" else 1
                    )
                    delta += value * (-1 if quantity < 0 else 1)
                    cost["commodity"] = code
                if (posting.get("assert") or {}).get("commodity") == old:
                    posting["assert"]["commodity"] = code
            if delta:
                if not equity:
                    raise ValueError(
                        f"{account}: opening balance has no matching equity currency {old}"
                    )
                # A shared opening entry may also open other accounts. Split only
                # this account's equity counterpart; keep every other amount/unit.
                remainder = Decimal(equity[0]["amount"]) + delta
                if remainder == 0 and not equity[0].get("assert"):
                    equity[0]["commodity"] = code
                else:
                    equity[0]["amount"] = format(remainder, ".2f")
                    entry["postings"].append(
                        {
                            "account": "Equity:Opening Balances",
                            "amount": format(-delta, ".2f"),
                            "commodity": code,
                            "cost": None,
                            "assert": None,
                            "notes": [],
                        }
                    )
            changed[path] = rows
    if any(
        s["account"] == account for s in documents[root / "data/card-statements.json"]
    ):
        raise ValueError(f"{account}: currency is fixed by a filed statement")
    metadata["currency"] = code
    if code not in commodities(declared):
        declared["commodities"].append(commodity_directive(code))
    return {root / "data/accounts.json": declared, **changed}
