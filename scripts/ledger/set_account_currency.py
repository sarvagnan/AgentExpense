"""Relabel an unused account and its opening balances under the ledger lock."""

import argparse
from functools import partial
from pathlib import Path
from account_currency import can_skip_currency_change, currency_changes
from ledger_lock import ledger_lock
from ledger_manifest import activated
from setup_ledger import apply_format3
from store import ROOT, dump, load
from write_commands import store_versions
from write_format2 import WriteInputs


def changes_for_store(root, code, account, *, documents, manifest, session):
    """`setup_ledger.apply_format3` passes its reads, which the session repeats itself."""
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
    unchanged = f"Currency is already {args.code}. Nothing changed."
    done = (
        "Updated default currency"
        if default_only
        else "Relabelled account and opening balances"
    )
    if activated(root):
        name = f"account {account}" if account else "default"
        try:
            saved = apply_format3(
                root,
                partial(changes_for_store, root, args.code, account),
                f"Change {name} currency to {args.code}",
            )
        except ValueError as error:
            raise SystemExit(str(error)) from None
        print(unchanged if saved is False else f"{done}. Committed.")
        return
    with ledger_lock(root):
        inputs = WriteInputs(lambda: store_versions(root))
        changes = currency_changes(
            root,
            args.code,
            account,
            inputs=inputs,
            skip_unchanged=can_skip_currency_change(root),
        )
        before = {path: path.read_bytes() for path in changes or ()}
        inputs.check()
        if changes is None:
            print(unchanged)
            return
        try:
            for path, value in changes.items():
                dump(path, value)
            load(root)
        except BaseException:
            for path, value in before.items():
                path.write_bytes(value)
            raise
    print(done)


if __name__ == "__main__":
    main()
