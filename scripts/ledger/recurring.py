"""Recurring payment identities, calendar schedules and conservative detection.

Pure functions share one contract across HTTP, CLI and checked additions. Amounts
remain exact decimals in their posting commodities; preferences come from the ledger.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from statistics import median
from calendar import monthrange
from math import gcd
from functools import lru_cache
import json
from pathlib import Path
import re
import secrets
from store import points_codes

PAYING_KINDS = {"bank", "card", "cash", "wallet"}
ANCILLARY = {"fee", "fees", "tax", "taxes", "discount", "discounts", "rounding"}
GENERIC = {
    "subscription",
    "membership",
    "renewal",
    "monthly",
    "yearly",
    "annual",
    "payment",
    "paid",
    "the",
    "a",
    "by",
    "on",
    "for",
}
# Words that name a kind of account (and its group) never identify one usual payment.
KIND_WORDS = {
    "bank",
    "banks",
    "card",
    "cards",
    "credit",
    "cash",
    "wallet",
    "wallets",
    "prepaid",
    "loan",
    "loans",
    "investment",
    "investments",
    "person",
    "people",
    "account",
    "accounts",
}
_PASS = ContextVar("recurring_pass", default=None)


@contextmanager
def read_only_pass():
    """Reuse each entry's payment identity and the points codes while the documents stay unchanged.

    Detection compares every entry with every rule and earlier entry; on a large ledger
    recomputing these per comparison takes minutes under the ledger lock. Callers must
    not change entries, rules or accounts inside the block."""
    token = _PASS.set({})
    try:
        yield
    finally:
        _PASS.reset(token)


def _reused(kind, value, accounts, compute):
    memo = _PASS.get()
    if memo is None:
        return compute()
    key = (kind, id(value), id(accounts))
    hit = memo.get(key)
    if hit is None or hit[0] is not value or hit[1] is not accounts:
        hit = memo[key] = (value, accounts, compute())
    return hit[2]


def new_rule(**values):
    """A format 2 rule with every field present: the given values over empty defaults."""
    rule = {
        "id": None,
        "date": None,
        "status": "confirmed",
        "description": None,
        "schedule": None,
        "amount": "fixed",
        "lifecycle": "active",
        "origin": None,
        "created": None,
        "removal": None,
        "bill": None,
        "evidence": [],
        "references": None,
        "classification": None,
        "original-amount": None,
        "reimbursement": None,
        "excluded-from-estimate": None,
        "notes": [],
        "postings": [],
    }
    unknown = set(values) - set(rule)
    if unknown:
        raise ValueError("Unknown rule fields: " + ", ".join(sorted(unknown)))
    rule.update(values)
    return rule


def active(rule):
    return rule["lifecycle"] == "active"


def words(text):
    return set(re.findall(r"[^\W\d_]+", text.casefold(), re.UNICODE))


@lru_cache(maxsize=4096)
def main_expense_account(account):
    """Only the immutable account name is cached; investment kinds stay live."""
    return (
        account.split(":")[0] == "Expenses"
        and not words(":".join(account.split(":")[1:])) & ANCILLARY
    )


def main_postings(entry, accounts=None):
    """Positive destinations: main expenses or explicitly declared investments."""
    accounts = accounts or {}
    return [
        p
        for p in rule_postings(entry, accounts)
        if Decimal(p["amount"]) > 0
        and (
            accounts.get(p["account"], {}).get("kind") == "investment"
            or main_expense_account(p["account"])
        )
    ]


def rule_postings(entry, accounts):
    points = _reused(
        "points", accounts, accounts, lambda: frozenset(points_codes(accounts))
    )
    return [p for p in entry["postings"] if p["commodity"] not in points]


def paying(entry, accounts):
    if any(
        accounts.get(p["account"], {}).get("kind") == "points" and p["cost"]
        for p in entry["postings"]
    ):
        return None
    rows = [
        p
        for p in entry["postings"]
        if accounts.get(p["account"], {}).get("kind") in PAYING_KINDS
        and Decimal(p["amount"]) < 0
    ]
    return rows[0] if len(rows) == 1 else None


def identity(entry, accounts):
    return _reused("identity", entry, accounts, lambda: _identity(entry, accounts))


def _identity(entry, accounts):
    main, payer = main_postings(entry, accounts), paying(entry, accounts)
    if not main or not payer:
        return None
    return tuple(sorted({p["account"] for p in main})), payer["account"]


def same_payment(entry, rule, accounts):
    one, two = identity(entry, accounts), identity(rule, accounts)
    # A deliberately unassigned rule still has a balanced placeholder posting.
    if not two and main_postings(rule, accounts):
        return bool(
            one
            and one[0]
            == tuple(sorted({p["account"] for p in main_postings(rule, accounts)}))
        )
    return one is not None and one == two


def amounts(entry, accounts=None):
    result = {}
    for p in main_postings(entry, accounts):
        cost = (
            p["cost"]
            if (accounts or {}).get(p["account"], {}).get("kind") == "investment"
            else None
        )
        commodity = cost["commodity"] if cost else p["commodity"]
        amount = (
            Decimal(cost["amount"])
            * (Decimal(p["amount"]) if cost["per"] == "unit" else 1)
            if cost
            else Decimal(p["amount"])
        )
        result[commodity] = result.get(commodity, Decimal(0)) + amount
    return result


def within_ten(one, two, accounts=None):
    a, b = amounts(one, accounts), amounts(two, accounts)
    # Small price changes are usual, while large changes are weaker evidence of a repeat.
    return bool(
        a
        and a.keys() == b.keys()
        and all(abs(a[c] - b[c]) <= abs(b[c]) * Decimal(".1") for c in a)
    )


def payee_match(one, two):
    return bool(
        (words(one["description"]) - GENERIC) & (words(two["description"]) - GENERIC)
    )


def simple_payment(rule, accounts):
    """Varying amounts need exactly one destination and one payer in one currency."""
    main, payer = main_postings(rule, accounts), paying(rule, accounts)
    postings = rule_postings(rule, accounts)
    return (
        len(postings) == 2
        and len(main) == 1
        and payer is not None
        and all(not p["cost"] and not p["assert"] for p in postings)
        and main[0]["commodity"] == payer["commodity"]
        and Decimal(main[0]["amount"]) == -Decimal(payer["amount"])
    )


def payment_history(rule, actual, accounts):
    """Linked payments plus compatible, unlinked payee history, newest first.

    No amount tolerance here: outliers are still payments. Automatic detection
    and the typed-word ranking keep their existing tolerance.
    """
    currency = main_postings(rule, accounts)[0]["commodity"]

    def matches(entry):
        link = entry["rule"]
        return (
            (entry["status"] == "confirmed" or link and link["id"] == rule["id"])
            and simple_payment(entry, accounts)
            and main_postings(entry, accounts)[0]["commodity"] == currency
            and (
                link["id"] == rule["id"]
                if link
                else same_payment(entry, rule, accounts) and payee_match(entry, rule)
            )
        )

    # Stable reverse order also respects ledger ordering for same-day payments.
    return [
        e
        for i, e in sorted(
            ((i, e) for i, e in enumerate(actual) if matches(e)),
            key=lambda pair: (pair[1]["date"], pair[0]),
            reverse=True,
        )
    ]


def recompute_estimate(rule, actual, accounts):
    """Shared mutation for link/correction/switch and future Delete/Restore callers.

    The store postings are the estimate's sole financial source of truth.
    Call with the transaction's final actual set, excluding undone payments.
    """
    if rule["amount"] != "varies":
        return
    if not simple_payment(rule, accounts):
        raise ValueError("Only simple two-posting payments in one currency can vary")
    history = payment_history(rule, actual, accounts)[:3]
    if not history:
        return
    value = median([Decimal(main_postings(e, accounts)[0]["amount"]) for e in history])
    # A two-payment median can need one additional decimal place; retain it
    # exactly rather than choosing a currency or silently rounding it.
    value = format(value, "f")
    if "." not in value:
        value += ".00"
    main_postings(rule, accounts)[0]["amount"] = value
    paying(rule, accounts)["amount"] = "-" + value


def varying_details(rule, actual, accounts):
    if rule["amount"] != "varies":
        return {}
    history = payment_history(rule, actual, accounts)[:12]
    recent = [Decimal(main_postings(e, accounts)[0]["amount"]) for e in history[:3]]
    return dict(
        varying=dict(
            history=[
                dict(
                    id=e["id"],
                    date=e["date"],
                    amount=main_postings(e, accounts)[0]["amount"],
                )
                for e in history
            ],
            min=format(min(recent), "f") if recent else None,
            max=format(max(recent), "f") if recent else None,
        )
    )


def amount_check(rule, value, actual, accounts):
    if rule["amount"] != "varies":
        return None
    # Six payments reflect recent variation. The wide range asks only about outliers.
    recent = [
        Decimal(main_postings(e, accounts)[0]["amount"])
        for e in payment_history(rule, actual, accounts)[:6]
    ]
    value = Decimal(value)
    if recent and (value > 2 * max(recent) or value < min(recent) / 2):
        return dict(
            amount=format(value, "f"),
            min=format(min(recent), "f"),
            max=format(max(recent), "f"),
            currency=main_postings(rule, accounts)[0]["commodity"],
        )
    return None


def amount_doubt(check):
    return (
        f"Amount check: {check['amount']} {check['currency']} is outside half the lowest "
        f"to twice the highest of the last 6 payments ({check['min']}–{check['max']} {check['currency']}); explicitly accepted."
    )


def step_months(rule):
    s = rule["schedule"]
    return (s.get("interval") or 1) * (12 if s["every"] == "year" else 1)


def occurrence(rule, index=0):
    s = rule["schedule"]
    start = date.fromisoformat(s["from"])
    month = start.year * 12 + start.month - 1 + index * step_months(rule)
    year, month0 = divmod(month, 12)
    anchor = s.get("anchor-day") or start.day
    return date(
        year, month0 + 1, min(anchor, monthrange(year, month0 + 1)[1])
    ).isoformat()


def advance(rule, through):
    """First anchored date strictly after the payment; never manufacture arrears."""
    through = date.fromisoformat(through)
    start = date.fromisoformat(rule["schedule"]["from"])
    index = max(
        0,
        ((through.year - start.year) * 12 + through.month - start.month)
        // step_months(rule),
    )
    while occurrence(rule, index) <= through.isoformat():
        index += 1
    result = deepcopy(rule)
    result["schedule"]["anchor-day"] = rule["schedule"].get("anchor-day") or start.day
    result["date"] = result["schedule"]["from"] = occurrence(rule, index)
    return result


def period_for(rule, payment_date):
    """Use the closer occurrence before the next due date, and skip stale periods."""
    start, day = (
        date.fromisoformat(rule["schedule"]["from"]),
        date.fromisoformat(payment_date),
    )
    step = step_months(rule)
    start_month = (start.year - 1) * 12 + start.month - 1
    index = ((day.year - start.year) * 12 + day.month - start.month) // step
    if start_month + index * step < 0:
        return occurrence(rule, index + 1)
    bucket = occurrence(rule, index)
    if day >= start or payment_date == bucket:
        return bucket
    # Compare the occurrences on either side of the payment, including across months.
    previous_index = index - (payment_date < bucket)
    following = occurrence(rule, previous_index + 1)
    if start_month + previous_index * step < 0:
        return following
    previous = occurrence(rule, previous_index)
    until_due = (date.fromisoformat(following) - day).days
    since_previous = (day - date.fromisoformat(previous)).days
    return following if until_due <= 3 or until_due < since_previous else previous


def periodic_schedules(rule):
    """Keep native, unbounded cadences; split only explicit February year anchors."""
    s = rule["schedule"]
    start = date.fromisoformat(s["from"])
    anchor = s.get("anchor-day") or start.day
    # Native schedules already clamp from their original day without drifting.
    # In particular, leave legacy schedules byte-identical, even on the 29th–31st.
    if s.get("anchor-day") is None or anchor < 29 or s["every"] == "week":
        return [s]
    step = step_months(rule)
    if step % 12 == 0:
        if start.month != 2:
            return [s]
        year_step = step // 12
        phases = 4 // gcd(year_step, 4)
        return [
            {
                "every": "year",
                "interval": year_step * phases,
                "from": occurrence(rule, phase),
            }
            for phase in range(phases)
        ]
    if anchor == start.day or step == 1:
        return [s]
    # A multi-month cadence advanced into a short month needs an unclamped
    # reference date in the same phase. Project backwards, never past a complete
    # calendar cycle; hledger's forecast window supplies the reporting boundary.
    for index in range(1, 12 // gcd(step, 12) + 1):
        reference = occurrence(rule, -index)
        if int(reference[-2:]) == anchor:
            return [{**s, "from": reference}]
    raise ValueError("No unclamped reference date for recurring schedule")


@lru_cache(maxsize=1)
def calendar_words():
    return json.loads(
        (
            Path(__file__).resolve().parents[2] / "schema/recurring-locales.json"
        ).read_text()
    )


@lru_cache(maxsize=1)
def currency_codes():
    return set(
        json.loads(
            (Path(__file__).resolve().parents[2] / "schema/currencies.json").read_text()
        )
    )


def text_amounts(text, locale=None):
    # Strip calendar expressions before looking at quantities, in every common order.
    months = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
    text = re.sub(r"\b\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}\b", " ", text)
    text = re.sub(r"\b\d{1,2}[/]\d{1,2}\b", " ", text)
    text = re.sub(
        rf"\b(?:\d{{1,2}}(?:st|nd|rd|th)?[\s-]+{months}(?:[\s-]+\d{{4}})?|{months}[\s-]+\d{{1,2}}(?:st|nd|rd|th)?(?:,?[\s-]+\d{{4}})?)\b",
        " ",
        text,
        flags=re.I,
    )
    local = calendar_words().get((locale or "en").split("-")[0], calendar_words()["en"])
    names = "|".join(
        re.escape(n) for n in sorted(local["months"], key=len, reverse=True)
    )
    if names:
        text = re.sub(
            rf"(?<!\w)(?:\d{{1,2}}[.\s-]+(?:{names})\.?|(?:{names})\.?[\s-]+\d{{1,2}})(?:[,\s-]+\d{{4}})?(?!\w)",
            " ",
            text,
            flags=re.I,
        )
    text = re.sub(r"\d{4}年\d{1,2}月\d{1,2}日", " ", text)
    if local["decimal"] == ",":
        if local["group"]:
            text = text.replace(local["group"], "")
        return [
            Decimal(n.replace(",", "."))
            for n in re.findall(r"(?<![\w./-])\d+(?:,\d+)?(?![\w./-])", text)
        ]
    return [
        Decimal(n.replace(",", ""))
        for n in re.findall(r"(?<![\w./-])\d+(?:,\d{2,3})*(?:\.\d+)?(?![\w./-])", text)
    ]


def rule_names(rule, accounts=None):
    """The words that name a rule: its description and its category's own (last) name."""
    return (
        words(rule["description"])
        | set().union(
            *(words(p["account"].split(":")[-1]) for p in main_postings(rule, accounts))
        )
    ) - GENERIC


def category_words(rules, accounts):
    """Words of category groups: every Expenses segment that has accounts under it."""
    paths = set(accounts) | {p["account"] for rule in rules for p in rule["postings"]}
    return set().union(
        *(
            words(segment)
            for path in paths
            if path.split(":")[0] == "Expenses"
            for segment in path.split(":")[1:-1]
        )
    )


def match_index(rules, accounts):
    commodities = currency_codes() | {
        p["commodity"] for rule in rules for p in rule["postings"]
    }
    payment_words = set().union(
        *(
            words(alias)
            for meta in accounts.values()
            if meta.get("kind") in PAYING_KINDS
            for alias in [
                meta.get("kind") or "",
                meta.get("label") or "",
                *(meta.get("aliases") or []),
            ]
        )
    )
    current = [(rule, rule_names(rule, accounts)) for rule in rules if active(rule)]
    # A word is distinctive when at most two rules' names use it and it names no category
    # group, account kind or paying account; shared words only rank.
    named = {}
    for _, names in current:
        for word in names:
            named[word] = named.get(word, 0) + 1
    common = (
        category_words([rule for rule, _ in current], accounts)
        | KIND_WORDS
        | {meta.get("kind", "") for meta in accounts.values()}
        | payment_words
    )
    by_word, candidates = {}, []
    for rule, names in current:
        names = names - payment_words
        distinctive = {w for w in names if named[w] <= 2 and w not in common}
        # A rule named only by shared words (two or more) is found by its whole name, which counts as one word.
        whole = not distinctive and len(names) > 1
        if whole:
            distinctive = names
        if not distinctive:
            continue
        aliases = []
        compared = amounts(rule, accounts)
        payer = paying(rule, accounts)
        if payer:
            meta = accounts[payer["account"]]
            aliases = [
                (alias, words(alias))
                for alias in [meta.get("label") or "", *(meta.get("aliases") or [])]
                if alias
            ]
            compared.setdefault(payer["commodity"], abs(Decimal(payer["amount"])))
        for word in distinctive:
            by_word.setdefault(word, []).append(len(candidates))
        candidates.append((rule, names, distinctive, whole, aliases, compared))
    return commodities, by_word, candidates


def match_text(rules, text, accounts, today, currency=None, locale=None, *, index=None):
    tokens = words(text)
    quantities = text_amounts(text, locale)
    commodities, by_word, candidates = (
        match_index(rules, accounts) if index is None else index
    )
    explicit = {c.upper() for c in re.findall(r"\b[A-Za-z]{3}\b", text)} & commodities
    ranked, weak = [], []
    for i in sorted({i for word in tokens for i in by_word.get(word, ())}):
        rule, names, distinctive, whole, aliases, compared = candidates[i]
        if whole and not names <= tokens:
            continue
        score = 4 * len(tokens & distinctive) + len(tokens & (names - distinctive))
        matched_alias = next(
            (alias for alias, words in aliases if words <= tokens), None
        )
        if matched_alias:
            score += 3
        matched_amounts = []
        for code, value in compared.items():
            if explicit and code in explicit or not explicit and code == currency:
                near = [
                    q
                    for q in quantities
                    if abs(q - value) <= abs(value) * Decimal(".1")
                ]
                if near:
                    score += 2
                    matched_amounts.append(dict(amount=str(near[0]), currency=code))
        distance = abs(
            (date.fromisoformat(rule["date"]) - date.fromisoformat(today)).days
        )
        score += max(0, 1 - distance / 40)
        matched_words = sorted(tokens & distinctive)
        found = dict(
            id=rule["id"],
            description=rule["description"],
            score=score,
            next_due=rule["date"],
            matched_words=matched_words,
            matched_alias=matched_alias,
            matched_amounts=matched_amounts,
        )
        # One distinctive word alone is a quiet suggestion, never a proposal: a proposal needs
        # two distinctive words, or one with the rule's amount. The paying account only ranks.
        (
            ranked if len(matched_words) > 1 and not whole or matched_amounts else weak
        ).append(found)
    ranked.sort(key=lambda r: (-r["score"], r["id"]))
    weak.sort(key=lambda r: (-r["score"], r["id"]))
    pick_list = len(ranked) > 1 and ranked[0]["score"] - ranked[1]["score"] < 2
    return dict(
        matches=ranked,
        suggestions=weak,
        pick_list=pick_list,
        rule_id=ranked[0]["id"] if ranked and not pick_list else None,
    )


def suppressed(entry, rules, accounts):
    removed = [
        r
        for r in rules
        if r["lifecycle"] == "removed"
        and same_payment(entry, r, accounts)
        and payee_match(entry, r)
    ]
    return max(removed, key=lambda r: r["removal"]["date"]) if removed else None


SUBSCRIPTION_PERIODS = (
    (
        "year",
        1,
        re.compile(
            r"\b(?:yearly|annual(?:ly)?|(?:per|a|every)\s+year|every\s+12\s+months)\b",
            re.I,
        ),
    ),
    (
        "month",
        3,
        re.compile(
            r"\b(?:quarterly|(?:per|a|every)\s+quarter|every\s+3\s+months)\b", re.I
        ),
    ),
    ("month", 1, re.compile(r"\b(?:monthly|(?:per|a|every)\s+month)\b", re.I)),
    ("year", 1, re.compile(r"\b12\s+months\b", re.I)),
    ("month", 3, re.compile(r"\b3\s+months\b", re.I)),
)


def candidate(
    entry, actual, rules, accounts, settings, today, text="", *, billing_period=None
):
    """Return a new rule or a weaker suggestion; never writes or calls an agent."""
    if entry["status"] != "confirmed" or not identity(entry, accounts):
        return None
    removed_evidence = {
        identity
        for rule in rules
        if rule["lifecycle"] == "removed"
        for identity in rule["removal"]["entry-ids"]
    }
    if entry["id"] in removed_evidence:
        return None
    main_accounts = {p["account"] for p in main_postings(entry, accounts)}
    if any(
        active(r) and main_accounts & {p["account"] for p in main_postings(r, accounts)}
        for r in rules
    ):
        return None
    if any(
        r["lifecycle"] in ("paused", "ended")
        and same_payment(entry, r, accounts)
        and payee_match(entry, r)
        for r in rules
    ):
        return None
    if any(
        p["account"] == prefix or p["account"].startswith(prefix + ":")
        for prefix in settings.get("never-automatic", [])
        for p in main_postings(entry, accounts)
    ):
        return None
    removal = suppressed(entry, rules, accounts)
    history = [
        e
        for e in actual
        if e["id"] != entry["id"]
        and e["id"] not in removed_evidence
        and e["date"] != entry["date"]
        and e["status"] == "confirmed"
        and same_payment(e, entry, accounts)
        and payee_match(e, entry)
        and (
            within_ten(entry, e, accounts)
            if e["date"] < entry["date"]
            else within_ten(e, entry, accounts)
        )
    ]
    if removal:
        if entry["date"] <= removal["removal"]["date"]:
            return None
        history = [
            e
            for e in history
            if e["date"] > removal["removal"]["date"]
            and e["id"] not in removal["removal"]["entry-ids"]
        ]
    typed = words(text)
    subscription = bool(
        billing_period or typed & {"subscription", "membership", "renewal"}
    ) and not any(w.startswith("cancel") for w in typed)
    previous = max(
        (e for e in history if e["date"] < entry["date"]),
        key=lambda e: e["date"],
        default=None,
    )
    if removal and not previous:
        return None
    if not subscription and not previous:
        return None
    days = (
        (date.fromisoformat(entry["date"]) - date.fromisoformat(previous["date"])).days
        if previous
        else 0
    )
    consecutive = previous and (
        (
            date.fromisoformat(entry["date"]).year
            - date.fromisoformat(previous["date"]).year
        )
        * 12
        + int(entry["date"][5:7])
        - int(previous["date"][5:7])
        == 1
    )
    # A plausible monthly gap allows billing shifts. Recent history keeps old patterns from reactivating.
    recent = (
        0 <= (date.fromisoformat(today) - date.fromisoformat(entry["date"])).days <= 40
    )
    automatic = subscription or recent and consecutive and 25 <= days <= 35
    if removal:
        automatic = bool(recent and consecutive and 25 <= days <= 35)
    origin = {
        "kind": "subscription-words" if subscription else "monthly-history",
        "words": text if subscription else None,
        "entry-ids": [previous["id"], entry["id"]] if previous else [entry["id"]],
        "came-back": bool(removal),
    }
    if subscription and billing_period:
        every, interval = (
            ("month", 3) if billing_period == "quarter" else (billing_period, 1)
        )
    else:
        every, interval = next(
            (
                (unit, count)
                for unit, count, pattern in SUBSCRIPTION_PERIODS
                if subscription and pattern.search(text)
            ),
            ("month", 1),
        )
    rule = new_rule(
        id=secrets.token_hex(8),
        date=entry["date"],
        status="confirmed",
        description=entry["description"],
        schedule={
            "every": every,
            "from": entry["date"],
            "interval": interval,
            "anchor-day": None,
        },
        origin=origin,
        created=today,
        postings=deepcopy(rule_postings(entry, accounts)),
    )
    for p in rule["postings"]:
        p["assert"] = None
    rule = advance(rule, entry["date"])
    if automatic:
        for later in sorted(
            (e for e in history if e["date"] > entry["date"]), key=lambda e: e["date"]
        ):
            through = max(later["date"], period_for(rule, later["date"]))
            if through >= rule["date"]:
                rule = advance(rule, through)
    return dict(
        rule=rule,
        automatic=bool(automatic),
        reason="monthly-history"
        if automatic
        else "Confirm an irregular or older payment pattern",
    )


def detect(actual, rules, accounts, settings, today):
    made, suggestions = [], []
    by_payment = {}
    for entry in actual:
        if key := identity(entry, accounts):
            by_payment.setdefault(key, []).append(entry)
    for entry in sorted(actual, key=lambda e: e["date"], reverse=True):
        history = by_payment.get(identity(entry, accounts), ())
        found = candidate(entry, history, [*rules, *made], accounts, settings, today)
        if found:
            if found["automatic"]:
                made.append(found["rule"])
            elif not any(same_payment(entry, s["rule"], accounts) for s in suggestions):
                suggestions.append(found)
    return made, suggestions


def stale_rules(actual, rules, accounts):
    result = []
    for rule in rules:
        if not active(rule):
            continue

        def paid_date(entry):
            link = entry["rule"] or {}
            return (
                max(entry["date"], link["occurrence"])
                if link.get("id") == rule["id"]
                else entry["date"]
            )

        matches = [
            e
            for e in actual
            if same_payment(e, rule, accounts) and paid_date(e) >= rule["date"]
        ]
        if matches:
            result.append((rule, max(matches, key=paid_date)))
    return result
