//! Recurring payment effects for Add, Edit and statement Apply.

use std::collections::{BTreeMap, BTreeSet, HashMap};

use serde::Deserialize;
use serde_json::{Value, json};

use super::{Object, Refusal, string};
use crate::{
    documents::{day_parts, month_len},
    money::{DEFAULT_PRECISION, Decimal},
};

#[derive(Debug, Default, Deserialize)]
pub struct Ledger {
    pub actual: Vec<Value>,
    pub rules: Vec<Value>,
    accounts: Object,
    points: BTreeSet<String>,
    words: HashMap<String, Vec<String>>,
    /// For each rule, the payments the owner said are not its own.
    #[serde(default)]
    dismissed: HashMap<String, BTreeSet<String>>,
    #[serde(default)]
    never_automatic: Vec<String>,
    /// Due dates of each rule whose skip still stands.
    #[serde(default)]
    pub(in crate::commands) skipped: HashMap<String, BTreeSet<String>>,
}

#[derive(Debug, Deserialize)]
pub struct Addition {
    pub entry: Value,
    pub today: String,
    pub text: String,
    pub cadence: (String, u32),
    pub typed_words: Vec<String>,
    pub billed_cadence: bool,
    pub declined: Vec<String>,
    pub usual: Option<Usual>,
    pub rule_hash_matches: bool,
    pub update_rule: bool,
    pub statement: bool,
    pub pending: BTreeSet<String>,
}

#[derive(Debug, Deserialize)]
pub struct Usual {
    rule_id: String,
    occurrence: String,
    another_anyway: bool,
    remember_account: bool,
    update_rule: bool,
}

#[derive(Debug, Deserialize)]
pub struct Correction {
    pub before: Value,
    pub after: Value,
    pub bill_payments: BTreeSet<String>,
    pub ignored: BTreeSet<String>,
    /// Payments whose due date the owner chose.
    pub chosen: BTreeSet<String>,
    /// Where the rule returns when a chosen payment stops counting for it.
    pub due: Option<String>,
    /// The schedule from just before a payment that stops counting for the rule.
    pub released_schedule: Option<Value>,
}

/// A payment that leaves the ledger, for one of the rules it is linked to.
#[derive(Debug, Deserialize)]
pub struct Release {
    pub entry_id: String,
    pub link: Value,
    pub ignored: BTreeSet<String>,
    pub due: Option<String>,
    pub released_schedule: Option<Value>,
}

pub const PAYING_KINDS: &[&str] = &["bank", "card", "cash", "wallet"];
const ANCILLARY: &[&str] = &[
    "fee",
    "fees",
    "tax",
    "taxes",
    "discount",
    "discounts",
    "rounding",
];
pub const GENERIC: &[&str] = &[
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
];

/// Words for a kind of account, or for how a payment was made. Like `GENERIC`, and like the
/// paying account's own name, they never say who was paid.
pub const PAYMENT_WORDS: &[&str] = &[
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
    "upi",
    "debit",
    "transfer",
    "autopay",
];

pub(in crate::commands) fn rows(value: &Value) -> &[Value] {
    value.as_array().map_or(&[], Vec::as_slice)
}

fn number(value: &Value) -> Decimal {
    Decimal::parse(string(value)).unwrap_or_default()
}

fn compare(a: &Decimal, b: &Decimal) -> std::cmp::Ordering {
    let difference = a.add(&b.clone().negate());
    match (difference.is_negative(), difference.is_zero()) {
        (_, true) => std::cmp::Ordering::Equal,
        (true, false) => std::cmp::Ordering::Less,
        _ => std::cmp::Ordering::Greater,
    }
}

// Python's max() keeps the first item on a tie.
fn first_max_by_key<T, K: Ord>(
    items: impl IntoIterator<Item = T>,
    key: impl Fn(&T) -> K,
) -> Option<T> {
    items.into_iter().fold(None, |best, item| {
        if best.as_ref().is_none_or(|old| key(&item) > key(old)) {
            Some(item)
        } else {
            best
        }
    })
}

impl Ledger {
    fn words(&self, text: &str) -> &[String] {
        self.words.get(text).map_or(&[], Vec::as_slice)
    }

    fn kind(&self, account: &Value) -> &str {
        string(&self.accounts[string(account)]["kind"])
    }

    fn postings<'a>(&'a self, item: &'a Value) -> impl Iterator<Item = (usize, &'a Value)> {
        rows(&item["postings"])
            .iter()
            .enumerate()
            .filter(|(_, p)| !self.points.contains(string(&p["commodity"])))
    }

    fn main<'a>(&'a self, item: &'a Value) -> impl Iterator<Item = (usize, &'a Value)> {
        self.postings(item).filter(|(_, p)| {
            let account = string(&p["account"]);
            number(&p["amount"]).is_positive()
                && (self.kind(&p["account"]) == "investment"
                    || account == "Expenses"
                    || account.strip_prefix("Expenses:").is_some_and(|tail| {
                        !self
                            .words(tail)
                            .iter()
                            .any(|word| ANCILLARY.contains(&word.as_str()))
                    }))
        })
    }

    fn payer(&self, item: &Value) -> Option<usize> {
        let postings = rows(&item["postings"]);
        if postings
            .iter()
            .any(|p| self.kind(&p["account"]) == "points" && !p["cost"].is_null())
        {
            return None;
        }
        let mut paying = postings.iter().enumerate().filter(|(_, p)| {
            PAYING_KINDS.contains(&self.kind(&p["account"])) && number(&p["amount"]).is_negative()
        });
        let (index, _) = paying.next()?;
        paying.next().is_none().then_some(index)
    }

    fn placeholder(&self, rule: &Value) -> Option<usize> {
        self.payer(rule).or_else(|| {
            rows(&rule["postings"])
                .iter()
                .position(|p| number(&p["amount"]).is_negative())
        })
    }

    fn destinations<'a>(&'a self, item: &'a Value) -> BTreeSet<&'a str> {
        self.main(item)
            .map(|(_, p)| string(&p["account"]))
            .collect()
    }

    /// Whether a payment is between a rule's accounts, unless the owner said it isn't the rule's.
    fn same(&self, entry: &Value, rule: &Value) -> bool {
        let dismissed = self.dismissed.get(string(&rule["id"]));
        if dismissed.is_some_and(|ids| ids.contains(string(&entry["id"]))) {
            return false;
        }
        let Some(index) = self.payer(entry) else {
            return false;
        };
        let destinations = self.destinations(entry);
        !destinations.is_empty()
            && destinations == self.destinations(rule)
            && self.payer(rule).is_none_or(|payer| {
                rule["postings"][payer]["account"] == entry["postings"][index]["account"]
            })
    }

    /// Whether a payment without a link counts for its nearest due date, as when the owner
    /// matches saved payments (`due_choices` in the server).
    fn counts(&self, entry: &Value, rule: &Value) -> bool {
        entry["rule"].is_null()
            && entry["status"] == "confirmed"
            && self.same(entry, rule)
            && self.payee(entry, rule)
    }

    /// Whether only the category of a payment differs.
    fn recategorised(&self, before: &Value, after: &Value) -> bool {
        let uncategorised = |entry: &Value| {
            let mut entry = entry.clone();
            for posting in entry["postings"].as_array_mut().into_iter().flatten() {
                if self.kind(&posting["account"]).is_empty() {
                    posting["account"] = Value::Null;
                }
            }
            entry
        };
        before["date"] == after["date"]
            && before["description"] == after["description"]
            && same_postings(&uncategorised(before), &uncategorised(after))
    }

    /// The words of a description that can say who was paid. The paying account's own name
    /// often ends a description, so an unrelated payment from it would match. A name made only
    /// of such words, like "Loan", keeps them.
    fn payee_words<'a>(&'a self, item: &'a Value) -> BTreeSet<&'a str> {
        let payer = self
            .payer(item)
            .map(|index| string(&item["postings"][index]["account"]));
        let named: BTreeSet<&str> = payer
            .into_iter()
            .flat_map(|name| {
                let meta = &self.accounts[name];
                [name, string(&meta["label"])]
                    .into_iter()
                    .chain(rows(&meta["aliases"]).iter().map(string))
            })
            .flat_map(|text| self.words(text))
            .map(String::as_str)
            .collect();
        let words = self.words(string(&item["description"])).iter();
        let words: BTreeSet<_> = words
            .map(String::as_str)
            .filter(|word| !GENERIC.contains(word))
            .collect();
        let payee: BTreeSet<_> = words
            .iter()
            .copied()
            .filter(|word| !PAYMENT_WORDS.contains(word) && !named.contains(word))
            .collect();
        if payee.is_empty() { words } else { payee }
    }

    fn payee(&self, one: &Value, two: &Value) -> bool {
        !self.payee_words(one).is_disjoint(&self.payee_words(two))
    }

    fn simple(&self, rule: &Value) -> Option<(usize, usize)> {
        let payer = self.payer(rule)?;
        let mut main = self.main(rule);
        let (destination, p) = main.next()?;
        let payment = &rule["postings"][payer];
        (main.next().is_none()
            && self.postings(rule).count() == 2
            && self
                .postings(rule)
                .all(|(_, p)| p["cost"].is_null() && p["assert"].is_null())
            && p["commodity"] == payment["commodity"]
            && number(&p["amount"]).equals(&number(&payment["amount"]).minus(DEFAULT_PRECISION)))
        .then_some((destination, payer))
    }

    pub(super) fn commodity<'a>(&'a self, rule: &'a Value) -> &'a str {
        self.main(rule)
            .next()
            .map_or("", |(_, posting)| string(&posting["commodity"]))
    }

    fn totals<'a>(&'a self, item: &'a Value) -> BTreeMap<&'a str, Decimal> {
        let mut totals: BTreeMap<_, Decimal> = BTreeMap::new();
        for (_, p) in self.main(item) {
            let cost = &p["cost"];
            let mut amount = number(&p["amount"]);
            let mut code = string(&p["commodity"]);
            if self.kind(&p["account"]) == "investment" && !cost.is_null() {
                code = string(&cost["commodity"]);
                let price = number(&cost["amount"]);
                amount = if cost["per"] == "unit" {
                    price.multiply(&amount).rounded(DEFAULT_PRECISION)
                } else {
                    price
                };
            }
            let total = totals.entry(code).or_default();
            *total = total.add(&amount).rounded(DEFAULT_PRECISION);
        }
        totals
    }

    // Only history accepts a converted expense. Keep the rule itself simple
    // and use the actual debit, never the foreign quantity or a fresh rate.
    fn settlement(&self, entry: &Value) -> Option<usize> {
        if let Some((_, payer)) = self.simple(entry) {
            return Some(payer);
        }
        let payer = self.payer(entry)?;
        let debit = &entry["postings"][payer];
        let (_, expense) = self.main(entry).next()?;
        (self.postings(entry).count() == 2
            && self.kind(&expense["account"]) != "investment"
            && expense["commodity"] != debit["commodity"]
            && expense["cost"]["commodity"] == debit["commodity"]
            && debit["cost"].is_null()
            && debit["assert"].is_null()
            && expense["assert"].is_null())
        .then_some(payer)
    }

    fn history(&self, rule: &Value, actual: &[Value], limit: usize) -> Vec<Decimal> {
        let mut matched: Vec<_> = actual
            .iter()
            .filter_map(|entry| {
                let link = &entry["rule"];
                let linked = link["id"] == rule["id"];
                if entry["status"] != "confirmed" && !linked {
                    return None;
                }
                let posting = &entry["postings"][self.settlement(entry)?];
                (posting["commodity"] == self.commodity(rule)
                    && (linked
                        || link.is_null() && self.same(entry, rule) && self.payee(entry, rule)))
                .then(|| (string(&entry["date"]), number(&posting["amount"]).negate()))
            })
            .collect();
        matched.sort_by_key(|(date, _)| *date);
        matched
            .into_iter()
            .rev()
            .take(limit)
            .map(|(_, amount)| amount)
            .collect()
    }

    pub(super) fn estimate(&self, rule: &mut Value, actual: &[Value]) -> Result<(), Refusal> {
        if rule["amount"] != "varies" {
            return Ok(());
        }
        let (destination, payer) = self.simple(rule).ok_or_else(|| {
            Refusal::new(
                "varying_postings",
                "Only simple two-posting payments in one currency can vary",
            )
        })?;
        let mut amounts = self.history(rule, actual, 3);
        amounts.sort_by(compare);
        let mut text = match amounts.as_slice() {
            [] => return Ok(()),
            [one] | [_, one, _] => one.fixed(),
            [one, two] => median_pair(one, two),
            _ => unreachable!(),
        };
        if !text.contains('.') {
            text.push_str(".00");
        }
        rule["postings"][destination]["amount"] = json!(text);
        rule["postings"][payer]["amount"] = json!(format!("-{text}"));
        Ok(())
    }

    pub fn amount_check(&self, rule: &Value, amount: &Value) -> Value {
        if rule["amount"] != "varies" {
            return Value::Null;
        }
        let recent = self.history(rule, &self.actual, 6);
        let Some(min) = recent.iter().min_by(|a, b| compare(a, b)) else {
            return Value::Null;
        };
        let max = recent.iter().rev().max_by(|a, b| compare(a, b)).unwrap();
        let value = number(amount);
        let upper = max
            .multiply(&Decimal::parse("2").unwrap())
            .rounded(DEFAULT_PRECISION);
        if compare(&value, &upper).is_gt() || compare(&value, &half(min)).is_lt() {
            json!({"amount": value.fixed(), "min": min.fixed(), "max": max.fixed(), "currency": self.commodity(rule)})
        } else {
            Value::Null
        }
    }

    fn close_amount(&self, later: &Value, earlier: &Value) -> bool {
        let a = self.totals(later);
        let b = self.totals(earlier);
        !a.is_empty()
            && a.keys().eq(b.keys())
            && a.iter().all(|(code, amount)| {
                let diff = amount
                    .add(&b[code].minus(DEFAULT_PRECISION))
                    .rounded(DEFAULT_PRECISION);
                let diff = if diff.is_negative() {
                    diff.negate()
                } else {
                    diff
                };
                compare(
                    &diff,
                    &b[code]
                        .multiply(&Decimal::parse("0.1").unwrap())
                        .rounded(DEFAULT_PRECISION),
                )
                .is_le()
            })
    }

    /// The payments that still count without this one.
    fn others(&self, id: &str, ignored: &BTreeSet<String>) -> Vec<&Value> {
        self.actual
            .iter()
            .filter(|e| e["id"] != id && !ignored.contains(string(&e["id"])))
            .collect()
    }

    pub(super) fn covered(&self, rule: &Value) -> BTreeSet<String> {
        self.actual
            .iter()
            .filter(|e| self.same(e, rule))
            .map(|e| string(&e["id"]).to_owned())
            .chain(
                rows(&rule["origin"]["entry-ids"])
                    .iter()
                    .map(|id| string(id).to_owned()),
            )
            .collect()
    }
}

fn median_pair(one: &Decimal, two: &Decimal) -> String {
    let sum = one.add(two).rounded(DEFAULT_PRECISION);
    let exact = sum.multiply(&Decimal::parse("0.5").unwrap());
    let mut value = exact.clone().rounded(DEFAULT_PRECISION).fixed();
    // A division with an even coefficient keeps the sum's scale. A significant
    // digit already removed by context rounding needs no further adjustment.
    if value.ends_with('0') && value.contains('.') && value == exact.fixed() {
        value.pop();
    }
    value
}

fn half(value: &Decimal) -> Decimal {
    value
        .multiply(&Decimal::parse("0.5").unwrap())
        .rounded(DEFAULT_PRECISION)
}

#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
struct Day(u32, u32, u32);

impl Day {
    fn parse(value: &Value) -> Result<Self, Refusal> {
        let (year, month, day) = day_parts(string(value)).ok_or_else(super::missing_facts)?;
        Ok(Self(year, month, day))
    }

    fn month(self) -> i64 {
        i64::from(self.0) * 12 + i64::from(self.1) - 1
    }

    fn ordinal(self) -> i64 {
        let past_years = i64::from(self.0 - 1);
        365 * past_years + past_years / 4 - past_years / 100
            + past_years / 400
            + (1..self.1)
                .map(|m| i64::from(month_len(self.0, m)))
                .sum::<i64>()
            + i64::from(self.2)
    }

    fn value(self) -> Value {
        json!(format!("{:04}-{:02}-{:02}", self.0, self.1, self.2))
    }
}

// A larger step can have only one occurrence in the supported calendar.
const MONTH_LIMIT: i64 = 10_000 * 12;

struct Schedule {
    start: Day,
    step: i64,
    anchor: u32,
}

impl Schedule {
    fn from_rule(rule: &Value) -> Result<Self, Refusal> {
        let schedule = &rule["schedule"];
        let start = Day::parse(&schedule["from"])?;
        let interval = schedule["interval"].as_i64().unwrap_or(MONTH_LIMIT).max(1);
        let unit = if schedule["every"] == "year" { 12 } else { 1 };
        let step = interval.saturating_mul(unit).min(MONTH_LIMIT);
        Ok(Self {
            start,
            step,
            anchor: schedule["anchor-day"]
                .as_u64()
                .map_or(start.2, |day| day as u32),
        })
    }

    fn occurrence(&self, index: i64) -> Result<Day, Refusal> {
        let months = index
            .checked_mul(self.step)
            .and_then(|delta| self.start.month().checked_add(delta))
            .filter(|month| (12..MONTH_LIMIT).contains(month))
            .ok_or_else(super::missing_facts)?;
        let (year, month) = ((months / 12) as u32, (months % 12 + 1) as u32);
        Ok(Day(year, month, self.anchor.min(month_len(year, month))))
    }

    fn period(&self, day: Day) -> Result<Day, Refusal> {
        let index = (day.month() - self.start.month()).div_euclid(self.step);
        if self.start.month() + index * self.step < 12 {
            return self.occurrence(index + 1);
        }
        let bucket = self.occurrence(index)?;
        if day >= self.start || day == bucket {
            return Ok(bucket);
        }
        let previous = index - i64::from(day < bucket);
        let following = self.occurrence(previous + 1)?;
        if self.start.month() + previous * self.step < 12 {
            return Ok(following);
        }
        let until_due = following.ordinal() - day.ordinal();
        if until_due <= 3 || until_due < day.ordinal() - self.occurrence(previous)?.ordinal() {
            Ok(following)
        } else {
            self.occurrence(previous)
        }
    }

    /// The due date after the one that `day` belongs to.
    fn following(&self, day: Day) -> Result<Day, Refusal> {
        let due = self.period(day)?;
        self.occurrence((due.month() - self.start.month()).div_euclid(self.step) + 1)
    }

    fn advance(&self, rule: &mut Value, through: Day) -> Result<(), Refusal> {
        let index = (through.month() - self.start.month())
            .div_euclid(self.step)
            .max(0);
        let bucket = self.occurrence(index)?;
        let next = if bucket <= through {
            self.occurrence(index + 1)?
        } else {
            bucket
        };
        rule["schedule"]["anchor-day"] = json!(self.anchor);
        set_date(rule, next.value());
        Ok(())
    }
}

fn set_date(rule: &mut Value, date: Value) {
    rule["date"] = date.clone();
    rule["schedule"]["from"] = date;
}

pub(in crate::commands) fn restore_schedule(rule: &mut Value, schedule: Value) {
    rule["date"] = schedule["from"].clone();
    rule["schedule"] = schedule;
}

impl Ledger {
    /// A payment that moves a rule never makes a skipped date due again.
    pub(in crate::commands) fn step_past_skips(&self, rule: &mut Value) -> Result<(), Refusal> {
        let Some(skipped) = self.skipped.get(string(&rule["id"])) else {
            return Ok(());
        };
        while skipped.contains(string(&rule["date"])) {
            let due = Day::parse(&rule["date"])?;
            Schedule::from_rule(rule)?.advance(rule, due)?;
        }
        Ok(())
    }

    /// Takes a payment away from its rule: its own due date becomes due again, unless
    /// another payment covers that date or payments after it already passed it. Returns
    /// whether one did. `others` are the payments that still count.
    fn release(
        &self,
        rule: &mut Value,
        link: &Value,
        others: &[&Value],
        due: Option<String>,
        schedule: Option<Value>,
    ) -> Result<bool, Refusal> {
        if others.iter().any(|e| e["rule"] == *link) {
            return Ok(true);
        }
        let held = rule.clone();
        if let Some(due) = due {
            set_date(rule, json!(due));
        } else if let Some(schedule) = schedule {
            restore_schedule(rule, schedule);
        } else if others.iter().any(|e| {
            e["rule"]["id"] == link["id"]
                && string(&e["rule"]["occurrence"]) > string(&link["occurrence"])
        }) {
            return Ok(true);
        } else {
            let due = json!(string(&rule["date"]).min(string(&link["occurrence"])));
            set_date(rule, due);
            let due = Schedule::from_rule(rule)?.occurrence(0)?;
            set_date(rule, due.value());
        }
        self.settle(rule, &held, link, others, false)
    }

    /// A changed payment never sends its rule back to a due date that the payments still
    /// counting for the rule have passed: the first date after them is the earliest. A
    /// skipped date stays skipped. `link` is the changed payment's: one without a link for
    /// that same due date does not pay it. `stays` says it still pays the date it paid before,
    /// so nothing became unpaid. Returns whether such payments moved the rule on.
    fn settle(
        &self,
        rule: &mut Value,
        held: &Value,
        link: &Value,
        others: &[&Value],
        stays: bool,
    ) -> Result<bool, Refusal> {
        let due = Day::parse(&rule["date"])?;
        let mut passed = None;
        if due < Day::parse(&held["date"])? {
            let (returned, schedule) = (Schedule::from_rule(rule)?, Schedule::from_rule(held)?);
            let own = schedule.period(Day::parse(&link["occurrence"])?)?;
            for entry in others {
                let paid = if entry["rule"]["id"] == rule["id"] {
                    Day::parse(&entry["rule"]["occurrence"])?
                } else if self.counts(entry, held) {
                    // One nearest the date the rule waits for proves nothing about earlier dates.
                    let paid = schedule.period(Day::parse(&entry["date"])?)?;
                    if paid == own || !stays && paid >= Day::parse(&held["date"])? {
                        continue;
                    }
                    paid
                } else {
                    continue;
                };
                // The two schedules can name different days for one due date.
                if returned.period(paid)? >= due {
                    passed = passed.max(Some(schedule.following(paid)?));
                }
            }
        }
        if let Some(next) = passed {
            let next = next.min(Day::parse(&held["date"])?);
            rule["schedule"] = held["schedule"].clone();
            set_date(rule, next.value());
        }
        if rule["date"] != held["date"] {
            self.step_past_skips(rule)?;
        }
        Ok(passed.is_some())
    }

    fn candidate(
        &self,
        entry: &Value,
        rules: &[Value],
        today: &Value,
        text: &str,
        cadence: (&str, u32),
        next_id: &mut impl FnMut() -> Result<String, Refusal>,
    ) -> Result<Option<(Value, bool)>, Refusal> {
        let destinations = self.destinations(entry);
        if entry["status"] != "confirmed" || destinations.is_empty() || self.payer(entry).is_none()
        {
            return Ok(None);
        }
        let removed: Vec<_> = rules
            .iter()
            .filter(|r| r["lifecycle"] == "removed")
            .collect();
        let removed_ids: BTreeSet<_> = removed
            .iter()
            .flat_map(|r| rows(&r["removal"]["entry-ids"]).iter().map(string))
            .collect();
        if removed_ids.contains(string(&entry["id"]))
            || rules.iter().any(|r| {
                r["lifecycle"] == "active" && !destinations.is_disjoint(&self.destinations(r))
            })
            || rules.iter().any(|r| {
                matches!(string(&r["lifecycle"]), "paused" | "ended")
                    && self.same(entry, r)
                    && self.payee(entry, r)
            })
            || self.never_automatic.iter().any(|prefix| {
                destinations.iter().any(|account| {
                    *account == prefix
                        || account
                            .strip_prefix(prefix)
                            .is_some_and(|tail| tail.starts_with(':'))
                })
            })
        {
            return Ok(None);
        }
        let removal = first_max_by_key(
            removed
                .into_iter()
                .filter(|r| self.same(entry, r) && self.payee(entry, r)),
            |r| string(&r["removal"]["date"]),
        );
        let removed_on = removal.map_or("", |r| string(&r["removal"]["date"]));
        let day = string(&entry["date"]);
        if day <= removed_on {
            return Ok(None);
        }
        let history: Vec<_> = self
            .actual
            .iter()
            .filter(|e| {
                let date = string(&e["date"]);
                date != day
                    && date > removed_on
                    && e["id"] != entry["id"]
                    && !removed_ids.contains(string(&e["id"]))
                    && e["status"] == "confirmed"
                    && self.same(e, entry)
                    && self.payee(e, entry)
                    && if date < day {
                        self.close_amount(entry, e)
                    } else {
                        self.close_amount(e, entry)
                    }
            })
            .collect();
        let previous = first_max_by_key(
            history.iter().copied().filter(|e| string(&e["date"]) < day),
            |e| string(&e["date"]),
        );
        let subscription = !cadence.0.is_empty();
        if previous.is_none() && (!subscription || removal.is_some()) {
            return Ok(None);
        }
        let day = Day::parse(&entry["date"])?;
        let recent = (0..=40).contains(&(Day::parse(today)?.ordinal() - day.ordinal()));
        let consecutive = previous
            .map(|e| Day::parse(&e["date"]))
            .transpose()?
            .is_some_and(|old| {
                day.month() - old.month() == 1
                    && (25..=35).contains(&(day.ordinal() - old.ordinal()))
            });
        let automatic = subscription && removal.is_none() || recent && consecutive;
        let mut evidence = Vec::new();
        if let Some(previous) = previous {
            evidence.push(previous["id"].clone());
        }
        evidence.push(entry["id"].clone());
        let postings: Vec<_> = self
            .postings(entry)
            .map(|(_, p)| {
                let mut p = p.clone();
                p["assert"] = Value::Null;
                p
            })
            .collect();
        let mut rule = super::new_rule();
        rule["id"] = json!(next_id()?);
        rule["date"] = entry["date"].clone();
        rule["description"] = entry["description"].clone();
        rule["schedule"] = json!({"every": if subscription { cadence.0 } else { "month" },
                                "from": entry["date"], "interval": if subscription { cadence.1 } else { 1 },
                                "anchor-day": null});
        rule["origin"] = json!({"kind": if subscription { "subscription-words" } else { "monthly-history" },
                               "words": subscription.then_some(text), "entry-ids": evidence, "came-back": removal.is_some()});
        rule["created"] = today.clone();
        rule["postings"] = json!(postings);
        Schedule::from_rule(&rule)?.advance(&mut rule, day)?;
        if automatic {
            let mut later: Vec<_> = history
                .into_iter()
                .filter(|e| string(&e["date"]) > string(&entry["date"]))
                .collect();
            later.sort_by_key(|e| string(&e["date"]));
            for entry in later {
                let date = Day::parse(&entry["date"])?;
                let schedule = Schedule::from_rule(&rule)?;
                let through = date.max(schedule.period(date)?);
                if through >= Day::parse(&rule["date"])? {
                    schedule.advance(&mut rule, through)?;
                }
            }
        }
        Ok(Some((rule, automatic)))
    }

    pub fn detect(
        &self,
        today: &Value,
        next_id: &mut impl FnMut() -> Result<String, Refusal>,
    ) -> Result<(Vec<Value>, Vec<Value>), Refusal> {
        let mut entries: Vec<_> = self.actual.iter().collect();
        entries.sort_by_key(|e| std::cmp::Reverse(string(&e["date"])));
        let mut rules = self.rules.clone();
        let mut suggestions = Vec::new();
        for entry in entries {
            if let Some((mut rule, automatic)) =
                self.candidate(entry, &rules, today, "", ("", 1), next_id)?
            {
                if automatic {
                    rule["origin"]["kind"] = json!("history-pass");
                    rules.push(rule);
                } else if !suggestions.iter().any(|r| self.same(entry, r)) {
                    suggestions.push(rule);
                }
            }
        }
        Ok((rules, suggestions))
    }

    pub(super) fn catch_up(
        &self,
        rules: &mut [Value],
        id: Option<&str>,
        selected: Option<&BTreeSet<String>>,
    ) -> Result<(), Refusal> {
        for rule in rules.iter_mut().filter(|r| {
            r["lifecycle"] == "active"
                && id.is_none_or(|id| r["id"] == id)
                && selected.is_none_or(|ids| ids.contains(string(&r["id"])))
        }) {
            // A linked payment counts for the due date it names, however late it was paid.
            let through = |e: &Value| {
                Day::parse(if e["rule"]["id"] == rule["id"] {
                    &e["rule"]["occurrence"]
                } else {
                    &e["date"]
                })
            };
            let mut latest = Day::parse(&rule["date"])?;
            let mut found = false;
            for entry in self.actual.iter().filter(|e| self.same(e, rule)) {
                let date = through(entry)?;
                if date >= latest {
                    latest = date;
                    found = true;
                }
            }
            if found {
                Schedule::from_rule(rule)?.advance(rule, latest)?;
                self.step_past_skips(rule)?;
            }
        }
        Ok(())
    }
}

/// Computes the changed rule and payment fields on caller-owned documents.
/// Statement Apply can reuse this directly and retain its own audit and commit.
pub fn addition(
    ledger: &mut Ledger,
    input: Addition,
    next_id: &mut impl FnMut() -> Result<String, Refusal>,
) -> Result<Value, Refusal> {
    let mut entry = input.entry;
    let allowed = |rule: &Value| !input.declined.iter().any(|id| rule["id"] == *id);
    let position = if let Some(usual) = &input.usual {
        let (index, rule) = ledger
            .rules
            .iter()
            .enumerate()
            .find(|(_, rule)| {
                rule["id"] == usual.rule_id && rule["lifecycle"] == "active" && allowed(rule)
            })
            .ok_or_else(|| {
                Refusal::new(
                    "unavailable_rule",
                    "This rule is no longer available for this draft",
                )
            })?;
        if !input.rule_hash_matches {
            return Err(Refusal::new(
                "stale_rule",
                "The rule changed; choose Add as usual again",
            ));
        }
        if !usual.another_anyway {
            let schedule = Schedule::from_rule(rule)?;
            let occurrence = json!(usual.occurrence);
            for other in ledger.actual.iter().filter(|e| e["id"] != entry["id"]) {
                let link = &other["rule"];
                if link["id"] == rule["id"] && link["occurrence"] == occurrence
                    || link.is_null()
                        && ledger.same(other, rule)
                        && schedule.period(Day::parse(&other["date"])?)?.value() == occurrence
                {
                    return Err(Refusal::new(
                        "occupied_occurrence",
                        "This period already has a payment; choose Add another anyway",
                    ));
                }
            }
        }
        Some(index)
    } else {
        let mut matches = ledger.rules.iter().enumerate().filter(|(_, rule)| {
            rule["lifecycle"] == "active"
                && allowed(rule)
                && ledger.same(&entry, rule)
                && (rule["amount"] != "varies"
                    || ledger.simple(&entry).is_some()
                        && ledger.payee(&entry, rule)
                        && ledger.commodity(&entry) == ledger.commodity(rule))
        });
        let first = matches.next();
        first.filter(|_| matches.next().is_none()).map(|(i, _)| i)
    };

    let mut paid_bill = Value::Null;
    let mut billed = None;
    let position = position.filter(|index| {
        let rule = &ledger.rules[*index];
        if !input.statement || rule["bill"].is_null() {
            return true;
        }
        let Some((main, _)) = ledger.simple(&entry) else {
            return false;
        };
        if ledger.simple(rule).is_some()
            && ledger.payee(&entry, rule)
            && ledger.commodity(&entry) == ledger.commodity(rule)
            && number(&entry["postings"][main]["amount"]).equals(&number(&rule["bill"]["amount"]))
        {
            billed = Some(rule["bill"]["occurrence"].clone());
        }
        billed.is_some()
    });

    let mut changes = vec![];
    let mut resumes = vec![];
    let mut made = vec![];
    if let Some(index) = position {
        let old = &ledger.rules[index];
        let mut rule = old.clone();
        let day = Day::parse(&entry["date"])?;
        let schedule = Schedule::from_rule(&rule)?;
        let occurrence = if let Some(usual) = &input.usual {
            Day::parse(&json!(usual.occurrence))?
        } else if let Some(billed) = billed {
            Day::parse(&billed)?
        } else {
            schedule.period(day)?
        };
        entry["rule"] = json!({"id": rule["id"], "occurrence": occurrence.value()});
        let another = input.usual.as_ref().is_some_and(|u| u.another_anyway);
        let remember = input.usual.as_ref().is_some_and(|u| u.remember_account);
        let update = input
            .usual
            .as_ref()
            .map_or(input.update_rule, |u| u.update_rule);
        let totals = ledger.totals(&rule);
        let paid = ledger.totals(&entry);
        let price = update
            && rule["amount"] != "varies"
            && (totals.len() != paid.len()
                || totals
                    .iter()
                    .any(|(k, amount)| !paid.get(k).is_some_and(|new| new.equals(amount))));
        let early_move = price
            && !input.statement
            && day.ordinal() + 3 < occurrence.ordinal()
            && day.2 != occurrence.2
            && occurrence.value() == rule["date"]
            && rule["bill"].is_null()
            && matches!(string(&rule["schedule"]["every"]), "month" | "year");
        let moved = update
            && day.2 != occurrence.2
            && day.ordinal() > occurrence.ordinal() + 3
            && (rule["bill"].is_null() || rule["bill"]["occurrence"] == occurrence.value());
        if price {
            let selected = ledger.payer(&entry);
            let placeholder = ledger.placeholder(&rule);
            let postings: Vec<_> = ledger
                .postings(&entry)
                .map(|(index, p)| {
                    let mut p = p.clone();
                    if !remember
                        && Some(index) == selected
                        && let Some(old) = placeholder
                    {
                        p["account"] = rule["postings"][old]["account"].clone();
                    }
                    p
                })
                .collect();
            rule["postings"] = json!(postings);
        } else if remember {
            let selected = ledger.payer(&entry);
            let placeholder = ledger.placeholder(&rule);
            let (Some(selected), Some(placeholder)) = (selected, placeholder) else {
                return Err(Refusal::new("paying_account", "Choose a paying account"));
            };
            if rule["postings"][placeholder]["commodity"]
                != entry["postings"][selected]["commodity"]
            {
                return Err(Refusal::new(
                    "paying_currency",
                    "The saved paying account needs a conversion; edit the rule postings first",
                ));
            }
            rule["postings"][placeholder]["account"] =
                entry["postings"][selected]["account"].clone();
        }
        if !another && rule["bill"]["occurrence"] == occurrence.value() {
            paid_bill = std::mem::take(&mut rule["bill"]);
            let mut seen = BTreeSet::new();
            entry["evidence"] = json!(
                rows(&entry["evidence"])
                    .iter()
                    .chain(rows(&paid_bill["evidence"]))
                    .filter(|path| seen.insert(string(path)))
                    .collect::<Vec<_>>()
            );
        }
        let paid_for = string(&entry["rule"]["occurrence"]);
        let latest = ledger
            .actual
            .iter()
            .filter(|e| {
                e["id"] != entry["id"]
                    && !input.pending.contains(string(&e["id"]))
                    && if e["rule"]["id"] == rule["id"] {
                        // A late payment for an earlier due date leaves this one unpaid.
                        string(&e["rule"]["occurrence"]) >= paid_for
                    } else {
                        ledger.same(e, &rule)
                    }
            })
            .map(|e| string(&e["date"]))
            .max()
            .unwrap_or("");
        if early_move && !another {
            set_date(&mut rule, day.value());
            rule["schedule"]["anchor-day"] = json!(day.2);
            Schedule::from_rule(&rule)?.advance(&mut rule, day)?;
        } else if !paid_bill.is_null() {
            schedule.advance(&mut rule, occurrence)?;
        } else if !another
            && string(&entry["date"]) >= latest
            && day.max(occurrence) >= Day::parse(&rule["date"])?
        {
            schedule.advance(&mut rule, day.max(occurrence))?;
        }
        if moved && !another {
            rule["schedule"]["anchor-day"] = json!(day.2);
            let schedule = Schedule::from_rule(&rule)?;
            let next = schedule.occurrence(0)?;
            set_date(&mut rule, next.value());
            if paid_bill.is_null() && next <= day {
                Schedule::from_rule(&rule)?.advance(&mut rule, day)?;
            }
        }
        if rule["date"] != old["date"] {
            ledger.step_past_skips(&mut rule)?;
        }
        if rule["amount"] == "varies" {
            let mut actual = ledger.actual.clone();
            if let Some(row) = actual.iter_mut().find(|e| e["id"] == entry["id"]) {
                *row = entry.clone();
            }
            ledger.estimate(&mut rule, &actual)?;
        }
        if rule != *old {
            changes.push(json!({"id": rule["id"], "before": old, "after": rule}));
            ledger.rules[index] = rule;
        }
    } else if !input.statement {
        resumes = ledger
            .rules
            .iter()
            .filter(|r| allowed(r) && r["lifecycle"] == "paused" && ledger.same(&entry, r))
            .map(|r| json!({"id": r["id"], "description": r["description"]}))
            .collect();
        let covered = input.declined.iter().any(|id| {
            ledger
                .rules
                .iter()
                .any(|r| r["id"] == *id && ledger.same(&entry, r))
        });
        let subscription = (input.billed_cadence
            || input
                .typed_words
                .iter()
                .any(|word| matches!(word.as_str(), "subscription" | "membership" | "renewal")))
            && !input
                .typed_words
                .iter()
                .any(|word| word.starts_with("cancel"));
        let cadence = if subscription {
            (input.cadence.0.as_str(), input.cadence.1)
        } else {
            ("", 1)
        };
        if !covered
            && let Some((rule, true)) = ledger.candidate(
                &entry,
                &ledger.rules,
                &json!(input.today),
                &input.text,
                cadence,
                next_id,
            )?
        {
            entry["rule"] = json!({"id": rule["id"], "occurrence": entry["date"]});
            made.push(rule["id"].clone());
            changes.push(json!({"id": rule["id"], "before": null, "after": rule}));
            ledger.rules.push(rule);
        }
    }
    let next_due = ledger
        .rules
        .iter()
        .find(|r| r["id"] == entry["rule"]["id"])
        .map(|r| &r["date"]);
    let mut result = json!({"rule_changes": changes, "made_rules": made, "rule": entry["rule"], "next_due": next_due, "resume_rules": resumes});
    if !paid_bill.is_null() {
        result["paid_bill"] = paid_bill;
    }
    Ok(json!({"entry": entry, "result": result}))
}

fn same_postings(a: &Value, b: &Value) -> bool {
    let mut remaining: Vec<_> = rows(&b["postings"]).iter().collect();
    for p in rows(&a["postings"]) {
        let Some(index) = remaining.iter().position(|q| {
            p["account"] == q["account"]
                && p["commodity"] == q["commodity"]
                && number(&p["amount"]).equals(&number(&q["amount"]))
                && p["cost"]["commodity"] == q["cost"]["commodity"]
                && p["cost"]["per"] == q["cost"]["per"]
                && number(&p["cost"]["amount"]).equals(&number(&q["cost"]["amount"]))
        }) else {
            return false;
        };
        remaining.swap_remove(index);
    }
    remaining.is_empty()
}

pub fn correction(ledger: &mut Ledger, input: Correction) -> Result<Value, Refusal> {
    let mut after = input.after;
    let before = input.before;
    let link = &before["rule"];
    let Some(index) = ledger.rules.iter().position(|r| r["id"] == link["id"]) else {
        return Ok(
            json!({"entry": after, "result": {"status": "none", "description": null, "next_due": null}}),
        );
    };
    let mut rule = ledger.rules[index].clone();
    let varying = rule["amount"] == "varies";
    let chosen = |e: &Value| input.chosen.contains(string(&e["id"]));
    let fixed_occurrence =
        |e: &Value| chosen(e) || varying && input.bill_payments.contains(string(&e["id"]));
    // An owner can link a different actual charge to one occurrence. Editing
    // its date, notes or references does not undo that decision.
    let unchanged =
        (before["date"] == after["date"] || chosen(&before)) && same_postings(&before, &after);
    let kept = unchanged
        || ledger.recategorised(&before, &after)
            && ledger.destinations(&after) == ledger.destinations(&rule)
        || ledger.same(&after, &rule)
            && if varying {
                ledger.simple(&after).is_some()
                    && ledger.commodity(&after) == ledger.commodity(&rule)
            } else {
                same_postings(&after, &rule)
            };
    after["rule"] = if kept {
        let occurrence = if before["date"] == after["date"] || fixed_occurrence(&before) {
            link["occurrence"].clone()
        } else {
            Schedule::from_rule(&rule)?
                .period(Day::parse(&after["date"])?)?
                .value()
        };
        json!({"id": rule["id"], "occurrence": occurrence})
    } else {
        Value::Null
    };
    let others = ledger.others(string(&after["id"]), &input.ignored);
    let mut actual: Vec<_> = ledger
        .actual
        .iter()
        .filter(|e| e["rule"]["id"] == rule["id"] && e["id"] != after["id"])
        .collect();
    let paid_through = |e: &Value| {
        if fixed_occurrence(e) {
            string(&e["rule"]["occurrence"]).to_owned()
        } else {
            string(&e["date"])
                .max(string(&e["rule"]["occurrence"]))
                .to_owned()
        }
    };
    let key = |e: &&Value| {
        (
            if varying || chosen(e) {
                paid_through(e)
            } else {
                string(&e["date"]).to_owned()
            },
            string(&e["id"]).to_owned(),
        )
    };
    // A correction that keeps the payment's date and link leaves the schedule alone: it may
    // hold a day the owner chose for this payment.
    let unmoved = kept && (before["date"] == after["date"] || chosen(&before));
    if !kept {
        ledger.release(&mut rule, link, &others, input.due, input.released_schedule)?;
    } else if !unmoved
        && first_max_by_key(std::iter::once(&before).chain(actual.iter().copied()), key)
            == Some(&before)
    {
        actual.push(&after);
        if let Some(latest) = first_max_by_key(actual, key) {
            set_date(&mut rule, latest["rule"]["occurrence"].clone());
            Schedule::from_rule(&rule)?
                .advance(&mut rule, Day::parse(&json!(paid_through(latest)))?)?;
        }
        let (held, stays) = (&ledger.rules[index], after["rule"] == *link);
        ledger.settle(&mut rule, held, &after["rule"], &others, stays)?;
    }
    if varying {
        // A payment that covers two rules is listed again for its second one. Its whole
        // amount says nothing about that rule.
        let mut listed = BTreeSet::new();
        let history: Vec<_> = ledger
            .actual
            .iter()
            .filter(|e| listed.insert(string(&e["id"])))
            .filter(|e| e["id"] != after["id"] && !input.ignored.contains(string(&e["id"])))
            .cloned()
            .chain(std::iter::once(after.clone()))
            .collect();
        ledger.estimate(&mut rule, &history)?;
    }
    let result = json!({"status": if kept {"kept"} else {"dropped"}, "description": rule["description"], "next_due": rule["date"]});
    ledger.rules[index] = rule;
    Ok(json!({"entry": after, "result": result}))
}

/// Where a rule goes when a payment linked to it leaves the ledger, and whether other
/// payments already passed or cover its due date.
pub fn release(ledger: &Ledger, input: Release) -> Result<Value, Refusal> {
    let rule = ledger.rules.iter().find(|r| r["id"] == input.link["id"]);
    let mut rule = rule.ok_or_else(super::missing_facts)?.clone();
    let others = ledger.others(&input.entry_id, &input.ignored);
    let passed = ledger.release(
        &mut rule,
        &input.link,
        &others,
        input.due,
        input.released_schedule,
    )?;
    Ok(json!({"schedule": rule["schedule"], "passed": passed}))
}

#[cfg(kani)]
mod proofs;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn median_preserves_fraction_and_preferred_scale() {
        let median = |a, b| median_pair(&Decimal::parse(a).unwrap(), &Decimal::parse(b).unwrap());
        assert_eq!(median("10.00", "10.01"), "10.005");
        assert_eq!(median("10.00", "10.02"), "10.01");
        assert_eq!(
            median(
                "12345678901234567890123456.00",
                "10000000000000000000000000.00"
            ),
            "11172839450617283945061728.00"
        );
    }

    #[test]
    fn the_paying_accounts_name_does_not_say_who_was_paid() {
        let texts = [
            "Willow power — Harbour credit card",
            "Corner shop — Harbour card",
            "Willow — Blue Pass",
            "Pine — Blue Pass",
            "Assets:Harbour",
            "Harbour",
            "Blue Pass",
        ];
        let words = texts.map(|text| {
            let words = text.to_lowercase();
            let words = words.split(|c: char| !c.is_alphabetic());
            (
                text.to_owned(),
                words.filter(|w| !w.is_empty()).map(str::to_owned).collect(),
            )
        });
        let ledger = Ledger {
            accounts: serde_json::from_value(json!({
                "Assets:Harbour": {"kind": "card", "label": "Harbour", "aliases": ["Blue Pass"]},
            }))
            .unwrap(),
            words: HashMap::from(words),
            ..Ledger::default()
        };
        let paid = |index: usize| {
            json!({"description": texts[index],
                   "postings": [{"account": "Assets:Harbour", "amount": "-10.00", "cost": null}]})
        };
        let rule = paid(0);
        assert!(!ledger.payee(&paid(1), &rule));
        assert!(ledger.payee(&paid(2), &rule));
        assert!(!ledger.payee(&paid(3), &paid(2)));
        // A name made only of such words keeps them.
        assert!(ledger.payee(&paid(5), &paid(5)));
        assert!(!ledger.payee(&paid(5), &rule));
    }

    #[test]
    fn a_step_beyond_the_calendar_does_not_become_monthly() {
        let rule = json!({"schedule": {"every": "month", "from": "2026-02-28", "interval": u64::MAX, "anchor-day": null}});
        let schedule = Schedule::from_rule(&rule).unwrap();
        assert_eq!(
            schedule.period(Day(2025, 11, 1)).unwrap().value(),
            "2026-02-28"
        );
        assert!(schedule.occurrence(1).is_err());
    }

    #[test]
    fn early_payment_uses_clamped_occurrence_and_keeps_anchor() {
        let mut rule = json!({"date": "2026-02-28", "schedule": {"every": "month", "from": "2026-02-28", "interval": 1, "anchor-day": 31}});
        let schedule = Schedule::from_rule(&rule).unwrap();
        let early = schedule.period(Day(2026, 2, 24)).unwrap();
        assert_eq!(early.value(), "2026-02-28");
        schedule.advance(&mut rule, early).unwrap();
        assert_eq!(rule["date"], "2026-03-31");
    }

    #[test]
    fn early_fixed_amount_change_reanchors_from_the_payment_when_accepted() {
        let postings = |amount: &str| {
            json!([
                {"account": "Expenses:Club", "amount": amount, "commodity": "EUR"},
                {"account": "Assets:Cash", "amount": format!("-{amount}"), "commodity": "EUR"},
            ])
        };
        for (due, day, interval, amount, update, expected, anchor) in [
            (
                "2026-12-20",
                "2026-12-10",
                1,
                "125.00",
                true,
                "2027-01-10",
                10,
            ),
            (
                "2027-01-05",
                "2026-12-27",
                1,
                "125.00",
                true,
                "2027-01-27",
                27,
            ),
            (
                "2027-01-05",
                "2026-12-27",
                1,
                "125.00",
                false,
                "2027-02-05",
                5,
            ),
            (
                "2027-01-05",
                "2026-12-27",
                1,
                "100.00",
                true,
                "2027-02-05",
                5,
            ),
            (
                "2026-02-05",
                "2026-01-31",
                1,
                "125.00",
                true,
                "2026-02-28",
                31,
            ),
            (
                "2026-10-05",
                "2026-09-30",
                3,
                "125.00",
                true,
                "2026-12-30",
                30,
            ),
        ] {
            let rule = json!({
                "id": "rule", "date": due, "description": "Willow club",
                "lifecycle": "active", "postings": postings("100.00"),
                "schedule": {"every": "month", "interval": interval, "from": due},
            });
            let mut ledger = Ledger {
                rules: vec![rule],
                accounts: serde_json::from_value(json!({
                    "Assets:Cash": {"kind": "cash"},
                    "Expenses:Club": {},
                }))
                .unwrap(),
                ..Ledger::default()
            };
            let input = Addition {
                entry: json!({
                    "id": "payment", "date": day, "description": "Willow club",
                    "postings": postings(amount),
                }),
                today: day.into(),
                text: "Willow club".into(),
                cadence: ("month".into(), 1),
                typed_words: vec![],
                billed_cadence: false,
                declined: vec![],
                usual: None,
                rule_hash_matches: false,
                update_rule: update,
                statement: false,
                pending: BTreeSet::new(),
            };
            let result = addition(&mut ledger, input, &mut || {
                panic!("Expected an existing rule")
            })
            .unwrap();
            assert_eq!(result["entry"]["rule"]["occurrence"], due);
            assert_eq!(result["result"]["next_due"], expected);
            let rule = &ledger.rules[0];
            assert_eq!(rule["schedule"]["from"], expected);
            assert_eq!(rule["schedule"]["anchor-day"], anchor);
            assert_eq!(
                rule["postings"][0]["amount"],
                if update { amount } else { "100.00" }
            );
            if amount != rule["postings"][0]["amount"] {
                continue;
            }
            // A later note on the same payment keeps the day it chose.
            let schedule = rule["schedule"].clone();
            let mut noted = result["entry"].clone();
            noted["notes"] = json!(["A fictional note"]);
            let corrected = correction(
                &mut ledger,
                Correction {
                    before: result["entry"].clone(),
                    after: noted,
                    bill_payments: BTreeSet::new(),
                    ignored: BTreeSet::new(),
                    chosen: BTreeSet::new(),
                    due: None,
                    released_schedule: None,
                },
            )
            .unwrap();
            assert_eq!(corrected["result"]["status"], "kept");
            assert_eq!(corrected["result"]["next_due"], expected);
            assert_eq!(ledger.rules[0]["schedule"], schedule);
        }
    }

    #[test]
    fn dropped_payment_without_a_recorded_schedule_reopens_its_own_due_date() {
        let postings = |amount: &str| {
            json!([
                {"account": "Expenses:Club", "amount": amount, "commodity": "EUR"},
                {"account": "Assets:Cash", "amount": format!("-{amount}"), "commodity": "EUR"},
            ])
        };
        let payment = |id: &str, day: &str, occurrence: &str| {
            json!({
                "id": id, "date": day, "description": "Willow club",
                "postings": postings("100.00"), "rule": {"id": "rule", "occurrence": occurrence},
            })
        };
        let before = payment("later", "2027-05-20", "2027-06-15");
        for (other, expected) in [
            (Some("2026-06-15"), "2027-06-20"),
            (Some("2027-06-15"), "2028-05-20"),
            (None, "2027-06-20"),
        ] {
            let mut ledger = Ledger {
                rules: vec![json!({
                    "id": "rule", "date": "2028-05-20", "description": "Willow club",
                    "lifecycle": "active", "postings": postings("100.00"),
                    "schedule": {"every": "year", "interval": 1, "from": "2028-05-20", "anchor-day": 20},
                })],
                actual: other
                    .map(|due| payment("earlier", "2026-06-15", due))
                    .into_iter()
                    .chain([before.clone()])
                    .collect(),
                accounts: serde_json::from_value(json!({
                    "Assets:Cash": {"kind": "cash"},
                    "Expenses:Club": {},
                }))
                .unwrap(),
                ..Ledger::default()
            };
            let mut after = before.clone();
            after["postings"] = postings("90.00");
            let corrected = correction(
                &mut ledger,
                Correction {
                    before: before.clone(),
                    after,
                    bill_payments: BTreeSet::new(),
                    ignored: BTreeSet::new(),
                    chosen: BTreeSet::new(),
                    due: None,
                    released_schedule: None,
                },
            )
            .unwrap();
            assert_eq!(corrected["result"]["status"], "dropped");
            assert_eq!(corrected["result"]["next_due"], expected);
        }
    }

    #[test]
    fn step_past_skips_follows_the_schedule_and_stops_at_the_first_date_not_skipped() {
        let ledger = Ledger {
            skipped: HashMap::from([(
                "rule".into(),
                ["2026-01-31", "2026-02-28", "2026-04-30"]
                    .map(String::from)
                    .into(),
            )]),
            ..Ledger::default()
        };
        for (id, date, expected) in [
            ("rule", "2026-01-31", "2026-03-31"),
            ("rule", "2026-03-31", "2026-03-31"),
            ("other", "2026-01-31", "2026-01-31"),
        ] {
            let mut rule = json!({"id": id, "date": date, "schedule": {
                "every": "month", "from": date, "interval": 1, "anchor-day": 31
            }});
            ledger.step_past_skips(&mut rule).unwrap();
            assert_eq!(rule["date"], expected);
            assert_eq!(rule["schedule"]["from"], expected);
        }
    }
}
