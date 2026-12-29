"""Add accounts and opening balances to a ledger during setup, under the ledger lock.

    make add-account ARGS='--kind bank --label "Example Checking" [--currency USD]
                           [--alias checking] [--reader example-card-pdf --identifier 1234]'
    make add-account ARGS='--account "Expenses:Groceries"'
    make opening-balances ARGS='--date 2026-11-05 "Example Checking=2400.00" "Example Card=312.40"'

Accounts get their hledger name from their kind and label unless --account names one.
Opening balances are positive amounts: what is in a bank, cash, wallet or investment
account, what is owed on a card or loan (including unbilled charges), and for a person
what they owe you (negative when you owe them). Each becomes a balance assertion on the
start date against Equity:Opening Balances, and the start date is saved as startDate.
Each save commits at once.
"""

from __future__ import annotations
import argparse
from copy import deepcopy
from datetime import date
from decimal import Decimal, InvalidOperation
from functools import partial
import json
from pathlib import Path
import re
from secrets import token_hex
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ledger_manifest import ordered_manifest
from strict_check import account_problem, check_assertions
from project_paths import APPLICATION_ROOT
from store import (
    ROOT,
    commodities,
    commodity_directive,
    entries as store_entries,
    load,
    new_id,
    read_json,
    validate,
)
from store_models import check_points_code
from account_metadata import empty
from setup_writes import change_context, documents_at, plan_setup

KINDS = ("bank", "card", "cash", "wallet", "loan", "investment", "person", "points")
PARENTS = {
    "bank": "Assets:Bank",
    "card": "Liabilities:Credit Cards",
    "cash": "Assets:Cash",
    "wallet": "Assets:Wallets",
    "loan": "Liabilities:Loans",
    "investment": "Assets:Investments",
    "person": "Assets:People",
    "points": "Assets:Points",
}
OWED = ("card", "loan")  # amounts typed as owed; the ledger holds them as negative
OPENING = "Equity:Opening Balances"
ROOTS = ("Assets", "Liabilities", "Equity", "Income", "Expenses")


def currencies():
    return set(json.loads((APPLICATION_ROOT / "schema/currencies.json").read_text()))


def minor_units(code):
    return json.loads(
        (APPLICATION_ROOT / "schema/currency-minor-units.json").read_text()
    ).get(code, 2)


def account_name(kind, label):
    if kind == "cash" and label.strip().lower() == "cash":
        return "Assets:Cash"
    return f"{PARENTS[kind]}:{label.strip()}"


def check_account_name(name):
    parts = name.split(":")
    if (
        parts[0] not in ROOTS
        or len(parts) < 2
        or any(not p.strip() or p != p.strip() for p in parts)
        or re.search(r"[\r\n;]|  |\t", name)
        or account_problem(name)
    ):
        raise ValueError(
            f'Account names look like "Assets:Bank:Example Checking": {name!r} is not one.'
        )


def account_changes(
    root,
    *,
    kind=None,
    label=None,
    currency=None,
    aliases=(),
    reader=None,
    identifier=None,
    account=None,
    readers=None,
    documents=None,
    manifest=None,
    mode="setup",
    session=None,
):
    """The changed accounts document for one new account, validated, not yet written.

    `documents` and `manifest` let a caller chain several changes in memory before
    one write (the first-run screens); by default both are read from the ledger.
    """
    path = root / "data/accounts.json"
    documents = load(root) if documents is None else documents
    declared = deepcopy(documents[path])
    manifest = read_json(root / "ledger.json") if manifest is None else manifest
    if kind is None:
        if not account or label or currency or aliases or reader or identifier:
            raise ValueError(
                "Give --kind and --label for a balance-sheet account, or only --account for a category."
            )
        if account.startswith(("Assets:", "Liabilities:")):
            raise ValueError("Assets and Liabilities accounts need --kind and --label.")
        name, meta = account, empty(account)
    else:
        if kind not in KINDS:
            raise ValueError("--kind must be one of " + ", ".join(KINDS))
        if not label or not label.strip() or "\n" in label:
            raise ValueError(
                '--label is the name you use for the account, such as "Example Checking".'
            )
        name = account or account_name(kind, label)
        if not name.startswith(("Assets:", "Liabilities:")):
            raise ValueError(
                "Balance-sheet accounts start with Assets: or Liabilities:."
            )
        currency = (currency or manifest["defaultCurrency"]).strip()
        if kind == "points":
            check_points_code(currency)
        elif kind != "investment":
            currency = currency.upper()
            if currency not in currencies():
                raise ValueError(
                    f"--currency must be an ISO 4217 code such as USD; {currency!r} is not one."
                )
        meta = dict(
            kind=kind,
            currency=currency,
            label=label.strip(),
            aliases=[],
            statement=None,
        )
        words = [a.strip().lower() for a in aliases if a.strip()]
        if words:
            meta["aliases"] = list(dict.fromkeys(words))
        if identifier and not reader:
            raise ValueError(
                "--identifier needs --reader: the reader that reads this account's statements."
            )
        if reader:
            if kind not in ("bank", "card"):
                raise ValueError("Statement readers apply to bank and card accounts.")
            known = readers if readers is not None else reader_ids(root)
            if reader not in known:
                raise ValueError(
                    f"Unknown statement reader {reader!r}; known readers: {', '.join(sorted(known))}."
                )
            meta["statement"] = {
                "reader": reader,
                "identifier": identifier.strip() if identifier else None,
                "options": None,
            }
    check_account_name(name)
    directive = (
        commodity_directive(meta["currency"])
        if meta.get("currency") and meta["currency"] not in commodities(declared)
        else None
    )
    plan = plan_setup(
        root,
        "declare",
        {path: declared},
        session=session,
        account=name,
        metadata=meta,
        directive=directive,
        mode=mode,
    )
    changes = documents_at(root, plan)
    check_changes(root, documents | changes, session)
    return changes, plan["receipt"]["result"]


def check_changes(root, documents, session):
    if session:
        session.validate_documents(documents)
    else:
        validate(documents, root)


def reader_ids(root):
    from statement_readers import Registry

    return set(Registry(root).readers)


def find_account(accounts, key):
    if key in accounts:
        return key
    matches = [
        name
        for name, meta in accounts.items()
        if meta.get("kind")
        and key.strip().lower()
        in {(meta.get("label") or "").lower(), *(meta.get("aliases") or [])}
    ]
    if len(matches) != 1:
        raise ValueError(
            f"{key!r} matches {'no' if not matches else 'more than one'} declared account; use its full name."
        )
    return matches[0]


def amount_text(value, currency, *, points=False):
    text = value.strip()
    if "," in text and not re.fullmatch(
        r"[+-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,2}(?:,[0-9]{2})+,[0-9]{3})(?:\.[0-9]+)?",
        text,
    ):
        raise ValueError(
            "Use a decimal point, for example 12.50. Commas are only for thousands grouping."
        )
    try:
        number = Decimal(text.replace(",", ""))
    except InvalidOperation:
        raise ValueError(f"{value!r} is not an amount.") from None
    if not number.is_finite():
        raise ValueError(f"{value!r} is not an amount.")
    places = 0 if points else minor_units(currency)
    if number != number.quantize(Decimal(1).scaleb(-places)):
        raise ValueError(
            f"{currency} amounts have at most {places} decimal places: {value!r}."
        )
    return number, format(number.quantize(Decimal(1).scaleb(-max(places, 2))), "f")


def opening_changes(
    root, start, balances, *, documents=None, manifest=None, session=None
):
    """Changed documents for opening balances on `start`; validated, not yet written.

    Each balance is "ACCOUNT=AMOUNT" or an (account, amount) pair.
    """
    date.fromisoformat(start)
    documents = deepcopy(load(root) if documents is None else documents)
    accounts_path = root / "data/accounts.json"
    manifest_path = root / "ledger.json"
    declared = documents[accounts_path]
    manifest = deepcopy(read_json(manifest_path) if manifest is None else manifest)
    if manifest.get("startDate") not in (None, start):
        raise ValueError(
            f"This ledger already starts on {manifest['startDate']}; opening balances use that date."
        )
    used = {
        e["id"]
        for items in documents.values()
        if isinstance(items, list)
        for e in items
    }
    opened = {
        p["account"]
        for items in documents.values()
        if isinstance(items, list)
        for e in items
        if any(q["account"] == OPENING for q in e.get("postings", []))
        for p in e["postings"]
    }
    if not balances:
        raise ValueError("Give at least one ACCOUNT=AMOUNT.")
    path = root / "data/expenses" / f"{start[:4]}.json"
    entries = documents.setdefault(path, [])
    seen, prepared = set(), []
    for item in balances:
        if isinstance(item, tuple):
            key, value = item
        elif "=" not in item:
            raise ValueError(
                f'{item!r}: write ACCOUNT=AMOUNT, for example "Example Checking=2400.00".'
            )
        else:
            key, value = item.rsplit("=", 1)
        name = find_account(declared["accounts"], key.strip())
        meta = declared["accounts"][name]
        if not meta.get("kind"):
            raise ValueError(f"{name} is not a balance-sheet account.")
        if name in opened or name in seen:
            raise ValueError(f"{name} already has an opening balance.")
        seen.add(name)
        currency = meta["currency"]
        if meta["kind"] == "investment" and currency not in currencies():
            raise ValueError(
                f"{name} holds units of {currency}; record its holdings as a purchase with their cost."
            )
        points = meta["kind"] == "points"
        number, _ = amount_text(value, currency, points=points)
        if meta["kind"] in OWED:
            number = -number
        text = amount_text(str(number), currency, points=points)[1]
        negated = amount_text(str(-number), currency, points=points)[1]
        identity = new_id(used)
        used.add(identity)
        prepared.append(
            dict(
                id=identity, account=name, currency=currency, held=text, equity=negated
            )
        )
    plan = plan_setup(
        root,
        "opening",
        {accounts_path: declared, path: entries, manifest_path: manifest},
        session=session,
        start=start,
        balances=prepared,
    )
    changes = documents_at(root, plan)
    changes[manifest_path] = ordered_manifest(changes[manifest_path])
    check_changes(root, documents | changes, session)
    return changes


def opening_postings(entry, account):
    """The account's posting and the equity posting that pays for it in an opening entry."""
    own = [p for p in entry["postings"] if p["account"] == account]
    equity = [
        p
        for p in entry["postings"]
        if p["account"] == OPENING and own and p["commodity"] == own[0]["commodity"]
    ]
    if len(own) != 1 or len(equity) != 1 or own[0].get("cost") or equity[0].get("cost"):
        return None
    return own[0], equity[0]


def opening_entries(documents, accounts):
    """The first opening entry of each account, for the ones a plain amount can correct."""
    found = {}
    for entry in store_entries(documents):
        for posting in entry["postings"]:
            account = posting["account"]
            if (
                accounts.get(account, {}).get("kind")
                and account not in found
                and any(p["account"] == OPENING for p in entry["postings"])
            ):
                found[account] = entry if opening_postings(entry, account) else None
    return {account: entry for account, entry in found.items() if entry}


def opening_text(entry, account, meta):
    """An opening balance as its owner writes it: positive for money owed."""
    own, _ = opening_postings(entry, account)
    number = Decimal(own["amount"])
    return format(-number if meta["kind"] in OWED else number, "f")


def correct_opening(root, account, previous, value, *, documents, session=None):
    """Changed documents for another opening balance of an account that has one.

    The opening states its own balance, so that moves with the amount. A later confirmed
    balance stays, and the save is refused when it no longer holds.
    """
    documents = deepcopy(documents)
    meta = documents[root / "data/accounts.json"]["accounts"][account]
    entry = opening_entries(documents, {account: meta}).get(account)
    if not entry:
        raise ValueError(f"{account} has no opening balance to correct here.")
    if opening_text(entry, account, meta) != previous:
        raise ValueError("This opening balance changed. Reload before correcting it.")
    points = meta["kind"] == "points"
    number, _ = amount_text(value, meta["currency"], points=points)
    if meta["kind"] in OWED:
        number = -number
    own, equity = opening_postings(entry, account)
    change = number - Decimal(own["amount"])
    if not change:
        return {}
    text = lambda n: amount_text(str(n), meta["currency"], points=points)[1]
    own["amount"] = text(number)
    equity["amount"] = text(Decimal(equity["amount"]) - change)
    if own["assert"]:
        own["assert"]["amount"] = text(Decimal(own["assert"]["amount"]) + change)
    path = next(p for p, rows in documents.items() if any(r is entry for r in rows))
    changes = {path: documents[path]}
    check_changes(root, documents, session)
    try:
        check_assertions(documents, root)
    except ValueError as exc:
        raise ValueError(f"A later confirmed balance no longer agrees. {exc}") from exc
    return changes


def first_run_changes(root, start, accounts, *, name=None, currency=None, session=None):
    """Every change for the first-run "Start from today" screen, validated, not yet written.

    `accounts` holds dicts with kind, label, currency and balance (as the person
    typed it: owed for cards and loans). Accounts are declared, then opened on
    `start` in one set of documents, so the caller can commit them together.
    """
    documents = deepcopy(session.absolute_documents() if session else load(root))
    manifest = deepcopy(
        documents[root / "ledger.json"] if session else read_json(root / "ledger.json")
    )
    if name is not None:
        manifest["name"] = name
    if currency is not None:
        manifest["defaultCurrency"] = currency
    if not accounts:
        raise ValueError("Add at least one account.")
    balances = []
    declared = documents[root / "data/accounts.json"]["accounts"]
    for row in accounts:
        kind, label = row.get("kind"), (row.get("label") or "").strip()
        existing = (
            declared.get(account_name(kind, label)) if kind in KINDS and label else None
        )
        if existing is not None:
            # An account declared earlier (for example with make add-account) is opened as it is.
            if existing.get("kind") != kind or existing.get("currency") != (
                row.get("currency") or manifest["defaultCurrency"]
            ):
                raise ValueError(
                    f"{label} is already a {existing.get('kind')} account in {existing.get('currency')}."
                )
            account = account_name(kind, label)
        else:
            changed, account = account_changes(
                root,
                kind=kind,
                label=label,
                currency=row.get("currency"),
                aliases=[label],
                documents=documents,
                manifest=manifest,
                session=session,
            )
            documents.update(changed)
            declared = documents[root / "data/accounts.json"]["accounts"]
        balances.append((account, str(row.get("balance", ""))))
    changes = opening_changes(
        root,
        start,
        balances,
        documents=documents,
        manifest=manifest,
        session=session,
    )
    return changes


def save_changes(root, compute, description=None):
    """Save what `compute` returns as one change; None saves nothing and returns False."""
    from audit import stamp
    from ledger_writer import LedgerWriter

    with LedgerWriter(root).session() as session:
        documents = session.absolute_documents()
        planned = compute(
            documents=documents,
            manifest=documents[root / "ledger.json"],
            session=session,
        )
        if planned is None:
            return False
        changes, name = planned if isinstance(planned, tuple) else (planned, None)
        changes = {
            path.relative_to(root).as_posix(): value for path, value in changes.items()
        }
        operation = token_hex(16)
        save = session.plan(
            "setup",
            dict(
                action="commit_settings",
                description=description
                or (f"Add account {name}" if name else "Record opening balances"),
                documents=changes,
                result={},
                audit_note="Setup via command line",
            ),
            lambda: dict(
                versions=session.versions("ledger"),
                documents=session.documents(*changes),
            ),
            lambda: change_context("user", stamp(), operation),
            key=operation,
        )
        save()
    return name


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--root", type=Path, default=ROOT, help="ledger root (default: LEDGER_DIR)"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("account", help="declare one account")
    add.add_argument("--kind", choices=KINDS)
    add.add_argument("--label")
    add.add_argument(
        "--currency",
        help="programme code for points; otherwise defaults to the ledger's main currency",
    )
    add.add_argument(
        "--alias",
        action="append",
        default=[],
        help="a word the person uses for it (repeatable)",
    )
    add.add_argument("--reader", help="statement reader ID (bank and card accounts)")
    add.add_argument(
        "--identifier",
        help="what the statement prints for this account, such as the last four digits",
    )
    add.add_argument(
        "--account", help="full hledger account name (default: from kind and label)"
    )
    opening = commands.add_parser(
        "opening", help="record opening balances on the start date"
    )
    opening.add_argument(
        "--date", required=True, help="the start date, YYYY-MM-DD (usually today)"
    )
    opening.add_argument("balances", nargs="+", metavar="ACCOUNT=AMOUNT")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if not root.is_dir():
        raise SystemExit(
            f"Ledger directory {root} does not exist. Set LEDGER_DIR to your ledger directory."
        )
    try:
        if args.command == "account":
            name = save_changes(
                root,
                partial(
                    account_changes,
                    root,
                    kind=args.kind,
                    label=args.label,
                    currency=args.currency,
                    aliases=args.alias,
                    reader=args.reader,
                    identifier=args.identifier,
                    account=args.account,
                ),
            )
            message = f"Declared {name}."
        else:
            save_changes(root, partial(opening_changes, root, args.date, args.balances))
            message = f"Recorded {len(args.balances)} opening balance(s) on {args.date} and set startDate."
        print(message + " Committed.")
    except ValueError as exc:
        raise SystemExit(str(exc))


if __name__ == "__main__":
    main()
