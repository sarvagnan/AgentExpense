"""Recurring-rule services and checked saves under the ledger lock."""

from copy import deepcopy
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from proposal_consent import proposal_hash as digest
import json
import re

from transactions import BalanceRefusal, Transaction
from currency_settings import SettingsRecords
from dashboard_data import home_time
from ledger_manifest import current_manifest
from store import load, load_readonly, ledger_models, entries, validate, new_id
from read_cache import TYPING_PATHS, typing_stamp
from recurring import (
    active,
    advance,
    amounts,
    detect,
    identity,
    main_postings,
    read_only_pass,
    match_text,
    paying,
    payee_match,
    payment_history,
    period_for,
    same_payment,
    stale_rules,
    simple_payment,
    recompute_estimate,
    varying_details,
    amount_doubt,
    new_rule,
    rule_postings,
)
from audit import older_bill, records
from ledger_writer import LedgerWriter
from store_models import balance


class AmountCheck(ValueError):
    def __init__(self, check):
        super().__init__(
            "This amount is outside the recent payment range; explicitly add it anyway"
        )
        self.check = check


def today(root, clock=None):
    """The date where the ledger is at home (docs/STORE.md, `timeZone`)."""
    at = clock() if clock else None
    return home_time(current_manifest(root), at).date().isoformat()


def policy(settings):
    import bookkeeping_policy

    bookkeeping_policy.read(settings)


def ignored_entries(lines):
    undone = {
        r.get("undoes")
        for r in lines
        if r["kind"] == "rule" and r["rule_action"] == "undone"
    }
    originals = {
        r["entry_id"] for r in lines if r["id"] in undone and r.get("entry_id")
    }
    return originals | {
        r["reversal_id"] for r in lines if r["kind"] == "rule" and r.get("reversal_id")
    }


def not_counted(root, documents, actual, lines):
    """Payments the owner turned down, by rule (`dismissed_payments`)."""
    from payment_matches import dismissed_payments

    accounts = documents[root / "data/accounts.json"]["accounts"]
    return dismissed_payments(actual, accounts, lines)


def rule_changes(before, after):
    old, new = {r["id"]: r for r in before}, {r["id"]: r for r in after}
    return [
        dict(id=i, before=deepcopy(old.get(i)), after=deepcopy(new.get(i)))
        for i in sorted(old.keys() | new.keys())
        if old.get(i) != new.get(i)
    ]


def decimal_text(value):
    """An amount the server writes, with the decimal point the store requires."""
    return value if "." in value else value + ".00"


def complete_posting(value):
    """A posting from a rule form, written in full (format 2)."""
    if not isinstance(value, dict):
        return value
    return {
        "account": value.get("account"),
        "amount": value.get("amount"),
        "commodity": value.get("commodity"),
        "cost": value.get("cost"),
        "assert": value.get("assert"),
        "notes": value.get("notes") or [],
    }


class PaymentHistory:
    def __init__(self, actual, accounts, dismissed):
        self.dismissed = dismissed
        self.order = {entry["id"]: index for index, entry in enumerate(actual)}
        self.by_payment, self.by_destination, self.by_rule = {}, {}, {}
        for entry in actual:
            signature = identity(entry, accounts)
            if signature:
                self.by_payment.setdefault(signature, []).append(entry)
                self.by_destination.setdefault(signature[0], []).append(entry)
            if entry["rule"]:
                self.by_rule.setdefault(entry["rule"]["id"], {})[entry["id"]] = entry

    def history(self, rule, accounts):
        signature = identity(rule, accounts)
        if signature:
            compatible = self.by_payment.get(signature, [])
        else:
            destinations = tuple(
                sorted({p["account"] for p in main_postings(rule, accounts)})
            )
            compatible = self.by_destination.get(destinations, [])
        not_this = self.dismissed.get(rule["id"], ())
        result = {e["id"]: e for e in compatible if e["id"] not in not_this}
        result.update(self.by_rule.get(rule["id"], {}))
        return sorted(result.values(), key=lambda entry: self.order[entry["id"]])

    def has_occurrence(self, rule, accounts, period):
        return any(
            e["rule"] == dict(id=rule["id"], occurrence=period)
            or not e["rule"]
            and period_for(rule, e["date"]) == period
            for e in self.history(rule, accounts)
        )


RULE_CHOICES = ("This payment only", "Update the rule too")


def linked_rule(entry, rules, accounts, declined):
    matches = [
        r
        for r in rules
        if r["id"] not in declined
        and active(r)
        and same_payment(entry, r, accounts)
        and (
            r.get("amount") != "varies"
            or simple_payment(entry, accounts)
            and payee_match(entry, r, accounts)
            and main_postings(entry, accounts)[0]["commodity"]
            == main_postings(r, accounts)[0]["commodity"]
        )
    ]
    return matches[0] if len(matches) == 1 else None


def payment_changes(rule, entry, accounts, period):
    old, paid = amounts(rule, accounts), amounts(entry, accounts)
    price = (old, paid) if rule["amount"] != "varies" and old != paid else None
    day = entry["date"]
    offset = (date.fromisoformat(day) - date.fromisoformat(period)).days
    late = offset > 3 and (not rule["bill"] or rule["bill"]["occurrence"] == period)
    early = (
        offset < -3
        and price is not None
        and period == rule["date"]
        and not rule["bill"]
        and rule["schedule"]["every"] in ("month", "year")
    )
    return price, day[-2:] != period[-2:] and (late or early)


def payment_choice(root, draft, prepared):
    """Return the current choice or put the checked proposal back in Queue for an answer."""
    accounts = prepared["declarations"]["accounts"]
    entry = prepared["entry"]
    rule = linked_rule(
        entry,
        prepared["documents"][root / "data/forecast.json"],
        accounts,
        draft.get("declined_rules", ()),
    )
    if not rule:
        return False
    period = period_for(rule, entry["date"])
    changes = []
    price, moved = payment_changes(rule, entry, accounts, period)
    if price:
        label = lambda totals: " + ".join(
            f"{value} {code}" for code, value in sorted(totals.items())
        )
        changes.append(f"Amount from {label(price[0])} to {label(price[1])}")
    if moved:
        changes.append(f"Date from {period} to {entry['date']}")
    if not changes:
        return False
    # A question asked before early dates were offered never moves the day unasked.
    early = ["early"] if moved and entry["date"] < period else []
    key = digest([rule, prepared["proposal_hash"], period, *early])
    current = draft.get("rule_question")
    if current and current["id"] == key:
        answer = draft["questions"][current["index"]]["answer"]
        if answer is not None:
            return answer == RULE_CHOICES[1]
        draft.update(state="question", waiting=None)
        return None
    from agent import now

    draft.update(
        state="question",
        waiting=None,
        rule_question=dict(id=key, index=len(draft["questions"])),
    )
    draft["questions"].append(
        dict(
            question="Update the rule from this payment? " + ". ".join(changes) + ".",
            answer=None,
            asked_at=now(),
        )
    )
    return None


def addition_effects(
    root, entry_id, draft, *, documents, lines, billing_period=None, update_rule=False
):
    from rules_commands import addition

    ignored = ignored_entries(lines)
    actual = [entry for entry in entries(documents) if entry["id"] not in ignored]
    entry = next((entry for entry in actual if entry["id"] == entry_id), None)
    if entry is None:
        raise ValueError(
            "This payment is missing or was undone and cannot be linked to a recurring rule"
        )
    return addition(
        root, documents, actual, entry, draft, billing_period, update_rule, lines
    )


def wire_posting(posting, rounded=None):
    cost = posting["cost"]
    if cost:
        value = abs(
            Decimal(cost["amount"])
            * (Decimal(posting["amount"]) if cost["per"] == "unit" else 1)
        )
        if rounded is not None:
            value = rounded(value, cost["commodity"])
        cost = dict(amount=format(value, "f"), commodity=cost["commodity"])
    return dict(
        account=posting["account"],
        amount=posting["amount"],
        commodity=posting["commodity"],
        cost=cost,
    )


def wire_proposal(rule, day, filenames, root, body, *, accounts):
    """Full balanced rule postings -> the existing agent-neutral checked wire shape."""
    postings = deepcopy(rule["postings"])
    payer = paying(rule, accounts)
    payer_index = next((i for i, p in enumerate(rule["postings"]) if p is payer), None)
    if "account" in body or not payer:
        selected = body.get("account")
        if accounts.get(selected, {}).get("kind") not in (
            "bank",
            "card",
            "cash",
            "wallet",
        ):
            raise ValueError("Choose a paying account")
        placeholder = payer or next(
            (p for p in postings if Decimal(p["amount"]) < 0), None
        )
        if not placeholder:
            raise ValueError("Edit this rule to include a balanced payment placeholder")
        payer_index = next(i for i, p in enumerate(postings) if p == placeholder)
        if accounts[selected]["currency"] != postings[payer_index]["commodity"]:
            raise ValueError(
                "Choose an account in the planned payment currency, or edit the rule conversion"
            )
        postings[payer_index]["account"] = selected
    rounded = None
    if body.get("amount") is not None:
        value = body["amount"]
        if (
            not isinstance(value, str)
            or not re.fullmatch(r"(0|[1-9]\d*)(\.\d+)?", value)
            or Decimal(value) <= 0
        ):
            raise ValueError("Enter a positive decimal amount")
        value = decimal_text(value)
        totals = amounts(rule, accounts)
        original = sum(totals.values(), Decimal(0))
        currencies = set(totals)
        if not original or len(currencies) != 1:
            raise ValueError("Edit the postings for this complex rule")
        if rule.get("amount") == "varies":
            if not simple_payment(rule, accounts):
                raise ValueError(
                    "Only simple two-posting payments in one currency can vary"
                )
            for p in postings:
                p["amount"] = ("-" if Decimal(p["amount"]) < 0 else "") + value
        else:
            fixed_amount = Decimal(value)
            payment = postings[payer_index]
            in_payer_currency = (
                not payment["cost"] and payment["commodity"] in currencies
            )
            if in_payer_currency:
                original = -Decimal(payment["amount"])
            minor = json.loads(
                (
                    __import__("settings").APPLICATION
                    / "schema/currency-minor-units.json"
                ).read_text()
            )

            def rounded(amount, code):
                return amount.quantize(
                    Decimal(1).scaleb(-minor.get(code, 2)), rounding=ROUND_HALF_UP
                )

            for i, p in enumerate(postings):
                quantity = Decimal(p["amount"]) * fixed_amount / original
                if i == payer_index and in_payer_currency:
                    if fixed_amount != rounded(fixed_amount, p["commodity"]):
                        raise ValueError(
                            f"{p['commodity']} amounts have at most "
                            f"{minor.get(p['commodity'], 2)} decimal places"
                        )
                    quantity = -fixed_amount
                p["amount"] = decimal_text(
                    format(rounded(quantity, p["commodity"]), "f")
                )
                if p.get("cost") and p["cost"]["per"] == "total":
                    cost = p["cost"]
                    cost["amount"] = format(
                        rounded(
                            Decimal(cost["amount"]) * fixed_amount / original,
                            cost["commodity"],
                        ),
                        "f",
                    )
    estimated = any(
        p["cost"] and p["commodity"] != p["cost"]["commodity"] for p in postings
    )
    # A rule describes the plan. Only facts about this occurrence go on the entry.
    notes = []
    if estimated:
        notes.append(
            "Currency estimate: planned conversion; statement reconciliation will correct it."
        )
    wire = [wire_posting(p, rounded) for p in postings]
    if rounded is not None:
        # Use the largest original share in each settlement currency, with ties
        # going to the earliest posting. Preserve signs even on tiny payments.
        weights = [
            next(iter(balance([p]).items()), (p["commodity"], Decimal(0)))
            for p in rule["postings"]
        ]

        def unbalanced():
            return balance(
                [
                    {**p, "cost": {**p["cost"], "per": "total"}} if p["cost"] else p
                    for p in wire
                ]
            )

        for code, remainder in unbalanced().items():
            shares = sorted(
                (
                    i
                    for i, (currency, _) in enumerate(weights)
                    if currency == code and i != payer_index
                ),
                key=lambda i: abs(weights[i][1]),
                reverse=True,
            )
            for i in shares:
                p = wire[i]
                leg = p["cost"] or p
                amount = Decimal(leg["amount"])
                sign = -1 if weights[i][1] < 0 else 1
                current = (abs(amount) * sign) if p["cost"] else amount
                adjusted = current - remainder
                if adjusted * sign < 0:
                    adjusted = Decimal(0)
                if p["cost"] and (Decimal(p["amount"]) == 0 or adjusted == 0):
                    continue
                leg["amount"] = decimal_text(
                    format(abs(adjusted) if p["cost"] else adjusted, "f")
                )
                remainder -= current - adjusted
                if not remainder:
                    break
        if unbalanced() or any(
            Decimal(planned["amount"])
            and not (Decimal(p["amount"]) and Decimal((p["cost"] or p)["amount"]))
            for p, planned in zip(wire, rule["postings"], strict=True)
        ):
            raise ValueError(
                "This amount is too small to split as this rule does. "
                "Add the payment with its own amounts."
            )
    from answers import answer_extensions

    entry = {
        "date": day,
        "status": "confirmed",
        "description": rule["description"],
        "references": None,
        "classification": None,
        "original-amount": None,
    }
    extensions = answer_extensions(root)
    if extensions is not None:
        entry["extensions"] = extensions
    entry.update(notes=notes, postings=wire)
    return {
        "status": "ready",
        "question": None,
        "entry": entry,
        "new-accounts": [],
        "doubts": [],
        "attachment-names": filenames,
        "explanation": None,
    }, estimated


def check_card(root, rule, body):
    version = digest(rule)
    if body.get("version") not in (None, version) or (
        "stamp" in body and body["stamp"] != typing_stamp(root)
    ):
        raise ValueError("This rule changed. Check the suggestion again.")
    return version


def queue_usual(settings, drafts, draft, body, *, attachments=None):
    from agent import now

    if draft.get("correction"):
        raise ValueError("A correction form cannot add another usual payment")
    if draft.get("bill_request"):
        raise ValueError("This item is saving a bill")
    allowed = {
        "rule_id",
        "version",
        "stamp",
        "date",
        "amount",
        "update_rule",
        "account",
        "remember_account",
        "another_anyway",
        "amount_anyway",
        "client_time",
        "client_zone",
        "file_kinds",
    }
    if not isinstance(body, dict) or set(body) - allowed:
        raise ValueError("Unknown usual payment field")
    for key in ("update_rule", "remember_account", "another_anyway", "amount_anyway"):
        if key in body and type(body[key]) is not bool:
            raise ValueError(key + " must be boolean")
    request_hash = digest(body)
    if draft.get("refusal"):
        raise ValueError(
            "Change the account or date before resubmitting this refused payment"
        )
    if draft.get("usual_payment"):
        drafts.check_payment_files(draft)
        if draft["usual_payment"]["request_hash"] != request_hash:
            raise ValueError("This draft already has a different usual payment")
        if draft["state"] == "failed" and draft.get("proposal"):
            draft.update(state="queued", save_attempt=now(), error=None, waiting=None)
            drafts.put(draft)
        return draft
    if draft["state"] not in ("editing", "queued", "failed", "question") or draft.get(
        "claim"
    ):
        raise ValueError("This draft cannot add a usual payment now")
    policy(settings)
    tx = Transaction(settings, drafts, draft)
    stamp = tx.preview_stamp()
    root = settings.ledger
    from read_cache import committed_inputs

    _, documents, lines, *_ = committed_inputs(root, audit=True)
    rules = documents[settings.ledger / "data/forecast.json"]
    rule = next((r for r in rules if r["id"] == body.get("rule_id")), None)
    if not rule or not active(rule) or rule["id"] in draft.get("declined_rules", []):
        raise ValueError("Choose an active rule that has not been declined")
    version = check_card(settings.ledger, rule, body)
    from draft_time import client_context

    context = (
        client_context(body.get("client_time"), body.get("client_zone"))
        if "client_time" in body or "client_zone" in body
        else None
    )
    day = (
        body.get("date")
        or (draft.get("pieces") or {}).get("fields", {}).get("date", {}).get("value")
        or (context or draft)["client_time"][:10]
    )
    if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day:
        raise ValueError("Choose a calendar payment date")
    effective = deepcopy(body)
    check = None
    lines = records(root) if lines is None else lines
    ignored = ignored_entries(lines)
    actual = [e for e in entries(documents) if e["id"] not in ignored]
    accounts = documents[settings.ledger / "data/accounts.json"]["accounts"]
    with read_only_pass():
        dismissed = not_counted(root, documents, actual, lines)
        payments = PaymentHistory(actual, accounts, dismissed)
    if rule["amount"] == "varies":
        if rule["bill"]:
            effective["amount"] = rule["bill"]["amount"]
        elif not body.get("amount"):
            raise ValueError("Needs an amount")
        amount = effective["amount"]
        if not isinstance(amount, str) or not re.fullmatch(
            r"-?(0|[1-9][0-9]*)(\.[0-9]+)?", amount
        ):
            raise ValueError("Enter a positive decimal amount")
        check = checked_amount(
            settings.ledger,
            documents,
            rule,
            amount,
            payments.history(rule, accounts),
            dismissed=dismissed,
        )
        if check and not body.get("amount_anyway"):
            raise AmountCheck(check)
    from transactions import safe_name

    proposal, estimated = wire_proposal(
        rule,
        day,
        [safe_name(f["original_name"].rsplit(".", 1)[0]) for f in draft["files"]],
        settings.ledger,
        effective,
        accounts=accounts,
    )
    if check:
        proposal["doubts"].append(amount_doubt(check))
    try:
        tx.prepared_add(proposal, person=False, documents=documents, stamp=stamp)
    except BalanceRefusal as exc:
        if draft.get("saved_at") is None:
            drafts.save_time(draft, body.get("client_time"), body.get("client_zone"))
        draft.update(
            state="failed",
            refusal=exc.refusal,
            error=str(exc),
            last_proposal=proposal,
            proposal=None,
        )
        draft["check_errors"].append(str(exc))
        from outcomes import queue_outcome

        queue_outcome(draft, "failed")
        drafts.put(draft)
        raise
    period = rule["bill"]["occurrence"] if rule["bill"] else period_for(rule, day)
    if not body.get("another_anyway") and payments.has_occurrence(
        rule, accounts, period
    ):
        raise ValueError("This period already has a payment; choose Add another anyway")
    if draft.get("saved_at") is None:
        drafts.save_time(draft, body.get("client_time"), body.get("client_zone"))
    attempt = now()
    draft.update(
        usual_payment=dict(
            rule_id=rule["id"],
            occurrence=period,
            request_hash=request_hash,
            estimated=estimated,
            update_rule=body.get("update_rule", False),
            another_anyway=body.get("another_anyway", False),
            remember_account=body.get("remember_account", False),
        ),
        payment_attachments=drafts.payment_files(draft)
        if attachments is None
        else attachments,
        usual_rule_hash=version,
        state="queued",
        save_attempt=attempt,
        queued_at=draft.get("queued_at") or attempt,
        proposal=proposal,
        error=None,
        waiting=None,
    )
    drafts.put(draft)
    return draft


def queue_bill(settings, drafts, draft, body, *, attachments=None):
    """Freeze an unpaid bill in the existing durable FIFO, without an agent."""
    from agent import now

    allowed = {
        "rule_id",
        "version",
        "stamp",
        "amount",
        "date",
        "pay_by",
        "amount_anyway",
        "client_time",
        "client_zone",
        "file_kinds",
    }
    if not isinstance(body, dict) or set(body) - allowed:
        raise ValueError("Unknown bill field")
    prior = draft.get("bill_request")
    if prior:
        drafts.check_payment_files(draft)
        if prior["body"] != body:
            raise ValueError("This bill item already has a different request")
        if draft["state"] == "failed":
            draft.update(state="queued", save_attempt=now(), error=None, waiting=None)
            drafts.put(draft)
        return draft
    if draft["state"] != "editing" or draft.get("claim") or draft.get("correction"):
        raise ValueError("This item cannot save a bill now")
    if "amount_anyway" in body and type(body["amount_anyway"]) is not bool:
        raise ValueError("amount_anyway must be boolean")
    from draft_time import client_context

    context = client_context(body.get("client_time"), body.get("client_zone"))
    policy(settings)
    root = settings.ledger
    documents, lines = snapshot_inputs(settings)
    rule = next(
        (
            r
            for r in documents[root / "data/forecast.json"]
            if r["id"] == body.get("rule_id")
        ),
        None,
    )
    if not rule or not active(rule) or rule["amount"] != "varies" or rule["bill"]:
        raise ValueError("Choose an active varying rule without a saved bill")
    version = check_card(root, rule, body)
    value = body.get("amount")
    value = (
        decimal_text(value)
        if isinstance(value, str) and re.fullmatch(r"(0|[1-9]\d*)(\.\d+)?", value)
        else value
    )
    bill = {
        "amount": value,
        "received": body.get("date") or context["client_time"][:10],
        "pay-by": body.get("pay_by") or None,
        "occurrence": rule["date"],
        "evidence": [],
    }
    rule["bill"] = bill
    validate(
        documents,
        root,
        manifest=documents[root / "ledger.json"],
        models=ledger_models(root),
    )
    lines = records(root) if lines is None else lines
    ignored = ignored_entries(lines)
    actual = [e for e in entries(documents) if e["id"] not in ignored]
    check = checked_amount(
        root,
        documents,
        rule,
        bill["amount"],
        actual,
        dismissed=not_counted(root, documents, actual, lines),
    )
    if check and not body.get("amount_anyway"):
        raise AmountCheck(check)
    if draft.get("saved_at") is None:
        drafts.save_time(draft, body.get("client_time"), body.get("client_zone"))
    operation = dict(
        action="bill-saved",
        rule_id=rule["id"],
        version=version,
        draft_id=draft["id"],
        bill=bill,
        **context,
        **({"amount_anyway": body["amount_anyway"]} if "amount_anyway" in body else {}),
    )
    attempt = now()
    draft.update(
        bill_request=dict(body=deepcopy(body), operation=operation),
        payment_attachments=drafts.payment_files(draft)
        if attachments is None
        else attachments,
        state="queued",
        save_attempt=attempt,
        queued_at=draft.get("queued_at") or attempt,
        error=None,
        waiting=None,
    )
    drafts.put(draft)
    return draft


class RuleRecords(SettingsRecords):
    def __init__(self, root):
        super().__init__(root)
        self.root = root / "drafts/rules"
        if self.root.is_symlink():
            raise ValueError("Rule records must stay inside drafts")
        self.root.mkdir(parents=True, exist_ok=True)


def review_proposals(lines):
    proposals, review_states, seen = {}, {}, set()
    for line in lines:
        if line["kind"] == "rule-review":
            identity, verdict = line["rule_id"], line["rule_verdict"]
            sources = {(identity, source) for source in line.get("rule_sources", [])}
            if proposals.get(identity, {}).get(
                "rule_verdict"
            ) != "propose-removal" and (
                verdict == "confirm" or not sources or sources - seen
            ):
                proposals[identity], review_states[identity] = line, verdict
            if verdict == "propose-removal":
                seen.update(sources)
        elif line["kind"] == "rule" and line["rule_action"] in ("removed", "kept"):
            for identity in {
                line.get("rule_id"),
                *[c["id"] for c in line["rule_changes"]],
            } - {None}:
                if line.get("review_proposal_id") and line[
                    "review_proposal_id"
                ] != proposals.get(identity, {}).get("id"):
                    continue
                proposals.pop(identity, None)
                review_states[identity] = (
                    "owner-kept" if line["rule_action"] == "kept" else "owner-removed"
                )
    return proposals, review_states


def snapshot_inputs(settings):
    root = settings.ledger
    from read_cache import committed_inputs

    _, documents, lines, *_ = committed_inputs(root, audit=True)
    return documents, lines


def snapshot(settings, clock=None, *, inputs=None):
    documents, lines = snapshot_inputs(settings) if inputs is None else inputs
    with read_only_pass():
        return _snapshot(
            settings.ledger, today(settings.ledger, clock), documents, lines
        )


def combined_payments(lines):
    """The entry has one primary link. The same checked change records its second rule."""
    pairs = {}
    for row in lines:
        if row["kind"] == "retention":
            # Restore can leave out the second link: another payment covers that date.
            result = row.get("result") or {}
            for left in result.get("covered_dates", ()):
                pair = pairs.get(result["entry_id"])
                if pair and pair[1] == {k: left[k] for k in ("id", "occurrence")}:
                    del pairs[result["entry_id"]]
        if row["kind"] != "change":
            continue
        for edit in row.get("entries", []):
            field = edit.get("changed_fields", {}).get("rule")
            if not field:
                continue
            pairs.pop(edit["id"], None)
            if row.get("note") != "Combined recurring payment" or not field.get(
                "after"
            ):
                continue
            link = field["after"]
            for rule in row.get("rules", []):
                due = rule.get("changed_fields", {}).get("date", {}).get("before")
                if due == link["occurrence"] and rule["id"] != link["id"]:
                    pairs[edit["id"]] = (link, dict(id=rule["id"], occurrence=due))
    return pairs


def with_second_links(actual, lines):
    """The payments, with a combined one listed again for its second rule."""
    pairs = combined_payments(lines)
    return [
        *actual,
        *(
            dict(e, rule=pairs[e["id"]][1])
            for e in actual
            if e["rule"] and pairs.get(e["id"], (None,))[0] == e["rule"]
        ),
    ]


def saved_links_and_dates(row):
    """The rule links one audit line's payments had or got, and the due dates it gave
    rules, except where it only took a payment away."""
    links, dates = [], []
    if row["kind"] == "retention":
        details = row.get("details")
        if isinstance(details, dict) and details.get("entry"):
            links = [details["entry"].get("rule")]
    elif row["kind"] == "change":
        for edit in row.get("entries", []):
            field = edit.get("changed_fields", {}).get("rule") or {}
            links += [field.get("before"), field.get("after")]
            links.append((edit.get("entry") or {}).get("rule"))
        for edit in row.get("rules", []):
            moved = edit.get("changed_fields", {}).get("date")
            if moved:
                dates.append((edit["id"], moved["after"]))
    else:
        if row["kind"] == "correction":
            links = [(row.get(side) or {}).get("rule") for side in ("before", "after")]
        if row["kind"] != "correction" or links[1]:
            for change in row.get("rule_changes", []):
                old, new = change["before"] or {}, change["after"] or {}
                if old.get("date") != new.get("date"):
                    dates.append((change["id"], new.get("date")))
    return [(link["id"], link["occurrence"]) for link in links if link], dates


def skipped_dates(lines, payments):
    """Each rule's skips that still stand, oldest first: where the rule stood and where
    it moved.

    A skip ends when it is undone, when anything but the removal of a payment makes its
    date due again, and when a payment is linked to its date."""
    skips = {}
    for row in lines:
        if row["kind"] == "rule" and row["rule_action"] == "skipped":
            change = row["rule_changes"][0]
            skips.setdefault(row["rule_id"], []).append(
                {
                    side: {k: change[key][k] for k in ("date", "schedule")}
                    for side, key in (("from", "before"), ("to", "after"))
                }
            )
        elif skips:
            links, dates = saved_links_and_dates(row)
            end_skips(skips, links + dates)
    links = [e["rule"] for e in payments if e["rule"]] if skips else []
    end_skips(skips, [(link["id"], link["occurrence"]) for link in links])
    return skips


def end_skips(skips, ended):
    for rule_id, due in ended:
        if rule_id in skips:
            skips[rule_id] = [s for s in skips[rule_id] if s["from"]["date"] != due]


def skipped_facts(lines, payments):
    """The due dates the core steps past when a payment moves a rule."""
    return {
        rule_id: [skip["from"]["date"] for skip in skips]
        for rule_id, skips in skipped_dates(lines, payments).items()
    }


def step_past_skips(rule, skipped):
    """The rule at its first date from here on that was not skipped (`step_past_skips` in
    the core)."""
    while rule["date"] in skipped:
        rule = advance(rule, rule["date"])
    return rule


def undoable_skip(rule, skips):
    """The last skip that stands, while the rule is still where it left it."""
    last = skips[-1] if skips else None
    if last and last["to"] == {k: rule[k] for k in ("date", "schedule")}:
        return last["from"]["date"]
    return None


# A change set's audit note. Its payments' links only follow their new dates.
CHANGE_SET = "Several changes via dashboard"


def chosen_links(lines):
    """Due dates the owner chose for saved payments: each link, the rule's next due date
    without the payment, and its next due date after the choice."""
    chosen = {}
    for row in lines:
        if row["kind"] != "change":
            continue
        dates = {
            r["id"]: r.get("changed_fields", {}).get("date") or {}
            for r in row.get("rules", [])
        }
        for edit in row.get("entries", []):
            field = edit.get("changed_fields", {}).get("rule")
            if field and row.get("note") == CHANGE_SET:
                chosen.pop(edit["id"], None)
            elif field:
                old, link = field.get("before"), field.get("after")
                moved = dates.get(link["id"], {}) if link else {}
                start = moved.get("before")
                if start and old and old["id"] == link["id"]:
                    # Moving a payment first gives back the due date it covered.
                    earlier = dict(id=edit["id"], rule=old)
                    start = released_due(earlier, dict(date=start), chosen) or min(
                        start, old["occurrence"]
                    )
                chosen[edit["id"]] = (link, start, moved.get("after"))
    return chosen


def released_due(entry, rule, chosen):
    """The rule's next due date once a payment with a chosen due date stops counting.

    None means the ordinary rule: the payment's own due date becomes due again.
    """
    link, start, after = chosen.get(entry["id"], (None, None, None))
    if not link or link != entry["rule"]:
        return None
    if not start or link["occurrence"] < start:
        # It covered a due date the rule had already passed.
        return rule["date"]
    return start if rule["date"] == after else None


def released_schedule(entry, rule, lines, others):
    """The schedule the rule had just before this payment, once it stops counting.

    None means the ordinary rule: the payment's own due date becomes due again.
    """
    linked, moves = False, []
    for row in lines:
        if row.get("entry_id") != entry["id"] or "rule_changes" not in row:
            continue
        if row["kind"] == "draft" and row.get("outcome") == "added":
            linked, moves = True, []
        elif row["kind"] != "correction":
            continue
        for change in row["rule_changes"]:
            if change["id"] == rule["id"]:
                old, new = (
                    (change[side] or {}).get("schedule") for side in ("before", "after")
                )
                if old != new:
                    moves.append((old, new))
    if not moves:
        # It covered a due date the rule had already passed.
        return rule["schedule"] if linked else None
    before, after = moves[0][0], moves[-1][1]
    if not before or after != rule["schedule"]:
        return None
    # A missed due date may have been paid since.
    due = dict(id=rule["id"], occurrence=before["from"])
    return None if any(e["rule"] == due for e in others) else before


def _snapshot(root, day, documents, lines):
    accounts = documents[root / "data/accounts.json"]["accounts"]
    ignored = ignored_entries(lines)
    actual = [e for e in entries(documents) if e["id"] not in ignored]
    rules = documents[root / "data/forecast.json"]
    not_these = not_counted(root, documents, actual, lines)
    stale = {r["id"] for r, e in stale_rules(actual, rules, accounts, not_these)}
    proposals, review_states = review_proposals(lines)
    _, suggestions = detect(
        actual,
        rules,
        accounts,
        documents.get(root / "data/recurring-settings.json", {}),
        day,
        not_these,
    )
    combined = combined_payments(lines)
    skips = skipped_dates(lines, entries(documents))
    payments = PaymentHistory(actual, accounts, not_these)
    for entry in actual:
        extra = combined.get(entry["id"])
        link = entry["rule"]
        if link and extra and extra[0] == link:
            payments.by_rule.setdefault(extra[1]["id"], {})[entry["id"]] = dict(
                entry, rule=extra[1]
            )
    public = []
    for rule in rules:
        rule_id = rule["id"]
        paid = (
            payment_history(rule, actual, accounts, not_these)
            if rule["amount"] == "varies"
            else payments.history(rule, accounts)
        )
        last = max(paid, key=lambda e: e["date"]) if paid else None
        life = rule["lifecycle"]
        status = (
            life
            if life != "active"
            else "bill-received"
            if rule["bill"]
            else "stale"
            if rule_id in stale
            else "overdue"
            if rule["date"] < day
            else "due"
            if rule["date"] == day
            else "on-track"
        )
        skipped = (
            undoable_skip(rule, skips.get(rule_id))
            if life == "active" and not rule["bill"]
            else None
        )
        standing = [skip["from"]["date"] for skip in skips.get(rule_id, ())]
        public.append(
            dict(
                rule,
                **({"skipped": skipped} if skipped else {}),
                **({"skips": standing} if standing else {}),
                version=digest(rule),
                last_payment=last,
                next_due=(rule["bill"] or {}).get("pay-by") or rule["date"],
                payments=[
                    dict(
                        id=e["id"],
                        date=e["date"],
                        **({"rule": e["rule"]} if e["rule"] else {}),
                    )
                    for e in paid
                ],
                rule_status=status,
                review=proposals.get(rule_id),
                review_state=review_states.get(rule_id, "waiting"),
                **(
                    varying_details(rule, actual, accounts, paid=paid)
                    if rule["amount"] == "varies"
                    else {}
                ),
            )
        )
    return dict(
        rules=public,
        suggestions=suggestions,
        history=[line for line in lines if line["kind"] in ("rule", "rule-review")],
    )


COMPACT_PAYMENTS_LIMIT = 3


def compact_rule(rule):
    compact = dict(rule)
    last = compact.get("last_payment")
    if isinstance(last, dict):
        compact["last_payment"] = dict(
            id=last["id"],
            date=last["date"],
            **({"rule": last["rule"]} if last.get("rule") else {}),
        )
    payments = compact.get("payments")
    if isinstance(payments, list) and len(payments) > COMPACT_PAYMENTS_LIMIT:
        rule_id = compact.get("id")
        periods = set()
        for payment in payments:
            linked = payment.get("rule")
            if isinstance(linked, dict) and linked.get("id") == rule_id:
                period = linked.get("occurrence")
            else:
                period = period_for(compact, payment["date"])
            if period:
                periods.add(period)
        compact["paid_periods"] = sorted(periods)
        if compact.get("amount") == "varies":
            compact["payments"] = payments[:COMPACT_PAYMENTS_LIMIT]
        else:
            newest = {
                idx
                for idx, _ in sorted(
                    enumerate(payments),
                    key=lambda pair: (pair[1]["date"], pair[0]),
                    reverse=True,
                )[:COMPACT_PAYMENTS_LIMIT]
            }
            compact["payments"] = [
                payment for idx, payment in enumerate(payments) if idx in newest
            ]
    return compact


def compact_snapshot(state):
    return {
        key: ([compact_rule(rule) for rule in value] if key == "rules" else value)
        for key, value in state.items()
        if key != "history"
    }


def read_match_inputs(root):
    forecast, accounts, manifest = (root / path for path in TYPING_PATHS)
    from read_cache import committed_inputs

    documents = committed_inputs(root, list(TYPING_PATHS))[1]
    return (
        documents[forecast],
        documents[accounts]["accounts"],
        documents[manifest],
    )


def match(text, day=None, currency=None, *, inputs, index=None):
    rules, accounts, manifest = inputs
    return match_text(
        rules,
        text,
        accounts,
        day or home_time(manifest).date().isoformat(),
        currency or manifest["defaultCurrency"],
        manifest.get("locale"),
        index=index,
    )


def from_entry(settings, identity, *, documents=None):
    if documents is None:
        documents = load_readonly(settings.ledger)
    entry = next((e for e in entries(documents) if e["id"] == identity), None)
    if not entry:
        raise ValueError("Unknown entry")
    used = {e["id"] for v in documents.values() if isinstance(v, list) for e in v}
    rule = new_rule(
        **{
            k: deepcopy(entry[k])
            for k in ("date", "status", "description", "postings", "notes")
        }
    )
    accounts = documents[settings.ledger / "data/accounts.json"]["accounts"]
    money = rule_postings(rule, accounts)
    if len(money) != len(rule["postings"]) and (
        not money or not paying(entry, accounts)
    ):
        raise ValueError("Only payments in money can become recurring rules")
    rule["postings"] = money
    rule.update(
        id=new_id(used, reserve=False),
        origin={
            "kind": "owner",
            "words": None,
            "entry-ids": [identity],
            "came-back": False,
        },
        created=today(settings.ledger),
        schedule={
            "every": "month",
            "from": entry["date"],
            "interval": 1,
            "anchor-day": None,
        },
    )
    for p in rule["postings"]:
        p["assert"] = None
    return dict(rule=advance(rule, entry["date"]), entry_id=identity)


EDIT_FIELDS = {
    "description",
    "postings",
    "schedule",
    "date",
    "status",
    "amount",
    "notes",
}


def prepare_edit(documents, root, rule, form, actual, accounts, dismissed):
    """Apply the editor's fields to an in-memory rule and check the resulting forecast."""
    patch = deepcopy(form)
    if not isinstance(patch, dict) or set(patch) - EDIT_FIELDS:
        raise ValueError(
            "Edit description, postings, schedule, date, status, amount or notes"
        )
    if patch.get("amount", "varies") in (None, "fixed"):
        if rule["bill"]:
            raise ValueError("Remove the saved bill before making the amount fixed")
        patch["amount"] = "fixed"
    if "schedule" in patch and isinstance(patch["schedule"], dict):
        patch["schedule"] = {
            "every": patch["schedule"].get("every"),
            "from": patch["schedule"].get("from"),
            "interval": patch["schedule"].get("interval") or 1,
            "anchor-day": patch["schedule"].get("anchor-day"),
        }
    if "postings" in patch and isinstance(patch["postings"], list):
        patch["postings"] = [complete_posting(p) for p in patch["postings"]]
    rule.update(patch)
    if "schedule" in patch:
        rule["date"] = rule["schedule"]["from"]
    elif "date" in patch:
        rule["schedule"]["from"] = rule["date"]
    recompute_estimate(rule, actual, accounts, dismissed)
    from store import commodities
    from strict_check import check_forecast

    validate(documents, root, manifest=documents.get(root / "ledger.json"))
    check_forecast(
        [rule], set(accounts), commodities(documents[root / "data/accounts.json"])
    )


def checked_amount(
    root, documents, rule, amount, actual, *, facts=None, dismissed=None
):
    from rules_commands import effect, ledger_facts

    outcome = effect(
        {"amount_check": dict(rule=rule, amount=amount)},
        facts
        if facts is not None
        else ledger_facts(root, documents, actual, dismissed),
    )
    return outcome["result"]


def prepare_bill(
    settings,
    documents,
    rule,
    actual,
    body,
    *,
    facts,
    pin_payment_uploads,
    session,
):
    bill = deepcopy(body.get("bill"))
    if not isinstance(bill, dict):
        raise ValueError("Supply a bill")
    root = settings.ledger
    # Validate the candidate before arithmetic or filing.
    rule["bill"] = bill
    try:
        session.validate_documents(documents)
    finally:
        rule["bill"] = None
    check = checked_amount(root, documents, rule, bill["amount"], actual, facts=facts)
    if check and body.get("amount_anyway") is not True:
        raise AmountCheck(check)
    bill_draft, copies = None, []
    if body.get("draft_id"):
        from drafts import Drafts
        from transactions import evidence_paths

        drafts = Drafts(root)
        with drafts.mutex:
            bill_draft = drafts.get(body["draft_id"])
            if (
                bill_draft["state"] not in ("queued", "working")
                or bill_draft.get("bill_request", {}).get("operation") != body
                or bill_draft.get("claim")
                or bill_draft.get("correction")
            ):
                raise ValueError("This item cannot save a bill now")
            if bill.get("evidence"):
                raise ValueError("Uploaded bills use their filed evidence")
            if bill_draft.get("saved_at") is None:
                drafts.save_time(
                    bill_draft, body.get("client_time"), body.get("client_zone")
                )
            answer = {
                "entry": {"date": bill["received"]},
                "attachment-names": [
                    f["original_name"].rsplit(".", 1)[0] for f in bill_draft["files"]
                ],
            }
            targets = evidence_paths(answer, bill_draft, root)
            copies = [
                (drafts.folder(bill_draft["id"]) / "files" / f["name"], target)
                for f, target in zip(bill_draft["files"], targets)
            ]
            pin_payment_uploads(drafts, bill_draft)
            bill["evidence"] = [str(path.relative_to(root)) for path in targets]
    return bill, bill_draft, copies, check


def catch_up_candidates(actual, rules, accounts, dismissed, skipped):
    for old, last in stale_rules(actual, rules, accounts, dismissed):
        occurrence = (
            last["rule"]["occurrence"]
            if (last["rule"] or {}).get("id") == old["id"]
            else last["date"]
        )
        new = advance(old, occurrence)
        yield old, step_past_skips(new, skipped.get(old["id"], ()))


def bulk_key(old, new):
    return digest([old, {k: v for k, v in new.items() if k != "id"}])


def preview_bulk(root, action):
    docs = load(root)
    lines = records(root)
    ignored = ignored_entries(lines)
    actual = [e for e in entries(docs) if e["id"] not in ignored]
    rules = docs[root / "data/forecast.json"]
    dismissed = not_counted(root, docs, actual, lines)
    if action == "backfill":
        from rules_commands import effect, ledger_facts

        facts = ledger_facts(root, docs, actual, dismissed)
        detection = effect({"detect": today(root)}, facts)
        pairs = ((None, new) for new in detection["result"]["rules"][len(rules) :])
    elif action == "catch-up":
        accounts = docs[root / "data/accounts.json"]["accounts"]
        skipped = skipped_facts(lines, entries(docs))
        pairs = catch_up_candidates(actual, rules, accounts, dismissed, skipped)
    else:
        raise ValueError("Select a rule operation.")
    return [
        dict(
            key=bulk_key(old, new),
            description=new["description"],
            before=old["date"] if old else None,
            after=new["date"],
            schedule=new["schedule"],
            postings=new["postings"],
        )
        for old, new in pairs
    ]


def operate(settings, op_id, body, *, clock=None):
    if not re.fullmatch(r"[0-9a-f]{32}", op_id):
        raise ValueError("Use a unique 32-hex operation id")
    if not isinstance(body, dict):
        raise ValueError("Supply an operation object")
    review_fields = {
        "review_issue_id",
        "review_suggestion_id",
        "review_proposal_id",
        "review_direct",
    }
    allowed = {
        "action",
        "rule_id",
        "rule",
        "version",
        "entry_id",
        "client_time",
        "client_zone",
        "bill",
        "text",
        "draft_id",
        "amount_anyway",
        "selected",
    }
    if "selected" in body and (
        body.get("action") not in ("backfill", "catch-up")
        or set(body) != {"action", "selected"}
        or not isinstance(body["selected"], list)
        or not body["selected"]
        or not all(
            isinstance(k, str) and re.fullmatch("[0-9a-f]{64}", k)
            for k in body["selected"]
        )
    ):
        raise ValueError("Choose rules from a current preview.")
    if set(body) - allowed - review_fields:
        raise ValueError("Unknown rule operation field")
    if "amount_anyway" in body and type(body["amount_anyway"]) is not bool:
        raise ValueError("amount_anyway must be boolean")
    # A change to an existing rule applies only to the version the owner saw.
    if body.get("rule_id") and body.get("action") != "made" and not body.get("version"):
        raise ValueError("The rule version is missing; reload it")
    from draft_time import client_context
    from format3_server import after_commit

    context = (
        client_context(body.get("client_time"), body.get("client_zone"))
        if "client_time" in body or "client_zone" in body
        else {}
    )
    action_day = (
        context["client_time"][:10] if context else today(settings.ledger, clock)
    )
    root = settings.ledger
    writer = LedgerWriter(root, post_commit=(after_commit(settings),))
    request_hash = digest(body)
    bill_draft_id = body.get("draft_id") if body.get("action") == "bill-saved" else None
    key = op_id if bill_draft_id else request_hash
    with writer.session() as session:
        if bill_draft_id and bill_draft_id != op_id:
            raise ValueError("A queued bill uses its draft id as the operation id")
        saved = session.prior(
            op_id,
            key,
            mismatch="This operation id was used for a different payload",
            imported_match=lambda row: (
                bool(bill_draft_id)
                and row["kind"] == "rule"
                and row["request_hash"] == request_hash
            ),
        )
        if saved is not None:
            return session.committed({**saved, "replayed": True})
        store = RuleRecords(root)
        policy(settings)
        draft = dict(
            id=op_id,
            request_hash=request_hash,
            marker=(
                "Draft: " if body.get("action") == "bill-saved" else "Rule operation: "
            )
            + op_id,
        )
        tx = Transaction(settings, store, draft)
        from read_cache import committed_inputs

        documents = session.absolute_documents()
        _, _, lines, *_ = committed_inputs(root, [], audit=True)
        prior = next((r for r in lines if r.get("request_id") == op_id), None)
        if prior:
            if prior["request_hash"] != request_hash:
                raise ValueError("This operation id was used for a different payload")
            result = dict(audit_id=prior["id"], replayed=True)
            if prior["rule_action"] == "bill-saved":
                after = next(
                    c["after"]
                    for c in prior["rule_changes"]
                    if c["id"] == prior["rule_id"]
                )
                bill = older_bill(prior["bill"])
                accounts = documents[root / "data/accounts.json"]["accounts"]
                result.update(
                    outcome="bill",
                    rule_id=prior["rule_id"],
                    description=after["description"],
                    bill=bill,
                    sources=bill["evidence"],
                    total=f"{bill['amount']} {main_postings(after, accounts)[0]['commodity']}",
                )
            return result
        receipt_path = store.folder(op_id) / "record.json"
        receipt = json.loads(receipt_path.read_text()) if receipt_path.exists() else {}
        if receipt.get("request_hash") and receipt["request_hash"] != request_hash:
            raise ValueError("This operation id was used for a different payload")
        if receipt.get("committed_result"):
            return {**receipt["committed_result"], "replayed": True}
        from rules_commands import operate as plan_operation

        rules = documents[root / "data/forecast.json"]
        ignored = ignored_entries(lines)
        actual = [e for e in entries(documents) if e["id"] not in ignored]
        action = body.get("action")
        rule = next((r for r in rules if r["id"] == body.get("rule_id")), None)
        from review_decisions import STALE, rule_card_limit, save_link

        link = save_link(
            lines,
            body,
            "rule",
            body.get("rule_id"),
            digest(rule) if rule else None,
            body.get("rule"),
            root=root,
        )
        if link and action != "edited":
            raise ValueError(STALE)
        if body.get("review_direct") and (limit := rule_card_limit(rule, body["rule"])):
            raise ValueError(limit + " Open Edit first to review the changes.")
        if action in ("removed", "kept") or "review_proposal_id" in body:
            proposal = review_proposals(lines)[0].get(body.get("rule_id"), {})
            pin = body.get("review_proposal_id")
            if (
                "review_proposal_id" in body
                or proposal.get("run_id")
                and proposal["rule_verdict"] == "propose-removal"
            ):
                if (
                    action not in ("removed", "kept")
                    or proposal.get("rule_verdict") != "propose-removal"
                    or pin != proposal["id"]
                ):
                    raise ValueError("The rule removal proposal changed; reload rules")
                link["review_proposal_id"] = pin
        return plan_operation(
            tx,
            documents,
            actual,
            rule,
            body,
            action_day,
            context,
            link,
            lines,
            clock=clock,
            session=session,
            key=key,
        )
