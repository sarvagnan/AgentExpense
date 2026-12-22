"""Relabel an unused account and its opening balances as one save."""

import argparse
from functools import partial
from pathlib import Path
from account_currency import currency_changes
from setup_ledger import save_changes
from store import ROOT


def changes_for_store(root, code, account, *, documents, manifest, session):
    """`setup_ledger.save_changes` passes its reads, which the session repeats itself."""
    return currency_changes(root, code, account, session=session)


def main(default_only=False):
    parser = argparse.ArgumentParser(description=__doc__)
    if not default_only:
        parser.add_argument("account")
    parser.add_argument("code")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args()
    root = args.root.resolve()
    account = None if default_only else args.account
    name = f"account {account}" if account else "default"
    try:
        saved = save_changes(
            root,
            partial(changes_for_store, root, args.code, account),
            f"Change {name} currency to {args.code}",
        )
    except ValueError as error:
        raise SystemExit(str(error)) from None
    if saved is False:
        print(f"Currency is already {args.code}. Nothing changed.")
    elif default_only:
        print("Updated default currency. Committed.")
    else:
        print("Relabelled account and opening balances. Committed.")


if __name__ == "__main__":
    main()
