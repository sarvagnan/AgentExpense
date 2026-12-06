"""Project checked reader facts and persist one statement plan under the lock."""

from decimal import Decimal
from functools import cache
import secrets

from add_edit_commands import relative_documents
from audit import event, records
from rules_commands import ledger_facts
from statement_readers import movement_start
from store import commodities, currency_codes, empty_entry, entries, new_id, validate
from write_format2 import plan_format2


def file_version(path):
    try:
        return repr(
            (
                path.resolve(),
                *[
                    (s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
                    for s in (path.lstat(), path.stat())
                ],
            )
        )
    except FileNotFoundError:
        return "missing"


def matched_id(item):
    choice = item["decision"]
    if choice and choice["action"] == "match":
        return choice.get("entry_id")
    if choice and choice["action"] == "conversion" and choice.get("entry_id"):
        return choice["entry_id"]
    return item["entry_id"] if not choice or choice["action"] == "conversion" else None


def foreign_mismatch(entry, row, currency):
    from reconcile_statement import foreign

    original = foreign(entry, currency) if row.get("foreignAmount") else None
    return bool(original) and (
        original["commodity"] != row["foreignCurrency"]
        or abs(Decimal(original["amount"])) != abs(Decimal(row["foreignAmount"]))
    )


def confirms_pending(session):
    from statement_rules import MATCH_RULE_VERSION

    return session["plan"].get("match_rule_version") == MATCH_RULE_VERSION


def prior_bank_members(documents, root, account):
    return {
        member["entry-id"]
        for statement in documents[root / "data/card-statements.json"]
        if statement["account"] == account
        for member in (statement.get("members") or [])
        if member["entry-id"]
    }


def confirmation_refusal(entry, item, accounts, currency, prior_members):
    from review import unresolved_category, wait_target

    if foreign_mismatch(entry, item["row"], currency):
        return "The foreign amount differs from the entry."
    if item.get("tiebreak") and (item.get("decision") or {}).get("action") != "match":
        return "Other entries matched equally well."
    if any(unresolved_category(p["account"], accounts) for p in entry["postings"]):
        return "A category still needs to be chosen."
    if wait_target(entry["notes"]) == "receipt":
        return "Waiting for a receipt."
    if entry["id"] in prior_members:
        return "This entry was matched on an earlier statement."
    return None


def confirm_match(
    entry,
    item,
    accounts,
    currency,
    confirmed,
    pending,
    *,
    prior_members=(),
    entry_date=None,
):

    if entry["status"] != "pending":
        return
    row = item["row"]
    detail = dict(
        id=entry["id"],
        description=entry["description"],
        date=entry_date or row["date"],
        amount=row["amount"],
        currency=currency,
    )
    reason = confirmation_refusal(entry, item, accounts, currency, prior_members)
    if reason:
        pending.append(dict(detail, reason=reason))
    else:
        entry["status"] = "confirmed"
        confirmed.append(detail)


def confirmation_summary(record, result, confirmed, pending):
    if confirmed:
        result["confirmed"] = confirmed
        record["confirmed_entry_ids"] = [entry["id"] for entry in confirmed]
    if pending:
        result["pending_matches"] = pending
    return ", ".join(record.get("confirmed_entry_ids", [])) or "none"


def conversion_facts(item, entry, account, bank):
    from statement_rules import conversion_allocation

    choice = item["decision"]
    if (
        item["rule"] != "foreign_currency"
        or (choice or {}).get("action") != "conversion"
        and (bank or choice)
    ):
        return item
    if entry is None:
        return item
    try:
        currency, old, shares = conversion_allocation(entry, item["row"], account)
    except ValueError as error:
        return {**item, "entry_id": entry["id"], "conversion": {"error": str(error)}}
    return {
        **item,
        "entry_id": entry["id"],
        "conversion": {
            "shares": shares,
            "prior_amount": f"{abs(old):.2f}",
            "currency": currency,
        },
    }


def apply_plan(
    tx, documents, lock_fd, *, account, label, currency, upload, target, reconciliation
):
    from ledger_manifest import read_manifest
    from rules_service import ignored_entries
    from statements import StaleChecklist

    root, session, writer = tx.root, tx.draft, tx.writer
    statement, checklist = session["statement"], session["plan"]["items"]
    source = str(target.relative_to(root))
    reconciliation_name = str(reconciliation.relative_to(root))
    # Format 3 reads an export; the upload stays in the ledger's draft workspace.
    upload_name = str(upload.relative_to(writer.ledger if writer else root))
    bank = statement.get("kind") == "bank"

    @cache
    def audit_snapshot():
        return records(root)

    def context():
        record = event("statement")
        opening = not any(
            p["account"] == account for e in entries(documents) for p in e["postings"]
        ) and not any(
            s["account"] == account
            for s in documents[root / "data/card-statements.json"]
        )
        used = {e["id"] for e in entries(documents)}
        ids = [new_id(used)] if opening else []
        used.update(
            e["id"]
            for rows in documents.values()
            if isinstance(rows, list)
            for e in rows
            if "id" in e
        )
        new = sum(
            not matched_id(i)
            and not (
                bank
                and (
                    i["rule"] == "pre_start"
                    or i["rule"] == "overlap"
                    and (i["decision"] or {}).get("action") == "pending"
                )
            )
            for i in checklist
        )
        ids.extend(new_id(used) for _ in range(new + (2 if bank else 1)))
        bills = sum(
            rule["bill"] is not None for rule in documents[root / "data/forecast.json"]
        )
        return dict(
            time=record["time"],
            audit_id=record["id"],
            operation_id=session["id"],
            actor="user",
            new_ids={
                "entry": ids,
                "bill_audit": [secrets.token_hex(16) for _ in range(min(new, bills))],
            },
        )

    def snapshot():
        actual = entries(documents)
        by_id = {e["id"]: e for e in actual}
        prepared = []
        allow_confirmation = confirms_pending(session)
        accounts = documents[root / "data/accounts.json"]["accounts"]
        prior_members = prior_bank_members(documents, root, account) if bank else ()
        for item in checklist:
            entry = by_id.get(matched_id(item))
            facts = conversion_facts(item, entry, account, bank)
            if allow_confirmation and entry and entry["status"] == "pending":
                facts = dict(
                    facts,
                    confirmation_refusal=confirmation_refusal(
                        entry, item, accounts, currency, prior_members
                    ),
                )
            prepared.append(facts)
        # W2 provides Python's Unicode tokenization for rule matching.
        forms = [
            dict(
                description=i["row"]["description"],
                postings=(i["postings"] or [])
                + (
                    [{"account": i["decision"].get("account")}] if i["decision"] else []
                ),
            )
            for i in checklist
        ]
        payment = ledger_facts(root, documents, actual, *forms)
        state = dict(
            statement=statement,
            checklist=prepared,
            allow_confirmation=allow_confirmation,
            counts=session["plan"]["counts"],
            decisions=session["decisions"],
            extraction=session["extraction"],
            runs=session["runs"],
            account=account,
            currency=currency,
            label=label,
            original_name=session["original_name"],
            upload=upload_name,
            source=source,
            reconciliation=reconciliation_name,
            opening_day=movement_start(statement, read_manifest(root).get("startDate")),
            entry_template=empty_entry(root),
            known_commodities=sorted(
                commodities(documents[root / "data/accounts.json"])
            ),
            currencies=sorted(currency_codes()),
            learn_mapping=bool(session.get("learn_mapping")),
            ignored=sorted(ignored_entries(audit_snapshot())),
            payment_words=payment["words"],
            points=payment["points"],
        )
        return dict(
            versions=writer.versions("ledger")
            if writer
            else tx.apply_versions(expected=True),
            documents=relative_documents(root, documents),
            statements=state,
        )

    def checked(plan):
        """The staged helper's prefix checks (card) or validation (bank), before anything is written."""
        planned_documents = {
            root / path: value for path, value in plan["documents"].items()
        }
        result = plan["receipt"]["result"]
        planned_reconciliation = planned_documents.pop(reconciliation)
        if not bank:
            check_card_additions(root, documents, planned_documents, result)
        else:
            validate(planned_documents, root)
        planned_documents[reconciliation] = planned_reconciliation
        return planned_documents, result

    def persist(plan):
        audit_lines = audit_snapshot()
        planned_documents, result = checked(plan)
        (intent,) = plan["evidence"]
        return tx.publish_statement(
            lock_fd,
            planned_documents,
            plan["audit"],
            audit_lines,
            result,
            plan["message"],
            upload=root / intent["upload"],
            target=root / intent["target"],
        )

    if writer:
        from agentexpense_core import WriteConflict

        try:
            return writer.plan(
                "statements",
                "apply",
                snapshot,
                context,
                key=tx.key,
                checks=(lambda _: tx.check_inputs(), checked),
            )()
        except WriteConflict as error:
            raise StaleChecklist(
                "The ledger changed. Upload this statement again to rebuild the checklist."
            ) from error
    planned = plan_format2(
        "statements", "apply", snapshot, context, lambda _: tx.apply_versions()
    )
    if planned is None:
        tx.check_inputs()
        return None
    from agentexpense_core import WriteConflict

    try:
        return planned(persist)
    except WriteConflict as error:
        raise StaleChecklist(
            "The ledger changed. Upload this statement again to rebuild the checklist."
        ) from error


def check_card_additions(root, previous, proposed, result):
    """Preserve the staged helper's prefix validations without staging an entry."""
    from add_entry import check_entry

    first, count = result["changed"], result["added"]
    if not count:
        return
    order = result["entry_ids"][first : first + count]
    original_links = {e["id"]: e["possible-duplicate-of"] for e in entries(previous)}
    added = {}
    prefix = {
        **proposed,
        root / "data/forecast.json": previous[root / "data/forecast.json"],
    }
    existing_years = {p for p in previous if p.parent.name == "expenses"}
    for path, items in proposed.items():
        if path.parent.name != "expenses":
            continue
        prefix[path] = []
        for entry in items:
            identity = entry["id"]
            if identity in order:
                added[identity] = {
                    **entry,
                    "rule": None,
                    "possible-duplicate-of": [],
                    "evidence": [result["source"]],
                }
            else:
                prefix[path].append(
                    {**entry, "possible-duplicate-of": original_links.get(identity, [])}
                )
        if not prefix[path] and path not in existing_years:
            del prefix[path]
    for identity in order:
        entry = added[identity]
        path = root / "data/expenses" / f"{entry['date'][:4]}.json"
        items = prefix.setdefault(path, [])
        index = next(
            (i for i, row in enumerate(items) if row["date"] > entry["date"]),
            len(items),
        )
        items.insert(index, entry)
        # The file has been pinned and will be copied by this same plan.
        check_entry(entry, root, prefix, planned_evidence=(result["source"],))
