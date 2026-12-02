"""Balance-style Apply using the existing lock, rollback journal and verified commit."""

from copy import deepcopy
from decimal import Decimal
from audit import event, records
from store import (
    commodities,
    commodity_directive,
    empty_entry,
    entries,
    new_id,
    posting,
    validate,
)
from statement_readers import check_statement, signed, money_text, card_debt
from reconcile_statement import reconciliation_path, card_amount
from statement_commands import (
    apply_plan,
    confirmation_summary,
    confirm_match,
    confirms_pending,
    matched_id,
    prior_bank_members,
)


def apply_bank(transaction, documents, lock_fd, *, upload):
    from statements import statement_opening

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
    result = apply_plan(
        t,
        documents,
        lock_fd,
        account=account,
        label=label,
        currency=currency,
        upload=upload,
        target=target,
        reconciliation=reconciliation,
    )
    if result is not None:
        return result
    source = str(target.relative_to(root))
    record = event(
        "statement",
        statement={**statement, "source": source},
        counts=session["plan"]["counts"],
        decisions=session["decisions"],
        entry_ids=[],
        extraction=session["extraction"],
        runs=session["runs"],
    )
    opening = statement_opening(documents, root, statement)
    if opening:
        opening["evidence"] = [source]
    actual = {e["id"]: e for e in entries(documents)}
    used_ids = {
        e["id"]
        for rows in documents.values()
        if isinstance(rows, list)
        for e in rows
        if "id" in e
    }
    members, added, matched, confirmed, pending, used, uncertain = (
        [],
        [],
        [],
        [],
        [],
        set(),
        [],
    )
    accounts = documents[root / "data/accounts.json"]["accounts"]
    allow_confirmation = confirms_pending(session)
    prior_members = (
        prior_bank_members(documents, root, account) if allow_confirmation else ()
    )

    def add(entry):
        entry["id"] = new_id(used_ids)
        documents.setdefault(
            root / "data/expenses" / f"{entry['date'][:4]}.json", []
        ).append(entry)
        actual[entry["id"]] = entry
        added.append(entry["id"])
        return entry["id"]

    for item in checklist:
        row, choice = item["row"], item["decision"]
        member = {
            **{
                k: row[k]
                for k in (
                    "date",
                    "serial",
                    "description",
                    "amount",
                    "direction",
                    "citation",
                )
            },
            "reference": row.get("reference"),
            "balance": row.get("balance"),
            "entry-id": None,
            "disposition": None,
            "review-candidates": [],
        }
        if item["rule"] == "pre_start":
            member["disposition"] = "pre-start"
            members.append(member)
            continue
        identity = matched_id(item)
        if item["rule"] == "overlap" and choice and choice["action"] == "pending":
            # Retain the unresolved source row in Review without booking a
            # second financial movement from an overlapping download.
            member.update(
                disposition="overlap-pending",
                **{"review-candidates": [c["entryId"] for c in item["candidates"]]},
            )
            if not member["review-candidates"]:
                raise ValueError("An overlapping row needs an existing member")
            members.append(member)
            continue
        if identity:
            if identity in used:
                raise ValueError("An entry was assigned more than once")
            entry = actual[identity]
            if (
                item["rule"] == "foreign_currency"
                and choice
                and choice["action"] == "conversion"
            ):
                from statement_rules import convert

                convert(entry, row, account)
            if card_amount(entry, account) != signed(row):
                raise ValueError("Matched account amount changed since review")
            if allow_confirmation:
                confirm_match(
                    entry,
                    item,
                    accounts,
                    currency,
                    confirmed,
                    pending,
                    prior_members=prior_members,
                    entry_date=entry["date"],
                )
            used.add(identity)
            matched.append(identity)
            member.update(
                disposition="already-in-ledger"
                if item["rule"] in ("already_in_ledger", "overlap")
                else "recorded",
                **{"entry-id": identity},
            )
            # Evidence may be added; financial postings, dates and descriptions
            # on an existing entry are never rewritten by balance-style Apply.
            if source not in entry["evidence"]:
                entry["evidence"].append(source)
        else:
            if (
                (not choice and not item.get("postings"))
                or choice
                and choice["action"] not in ("account", "pending")
            ):
                raise ValueError("New row has no approved account")
            total = -signed(row)
            line = posting(
                choice["account"] if choice else item["postings"][0]["account"],
                money_text(total),
                currency,
            )
            if row.get("foreignAmount"):
                original = Decimal(row["foreignAmount"]) * (1 if total >= 0 else -1)
                line.update(
                    amount=money_text(original),
                    commodity=row["foreignCurrency"],
                    cost=dict(amount=row["amount"], commodity=currency, per="total"),
                )
            entry = empty_entry(
                root,
                date=row["date"],
                status="pending"
                if choice and choice["action"] == "pending"
                else "confirmed",
                description=row["description"],
                evidence=[source],
                postings=[line, posting(account, money_text(signed(row)), currency)]
                if choice
                else deepcopy(item["postings"]),
            )
            if row.get("reference"):
                entry["references"] = {"reference": row["reference"], "order-id": []}
            cited_row = (row.get("citation") or {}).get("row")
            if cited_row or row.get("page"):
                entry["statement"] = {
                    "end": None,
                    "serial": None,
                    "page": None,
                    "source-page": None if cited_row else row["page"],
                    "source-row": cited_row or None,
                }
            if row.get("foreignAmount"):
                entry["original-amount"] = dict(
                    amount=row["foreignAmount"], commodity=row["foreignCurrency"]
                )
            identity = add(entry)
            member.update(disposition="recorded", **{"entry-id": identity})
            if choice and choice["action"] == "pending" and item.get("candidates"):
                uncertain.append((identity, item))
        members.append(member)
    declarations = documents[root / "data/accounts.json"]
    if (
        not metadata.get("statement") or session.get("learn_mapping")
    ) and statement.get("readerConfig"):
        config = statement["readerConfig"]
        metadata["statement"] = {
            "reader": config["reader"],
            "identifier": config.get("identifier"),
            "options": deepcopy(config.get("options")),
        }
    if any(
        p["account"] == "Expenses:Uncategorized"
        for e in actual.values()
        for p in e["postings"]
    ):
        declarations["accounts"].setdefault(
            "Expenses:Uncategorized", {"category": None}
        )
    for code in sorted(
        {p["commodity"] for e in actual.values() for p in e["postings"]}
    ):
        if code not in commodities(declarations):
            declarations["commodities"].append(commodity_directive(code))
    if uncertain:
        from review import link_pair

        for identity, item in uncertain:
            reason = item.get("duplicate_reason") or (
                "several-candidates"
                if len(item["candidates"]) > 1
                else "amount-date-gap"
                if item["candidates"][0]["dayDistance"] > 3
                else "dissimilar-name"
            )
            for candidate in item["candidates"]:
                link_pair(actual, identity, candidate["entryId"], reason)
    assertion = empty_entry(
        root,
        id=new_id(used_ids),
        date=end,
        status="confirmed",
        description="Statement closing balance",
        evidence=[source],
        postings=[
            posting(
                account,
                "0.00",
                currency,
                assertion=dict(amount=statement["closingBalance"], commodity=currency),
            )
        ],
    )
    # Billed debt is a membership total, not the account balance on that date:
    # unbilled purchases may already exist, or arrive on the next statement.
    if not card_debt(statement):
        documents.setdefault(root / "data/expenses" / f"{end[:4]}.json", []).append(
            assertion
        )
    summary = dict(
        id=new_id(used_ids),
        kind="bank",
        account=account,
        start=statement["periodStart"],
        end=end,
        source=source,
        reader=statement["reader"],
        rows=len(members),
        members=members,
        **{
            "source-balance-style": None,
            "opening-balance": statement["openingBalance"],
            "closing-balance": statement["closingBalance"],
            "debits": statement["debits"],
            "credits": statement["credits"],
            "assertion-id": assertion["id"],
        },
    )
    if card_debt(statement):
        summary["assertion-id"] = None
        summary["source-balance-style"] = "debt"
    documents[root / "data/card-statements.json"].append(summary)
    documents[root / "data/card-statements.json"].sort(key=lambda s: s["end"])
    for path, rows in documents.items():
        if path.parent.name == "expenses":
            rows.sort(key=lambda e: e["date"])
    validate(documents, root)
    record["entry_ids"] = (
        matched
        + added
        + ([] if card_debt(statement) else [assertion["id"]])
        + ([opening["id"]] if opening else [])
    )
    from rules_service import statement_effects

    audit_lines = records(root)
    audits = []
    changes = statement_effects(
        root,
        added,
        session,
        documents=documents,
        lines=audit_lines,
        use_core=False,
        prepared_audit=audits,
    )
    if changes:
        record["rule_changes"] = changes
    audits.append(record)
    result = dict(
        entry_ids=record["entry_ids"],
        changed=len(matched),
        added=len(added),
        converted=sum(
            i["rule"] == "foreign_currency"
            and (i["decision"] or {}).get("action") == "conversion"
            for i in checklist
        ),
        source=source,
        end=end,
        audit_id=record["id"],
        skipped=sum(
            m["disposition"] in ("already-in-ledger", "pre-start", "overlap-pending")
            for m in members
        ),
    )
    confirmed_ids = confirmation_summary(record, result, confirmed, pending)
    message = f"Reconcile {label} statement ending {end}\n\nMatched {len(matched)} entries; added {len(added)}; skipped {result['skipped']}.\nConfirmed: {confirmed_ids}\nSource: {source}\n{t.marker}\nAdded-by: dashboard statements ({statement['reader']})"
    documents[reconciliation] = {**statement, "source": source}
    return t.publish_statement(
        lock_fd,
        documents,
        audits,
        audit_lines,
        result,
        message,
        upload=upload,
        target=target,
    )
