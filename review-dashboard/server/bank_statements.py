"""Balance-style statement Apply through the one save path."""

from statement_commands import apply_plan, matched_id
from statement_readers import card_debt
from store import entries


def dated_after(documents, checklist, end):
    """The closing balance counts payments up to the statement's end, so none may be dated later."""
    actual = {e["id"]: e for e in entries(documents)}
    for item in checklist:
        entry = actual.get(matched_id(item))
        if entry and entry["date"] > end:
            raise ValueError(
                f"{entry['description']} is dated {entry['date']}, after this statement ends on {end}. "
                f"The statement dates it {item['row']['date']}. Change its date in Edit entry, then try again."
            )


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
    if not card_debt(statement):
        dated_after(documents, checklist, end)
    return apply_plan(t, documents, account=account, upload=upload)
