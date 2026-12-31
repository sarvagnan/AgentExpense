//! Recurring rules: their schedule, their forecast and the payments that count for them.

use std::borrow::Cow;
use std::collections::{BTreeSet, HashMap, HashSet};

use agentexpense_core::commands::rules::payments::{GENERIC, PAYING_KINDS, PAYMENT_WORDS};
use agentexpense_core::documents::{
    Bill, Frequency, Lifecycle, Line, Rule, RuleAmount, Schedule, Status, ancillary, fold_case,
};
use agentexpense_core::unicode::letter;
use serde_json::{Value, json};

use crate::Result;
use crate::accounts::Book;
use crate::js::compact;
use crate::json::{Json, Writer, number};
use crate::transactions::{Posting, Transaction, postings};

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub struct Day {
    year: i64,
    month: i64,
    day: i64,
}

impl Day {
    /// A checked `YYYY-MM-DD`.
    pub fn new(text: &str) -> Self {
        let part = |range: std::ops::Range<usize>| text[range].parse().expect("a checked day");
        Self {
            year: part(0..4),
            month: part(5..7),
            day: part(8..10),
        }
    }

    pub fn first_of_month(self) -> Self {
        Self { day: 1, ..self }
    }

    /// The same day some months away, or the anchor day, within the month's length.
    /// Always counted from the original date: 30 January, 28 February, 30 March.
    pub fn after(self, months: i64, anchor: Option<i64>) -> Self {
        let index = self.months() + months;
        let (year, month) = (index.div_euclid(12), index.rem_euclid(12) + 1);
        let length = match month {
            4 | 6 | 9 | 11 => 30,
            2 if year % 4 == 0 && (year % 100 != 0 || year % 400 == 0) => 29,
            2 => 28,
            _ => 31,
        };
        Self {
            year,
            month,
            day: anchor.unwrap_or(self.day).min(length),
        }
    }

    fn months(self) -> i64 {
        self.year * 12 + self.month - 1
    }

    /// Days since a fixed date, for differences.
    fn number(self) -> i64 {
        let year = if self.month < 3 {
            self.year - 1
        } else {
            self.year
        };
        let month = (self.month + 9) % 12;
        year * 365 + year.div_euclid(4) - year.div_euclid(100)
            + year.div_euclid(400)
            + (month * 306 + 5) / 10
            + self.day
    }
}

impl std::fmt::Display for Day {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{:04}-{:02}-{:02}", self.year, self.month, self.day)
    }
}

/// How often a rule repeats, in months from its next date.
#[derive(Clone, Copy)]
struct Cycle {
    from: Day,
    anchor: Option<i64>,
    step: i64,
}

impl Cycle {
    fn new(schedule: &Schedule) -> Result<(Self, String)> {
        let count: i64 = schedule
            .interval
            .to_string()
            .parse()
            .ok()
            .filter(|count| (1..1 << 53).contains(count))
            .ok_or_else(|| {
                format!(
                    "Unsupported forecast schedule: every {} from {}",
                    schedule.interval, &*schedule.from
                )
            })?;
        let (unit, months) = match schedule.every {
            Frequency::Month => ("month", 1),
            Frequency::Year => ("year", 12),
        };
        let text = if count == 1 {
            format!("{unit}ly from {}", &*schedule.from)
        } else {
            format!("every {count} {unit}s from {}", &*schedule.from)
        };
        let cycle = Self {
            from: Day::new(&schedule.from),
            anchor: schedule.anchor_day.as_ref().map(|day| i64::from(day.0)),
            step: count * months,
        };
        Ok((cycle, text))
    }

    fn at(self, months: i64) -> Day {
        self.from.after(months, self.anchor)
    }

    /// The due date a payment on this day belongs to.
    fn period(self, day: Day) -> Day {
        let first = self.from.months() - 12;
        let offset = (day.months() - self.from.months()).div_euclid(self.step) * self.step;
        if first + offset < 0 {
            return self.at(offset + self.step);
        }
        let bucket = self.at(offset);
        if day >= self.from || day == bucket {
            return bucket;
        }
        let previous_offset = if day < bucket {
            offset - self.step
        } else {
            offset
        };
        let following = self.at(previous_offset + self.step);
        if first + previous_offset < 0 {
            return following;
        }
        let previous = self.at(previous_offset);
        let until_due = following.number() - day.number();
        if until_due <= 3 || until_due < day.number() - previous.number() {
            following
        } else {
            previous
        }
    }
}

pub struct Recurring<'a> {
    pub rule: &'a Rule,
    pub description: Cow<'a, str>,
    pub postings: Vec<Posting<'a>>,
    pub schedule: String,
    cycle: Cycle,
}

impl<'a> Recurring<'a> {
    pub fn new(rule: &'a Rule, book: &Book<'_>) -> Result<Self> {
        let (cycle, schedule) = Cycle::new(&rule.schedule)?;
        Ok(Self {
            rule,
            description: compact(&rule.description),
            postings: postings(&rule.postings.0, book),
            schedule,
            cycle,
        })
    }

    pub fn active(&self) -> bool {
        self.rule.lifecycle == Lifecycle::Active
    }

    pub fn varies(&self) -> bool {
        self.rule.amount == RuleAmount::Varies
    }

    pub fn period(&self, day: &str) -> String {
        self.cycle.period(Day::new(day)).to_string()
    }

    /// The occurrences from `start` until before `end`: a saved bill, then the later dates.
    pub fn occurrences(&self, start: Day, end: Day) -> Vec<(Day, Transaction<'a>, bool)> {
        let mut result = Vec::new();
        let due = self
            .rule
            .bill
            .as_ref()
            .map(|bill| Day::new(&bill.occurrence));
        if let Some(bill) = &self.rule.bill {
            let date = Day::new(bill.pay_by.as_ref().unwrap_or(&bill.occurrence));
            if (start..end).contains(&date) {
                result.push((date, self.billed(bill, date), true));
            }
        }
        let first = (start.months() - self.cycle.from.months()).div_euclid(self.cycle.step);
        for index in first.max(0).. {
            let date = self.cycle.at(index * self.cycle.step);
            if date >= end {
                break;
            }
            if date >= start && due.is_none_or(|due| date > due) {
                let transaction =
                    self.transaction(date, &self.rule.evidence, self.postings.clone());
                result.push((date, transaction, false));
            }
        }
        result
    }

    fn billed(&self, bill: &'a Bill, date: Day) -> Transaction<'a> {
        let amount: f64 = bill.amount.text.parse().expect("a checked amount");
        let postings = self
            .postings
            .iter()
            .map(|posting| Posting {
                amount: if posting.amount == 0.0 {
                    0.0
                } else {
                    amount.copysign(posting.amount)
                },
                ..posting.clone()
            })
            .collect();
        self.transaction(date, &bill.evidence.0, postings)
    }

    fn transaction(
        &self,
        date: Day,
        sources: &'a [Line],
        postings: Vec<Posting<'a>>,
    ) -> Transaction<'a> {
        Transaction {
            id: Cow::Borrowed(&self.rule.id),
            store_id: None,
            date: date.to_string().into(),
            description: self.description.clone(),
            sources,
            postings,
            extensions: Value::Null,
            entry: None,
        }
    }
}

/// The words of a text: runs of letters without their case, as in `recurring.py`.
pub fn tokens(text: &str) -> HashSet<String> {
    fold_case(text)
        .split(|c| !letter(c))
        .filter(|word| !word.is_empty())
        .map(str::to_owned)
        .collect()
}

/// The postings that say what was paid for, by place in the entry.
pub fn main_postings<'p, 'a>(
    postings: &'p [Posting<'a>],
    book: &Book<'_>,
) -> impl Iterator<Item = (usize, &'p Posting<'a>)> {
    postings.iter().enumerate().filter(|(_, posting)| {
        !posting.points
            && posting.amount > 0.0
            && (book.kind(&posting.account) == Some("investment")
                || posting.account == "Expenses"
                || posting
                    .account
                    .strip_prefix("Expenses:")
                    .is_some_and(|name| !ancillary(name)))
    })
}

/// The only posting money came from, if one account paid for everything.
pub fn payer<'p, 'a>(postings: &'p [Posting<'a>], book: &Book<'_>) -> Option<&'p Posting<'a>> {
    let mut payers = postings.iter().filter(|posting| {
        posting.amount < 0.0
            && book
                .kind(&posting.account)
                .is_some_and(|kind| PAYING_KINDS.contains(&kind))
    });
    payers.next().filter(|_| payers.next().is_none())
}

/// What a dismissed payment is compared by, as `payment_facts` in `payment_matches.py` saves it.
pub fn payment_facts(transaction: &Transaction<'_>, book: &Book<'_>) -> Value {
    let entry = transaction.entry.expect("an actual entry");
    let postings = &transaction.postings;
    let with_points = postings
        .iter()
        .any(|posting| posting.cost.is_some() && book.kind(&posting.account) == Some("points"));
    let paid = payer(postings, book)
        .filter(|_| !with_points)
        .and_then(|payer| postings.iter().position(|p| std::ptr::eq(p, payer)))
        .map(|index| {
            let amount = &*entry.postings.0[index].amount.text;
            let trimmed = amount.trim_end_matches('0').trim_end_matches('.');
            let amount = if amount.contains('.') {
                trimmed
            } else {
                amount
            };
            (amount, postings[index].currency)
        });
    let categories: BTreeSet<_> = main_postings(postings, book)
        .map(|(index, _)| &*entry.postings.0[index].account)
        .collect();
    json!({
        "description": entry.description,
        "amount": paid.map(|(amount, _)| amount),
        "currency": paid.map(|(_, currency)| currency),
        "categories": categories,
    })
}

/// The words that can say who was paid, as `payee_words` in `recurring.py` finds them.
fn payee_words(text: &str, named: &HashSet<String>) -> HashSet<String> {
    let mut words = tokens(text);
    words.retain(|word| !GENERIC.contains(&word.as_str()));
    let payee: HashSet<_> = words
        .iter()
        .filter(|word| !PAYMENT_WORDS.contains(&word.as_str()) && !named.contains(*word))
        .cloned()
        .collect();
    if payee.is_empty() { words } else { payee }
}

/// A two-posting payment that can count for a rule whose amount varies.
#[derive(Clone, Copy)]
pub struct Payment<'t> {
    pub transaction: &'t Transaction<'t>,
    index: usize,
    payer: usize,
}

impl Payment<'_> {
    fn currency(&self) -> &str {
        self.transaction.postings[self.payer].currency
    }

    pub fn amount(&self) -> f64 {
        -self.transaction.postings[self.payer].amount
    }

    /// The amount as the store has it, which very long decimals read differently.
    fn stored_amount(&self) -> f64 {
        let entry = self.transaction.entry.expect("an actual entry");
        let text = &entry.postings.0[self.payer].amount.text;
        -text.parse::<f64>().expect("a checked amount")
    }
}

/// Simple payments by linked rule, and by accounts and currency when no rule is linked.
#[derive(Default)]
pub struct History<'t> {
    linked: HashMap<&'t str, Vec<Payment<'t>>>,
    unlinked: HashMap<[&'t str; 3], Vec<Payment<'t>>>,
    dismissed: HashSet<(&'t str, &'t str)>,
}

impl<'t> History<'t> {
    pub fn new(
        transactions: &'t [Transaction<'t>],
        book: &Book<'_>,
        ignored: &HashSet<&str>,
        dismissed: HashSet<(&'t str, &'t str)>,
    ) -> Self {
        let mut history = Self {
            dismissed,
            ..Self::default()
        };
        for (index, transaction) in transactions.iter().enumerate() {
            let entry = transaction.entry.expect("an actual entry");
            let postings = &transaction.postings;
            if ignored.contains(&*transaction.id)
                || (entry.rule.is_none() && entry.status != Status::Confirmed)
                || postings.iter().filter(|posting| !posting.points).count() != 2
                || postings
                    .iter()
                    .zip(&entry.postings.0)
                    .any(|(posting, stored)| {
                        (!posting.points && stored.assertion.is_some())
                            || (posting.cost.is_some()
                                && book.kind(&posting.account) == Some("points"))
                    })
            {
                continue;
            }
            let mut mains = main_postings(postings, book);
            let (Some((_, paid)), None, Some(payer)) =
                (mains.next(), mains.next(), payer(postings, book))
            else {
                continue;
            };
            let settles = match paid.cost {
                Some((currency, _)) => {
                    book.kind(&paid.account) != Some("investment")
                        && paid.currency != payer.currency
                        && currency == payer.currency
                }
                None => paid.currency == payer.currency && paid.amount == -payer.amount,
            };
            if payer.points || payer.cost.is_some() || !settles {
                continue;
            }
            let payment = Payment {
                transaction,
                index,
                payer: postings
                    .iter()
                    .position(|posting| std::ptr::eq(posting, payer))
                    .expect("a posting from this entry"),
            };
            match &entry.rule {
                Some(link) => history.linked.entry(&link.id).or_default().push(payment),
                None => history
                    .unlinked
                    .entry([&paid.account, &payer.account, payer.currency])
                    .or_default()
                    .push(payment),
            }
        }
        history
    }

    /// A varying rule's payments, latest first: those linked to it, and those between its
    /// accounts whose description shares a word with the rule's.
    pub fn payments(&self, recurring: &Recurring<'_>, book: &Book<'_>) -> Vec<Payment<'t>> {
        let Some((_, main)) = main_postings(&recurring.postings, book).next() else {
            return Vec::new();
        };
        let mut result: Vec<_> = self
            .linked
            .get(&*recurring.rule.id)
            .into_iter()
            .flatten()
            .filter(|payment| payment.currency() == main.currency)
            .copied()
            .collect();
        if let Some(payer) = payer(&recurring.postings, book)
            && let Some(unlinked) =
                self.unlinked
                    .get(&[&*main.account, &*payer.account, main.currency])
        {
            // The pool shares this payer, whose own name does not say who was paid.
            let named: HashSet<_> = book.names(&payer.account).flat_map(tokens).collect();
            let words = payee_words(&recurring.rule.description, &named);
            result.extend(unlinked.iter().filter(|payment| {
                let transaction = payment.transaction;
                !self
                    .dismissed
                    .contains(&(&*recurring.rule.id, &*transaction.id))
                    && !payee_words(&transaction.description, &named).is_disjoint(&words)
            }));
        }
        result.sort_by(|a, b| (&b.transaction.date, b.index).cmp(&(&a.transaction.date, a.index)));
        result
    }
}

/// The lowest and highest of the latest three amounts, as text.
#[derive(Clone, Default)]
pub struct Range {
    pub min: Option<String>,
    pub max: Option<String>,
}

impl Range {
    fn of(amounts: impl Iterator<Item = f64>) -> Self {
        let latest: Vec<_> = amounts.take(3).collect();
        let text = |value: Option<f64>| value.map(number);
        Self {
            min: text(latest.iter().copied().reduce(f64::min)),
            max: text(latest.iter().copied().reduce(f64::max)),
        }
    }

    /// The range the forecast shows, from entries that only pay.
    pub fn forecast(payments: &[Payment<'_>]) -> Self {
        Self::of(payments.iter().map(Payment::stored_amount))
    }

    pub fn write(&self, writer: &mut Writer) {
        writer.field("min", &self.min);
        writer.field("max", &self.max);
    }
}

/// The latest payments of a varying rule with their range, as Add shows them.
pub struct Varying<'t>(pub Vec<Payment<'t>>);

impl Json for Varying<'_> {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            writer.key("history");
            writer.array(|writer| {
                for payment in self.0.iter().take(12) {
                    writer.element();
                    writer.object(|writer| {
                        writer.field("id", &payment.transaction.id);
                        writer.field("date", &payment.transaction.date);
                        writer.field("amount", number(payment.amount()));
                    });
                }
            });
            Range::of(self.0.iter().map(Payment::amount)).write(writer);
        });
    }
}
