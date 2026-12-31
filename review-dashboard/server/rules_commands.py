"""Project locked recurring inputs onto the checked writer."""

import secrets

from add_edit_commands import copy_facts, relative_documents
from store import entries, new_id
from write_plan import NativePlanningError, WriteRefusal, log


def ledger_facts(root, documents, actual, dismissed, *forms):
    # Python supplies lexical facts with exactly its Unicode case folding and
    # word boundaries. Rust determines matches, dates, and financial changes.
    from recurring import PAYING_KINDS, words

    accounts = documents[root / "data/accounts.json"]["accounts"]
    rules = documents[root / "data/forecast.json"]
    vocabulary = {}
    # A paying account's own name in a description does not say who was paid.
    for name, meta in accounts.items():
        if meta.get("kind") in PAYING_KINDS:
            for text in (name, meta.get("label"), *(meta.get("aliases") or ())):
                if text:
                    vocabulary[text] = sorted(words(text))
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
        dismissed={rule: sorted(ids) for rule, ids in (dismissed or {}).items()},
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


def effect(command, facts):
    operation = next(iter(command))
    try:
        from agentexpense_core import rule_effect

        outcome, refusal = rule_effect(command, facts, lambda: secrets.token_hex(8))
    except Exception as error:
        log.error("Rust rule effect %s failed (%s)", operation, type(error).__name__)
        raise NativePlanningError from None
    if refusal:
        if refusal["code"] == "missing_facts":
            log.error("Rust rule effect %s failed (missing_facts)", operation)
            raise NativePlanningError
        raise WriteRefusal(refusal)
    return outcome


def apply_effect(outcome, rules, entry):
    rules[:] = outcome["rules"]
    entry.update(outcome["result"]["entry"])
    return outcome["result"]["result"]


def addition(
    root, documents, actual, entry, draft, billing_period, update_rule, lines=()
):
    from recurring import SUBSCRIPTION_PERIODS, words
    from rules_service import digest, not_counted, skipped_facts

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
    dismissed = not_counted(root, documents, actual, lines)
    facts = ledger_facts(root, documents, actual, dismissed, entry)
    facts["skipped"] = skipped_facts(lines, entries(documents))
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
                statement=False,
                pending=[],
            )
        },
        facts,
    )
    return apply_effect(outcome, facts["rules"], entry)


def removal(root, documents, lines, entry, link):
    """The schedule of one of a payment's rules once the payment is deleted, and whether
    other payments already cover or passed its due date. None when the rule is gone."""
    from rules_service import (
        chosen_links,
        ignored_entries,
        not_counted,
        released_due,
        released_schedule,
        skipped_facts,
        with_second_links,
    )

    rules = documents[root / "data/forecast.json"]
    rule = next((r for r in rules if r["id"] == link["id"]), None)
    if not rule:
        return None
    actual = entries(documents)
    due = schedule = None
    if link == entry["rule"]:
        links = chosen_links(lines)
        due = released_due(entry, rule, links)
        if links.get(entry["id"], (None,))[0] != link:
            others = [e for e in actual if e["id"] != entry["id"]]
            schedule = released_schedule(entry, rule, lines, others)
    dismissed = not_counted(root, documents, actual, lines)
    facts = ledger_facts(root, documents, with_second_links(actual, lines), dismissed)
    facts["skipped"] = skipped_facts(lines, actual)
    outcome = effect(
        {
            "release": dict(
                entry_id=entry["id"],
                link=link,
                ignored=sorted(ignored_entries(lines)),
                due=due,
                released_schedule=schedule,
            )
        },
        facts,
    )
    return outcome["result"]


def correction(root, documents, before, after, lines, chosen, due, schedule):
    from recurring import words
    from rules_service import (
        ignored_entries,
        not_counted,
        skipped_facts,
        with_second_links,
    )

    actual = entries(documents)
    dismissed = not_counted(root, documents, actual, lines)
    # The core asks only about the rule's own payments, and those without a link that share
    # a word with its description. The others would cost a change set the whole ledger each time.
    identity = before["rule"]["id"]
    rules = documents[root / "data/forecast.json"]
    named = words(next(r for r in rules if r["id"] == identity)["description"])
    counted = with_second_links(actual, lines)
    # Both listings of a combined payment: the core reads its amount only for the first.
    own = {e["id"] for e in counted if e["rule"] and e["rule"]["id"] == identity}
    counted = [
        e
        for e in counted
        if e["id"] in own or not e["rule"] and named & words(e["description"])
    ]
    facts = ledger_facts(root, documents, counted, dismissed, before, after)
    facts["skipped"] = skipped_facts(lines, [before, *actual])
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
                chosen=sorted(chosen),
                due=due,
                released_schedule=schedule,
            )
        },
        facts,
    )
    return apply_effect(outcome, facts["rules"], after)


def check_sources(root, rule, form):
    """A source is a filed file or a short text; new files must already be in the ledger."""
    from replacements import safe_evidence

    sources = form.get("evidence") if isinstance(form, dict) else None
    if not sources:
        return
    if not isinstance(sources, list) or not all(
        isinstance(source, str) and source.strip() for source in sources
    ):
        raise ValueError("Describe each source, or remove it.")
    if len(set(sources)) != len(sources):
        raise ValueError("This source is listed twice. Remove one.")
    for source in set(sources) - set(rule["evidence"] if rule else ()):
        if source.startswith("Bills/"):
            safe_evidence(root, source)


def operate(
    tx,
    documents,
    actual,
    rule,
    body,
    action_day,
    client,
    review,
    lines,
    *,
    clock,
    session,
    key,
):
    from audit import event
    from draft_time import client_context, saved_local
    from rules_service import (
        AmountCheck,
        catch_up_candidates,
        bulk_key,
        digest,
        from_entry,
        not_counted,
        prepare_bill,
        skipped_dates,
        skipped_facts,
        today,
    )
    from recurring import advance

    root, settings, store = tx.root, tx.settings, tx.drafts
    check_sources(root, rule, body.get("rule"))
    op_id, request_hash = tx.draft["id"], tx.draft["request_hash"]
    action, rule_id = body.get("action"), body.get("rule_id")
    stale = bool(body.get("version") and (not rule or digest(rule) != body["version"]))
    form = body.get("rule")
    if not stale and action == "made" and not form:
        form = (
            from_entry(
                settings,
                body["entry_id"],
                documents=documents,
            )["rule"]
            if body.get("entry_id")
            else None
        )
    dismissed = not_counted(root, documents, actual, lines)
    facts = ledger_facts(root, documents, actual, dismissed, form)
    facts["skipped"] = skipped_facts(lines, entries(documents))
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
        pairs = catch_up_candidates(
            actual, facts["rules"], facts["accounts"], dismissed, facts["skipped"]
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
        detected = effect({"detect": today(root, clock)}, facts)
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
                session=session,
            )
        if copies:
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

    skip = None
    if not stale and rule and action == "skipped":
        moved = advance(rule, rule["date"])
        skip = {
            side: {k: value[k] for k in ("date", "schedule")}
            for side, value in (("from", rule), ("to", moved))
        }
    elif action == "unskipped":
        skips = skipped_dates(lines, entries(documents)).get(rule_id, ())
        skip = next(reversed(skips), None)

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
        tx.check_inputs()
        session.validate_documents(updated)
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

    command = dict(
        action=action or "",
        rule_id=rule_id,
        selected_ids=selected_ids,
        request_hash=request_hash,
        day=action_day,
        stale=stale,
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
            skip=skip,
        )

    try:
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
    except WriteRefusal as refusal:
        if refusal.code == "amount_check":
            raise AmountCheck(refusal.details) from None
        raise
    return planned()
