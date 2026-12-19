"""Recurring-rule services and checked saves under the ledger lock."""

from copy import deepcopy
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
import re
import secrets

from transactions import BalanceRefusal, LedgerBusy, Transaction, jj, refresh
from currency_settings import SettingsRecords
from store import (
    check_document,
    load,
    load_readonly,
    ledger_models,
    entries,
    dump,
    read_json,
    validate,
    new_id,
)
from read_cache import TYPING_PATHS, typing_stamp
from recurring import (
    active,
    advance,
    amounts,
    candidate,
    detect,
    identity,
    main_postings,
    read_only_pass,
    match_text,
    paying,
    payee_match,
    period_for,
    same_payment,
    stale_rules,
    simple_payment,
    recompute_estimate,
    varying_details,
    amount_check,
    amount_doubt,
    new_rule,
    rule_postings,
    occurrence as calendar_occurrence,
)
import format1
from audit import records, append, event, audit_path
from ledger_manifest import activated, read_manifest
from ledger_writer import LedgerWriter


def digest(value):
    return sha256(
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    ).hexdigest()


class AmountCheck(ValueError):
    def __init__(self, check):
        super().__init__(
            "This amount is outside the recent payment range; explicitly add it anyway"
        )
        self.check = check


def today(clock=None):
    return (clock() if clock else datetime.now().astimezone()).date().isoformat()


def current_time(clock=None):
    return clock() if clock else datetime.now(timezone.utc)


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


def complete_rule(value, day):
    """A new rule from the rule form or a suggestion, written in full: the server fills what the form leaves out."""
    rule = new_rule(
        **{key: deepcopy(item) for key, item in value.items() if key in new_rule()}
    )
    rule["created"] = rule["created"] or day
    rule["origin"] = rule["origin"] or {
        "kind": "owner",
        "words": None,
        "entry-ids": [],
        "came-back": False,
    }
    if isinstance(rule["schedule"], dict):
        schedule = rule["schedule"]
        rule["schedule"] = {
            "every": schedule.get("every"),
            "from": schedule.get("from"),
            "interval": schedule.get("interval") or 1,
            "anchor-day": schedule.get("anchor-day"),
        }
    rule["postings"] = [complete_posting(p) for p in rule["postings"]]
    return rule


class StatementPayments:
    """One locked batch's ordered actuals, signatures and linked history.

    Postings do not change while linking. Only the linked-rule buckets and the
    current rule objects need updating as each chronological payment is consumed.
    """

    def __init__(self, actual, rules, accounts):
        self.actual = actual
        self.pending = set()
        self.by_id = {entry["id"]: entry for entry in actual}
        self.order = {entry["id"]: index for index, entry in enumerate(actual)}
        self.signatures = {}
        self.by_payment, self.by_destination, self.by_rule = {}, {}, {}
        self.rule_by_id = {rule["id"]: rule for rule in rules}
        self.positions = {rule["id"]: index for index, rule in enumerate(rules)}
        self.rules_by_payment, self.unassigned = {}, {}
        for entry in actual:
            signature = identity(entry, accounts)
            self.signatures[entry["id"]] = signature
            if signature:
                self.by_payment.setdefault(signature, []).append(entry)
                self.by_destination.setdefault(signature[0], []).append(entry)
            if entry["rule"]:
                self.by_rule.setdefault(entry["rule"]["id"], {})[entry["id"]] = entry
        for rule in rules:
            signature = identity(rule, accounts)
            if signature:
                self.rules_by_payment.setdefault(signature, []).append(rule["id"])
            elif main_postings(rule, accounts):
                destinations = tuple(
                    sorted({p["account"] for p in main_postings(rule, accounts)})
                )
                self.unassigned.setdefault(destinations, []).append(rule["id"])

    def matching_rules(self, entry):
        signature = self.signatures[entry["id"]]
        if not signature:
            return []
        ids = [
            *self.rules_by_payment.get(signature, []),
            *self.unassigned.get(signature[0], []),
        ]
        return [self.rule_by_id[identity] for identity in ids]

    def history(self, rule, accounts):
        signature = identity(rule, accounts)
        if signature:
            compatible = self.by_payment.get(signature, [])
        else:
            destinations = tuple(
                sorted({p["account"] for p in main_postings(rule, accounts)})
            )
            compatible = self.by_destination.get(destinations, [])
        result = {e["id"]: e for e in compatible}
        result.update(self.by_rule.get(rule["id"], {}))
        return sorted(result.values(), key=lambda entry: self.order[entry["id"]])

    def linked(self, entry, rule):
        self.by_rule.setdefault(rule["id"], {})[entry["id"]] = entry
        self.rule_by_id[rule["id"]] = rule

    def has_occurrence(self, rule, accounts, period, *, exclude=None):
        return any(
            e["id"] != exclude
            and (
                e["rule"] == dict(id=rule["id"], occurrence=period)
                or not e["rule"]
                and period_for(rule, e["date"]) == period
            )
            for e in self.history(rule, accounts)
        )


RULE_CHOICES = ("This payment only", "Update the rule too")


def linked_rule(entry, rules, accounts, declined, *, indexed=False):
    matches = [
        r
        for r in rules
        if r["id"] not in declined
        and active(r)
        and (indexed or same_payment(entry, r, accounts))
        and (
            r.get("amount") != "varies"
            or simple_payment(entry, accounts)
            and payee_match(entry, r)
            and main_postings(entry, accounts)[0]["commodity"]
            == main_postings(r, accounts)[0]["commodity"]
        )
    ]
    return matches[0] if len(matches) == 1 else None


def payment_changes(rule, entry, accounts, period, *, statement=False):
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
        and not statement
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
    root,
    entry_id,
    draft,
    *,
    documents=None,
    lines=None,
    persist=True,
    statement=False,
    batch=None,
    billing_period=None,
    update_rule=False,
    use_core=True,
):
    """Checked addition effects; statement batches validate and persist once at the end."""
    documents = load(root) if documents is None else documents
    rules = documents[root / "data/forecast.json"]
    before = deepcopy(rules) if batch is None else []
    lines = records(root) if lines is None else lines
    ignored = ignored_entries(lines) if batch is None else set()
    actual = (
        batch.actual
        if batch is not None
        else [e for e in entries(documents) if e["id"] not in ignored]
    )
    entry = (
        batch.by_id.get(entry_id)
        if batch is not None
        else next((e for e in actual if e["id"] == entry_id), None)
    )
    if entry is None:
        raise ValueError(
            "This payment is missing or was undone and cannot be linked to a recurring rule"
        )
    entry_before = deepcopy(entry)
    from rules_commands import addition

    planned = (
        addition(
            root,
            documents,
            actual,
            entry,
            draft,
            billing_period,
            update_rule,
            statement=statement,
            batch=batch,
        )
        if use_core and (batch is None or statement)
        else None
    )
    if planned is not None:
        if persist:
            validate(documents, root)
            if entry != entry_before:
                path = root / "data/expenses" / f"{entry['date'][:4]}.json"
                dump(path, documents[path])
            if rules != before:
                dump(root / "data/forecast.json", rules)
        return planned
    accounts = documents[root / "data/accounts.json"]["accounts"]
    link = None
    resumed = []
    paid_bill = None
    usual = draft.get("usual_payment")
    declined = set(draft.get("declined_rules", []))
    if usual:
        rule = next((r for r in rules if r["id"] == usual["rule_id"]), None)
        if not rule or not active(rule) or rule["id"] in declined:
            raise ValueError("This rule is no longer available for this draft")
        # The proposal is frozen at queue time; concurrent edits must be reviewed.
        if digest(rule) != draft["usual_rule_hash"]:
            raise ValueError("The rule changed; choose Add as usual again")
        period = usual["occurrence"]
        with read_only_pass():
            batch = StatementPayments(actual, rules, accounts)
        if not usual["another_anyway"] and batch.has_occurrence(
            rule, accounts, period, exclude=entry_id
        ):
            raise ValueError(
                "This period already has a payment; choose Add another anyway"
            )
        link = rule
        update_rule = usual["update_rule"]
    else:
        possible = batch.matching_rules(entry) if batch is not None else rules
        link = linked_rule(
            entry, possible, accounts, declined, indexed=batch is not None
        )
    # A statement identifies a saved bill by its exact money amount and payee,
    # rather than guessing its occurrence from an early or late payment date.
    billed_occurrence = None
    if statement and link and link["bill"]:
        bill = link["bill"]
        if (
            simple_payment(entry, accounts)
            and simple_payment(link, accounts)
            and payee_match(entry, link)
            and main_postings(entry, accounts)[0]["commodity"]
            == main_postings(link, accounts)[0]["commodity"]
            and Decimal(main_postings(entry, accounts)[0]["amount"])
            == Decimal(bill["amount"])
        ):
            billed_occurrence = bill["occurrence"]
        else:
            link = None
    if link:
        if batch is not None:
            before = [deepcopy(link)]
        occurrence = (
            usual["occurrence"]
            if usual
            else billed_occurrence or period_for(link, entry["date"])
        )
        entry["rule"] = dict(id=link["id"], occurrence=occurrence)
        another = usual and usual["another_anyway"]
        price, moved = (
            payment_changes(link, entry, accounts, occurrence, statement=statement)
            if update_rule
            else (None, False)
        )
        remember = usual and usual["remember_account"]
        if price:
            updated = deepcopy(rule_postings(entry, accounts))
            if not remember:
                original_payer = paying(link, accounts) or next(
                    (p for p in link["postings"] if Decimal(p["amount"]) < 0), None
                )
                selected = paying(entry, accounts)
                if original_payer and selected:
                    next(p for p in updated if p == selected)["account"] = (
                        original_payer["account"]
                    )
            link["postings"] = updated
        elif remember:
            selected = paying(entry, accounts)
            placeholder = paying(link, accounts) or next(
                (p for p in link["postings"] if Decimal(p["amount"]) < 0), None
            )
            if not placeholder or not selected:
                raise ValueError("Choose a paying account")
            if placeholder["commodity"] != selected["commodity"]:
                raise ValueError(
                    "The saved paying account needs a conversion; edit the rule postings first"
                )
            placeholder["account"] = selected["account"]
        if not another and (link["bill"] or {}).get("occurrence") == occurrence:
            paid_bill = deepcopy(link["bill"])
            link["bill"] = None
            entry["evidence"] = list(
                dict.fromkeys([*entry["evidence"], *paid_bill["evidence"]])
            )
        history = batch.history(link, accounts) if batch is not None else actual
        latest = max(
            (
                e["date"]
                for e in history
                if e["id"] != entry_id
                and (batch is None or e["id"] not in batch.pending)
                and (
                    (e["rule"] or {}).get("id") == link["id"]
                    or same_payment(e, link, accounts)
                )
            ),
            default="",
        )
        early_move = moved and entry["date"] < occurrence
        if early_move and not another:
            index = rules.index(link)
            link["date"] = link["schedule"]["from"] = entry["date"]
            link["schedule"]["anchor-day"] = int(entry["date"][-2:])
            rules[index] = link = advance(link, entry["date"])
        elif paid_bill:
            # A saved bill identifies exactly one occurrence, even if its
            # payment is backdated or arrives after the following due date.
            index = (
                batch.positions[link["id"]] if batch is not None else rules.index(link)
            )
            rules[index] = link = advance(link, occurrence)
        elif (
            not another
            and entry["date"] >= latest
            and max(entry["date"], occurrence) >= link["date"]
        ):
            index = (
                batch.positions[link["id"]] if batch is not None else rules.index(link)
            )
            rules[index] = link = advance(link, max(entry["date"], occurrence))
        if moved and not early_move and not another:
            link["schedule"]["anchor-day"] = int(entry["date"][-2:])
            link["date"] = link["schedule"]["from"] = calendar_occurrence(link)
            if not paid_bill and link["date"] <= entry["date"]:
                rules[rules.index(link)] = link = advance(link, entry["date"])
        if batch is not None:
            batch.linked(entry, link)
        recompute_estimate(
            link,
            batch.history(link, accounts) if batch is not None else actual,
            accounts,
        )
    elif not statement:
        resumed = [
            dict(id=r["id"], description=r["description"])
            for r in rules
            if r["id"] not in declined
            and r.get("lifecycle") == "paused"
            and same_payment(entry, r, accounts)
        ]
    found = None
    if not statement:
        settings = documents.get(
            root / "data/recurring-settings.json", {"never-automatic": []}
        )
        covered = any(
            r["id"] in declined and same_payment(entry, r, accounts) for r in rules
        )
        if not link and not covered:
            found = candidate(
                entry,
                actual,
                rules,
                accounts,
                settings,
                draft["client_time"][:10],
                draft["text"],
                billing_period=billing_period,
            )
    made = []
    if found and found["automatic"]:
        made = [found["rule"]]
        rules.extend(made)
        entry["rule"] = dict(id=made[0]["id"], occurrence=entry["date"])
    if persist:
        validate(documents, root)
        if entry != entry_before:
            path = root / "data/expenses" / f"{entry['date'][:4]}.json"
            dump(path, documents[path])
        if rules != before:
            dump(root / "data/forecast.json", rules)
    after = rules if batch is None else [link] if link else []
    return dict(
        rule_changes=rule_changes(before, after),
        made_rules=[r["id"] for r in made],
        rule=entry["rule"],
        next_due=next(
            (r["date"] for r in rules if (entry["rule"] or {}).get("id") == r["id"]),
            None,
        ),
        resume_rules=resumed,
        **({"paid_bill": paid_bill} if paid_bill else {}),
    )


def statement_effects(
    root,
    entry_ids,
    session,
    *,
    documents,
    lines=None,
    use_core=True,
    prepared_audit=None,
):
    """Link a statement's unlinked payments in its existing checked transaction.

    Reuse the caller's documents and validate/persist the final batch once. The
    caller holds the lock. With prepared_audit, return the document changes
    in memory and collect audit rows for the caller's rollback snapshot.
    Existing explicit links and the owner's classification remain unchanged.
    """
    rules = documents[root / "data/forecast.json"]
    if not rules or not entry_ids:
        return []
    before = deepcopy(rules)
    accounts = documents[root / "data/accounts.json"]["accounts"]
    entry_ids = set(entry_ids)
    lines = records(root) if lines is None else lines
    ignored = ignored_entries(lines)
    actual = [e for e in entries(documents) if e["id"] not in ignored]
    batch = StatementPayments(actual, rules, accounts)
    payments = [
        e
        for e in actual
        if e["id"] in entry_ids and not e["rule"] and batch.signatures[e["id"]]
    ]
    if not payments:
        return []
    saved = (
        session.get("client_time")
        or session.get("saved_at")
        or session.get("created_at")
    )
    context = dict(
        client_time=saved or current_time().astimezone().isoformat(), text=""
    )
    changed_years, bills = set(), []
    # Future rows in this Apply must not make the current payment look backdated.
    batch.pending.update(entry["id"] for entry in payments)
    for entry in sorted(payments, key=lambda e: e["date"]):
        batch.pending.remove(entry["id"])
        previous = deepcopy(entry)
        result = addition_effects(
            root,
            entry["id"],
            context,
            documents=documents,
            lines=lines,
            persist=False,
            statement=True,
            batch=batch,
            use_core=use_core,
        )
        if entry != previous:
            changed_years.add(entry["date"][:4])
        if result.get("paid_bill"):
            bills.append((entry["id"], result))
    changes = rule_changes(before, rules)
    if changed_years or changes:
        validate(documents, root)
        if prepared_audit is None:
            for year in sorted(changed_years):
                path = root / "data/expenses" / f"{year}.json"
                dump(path, documents[path])
            if changes:
                dump(root / "data/forecast.json", rules)
    for entry_id, result in bills:
        row = event(
            "rule",
            rule_action="bill-paid",
            rule_id=result["rule"]["id"],
            request_id=session["id"],
            request_hash=digest(
                dict(statement=session["id"], entry=entry_id, bill=result["paid_bill"])
            ),
            rule_changes=result["rule_changes"],
            bill=result["paid_bill"],
            text="",
            entry_id=entry_id,
            files=[
                dict(
                    original_name=session["original_name"],
                    filed_path=f"Bills/{session['statement']['periodEnd']}/{session['original_name']}",
                )
            ],
            doubts=[],
        )
        if prepared_audit is None:
            append(root, row, lines=lines)
        else:
            prepared_audit.append(row)
    return changes


def wire_proposal(rule, day, filenames, root, body, *, accounts=None):
    """Full balanced rule postings -> the existing agent-neutral checked wire shape."""
    postings = deepcopy(rule["postings"])
    if accounts is None:
        accounts = load(root)[root / "data/accounts.json"]["accounts"]
    payer = paying(rule, accounts)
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
        # Locate by position, since the payer came from the original rule.
        index = next(i for i, p in enumerate(postings) if p == placeholder)
        if accounts[selected]["currency"] != postings[index]["commodity"]:
            raise ValueError(
                "Choose an account in the planned payment currency, or edit the rule conversion"
            )
        postings[index]["account"] = selected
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
            scale = Decimal(value) / original
            minor = json.loads(
                (
                    __import__("settings").APPLICATION
                    / "schema/currency-minor-units.json"
                ).read_text()
            )
            from decimal import ROUND_HALF_UP

            for p in postings:
                precision = int(minor.get(p["commodity"], 2))
                p["amount"] = decimal_text(
                    format(
                        (Decimal(p["amount"]) * scale).quantize(
                            Decimal(10) ** -precision, rounding=ROUND_HALF_UP
                        ),
                        "f",
                    )
                )
                if p.get("cost") and p["cost"]["per"] == "total":
                    p["cost"]["amount"] = format(
                        (Decimal(p["cost"]["amount"]) * scale).quantize(
                            Decimal(10) ** -int(minor.get(p["cost"]["commodity"], 2)),
                            rounding=ROUND_HALF_UP,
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
    wire = []
    for p in postings:
        cost = p["cost"]
        if cost:
            value = abs(
                Decimal(cost["amount"])
                * (Decimal(p["amount"]) if cost["per"] == "unit" else 1)
            )
            cost = dict(amount=format(value, "f"), commodity=cost["commodity"])
        wire.append(
            dict(
                account=p["account"],
                amount=p["amount"],
                commodity=p["commodity"],
                cost=cost,
            )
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
    if activated(root):
        from read_cache import committed_inputs

        _, documents, lines, *_ = committed_inputs(root, audit=True)
    else:
        documents = load(root)
        lines = None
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
    ignored = ignored_entries(records(root) if lines is None else lines)
    actual = [e for e in entries(documents) if e["id"] not in ignored]
    accounts = documents[settings.ledger / "data/accounts.json"]["accounts"]
    with read_only_pass():
        payments = StatementPayments(actual, rules, accounts)
    if rule["amount"] == "varies":
        if rule["bill"]:
            effective["amount"] = rule["bill"]["amount"]
        elif not body.get("amount"):
            raise ValueError("Needs an amount")
        check = checked_amount(
            settings.ledger,
            documents,
            rule,
            effective["amount"],
            payments.history(rule, accounts),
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
    sqlite = activated(root)
    documents, lines = snapshot_inputs(settings) if sqlite else (load(root), None)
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
    if sqlite:
        validate(
            documents,
            root,
            manifest=documents[root / "ledger.json"],
            models=ledger_models(root),
        )
    else:
        validate(documents, root)
    ignored = ignored_entries(records(root) if lines is None else lines)
    actual = [e for e in entries(documents) if e["id"] not in ignored]
    check = checked_amount(root, documents, rule, bill["amount"], actual)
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
    if activated(root):
        from read_cache import committed_inputs

        _, documents, lines, *_ = committed_inputs(root, audit=True)
        return documents, lines
    return load_readonly(root), records(root)


def snapshot(settings, clock=None, *, inputs=None):
    documents, lines = snapshot_inputs(settings) if inputs is None else inputs
    with read_only_pass():
        return _snapshot(settings.ledger, today(clock), documents, lines)


def combined_payments(lines):
    """The entry has one primary link. The same checked change records its second rule."""
    pairs = {}
    for row in lines:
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


def _snapshot(root, day, documents, lines):
    accounts = documents[root / "data/accounts.json"]["accounts"]
    ignored = ignored_entries(lines)
    actual = [e for e in entries(documents) if e["id"] not in ignored]
    rules = documents[root / "data/forecast.json"]
    stale = {r["id"] for r, e in stale_rules(actual, rules, accounts)}
    proposals, review_states = review_proposals(lines)
    _, suggestions = detect(
        actual,
        rules,
        accounts,
        documents.get(root / "data/recurring-settings.json", {}),
        day,
    )
    combined = combined_payments(lines)
    by_rule_id = {}
    by_identity = {}
    by_main_accounts = {}
    for idx, entry in enumerate(actual):
        pair = (idx, entry)
        link = entry["rule"]
        if link:
            by_rule_id.setdefault(link["id"], []).append(pair)
            extra = combined.get(entry["id"])
            if extra and extra[0] == link:
                by_rule_id.setdefault(extra[1]["id"], []).append(
                    (idx, dict(entry, rule=extra[1]))
                )
        ident = identity(entry, accounts)
        if ident is not None:
            by_identity.setdefault(ident, []).append(pair)
            by_main_accounts.setdefault(ident[0], []).append(pair)
    public = []
    for rule in rules:
        rule_id = rule["id"]
        rule_ident = identity(rule, accounts)
        if rule_ident is not None:
            same_candidates = by_identity.get(rule_ident, ())
        else:
            rule_main = main_postings(rule, accounts)
            same_candidates = (
                by_main_accounts.get(
                    tuple(sorted({p["account"] for p in rule_main})), ()
                )
                if rule_main
                else ()
            )
        if rule["amount"] == "varies":
            currency = main_postings(rule, accounts)[0]["commodity"]
            matched = [
                (idx, entry)
                for idx, entry in by_rule_id.get(rule_id, ())
                if simple_payment(entry, accounts)
                and main_postings(entry, accounts)[0]["commodity"] == currency
            ]
            for idx, entry in same_candidates:
                if (
                    not entry["rule"]
                    and entry["status"] == "confirmed"
                    and simple_payment(entry, accounts)
                    and main_postings(entry, accounts)[0]["commodity"] == currency
                    and payee_match(entry, rule)
                ):
                    matched.append((idx, entry))
            matched.sort(key=lambda pair: (pair[1]["date"], pair[0]), reverse=True)
            paid = [entry for _, entry in matched]
        else:
            linked = by_rule_id.get(rule_id, ())
            if not linked:
                paid = [entry for _, entry in same_candidates]
            elif not same_candidates:
                paid = [entry for _, entry in linked]
            else:
                merged = dict(same_candidates)
                merged.update(linked)
                paid = [merged[idx] for idx in sorted(merged)]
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
        public.append(
            dict(
                rule,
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


def read_match_inputs(root, *, raw=(None, None, None)):
    from store_models import Accounts, Forecast

    forecast, accounts, _ = (root / path for path in TYPING_PATHS)
    rules, declarations = (
        read_json(forecast, raw=raw[0]),
        read_json(accounts, raw=raw[1]),
    )
    check_document(
        forecast, rules, root, model=Forecast if raw[0] is not None else None
    )
    check_document(
        accounts, declarations, root, model=Accounts if raw[1] is not None else None
    )
    return rules, declarations["accounts"], read_manifest(root, raw=raw[2])


def match(text, day=None, currency=None, *, inputs, index=None):
    rules, accounts, manifest = inputs
    return match_text(
        rules,
        text,
        accounts,
        day or today(),
        currency or manifest["defaultCurrency"],
        manifest.get("locale"),
        index=index,
    )


def from_entry(settings, identity, *, documents=None, by_id=None, used=None):
    if documents is None:
        documents = load_readonly(settings.ledger)
    entry = (
        by_id.get(identity)
        if by_id is not None
        else next((e for e in entries(documents) if e["id"] == identity), None)
    )
    if not entry:
        raise ValueError("Unknown entry")
    if used is None:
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
        created=today(),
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


def prepare_edit(documents, root, rule, form, actual, accounts):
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
    recompute_estimate(rule, actual, accounts)
    from store import commodities
    from strict_check import check_forecast

    validate(documents, root)
    check_forecast(
        [rule], set(accounts), commodities(documents[root / "data/accounts.json"])
    )


def checked_amount(root, documents, rule, amount, actual, *, facts=None):
    from rules_commands import core_enabled, effect, ledger_facts

    if (
        core_enabled()
        and isinstance(amount, str)
        and re.fullmatch(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?", amount)
    ):
        outcome = effect(
            {"amount_check": dict(rule=rule, amount=amount)},
            facts if facts is not None else ledger_facts(root, documents, actual),
        )
        if outcome is not None:
            return outcome["result"]
    return amount_check(
        rule, amount, actual, documents[root / "data/accounts.json"]["accounts"]
    )


def prepare_bill(
    settings,
    documents,
    rule,
    actual,
    body,
    *,
    facts=None,
    pin_payment_uploads=lambda *_: None,
    session=None,
):
    bill = deepcopy(body.get("bill"))
    if not isinstance(bill, dict):
        raise ValueError("Supply a bill")
    root = settings.ledger
    # Validate the candidate before arithmetic or filing.
    rule["bill"] = bill
    try:
        if session:
            session.validate_documents(documents)
        else:
            validate(documents, root)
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


def publish_operation(tx, documents, record, result, message, copies, lock_fd):
    root = tx.root
    tx.drafts.put(tx.draft)
    journal = tx.snapshot(
        [
            *documents,
            root / "expense_ledger.ledger",
            audit_path(root, record),
            *(target for _, target in copies),
        ]
    )
    try:
        for source, target in copies:
            tx.file_upload(source, target)
        for path, value in documents.items():
            dump(path, value)
        append(root, record)
        journal["result"] = result
        tx.save_journal(journal)
        result["commit_id"] = tx.verified_commit(lock_fd, message)
        tx.draft["committed_result"] = result
        tx.drafts.put(tx.draft)
        tx.finish_commit()
    except BaseException:
        tx.rollback(journal)
        raise
    return result


def bulk_candidates(action, documents, root, actual, rules, accounts, day):
    if action == "backfill":
        made, _ = detect(
            actual,
            rules,
            accounts,
            documents.get(root / "data/recurring-settings.json", {}),
            day,
        )
        for rule in made:
            rule["origin"]["kind"] = "history-pass"
            yield None, rule
    elif action == "catch-up":
        for old, last in stale_rules(actual, rules, accounts):
            occurrence = (
                last["rule"]["occurrence"]
                if (last["rule"] or {}).get("id") == old["id"]
                else last["date"]
            )
            yield old, advance(old, max(last["date"], occurrence))
    else:
        raise ValueError("Select a rule operation.")


def bulk_key(old, new):
    return digest([old, {k: v for k, v in new.items() if k != "id"}])


def preview_bulk(root, action):
    docs = load(root)
    ignored = ignored_entries(records(root))
    actual = [e for e in entries(docs) if e["id"] not in ignored]
    pairs = bulk_candidates(
        action,
        docs,
        root,
        actual,
        docs[root / "data/forecast.json"],
        docs[root / "data/accounts.json"]["accounts"],
        today(),
    )
    if action == "backfill":
        from rules_commands import core_enabled, effect, ledger_facts

        if core_enabled():
            facts = ledger_facts(root, docs, actual)
            detection = effect({"detect": today()}, facts)
            if detection:
                pairs = (
                    (None, new)
                    for new in detection["result"]["rules"][len(facts["rules"]) :]
                )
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
    action_day = context["client_time"][:10] if context else today(clock)
    root = settings.ledger
    writer = LedgerWriter(root, post_commit=(after_commit(settings),))
    request_hash = digest(body)
    bill_draft_id = body.get("draft_id") if body.get("action") == "bill-saved" else None
    key = op_id if bill_draft_id else request_hash
    with writer.session() as session:
        fd = session.fd
        if session.format3:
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
        if not session.format3:
            for folder in store.root.iterdir():
                if (folder / "transaction.json").exists():
                    draft = json.loads((folder / "record.json").read_text())
                    tx = Transaction(settings, store, draft)
                    tx.marker = draft.get("marker", "Rule operation: " + draft["id"])
                    tx.recover()
        draft = dict(
            id=op_id,
            request_hash=request_hash,
            marker=(
                "Draft: " if body.get("action") == "bill-saved" else "Rule operation: "
            )
            + op_id,
        )
        tx = Transaction(settings, store, draft)
        tx.marker = draft["marker"]
        if session.format3:
            from read_cache import committed_inputs

            ready = True
            documents = session.absolute_documents()
            _, _, lines, *_ = committed_inputs(root, [], audit=True)
        else:
            ready = tx.clean()
            documents = None
            lines = records(root)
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
                bill = format1.bill(prior["bill"])
                accounts = (load(root) if documents is None else documents)[
                    root / "data/accounts.json"
                ]["accounts"]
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

        if not ready:
            raise LedgerBusy("Waiting for a clean ledger before changing rules")
        if documents is None:
            documents = load(root)
        rules = documents[root / "data/forecast.json"]
        before = deepcopy(rules)
        ignored = ignored_entries(lines)
        actual = [e for e in entries(documents) if e["id"] not in ignored]
        accounts = documents[root / "data/accounts.json"]["accounts"]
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
        planned = plan_operation(
            tx,
            documents,
            actual,
            rule,
            body,
            action_day,
            context,
            link,
            fd,
            clock=clock,
            session=session,
            key=key,
        )
        if planned is not None:
            if session.format3:
                return planned
            result = planned
        else:
            if body.get("version") and (not rule or digest(rule) != body["version"]):
                raise ValueError("The rule changed; reload it")
            bill_draft = None
            copies = []
            check = None
            bill_record = None
            if action == "made":
                proposed = (
                    deepcopy(body.get("rule"))
                    if body.get("rule")
                    else from_entry(settings, body["entry_id"])["rule"]
                    if body.get("entry_id")
                    else None
                )
                if not isinstance(proposed, dict):
                    raise ValueError("Supply a complete rule")
                used = {
                    e["id"]
                    for v in documents.values()
                    if isinstance(v, list)
                    for e in v
                }
                if not proposed.get("id"):
                    proposed["id"] = new_id(used)
                elif proposed["id"] in used:
                    raise ValueError("Rule id already exists")
                proposed = complete_rule(proposed, action_day)
                rules.append(proposed)
                recompute_estimate(proposed, actual, accounts)
            elif action in ("backfill", "catch-up"):
                selected = body.get("selected")
                if body.get("rule_id") and not rule:
                    raise ValueError("Unknown rule")
                wanted = set(selected or [])
                for old, new in list(
                    bulk_candidates(
                        action, documents, root, actual, rules, accounts, today(clock)
                    )
                ):
                    if old and body.get("rule_id") and old["id"] != body["rule_id"]:
                        continue
                    key = bulk_key(old, new)
                    if selected is not None and key not in wanted:
                        continue
                    wanted.discard(key)
                    if old:
                        rules[rules.index(old)] = new
                    else:
                        rules.append(new)
                if wanted:
                    raise ValueError("The proposed rules changed. Preview them again.")
                if rules == before:
                    result = dict(changed=0, changes=[])
                    store.put(
                        dict(
                            id=op_id, request_hash=request_hash, committed_result=result
                        )
                    )
                    return result
            else:
                if (
                    action == "removed"
                    and not rule
                    and "rule" in body
                    and not body.get("rule_id")
                ):
                    # Dismiss a suggestion by retaining its evidence as a suppression rule.
                    proposed = body["rule"]
                    if (
                        not isinstance(proposed, dict)
                        or not isinstance(proposed.get("origin"), dict)
                        or not isinstance(proposed["origin"].get("entry-ids"), list)
                    ):
                        raise ValueError(
                            "Supply a current suggestion with its evidence"
                        )
                    evidence = proposed["origin"]["entry-ids"]
                    if not evidence or not any(e["id"] == evidence[-1] for e in actual):
                        raise ValueError(
                            "The suggestion evidence changed; reload rules"
                        )
                    _, suggestions = detect(
                        actual,
                        rules,
                        accounts,
                        documents.get(root / "data/recurring-settings.json", {}),
                        today(clock),
                    )
                    suggestion = next(
                        (
                            s["rule"]
                            for s in suggestions
                            if (s["rule"]["origin"] or {}).get("entry-ids") == evidence
                        ),
                        None,
                    )
                    if not suggestion:
                        raise ValueError("The suggestion changed; reload rules")
                    # Trust the current detector, not caller-supplied postings.
                    rule = deepcopy(suggestion)
                    rules.append(rule)
                if not rule:
                    raise ValueError("Unknown rule")
                life = rule["lifecycle"]
                if action in ("bill-saved", "bill-removed"):
                    if rule["amount"] != "varies":
                        raise ValueError("Bills need a varying rule")
                    if action == "bill-removed":
                        if not rule["bill"]:
                            raise ValueError("There is no saved bill")
                        bill_record = rule["bill"]
                        rule["bill"] = None
                    else:
                        if rule["bill"]:
                            raise ValueError(
                                "Remove the saved bill before replacing it"
                            )
                        bill, bill_draft, copies, check = prepare_bill(
                            settings,
                            documents,
                            rule,
                            actual,
                            body,
                            pin_payment_uploads=tx.pin_payment_uploads,
                        )
                        rule["bill"] = bill
                        bill_record = bill
                elif action == "edited":
                    prepare_edit(
                        documents, root, rule, body.get("rule"), actual, accounts
                    )
                elif action == "removed":
                    evidence = {
                        e["id"] for e in actual if same_payment(e, rule, accounts)
                    } | set((rule["origin"] or {}).get("entry-ids", []))
                    rule.update(
                        lifecycle="removed",
                        removal={"date": action_day, "entry-ids": sorted(evidence)},
                    )
                elif action == "kept":
                    pass
                else:
                    transitions = {
                        "paused": ({"active"}, "paused"),
                        "resumed": ({"paused"}, "active"),
                        "ended": ({"active", "paused"}, "ended"),
                        "restored": ({"ended", "removed"}, "active"),
                    }
                    if action not in transitions:
                        raise ValueError("Unknown rule operation")
                    allowed_lives, target = transitions[action]
                    if life not in allowed_lives:
                        raise ValueError(
                            "This operation does not apply to the rule lifecycle"
                        )
                    rule["lifecycle"] = target
            if action != "edited":
                validate(documents, root)
            changes = rule_changes(before, rules)
            if link.get("review_issue_id") and not changes:
                raise ValueError("No changes yet")
            record = event(
                "rule",
                rule_action=action,
                request_id=op_id,
                request_hash=request_hash,
                rule_changes=changes,
                **context,
                **link,
                **({"rule_id": rule["id"]} if rule else {}),
            )
            if bill_record is not None:
                record.update(
                    bill=deepcopy(bill_record),
                    text=bill_draft["text"] if bill_draft else body.get("text", ""),
                    files=[
                        dict(original_name=f["original_name"], filed_path=source)
                        for f, source in zip(
                            bill_draft["files"], bill_record["evidence"]
                        )
                    ]
                    if bill_draft
                    else [
                        dict(original_name=source, filed_path=source)
                        for source in bill_record["evidence"]
                    ],
                    doubts=[amount_doubt(check)] if check else [],
                )
                if check:
                    record["amount_check"] = check
            result = dict(
                audit_id=record["id"],
                action=action,
                changes=changes,
                changed=len(changes),
            )
            message = f"Rules: {action}\n\n{tx.marker}\nAudit: {record['id']}\nAdded-by: user (rule operation)"
            if action == "bill-saved":
                result.update(
                    outcome="bill",
                    rule_id=rule["id"],
                    description=rule["description"],
                    bill=deepcopy(bill_record),
                    sources=bill_record["evidence"],
                    total=f"{bill_record['amount']} {main_postings(rule, accounts)[0]['commodity']}",
                )
                from draft_time import saved_local, client_context

                local = bill_draft or {
                    **(context or client_context()),
                    "created_at": record["time"],
                }
                message = "\n".join(
                    [
                        f"Record {rule['description']} bill via dashboard",
                        "",
                        "Typed: " + json.dumps(record["text"], ensure_ascii=False),
                        "Saved: " + saved_local(local),
                        f"Bill: {result['total']}, pay by {bill_record['pay-by'] or 'none'}",
                        "Evidence: " + (", ".join(bill_record["evidence"]) or "none"),
                        "Agent doubts: " + ("; ".join(record["doubts"]) or "none"),
                        f"Draft: {op_id}",
                        f"Added-by: user (bill, rule {rule['id']})",
                    ]
                )
            result = publish_operation(
                tx, documents, record, result, message, copies, fd
            )
    return refresh(settings, result) if "commit_id" in result else result
