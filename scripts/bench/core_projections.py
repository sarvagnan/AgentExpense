"""Python reference projections used by the format 2 benchmark and parity tests."""

from decimal import Decimal
from functools import cached_property

from store import entries, load
from ledger_manifest import read_manifest
from lookups import LookupStore


class PythonProjections:
    def __init__(self, root):
        self.root = root
        self.documents = load(root)
        self.accounts = self.documents[root / "data/accounts.json"]["accounts"]
        self.rules = self.documents[root / "data/forecast.json"]

    def entries(self):
        return entries(self.documents)

    def entry(self, identity):
        return next(
            (entry for entry in self.entries() if entry["id"] == identity), None
        )

    def postings(self):
        for entry in self.entries():
            for posting in entry["postings"]:
                yield entry, posting

    def account_metadata(self, account):
        return self.accounts.get(account)

    def account_balance(self, account, commodity):
        return format(
            sum(
                (
                    Decimal(p["amount"])
                    for _, p in self.postings()
                    if p["account"] == account and p["commodity"] == commodity
                ),
                Decimal(0),
            ),
            "f",
        )

    def histories(self, account=None):
        balances, histories = {}, {}
        for entry, posting in self.postings():
            name = posting["account"]
            if account is not None and name != account:
                continue
            key = name, posting["commodity"]
            balance = balances[key] = balances.get(key, Decimal(0)) + Decimal(
                posting["amount"]
            )
            histories.setdefault(name, []).append(
                dict(
                    entry_id=entry["id"],
                    date=entry["date"],
                    posting=posting,
                    running_balance=format(balance, "f"),
                )
            )
        return histories

    def posting_history(self, account):
        return self.histories(account).get(account, [])

    def balances(self):
        balances = {}
        for _, posting in self.postings():
            totals = balances.setdefault(posting["account"], {})
            code = posting["commodity"]
            totals[code] = totals.get(code, Decimal(0)) + Decimal(posting["amount"])
        return {
            name: {code: format(amount, "f") for code, amount in totals.items()}
            for name, totals in balances.items()
        }

    def commodity_balances(self):
        totals = {}
        for _, posting in self.postings():
            code = posting["commodity"]
            totals[code] = totals.get(code, Decimal(0)) + Decimal(posting["amount"])
        return {code: format(amount, "f") for code, amount in totals.items()}

    def balances_on(self, account, day):
        totals = {}
        for entry, posting in self.postings():
            if entry["date"] > day:
                break
            if posting["account"] == account:
                code = posting["commodity"]
                totals[code] = totals.get(code, Decimal(0)) + Decimal(posting["amount"])
        return {code: format(amount, "f") for code, amount in totals.items()}

    def list_accounts(self, contains="", limit=150, *, cutoff="9999-12-31", exclude=()):
        # Reuse the actual lookup formatter. Supply the same input from the
        # already-loaded documents so a warm run does not read the files again.
        lookup = LookupStore.__new__(LookupStore)
        lookup.DECLARED = self.accounts
        used = {p["account"] for _, p in self.postings()}
        visible = {
            p["account"]
            for e, p in self.postings()
            if e["date"] <= cutoff and e["id"] not in exclude
        }
        visible.update(p["account"] for rule in self.rules for p in rule["postings"])
        lookup.ACCOUNTS = [
            name for name in self.accounts if name in visible or name not in used
        ]
        return lookup.list_accounts(contains, limit)

    def rule_list(self):
        return [
            dict(rule, next_due=(rule["bill"] or {}).get("pay-by") or rule["date"])
            for rule in self.rules
        ]

    @cached_property
    def manifest(self):
        return read_manifest(self.root)

    def match_inputs(self):
        return self.rules, self.accounts, self.manifest
