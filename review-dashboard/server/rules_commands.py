"""Project locked recurring inputs onto the checked writer."""

import os
import secrets

from add_edit_commands import copy_facts, evidence_for, plan_save, relative_documents
from store import entries, new_id, validate
from write_format2 import WriteRefusal, log


def core_enabled():
    if os.environ.get("EXPENSES_CORE") == "0":
        return False
    try:
        from agentexpense_core import rule_effect
    except ImportError:
        return False
    return callable(rule_effect)


def ledger_facts(root, documents, actual, *forms, rules=None):
    # Python supplies lexical facts with exactly its Unicode case folding and
    # word boundaries. Rust determines matches, dates, and financial changes.
    from recurring import words

    accounts = documents[root / "data/accounts.json"]["accounts"]
    if rules is None:
        rules = documents[root / "data/forecast.json"]
    vocabulary = {}
    for item in (*actual, *rules, *forms):
        if not isinstance(item, dict):
            continue
        description = item.get("description")
        if isinstance(description, str) and description not in vocabulary:
            vocabulary[description] = sorted(words(description))
        for posting in (
            item.get("postings", []) if isinstance(item.get("postings"), list) else ()
        ):
            account = posting.get("account") if isinstance(posting, dict) else None
            if isinstance(account, str) and account.startswith("Expenses:"):
                tail = account.split(":", 1)[1]
                if tail not in vocabulary:
                    vocabulary[tail] = sorted(words(tail))
    payments = [
        {
            key: item[key]
            for key in ("id", "date", "description", "status", "rule", "postings")
        }
        for item in actual
    ]
    return dict(
        actual=payments,
        rules=rules,
        accounts=accounts,
        words=vocabulary,
        points=sorted(
            {
                meta["currency"]
                for meta in accounts.values()
                if meta.get("kind") == "points"
            }
        ),
        never_automatic=documents.get(root / "data/recurring-settings.json", {}).get(
            "never-automatic", []
        ),
    )


def effect(command, facts, *, fallback=True):
    from agentexpense_core import rule_effect

    try:
        outcome, refusal = rule_effect(command, facts, lambda: secrets.token_hex(8))
        if refusal and refusal["code"] == "missing_facts":
            raise RuntimeError(refusal["message"])
    except Exception as error:
        if not fallback:
            raise RuntimeError(
                "Rust could not plan the recurring payment for this statement"
            ) from error
        log.warning("Rust rule planning fell back to Python (%s)", type(error).__name__)
        return None
    if refusal:
        raise WriteRefusal(refusal)
    return outcome


def apply_effect(outcome, rules, entry):
    rules[:] = outcome["rules"]
    entry.update(outcome["result"]["entry"])
    return outcome["result"]["result"]


def addition(
    root,
    documents,
    actual,
    entry,
    draft,
    billing_period,
    update_rule,
    *,
    statement=False,
    batch=None,
):
    if not core_enabled():
        return None
    from recurring import SUBSCRIPTION_PERIODS, words
    from rules_service import digest

    text = draft["text"]
    tokens = words(text)
    if billing_period:
        cadence = ("month", 3) if billing_period == "quarter" else (billing_period, 1)
    else:
        cadence = next(
            (
                (unit, count)
                for unit, count, pattern in SUBSCRIPTION_PERIODS
                if pattern.search(text)
            ),
            ("month", 1),
        )
    rules = None
    if batch is not None:
        # Reuse the statement transaction's ordered indices to avoid revisiting
        # unrelated payments on every row.
        rules = batch.matching_rules(entry)
        accounts = documents[root / "data/accounts.json"]["accounts"]
        related = {
            row["id"]: row for rule in rules for row in batch.history(rule, accounts)
        }
        actual = sorted(related.values(), key=lambda row: batch.order[row["id"]])
    facts = ledger_facts(root, documents, actual, entry, rules=rules)
    usual = draft.get("usual_payment")
    rule = next(
        (rule for rule in facts["rules"] if usual and rule["id"] == usual["rule_id"]),
        None,
    )
    outcome = effect(
        {
            "addition": dict(
                entry=entry,
                today=draft["client_time"][:10],
                text=text,
                cadence=cadence,
                typed_words=sorted(tokens),
                billed_cadence=bool(billing_period),
                declined=draft.get("declined_rules", []),
                usual=usual,
                rule_hash_matches=bool(
                    rule and digest(rule) == draft["usual_rule_hash"]
                ),
                update_rule=update_rule,
                statement=statement,
                pending=[identity for identity in related if identity in batch.pending]
                if batch is not None
                else [],
            )
        },
        facts,
        fallback=not statement,
    )
    if outcome is None:
        return None
    if batch is None:
        return apply_effect(outcome, facts["rules"], entry)
    entry.update(outcome["result"]["entry"])
    if entry["rule"]:
        identity = entry["rule"]["id"]
        linked = next(rule for rule in outcome["rules"] if rule["id"] == identity)
        documents[root / "data/forecast.json"][batch.positions[identity]] = linked
        batch.linked(entry, linked)
    return outcome["result"]["result"]


def correction(root, documents, before, after, lines):
    if not core_enabled():
        return None
    from rules_service import ignored_entries

    facts = ledger_facts(root, documents, entries(documents), before)
    outcome = effect(
        {
            "correction": dict(
                before=before,
                after=after,
                bill_payments=[
                    r["entry_id"]
                    for r in lines
                    if r["kind"] == "rule"
                    and r["rule_action"] == "bill-paid"
                    and r.get("entry_id")
                ],
                ignored=sorted(ignored_entries(lines)),
            )
        },
        facts,
    )
    if outcome is not None:
        return apply_effect(outcome, facts["rules"], after)
    return None


def operate(
    tx,
    documents,
    actual,
    rule,
    body,
    action_day,
    client,
    review,
    lock_fd,
    *,
    clock,
    session,
    key,
):
    if not session.format3 and not core_enabled():
        return None
    from audit import event
    from draft_time import client_context, saved_local
    from rules_service import (
        AmountCheck,
        bulk_candidates,
        bulk_key,
        digest,
        from_entry,
        prepare_bill,
        publish_operation,
        today,
    )

    root, settings, store = tx.root, tx.settings, tx.drafts
    op_id, request_hash = tx.draft["id"], tx.draft["request_hash"]
    action, rule_id = body.get("action"), body.get("rule_id")
    stale = bool(body.get("version") and (not rule or digest(rule) != body["version"]))
    form = body.get("rule")
    if not stale and action == "made" and not form:
        form = (
            from_entry(
                settings,
                body["entry_id"],
                documents=documents if session.format3 else None,
            )["rule"]
            if body.get("entry_id")
            else None
        )
    facts = ledger_facts(root, documents, actual, form)
    used = (
        {
            row["id"]
            for value in documents.values()
            if isinstance(value, list)
            for row in value
        }
        if action == "made"
        else set()
    )
    allocated = (
        [new_id(used)]
        if not stale
        and action == "made"
        and isinstance(form, dict)
        and not form.get("id")
        else []
    )
    selected = body.get("selected")
    wanted = set(selected or ())
    selected_ids = None
    changed_preview = "The proposed rules changed. Preview them again."
    if selected and action == "catch-up":
        pairs = bulk_candidates(
            action,
            documents,
            root,
            actual,
            facts["rules"],
            facts["accounts"],
            action_day,
        )
        selected_ids = [old["id"] for old, new in pairs if bulk_key(old, new) in wanted]
        if len(selected_ids) != len(wanted):
            raise ValueError(changed_preview)
    suggestion = backfilled = None
    if not stale and (
        action == "backfill"
        or action == "removed"
        and not rule
        and "rule" in body
        and not rule_id
    ):
        evidence = None
        if action == "removed":
            origin = form.get("origin") if isinstance(form, dict) else None
            evidence = origin.get("entry-ids") if isinstance(origin, dict) else None
            if not isinstance(evidence, list):
                raise ValueError("Supply a current suggestion with its evidence")
            if not evidence or not any(entry["id"] == evidence[-1] for entry in actual):
                raise ValueError("The suggestion evidence changed; reload rules")
        detected = effect({"detect": today(clock)}, facts)
        if detected is None:
            if session.format3:
                raise ValueError("Could not plan the recurring rule change")
            return None
        if action == "backfill":
            backfilled = detected["result"]["rules"]
            if selected:
                existing = facts["rules"]
                chosen = [
                    r
                    for r in backfilled[len(existing) :]
                    if bulk_key(None, r) in wanted
                ]
                if len(chosen) != len(wanted):
                    raise ValueError(changed_preview)
                backfilled = existing + chosen
        else:
            suggestion = next(
                (
                    item
                    for item in detected["result"]["suggestions"]
                    if item["origin"]["entry-ids"] == evidence
                ),
                None,
            )
            if suggestion is None:
                raise ValueError("The suggestion changed; reload rules")

    bill_draft, copies, bill = None, [], None
    if not stale and action in ("bill-saved", "bill-removed"):
        value = body.get("bill")
        if (
            action == "bill-saved"
            and rule
            and rule["amount"] == "varies"
            and not rule["bill"]
        ):
            value, bill_draft, copies, _ = prepare_bill(
                settings,
                documents,
                rule,
                actual,
                body,
                facts=facts,
                pin_payment_uploads=tx.pin_payment_uploads,
                session=session if session.format3 else None,
            )
        if session.format3 and copies:
            copies = session.leases.enter_context(
                session.stage(op_id, copies, tx.file_upload, tx.check_inputs)
            )
        bill = dict(
            value=value,
            text=bill_draft["text"] if bill_draft else body.get("text", ""),
            files=[
                dict(original_name=file["original_name"], filed_path=source)
                for file, source in zip(bill_draft["files"], value["evidence"])
            ]
            if bill_draft
            else [
                dict(original_name=source, filed_path=source)
                for source in value["evidence"]
            ]
            if isinstance(value, dict)
            else [],
            copies=copy_facts(root, copies),
            amount_anyway=body.get("amount_anyway", False),
        )
        if action == "bill-saved" and not isinstance(value, dict):
            bill = None

    def context():
        record = event("rule")
        local = (
            bill_draft or {**(client or client_context()), "created_at": record["time"]}
            if action == "bill-saved"
            else None
        )
        return dict(
            time=record["time"],
            audit_id=record["id"],
            operation_id=op_id,
            actor="user",
            saved_local=saved_local(local) if local else None,
            new_ids={"rule": allocated},
        )

    def save_no_op(plan):
        if selected:
            raise ValueError(changed_preview)
        result = plan["receipt"]["result"]
        store.put(dict(id=op_id, request_hash=request_hash, committed_result=result))
        return result

    def checked_documents(plan):
        if selected:
            # Check the actual native plan too, including when an older wheel
            # ignores a selection field. Never commit unpreviewed changes.
            changes = plan["receipt"]["result"]["changes"]
            if {
                bulk_key(row["before"], row["after"]) for row in changes
            } != wanted or len(changes) != len(wanted):
                raise ValueError(changed_preview)
        updated = {root / path: value for path, value in plan["documents"].items()}
        if session.format3:
            tx.check_inputs()
            session.validate_documents(updated)
        else:
            validate(updated, root)
        if action == "edited":
            from store import commodities
            from strict_check import check_forecast

            accounts = updated[root / "data/accounts.json"]
            changed = next(
                item
                for item in updated[root / "data/forecast.json"]
                if item["id"] == rule_id
            )
            check_forecast([changed], set(accounts["accounts"]), commodities(accounts))
        return updated

    def publish(plan):
        if plan["message"] is None:
            return save_no_op(plan)
        updated = checked_documents(plan)
        copies, _ = evidence_for(root, plan)
        return publish_operation(
            tx,
            updated,
            plan["audit"][0],
            plan["receipt"]["result"],
            plan["message"],
            copies,
            lock_fd,
        )

    command = dict(
        operate=dict(
            action=action or "",
            rule_id=rule_id,
            selected_ids=selected_ids,
            request_hash=request_hash,
            day=action_day,
            stale=stale,
        )
    )

    def state():
        return dict(
            ledger=facts,
            form=form,
            suggestion=suggestion,
            backfilled=backfilled,
            used_ids=sorted(used),
            context_fields=client,
            review=review,
            bill=bill,
        )

    try:
        if session.format3:
            planned = session.plan(
                "rules",
                command,
                lambda: dict(
                    versions=session.versions("ledger"),
                    documents=relative_documents(root, documents),
                    rules=state(),
                ),
                context,
                key=key,
                checks=(checked_documents,),
                no_op=save_no_op if action in ("backfill", "catch-up") else None,
            )
        else:
            planned = plan_save(
                tx,
                command,
                context,
                state=state,
                documents=lambda: documents,
                family="rules",
            )
    except WriteRefusal as refusal:
        if refusal.code == "amount_check":
            raise AmountCheck(refusal.details) from None
        raise
    if session.format3:
        return planned()
    return planned(publish) if planned else None
