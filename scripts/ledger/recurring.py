"""Recurring payment identities, calendar schedules and conservative detection.

Pure functions share one contract across HTTP, CLI and checked additions. Amounts
remain exact decimals in their posting commodities; preferences come from the ledger.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import date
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
_GENERIC_FROZEN = frozenset(GENERIC)
_WORD_RE = re.compile(r"[^\W\d_]+", re.UNICODE)
_TENTH = Decimal(".1")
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


@lru_cache(maxsize=8192)
def _words_frozen(text):
    return frozenset(_WORD_RE.findall(text.casefold()))


@lru_cache(maxsize=8192)
def _payee_words(text):
    return _words_frozen(text) - _GENERIC_FROZEN


def words(text):
    return set(_words_frozen(text))


@lru_cache(maxsize=4096)
def main_expense_account(account):
    """Only the immutable account name is cached; investment kinds stay live."""
    colon = account.find(":")
    return (
        account == "Expenses" or (colon == 8 and account.startswith("Expenses:"))
    ) and not (_words_frozen(account[9:]) & ANCILLARY if colon == 8 else False)


def _acct_info(accounts, memo=None):
    accounts = accounts or {}
    if memo is None:
        memo = _PASS.get()
    if memo is not None:
        key = ("acct_info", id(accounts))
        hit = memo.get(key)
        if hit is not None and hit[0] is accounts:
            return hit[1]
    points = _reused(
        "points", accounts, accounts, lambda: frozenset(points_codes(accounts))
    )
    investments = frozenset(
        name for name, meta in accounts.items() if meta.get("kind") == "investment"
    )
    payers = frozenset(
        name for name, meta in accounts.items() if meta.get("kind") in PAYING_KINDS
    )
    points_accts = frozenset(
        name for name, meta in accounts.items() if meta.get("kind") == "points"
    )
    info = (points, investments, payers, points_accts)
    if memo is not None:
        memo[("acct_info", id(accounts))] = (accounts, info)
    return info


def _main_postings_fast(entry, points, investments):
    result = []
    for p in entry["postings"]:
        if points and p["commodity"] in points:
            continue
        amt = p["amount"]
        if amt[0] == "-":
            continue
        acct = p["account"]
        if (acct in investments or main_expense_account(acct)) and Decimal(amt) > 0:
            result.append(p)
    return result


def _paying_fast(entry, payers, points_accts):
    found = None
    for p in entry["postings"]:
        acct = p["account"]
        if points_accts and acct in points_accts and p["cost"]:
            return None
        if acct in payers:
            amt = p["amount"]
            if amt[0] == "-" and Decimal(amt) < 0:
                if found is not None:
                    return None
                found = p
    return found


def _identity_fast(entry, points, investments, payers, points_accts):
    main_accts = set()
    payer = None
    for p in entry["postings"]:
        acct = p["account"]
        if points_accts and acct in points_accts and p["cost"]:
            return None
        amt = p["amount"]
        if acct in payers and amt[0] == "-" and Decimal(amt) < 0:
            if payer is not None:
                return None
            payer = acct
        if points and p["commodity"] in points:
            continue
        if (
            amt[0] != "-"
            and (acct in investments or main_expense_account(acct))
            and Decimal(amt) > 0
        ):
            main_accts.add(acct)
    if not main_accts or payer is None:
        return None
    return tuple(sorted(main_accts)), payer


def _amounts_fast(entry, points, investments):
    result = {}
    for p in entry["postings"]:
        if points and p["commodity"] in points:
            continue
        amt = p["amount"]
        if amt[0] == "-":
            continue
        acct = p["account"]
        is_inv = acct in investments
        if not (is_inv or main_expense_account(acct)):
            continue
        val = Decimal(amt)
        if val <= 0:
            continue
        cost = p["cost"] if is_inv else None
        if cost:
            commodity = cost["commodity"]
            amount = Decimal(cost["amount"]) * (val if cost["per"] == "unit" else 1)
        else:
            commodity = p["commodity"]
            amount = val
        result[commodity] = result.get(commodity, Decimal(0)) + amount
    return result


def _simple_info(entry, points, investments, payers, points_accts, *, history=False):
    """Return (main_posting, payer_posting) if simple_payment holds, else None."""
    count = 0
    main_p = None
    payer_p = None
    for p in entry["postings"]:
        acct = p["account"]
        if points_accts and acct in points_accts and p["cost"]:
            return None
        if points and p["commodity"] in points:
            continue
        count += 1
        if count > 2 or p["assert"] or (p["cost"] and (not history or acct in payers)):
            return None
        amt = p["amount"]
        if amt[0] == "-":
            if acct in payers and Decimal(amt) < 0:
                if payer_p is not None:
                    return None
                payer_p = p
        else:
            if (acct in investments or main_expense_account(acct)) and Decimal(amt) > 0:
                if main_p is not None:
                    return None
                main_p = p
    # Historical purchases can carry a conversion on the expense. Only the
    # settled debit is comparable to a variable rule in the payer currency.
    if history and count == 2 and main_p and payer_p and main_p["cost"]:
        if (
            main_p["account"] not in investments
            and main_p["commodity"] != payer_p["commodity"]
            and main_p["cost"]["commodity"] == payer_p["commodity"]
        ):
            return main_p, payer_p
        return None
    if (
        count == 2
        and main_p is not None
        and payer_p is not None
        and main_p["commodity"] == payer_p["commodity"]
        and Decimal(main_p["amount"]) == -Decimal(payer_p["amount"])
    ):
        return main_p, payer_p
    return None


def main_postings(entry, accounts=None):
    """Positive destinations: main expenses or explicitly declared investments."""
    points, investments, _, _ = _acct_info(accounts)
    return _main_postings_fast(entry, points, investments)


def rule_postings(entry, accounts):
    points = _reused(
        "points", accounts, accounts, lambda: frozenset(points_codes(accounts))
    )
    if not points:
        return list(entry["postings"])
    return [p for p in entry["postings"] if p["commodity"] not in points]


def paying(entry, accounts):
    _, _, payers, points_accts = _acct_info(accounts)
    return _paying_fast(entry, payers, points_accts)


def identity(entry, accounts):
    return _reused("identity", entry, accounts, lambda: _identity(entry, accounts))


def _identity(entry, accounts):
    points, investments, payers, points_accts = _acct_info(accounts)
    return _identity_fast(entry, points, investments, payers, points_accts)


def same_payment(entry, rule, accounts):
    one, two = identity(entry, accounts), identity(rule, accounts)
    # A deliberately unassigned rule still has a balanced placeholder posting.
    if not two:
        rule_main = main_postings(rule, accounts)
        if rule_main:
            return bool(
                one and one[0] == tuple(sorted({p["account"] for p in rule_main}))
            )
    return one is not None and one == two


def amounts(entry, accounts=None):
    points, investments, _, _ = _acct_info(accounts)
    return _amounts_fast(entry, points, investments)


def _within_ten_amounts(a, b):
    return bool(
        a
        and a.keys() == b.keys()
        and all(abs(a[c] - b[c]) <= abs(b[c]) * _TENTH for c in a)
    )


def within_ten(one, two, accounts=None):
    a, b = amounts(one, accounts), amounts(two, accounts)
    # Small price changes are usual, while large changes are weaker evidence of a repeat.
    return _within_ten_amounts(a, b)


def payee_match(one, two):
    return bool(_payee_words(one["description"]) & _payee_words(two["description"]))


def simple_payment(rule, accounts):
    """Varying amounts need exactly one destination and one payer in one currency."""
    points, investments, payers, points_accts = _acct_info(accounts)
    return _simple_info(rule, points, investments, payers, points_accts) is not None


def _payment_history_index(actual, accounts, memo):
    key = ("pay_hist_idx", id(actual), id(accounts))
    hit = memo.get(key)
    if hit is not None and hit[0] is actual and hit[1] is accounts:
        return hit[2]
    points, investments, payers, points_accts = _acct_info(accounts, memo)
    by_rule = {}
    unlinked_by_ident = {}
    unlinked_by_main = {}
    for i, entry in enumerate(actual):
        simple = _simple_info(
            entry, points, investments, payers, points_accts, history=True
        )
        if simple is None:
            continue
        main_p, payer_p = simple
        currency = payer_p["commodity"]
        link = entry["rule"]
        if link:
            by_rule.setdefault(link["id"], []).append((i, entry, currency))
        elif entry["status"] == "confirmed":
            main_t = (main_p["account"],)
            ident = (main_t, payer_p["account"])
            row = (i, entry, currency)
            unlinked_by_ident.setdefault(ident, []).append(row)
            unlinked_by_main.setdefault(main_t, []).append(row)
    index = (by_rule, unlinked_by_ident, unlinked_by_main)
    memo[key] = (actual, accounts, index)
    return index


def payment_history(rule, actual, accounts):
    """Linked payments plus compatible, unlinked payee history, newest first.

    No amount tolerance here: outliers are still payments. Automatic detection
    and the typed-word ranking keep their existing tolerance.
    """
    memo = _PASS.get()
    points, investments, payers, points_accts = _acct_info(accounts, memo)
    rule_main_postings = _main_postings_fast(rule, points, investments)
    currency = rule_main_postings[0]["commodity"]
    rule_id = rule["id"]
    rule_words = _payee_words(rule["description"])
    rule_ident = _identity_fast(rule, points, investments, payers, points_accts)
    rule_main_tuple = (
        tuple(sorted({p["account"] for p in rule_main_postings}))
        if not rule_ident and rule_main_postings
        else None
    )

    if memo is not None:
        by_rule, unlinked_by_ident, unlinked_by_main = _payment_history_index(
            actual, accounts, memo
        )
        matched = [(i, e) for i, e, c in by_rule.get(rule_id, ()) if c == currency]
        pool = (
            unlinked_by_ident.get(rule_ident, ())
            if rule_ident is not None
            else unlinked_by_main.get(rule_main_tuple, ())
            if rule_main_tuple is not None
            else ()
        )
        if rule_words:
            for i, e, c in pool:
                if c == currency and (_payee_words(e["description"]) & rule_words):
                    matched.append((i, e))
    else:
        matched = []
        for i, entry in enumerate(actual):
            link = entry["rule"]
            if entry["status"] != "confirmed" and not (link and link["id"] == rule_id):
                continue
            simple = _simple_info(
                entry, points, investments, payers, points_accts, history=True
            )
            if simple is None or simple[1]["commodity"] != currency:
                continue
            if link:
                if link["id"] == rule_id:
                    matched.append((i, entry))
            else:
                if not (
                    rule_words and (_payee_words(entry["description"]) & rule_words)
                ):
                    continue
                e_main_t = (simple[0]["account"],)
                if rule_ident is not None:
                    if (e_main_t, simple[1]["account"]) == rule_ident:
                        matched.append((i, entry))
                elif rule_main_tuple is not None and e_main_t == rule_main_tuple:
                    matched.append((i, entry))

    # Stable reverse order also respects ledger ordering for same-day payments.
    matched.sort(key=lambda pair: (pair[1]["date"], pair[0]), reverse=True)
    return [e for _, e in matched]


def history_amount(entry, accounts):
    """A payment_history row has exactly one debit in the settlement currency."""
    return paying(entry, accounts)["amount"].removeprefix("-")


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
    value = median([Decimal(history_amount(e, accounts)) for e in history])
    # A two-payment median can need one additional decimal place; retain it
    # exactly rather than choosing a currency or silently rounding it.
    value = format(value, "f")
    if "." not in value:
        value += ".00"
    main_postings(rule, accounts)[0]["amount"] = value
    paying(rule, accounts)["amount"] = "-" + value


def varying_details(rule, actual, accounts, *, paid=None):
    if rule["amount"] != "varies":
        return {}
    history = (payment_history(rule, actual, accounts) if paid is None else paid)[:12]
    rows = []
    recent = []
    for idx, e in enumerate(history):
        amount = history_amount(e, accounts)
        rows.append(dict(id=e["id"], date=e["date"], amount=amount))
        if idx < 3:
            recent.append(Decimal(amount))
    return dict(
        varying=dict(
            history=rows,
            min=format(min(recent), "f") if recent else None,
            max=format(max(recent), "f") if recent else None,
        )
    )


def amount_check(rule, value, actual, accounts):
    if rule["amount"] != "varies":
        return None
    # Six payments reflect recent variation. The wide range asks only about outliers.
    recent = [
        Decimal(history_amount(e, accounts))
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


# Codes that are also words, as in scripts/formatting.mjs.
WORD_CODES = frozenset("all bob cop cup gel mad mop pen ron sos top try".split())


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
    ledger_codes = {meta.get("currency") for meta in accounts.values()}
    explicit = {
        token.upper()
        for token in re.findall(r"(?a:\b[A-Za-z]{3}\b)", text)
        if token.upper() in ledger_codes
        or (
            token.upper() in commodities
            and (token.isupper() or token.lower() not in WORD_CODES)
        )
    }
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


def _build_candidate_rule(
    entry,
    history,
    removal,
    accounts,
    today,
    today_date,
    text,
    billing_period,
    points,
):
    typed = _words_frozen(text) if text else frozenset()
    subscription = bool(
        billing_period or typed & {"subscription", "membership", "renewal"}
    ) and not any(w.startswith("cancel") for w in typed)
    entry_date = entry["date"]
    previous = max(
        (e for e in history if e["date"] < entry_date),
        key=lambda e: e["date"],
        default=None,
    )
    if removal and not previous:
        return None
    if not subscription and not previous:
        return None
    entry_day = date.fromisoformat(entry_date)
    if previous:
        prev_day = date.fromisoformat(previous["date"])
        days = (entry_day - prev_day).days
        consecutive = (
            entry_day.year - prev_day.year
        ) * 12 + entry_day.month - prev_day.month == 1
    else:
        days = 0
        consecutive = False
    # A plausible monthly gap allows billing shifts. Recent history keeps old patterns from reactivating.
    recent = 0 <= (today_date - entry_day).days <= 40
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
    postings = (
        deepcopy(entry["postings"])
        if not points
        else deepcopy([p for p in entry["postings"] if p["commodity"] not in points])
    )
    for p in postings:
        p["assert"] = None
    rule = new_rule(
        id=secrets.token_hex(8),
        date=entry_date,
        status="confirmed",
        description=entry["description"],
        schedule={
            "every": every,
            "from": entry_date,
            "interval": interval,
            "anchor-day": None,
        },
        origin=origin,
        created=today,
        postings=postings,
    )
    rule = advance(rule, entry_date)
    if automatic:
        for later in sorted(
            (e for e in history if e["date"] > entry_date), key=lambda e: e["date"]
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


def candidate(
    entry, actual, rules, accounts, settings, today, text="", *, billing_period=None
):
    """Return a new rule or a weaker suggestion; never writes or calls an agent."""
    if entry["status"] != "confirmed":
        return None
    memo = _PASS.get()
    points, investments, payers, points_accts = _acct_info(accounts, memo)
    entry_ident = (
        identity(entry, accounts)
        if memo is not None
        else _identity_fast(entry, points, investments, payers, points_accts)
    )
    if not entry_ident:
        return None
    removed_evidence = {
        eid
        for rule in rules
        if rule["lifecycle"] == "removed"
        for eid in rule["removal"]["entry-ids"]
    }
    if entry["id"] in removed_evidence:
        return None
    main_tuple = entry_ident[0]
    main_accounts = set(main_tuple)
    for r in rules:
        if active(r):
            r_main = _main_postings_fast(r, points, investments)
            if any(p["account"] in main_accounts for p in r_main):
                return None
    e_words = _payee_words(entry["description"])
    removed_matches = []
    for r in rules:
        life = r["lifecycle"]
        if life not in ("paused", "ended", "removed"):
            continue
        if not (e_words and (e_words & _payee_words(r["description"]))):
            continue
        r_ident = _identity_fast(r, points, investments, payers, points_accts)
        if r_ident is not None:
            matched = entry_ident == r_ident
        else:
            r_main = _main_postings_fast(r, points, investments)
            matched = bool(r_main) and main_tuple == tuple(
                sorted({p["account"] for p in r_main})
            )
        if not matched:
            continue
        if life in ("paused", "ended"):
            return None
        removed_matches.append(r)
    never_prefixes = settings.get("never-automatic", [])
    if never_prefixes and any(
        acct == prefix or acct.startswith(prefix + ":")
        for prefix in never_prefixes
        for acct in main_tuple
    ):
        return None
    removal = (
        max(removed_matches, key=lambda r: r["removal"]["date"])
        if removed_matches
        else None
    )
    if removal and entry["date"] <= removal["removal"]["date"]:
        return None
    removal_date = removal["removal"]["date"] if removal else None
    removal_ids = set(removal["removal"]["entry-ids"]) if removal else frozenset()
    entry_id = entry["id"]
    entry_date = entry["date"]
    entry_amt = _amounts_fast(entry, points, investments)
    history = []
    if e_words and entry_amt:
        for e in actual:
            if (
                e["id"] == entry_id
                or e["date"] == entry_date
                or e["status"] != "confirmed"
                or e["id"] in removed_evidence
            ):
                continue
            if removal_date is not None and (
                e["date"] <= removal_date or e["id"] in removal_ids
            ):
                continue
            if not (e_words & _payee_words(e["description"])):
                continue
            other_ident = (
                identity(e, accounts)
                if memo is not None
                else _identity_fast(e, points, investments, payers, points_accts)
            )
            if other_ident != entry_ident:
                continue
            other_amt = _amounts_fast(e, points, investments)
            ok = (
                _within_ten_amounts(entry_amt, other_amt)
                if e["date"] < entry_date
                else _within_ten_amounts(other_amt, entry_amt)
            )
            if ok:
                history.append(e)
    return _build_candidate_rule(
        entry,
        history,
        removal,
        accounts,
        today,
        date.fromisoformat(today),
        text,
        billing_period,
        points,
    )


def _ident_index(actual, accounts, memo):
    if memo is not None:
        key = ("ident_index", id(actual), id(accounts))
        hit = memo.get(key)
        if hit is not None and hit[0] is actual and hit[1] is accounts:
            return hit[2]
    points, investments, payers, points_accts = _acct_info(accounts, memo)
    entry_idents = {}
    by_ident = {}
    by_main = {}
    acct_id = id(accounts)
    for entry in actual:
        eid = id(entry)
        if memo is not None:
            mkey = ("identity", eid, acct_id)
            mhit = memo.get(mkey)
            if mhit is not None and mhit[0] is entry and mhit[1] is accounts:
                ident = mhit[2]
            else:
                ident = _identity_fast(entry, points, investments, payers, points_accts)
                memo[mkey] = (entry, accounts, ident)
        else:
            ident = _identity_fast(entry, points, investments, payers, points_accts)
        if ident is not None:
            entry_idents[eid] = ident
            by_ident.setdefault(ident, []).append(entry)
            by_main.setdefault(ident[0], []).append(entry)
    index = (entry_idents, by_ident, by_main)
    if memo is not None:
        memo[("ident_index", id(actual), id(accounts))] = (actual, accounts, index)
    return index


def detect(actual, rules, accounts, settings, today):
    memo = _PASS.get()
    points, investments, payers, points_accts = _acct_info(accounts, memo)
    entry_idents, by_ident, _ = _ident_index(actual, accounts, memo)

    removed_evidence = {
        eid
        for rule in rules
        if rule["lifecycle"] == "removed"
        for eid in rule["removal"]["entry-ids"]
    }
    active_main_accounts = {
        p["account"]
        for r in rules
        if active(r)
        for p in _main_postings_fast(r, points, investments)
    }

    paused_by_ident = {}
    paused_by_main = {}
    removed_by_ident = {}
    removed_by_main = {}
    for r in rules:
        life = r["lifecycle"]
        if life not in ("paused", "ended", "removed"):
            continue
        r_words = _payee_words(r["description"])
        if not r_words:
            continue
        r_ident = _identity_fast(r, points, investments, payers, points_accts)
        if r_ident is not None:
            if life == "removed":
                removed_by_ident.setdefault(r_ident, []).append((r, r_words))
            else:
                paused_by_ident.setdefault(r_ident, []).append(r_words)
        else:
            r_main = _main_postings_fast(r, points, investments)
            if r_main:
                mt = tuple(sorted({p["account"] for p in r_main}))
                if life == "removed":
                    removed_by_main.setdefault(mt, []).append((r, r_words))
                else:
                    paused_by_main.setdefault(mt, []).append(r_words)

    never_prefixes = tuple(settings.get("never-automatic", ()))
    never_cache = {}
    confirmed_by_ident = {}
    for ident, bucket in by_ident.items():
        if removed_evidence:
            filtered = [
                e
                for e in bucket
                if e["status"] == "confirmed" and e["id"] not in removed_evidence
            ]
        else:
            filtered = [e for e in bucket if e["status"] == "confirmed"]
        if filtered:
            confirmed_by_ident[ident] = filtered

    today_date = date.fromisoformat(today)
    amounts_cache = {}
    suggested_idents = set()
    made, suggestions = [], []

    for entry in sorted(actual, key=lambda e: e["date"], reverse=True):
        if entry["status"] != "confirmed":
            continue
        ident = entry_idents.get(id(entry))
        if ident is None:
            continue
        entry_id = entry["id"]
        if removed_evidence and entry_id in removed_evidence:
            continue
        main_tuple = ident[0]
        if any(a in active_main_accounts for a in main_tuple):
            continue
        if never_prefixes:
            blocked = False
            for a in main_tuple:
                flag = never_cache.get(a)
                if flag is None:
                    flag = any(
                        a == prefix or a.startswith(prefix + ":")
                        for prefix in never_prefixes
                    )
                    never_cache[a] = flag
                if flag:
                    blocked = True
                    break
            if blocked:
                continue
        entry_date = entry["date"]
        if (
            ident in suggested_idents
            and (today_date - date.fromisoformat(entry_date)).days > 40
        ):
            continue
        bucket = confirmed_by_ident.get(ident)
        if not bucket or len(bucket) < 2:
            continue
        e_words = _payee_words(entry["description"])
        if not e_words:
            continue
        if paused_by_ident or paused_by_main:
            if any(e_words & rw for rw in paused_by_ident.get(ident, ())) or any(
                e_words & rw for rw in paused_by_main.get(main_tuple, ())
            ):
                continue
        removal = None
        if removed_by_ident or removed_by_main:
            matched_removed = [
                r for r, rw in removed_by_ident.get(ident, ()) if e_words & rw
            ]
            if main_tuple in removed_by_main:
                matched_removed.extend(
                    r for r, rw in removed_by_main[main_tuple] if e_words & rw
                )
            if matched_removed:
                removal = max(matched_removed, key=lambda r: r["removal"]["date"])
                if entry_date <= removal["removal"]["date"]:
                    continue
        eid = id(entry)
        e_amt = amounts_cache.get(eid)
        if e_amt is None:
            e_amt = amounts_cache[eid] = _amounts_fast(entry, points, investments)
        if not e_amt:
            continue
        removal_date = removal["removal"]["date"] if removal else None
        removal_ids = set(removal["removal"]["entry-ids"]) if removal else frozenset()
        history = []
        for other in bucket:
            if other["id"] == entry_id or other["date"] == entry_date:
                continue
            if removal_date is not None and (
                other["date"] <= removal_date or other["id"] in removal_ids
            ):
                continue
            if not (e_words & _payee_words(other["description"])):
                continue
            oid = id(other)
            o_amt = amounts_cache.get(oid)
            if o_amt is None:
                o_amt = amounts_cache[oid] = _amounts_fast(other, points, investments)
            ok = (
                _within_ten_amounts(e_amt, o_amt)
                if other["date"] < entry_date
                else _within_ten_amounts(o_amt, e_amt)
            )
            if ok:
                history.append(other)
        if not history:
            continue
        found = _build_candidate_rule(
            entry, history, removal, accounts, today, today_date, "", None, points
        )
        if found:
            if found["automatic"]:
                made.append(found["rule"])
                active_main_accounts.update(main_tuple)
            elif ident not in suggested_idents:
                suggested_idents.add(ident)
                suggestions.append(found)
    return made, suggestions


def stale_rules(actual, rules, accounts):
    active_rules = [rule for rule in rules if active(rule)]
    if not active_rules:
        return []
    memo = _PASS.get()
    points, investments, payers, points_accts = _acct_info(accounts, memo)
    _, by_ident, by_main = _ident_index(actual, accounts, memo)
    result = []
    for rule in active_rules:
        rule_ident = _identity_fast(rule, points, investments, payers, points_accts)
        if rule_ident is not None:
            pool = by_ident.get(rule_ident, ())
        else:
            rule_main = _main_postings_fast(rule, points, investments)
            if not rule_main:
                continue
            pool = by_main.get(tuple(sorted({p["account"] for p in rule_main})), ())
        if not pool:
            continue
        rule_id = rule["id"]
        rule_date = rule["date"]
        best = None
        best_date = None
        for entry in pool:
            link = entry["rule"]
            # A linked payment counts for the due date it names, however late it was paid.
            pd = link["occurrence"] if link and link["id"] == rule_id else entry["date"]
            if pd >= rule_date and (best_date is None or pd > best_date):
                best = entry
                best_date = pd
        if best is not None:
            result.append((rule, best))
    return result
