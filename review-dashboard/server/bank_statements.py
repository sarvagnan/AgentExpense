"""Balance-style statement Apply through the one save path."""

from reconcile_statement import reconciliation_path
from statement_commands import apply_plan


def apply_bank(transaction, documents, *, upload):
    t, root, session = transaction, transaction.root, transaction.draft
    statement, checklist = session["statement"], session["plan"]["items"]
    account = statement["account"]
    metadata = documents[root / "data/accounts.json"]["accounts"][account]
    currency, end = metadata["currency"], statement["periodEnd"]
    if statement.get("currency") != currency:
        raise ValueError("Statement currency changed; rebuild the checklist")
    if any(i["needs_user"] and not i["decision"] for i in checklist):
        raise ValueError("There are undecided statement rows")
    if all(i["rule"] == "pre_start" for i in checklist):
        raise ValueError(
            "This statement is entirely covered by opening balances. No entries should be applied."
        )
    target = root / "Bills" / end / session["original_name"]
    if not target.resolve().is_relative_to((root / "Bills").resolve()) or not (
        root / "Bills"
    ).resolve().is_relative_to(root.resolve()):
        raise ValueError("Evidence directory escapes Bills")
    if target.exists() or target.is_symlink():
        raise ValueError("A statement file with this name is already filed")
    reconciliation = reconciliation_path(root, end, account, metadata)
    if reconciliation.exists():
        raise ValueError("This reconciliation file already exists")
    label = metadata.get("label") or account.split(":")[-1]
    t.pin_targets(target, reconciliation)
    return apply_plan(
        t,
        documents,
        account=account,
        label=label,
        currency=currency,
        upload=upload,
        target=target,
        reconciliation=reconciliation,
    )
