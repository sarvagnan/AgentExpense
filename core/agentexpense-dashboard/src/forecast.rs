//! What recurring rules commit in the coming year, and the usual spending outside them.

use std::borrow::Cow;
use std::collections::HashSet;

use indexmap::IndexMap;

use crate::Result;
use crate::audit::Decisions;
use crate::js::{round_money, sorted, space};
use crate::json::{Json, Writer};
use crate::page::day_of_month;
use crate::records::{Record, exclusion};
use crate::rules::{Day, Range};
use crate::store::Store;
use crate::transactions::Transaction;

/// A payment a rule expects, with the rule's text and what it says about its amount.
pub struct Expected<'a> {
    pub transaction: Transaction<'a>,
    rule: &'a str,
    schedule: String,
    varying: Option<Varying>,
}

#[derive(Clone)]
struct Varying {
    bill: bool,
    range: Range,
}

/// The payments of the current month and the twelve after it. Each rule's own next date
/// decides them; unrelated entries never take one's place.
pub fn expected<'a>(store: &Store<'a>, today: &str) -> Result<Vec<Expected<'a>>> {
    let start = Day::new(today).first_of_month();
    let end = start.after(13, None);
    let decisions = Decisions::new(&store.source.audit);
    let history = store.history(&decisions.ignored, decisions.dismissed(store));
    let mut dated = Vec::new();
    for rule in store.rules.iter().filter(|rule| rule.active()) {
        let range = rule
            .varies()
            .then(|| Range::forecast(&history.payments(rule, &store.book)));
        for (date, transaction, bill) in rule.occurrences(start, end) {
            let varying = range.clone().map(|range| Varying { bill, range });
            dated.push((date, rule, transaction, varying));
        }
    }
    dated.sort_by_key(|(date, ..)| *date);
    let mut rows = Vec::new();
    for (_, rule, transaction, varying) in dated {
        for row in transaction.funded(&store.book)? {
            rows.push(Expected {
                transaction: row.into_owned(),
                rule: &rule.rule.id,
                schedule: rule.schedule.clone(),
                varying: varying.clone(),
            });
        }
    }
    Ok(rows)
}

/// One currency's forecast.
pub struct Forecast<'a> {
    pub currency: &'a str,
    precision: i32,
    today: String,
    as_of: &'a str,
    paid_today: bool,
    first_full: String,
    recurring: Vec<&'a str>,
    /// The full months before this one, each with its spending in the four parts.
    usual: IndexMap<&'a str, [f64; 4]>,
    variable_spent: f64,
    excluded: Vec<Excluded>,
    items: Vec<(&'a Expected<'a>, Record<'a>)>,
}

/// Spending that is not usual: card instalments, which are commitments, and the entries
/// that the ledger leaves out of the estimate.
struct Excluded {
    reason: String,
    detail: String,
    amount: f64,
    precision: i32,
    months: Vec<String>,
    account: String,
}

const PARTS: [(usize, usize); 4] = [(1, 7), (8, 14), (15, 21), (22, 31)];

impl<'a> Forecast<'a> {
    pub fn new(
        currency: &'a str,
        items: Vec<(&'a Expected<'a>, Record<'a>)>,
        records: &[Record<'a>],
        recurring: &HashSet<&'a str>,
        today: &str,
        precision: i32,
    ) -> Self {
        let current = &today[..7];
        let records: Vec<_> = records
            .iter()
            .filter(|record| record.kind != "Points" && record.currency == currency)
            .collect();
        let dates = || records.iter().map(|record| &*record.transaction.date);
        let months = sorted(dates().map(|date| &date[..7]));
        let first_full = match dates().min() {
            Some(first) if first.ends_with("-01") => &first[..7],
            _ => months.get(1).copied().unwrap_or(current),
        };
        let mut usual: IndexMap<_, _> = months
            .iter()
            .filter(|month| **month >= first_full && **month < current)
            .map(|month| (*month, [0.0; 4]))
            .collect();
        let mut excluded: IndexMap<Cow<'_, str>, Excluded> = IndexMap::new();
        let mut variable_spent = 0.0;
        for record in records.iter().filter(|record| record.spends()) {
            let parts = usual.get_mut(record.month());
            let current_spending = record.month() == current && &*record.transaction.date <= today;
            if parts.is_none() && !current_spending {
                continue;
            }
            let amount = record.spent - record.recurring(recurring);
            let instalment = instalment(&record.transaction.description);
            let (key, reason) = match (instalment, exclusion(record)) {
                (Some(plan), _) => (Cow::Owned(plan), "instalment plan"),
                (None, Some(reason)) => (Cow::Borrowed(record.ledger_account), reason),
                (None, None) => {
                    if let Some(parts) = parts {
                        let day = day_of_month(&record.transaction.date);
                        let part = PARTS.iter().position(|(_, last)| day <= *last);
                        parts[part.expect("a day of the month")] += amount;
                    } else {
                        variable_spent += amount;
                    }
                    continue;
                }
            };
            if current_spending {
                continue;
            }
            let plan = matches!(key, Cow::Owned(_));
            let item = excluded.entry(key).or_insert_with_key(|key| Excluded {
                reason: reason.to_owned(),
                detail: if plan { key } else { reason }.to_owned(),
                amount: 0.0,
                precision,
                months: Vec::new(),
                account: String::new(),
            });
            item.amount += amount;
            item.months.push(record.month().to_owned());
            // The plan's own account names it better than the card's merchant code.
            if !record.ledger_account.starts_with("Expenses:Uncategorized") {
                let parts: Vec<_> = record.ledger_account.split(':').collect();
                item.account = if plan {
                    parts[parts.len().saturating_sub(2)..].join(" ")
                } else {
                    parts[1..].join(" · ")
                };
            }
        }
        let mut excluded: Vec<_> = excluded.into_values().collect();
        excluded.sort_by(|a, b| b.amount.partial_cmp(&a.amount).expect("finite amounts"));
        Self {
            currency,
            precision,
            as_of: dates().max().unwrap_or_default(),
            paid_today: dates().any(|date| date == today),
            first_full: first_full.to_owned(),
            recurring: sorted(recurring.iter().copied()),
            usual,
            variable_spent,
            excluded,
            items,
            today: today.to_owned(),
        }
    }

    fn write_usual(&self, writer: &mut Writer) {
        writer.object(|writer| {
            writer.key("months");
            writer.array(|writer| self.usual.keys().for_each(|month| writer.item(month)));
            writer.key("portions");
            writer.array(|writer| {
                for (index, (from, to)) in PARTS.into_iter().enumerate() {
                    writer.element();
                    let values: Vec<_> = self.usual.values().map(|parts| parts[index]).collect();
                    write_part(writer, from, to, &values, self.precision);
                }
            });
            writer.field("excluded", &self.excluded);
        });
    }

    fn write_months(&self, writer: &mut Writer) {
        let current = &self.today[..7];
        let months = self.items.iter().map(|(_, record)| record.month());
        writer.array(|writer| {
            for month in sorted(months.chain([current])) {
                let (mut committed, mut invested) = (0.0, 0.0);
                for (_, record) in &self.items {
                    if record.month() == month {
                        if record.spends() {
                            committed += record.spent;
                        }
                        invested += record.invested.max(0.0);
                    }
                }
                writer.element();
                writer.object(|writer| {
                    writer.field("month", month);
                    writer.field("committed", round_money(committed, self.precision));
                    writer.field("investments", round_money(invested, self.precision));
                });
            }
        });
    }

    fn write_item(&self, writer: &mut Writer, expected: &Expected<'_>, record: &Record<'_>) {
        writer.object(|writer| {
            writer.field("currency", self.currency);
            writer.field("date", &record.transaction.date);
            writer.field("month", record.month());
            writer.field("description", &record.transaction.description);
            writer.field("rule", &expected.schedule);
            writer.field("ruleId", expected.rule);
            writer.field("kind", record.kind);
            writer.field("category", record.category);
            writer.field("account", record.ledger_account);
            writer.field("amount", record.amount);
            writer.field("signedExpense", record.spent);
            // The headline has no direction: only money put in is set aside, never a withdrawal.
            writer.field(
                "setAside",
                round_money(record.invested.max(0.0), self.precision),
            );
            writer.field("paymentLabel", &record.payment_label);
            writer.field("sources", record.transaction.sources);
            if let Some(varying) = &expected.varying {
                writer.key("varying");
                writer.object(|writer| {
                    writer.field("bill", varying.bill);
                    varying.range.write(writer);
                });
            }
        });
    }
}

impl Json for Forecast<'_> {
    fn write(&self, writer: &mut Writer) {
        let current = &self.today[..7];
        let start = Day::new(&self.today).first_of_month();
        let today = day_of_month(&self.today);
        writer.object(|writer| {
            writer.field("currency", self.currency);
            writer.field("asOf", self.as_of);
            writer.field("currentMonth", current);
            let begun = self.as_of.starts_with(current);
            writer.field(
                "daysPassed",
                if begun { day_of_month(self.as_of) } else { 0 },
            );
            // Today's estimate stays until an entry in this currency is dated today.
            let after = if self.paid_today { today } else { today - 1 };
            writer.field("variableAfterDay", after);
            writer.field(
                "variableSpent",
                round_money(self.variable_spent, self.precision),
            );
            writer.field("start", start.to_string());
            writer.field("end", start.after(13, None).to_string());
            // The months before this one are partial, and no average counts them.
            writer.field("firstFullMonth", &self.first_full);
            writer.field("recurringAccounts", &self.recurring);
            writer.key("variable");
            self.write_usual(writer);
            writer.key("months");
            self.write_months(writer);
            writer.key("items");
            writer.array(|writer| {
                for (expected, record) in &self.items {
                    writer.element();
                    self.write_item(writer, expected, record);
                }
            });
        });
    }
}

fn write_part(writer: &mut Writer, from: usize, to: usize, values: &[f64], precision: i32) {
    let mut ordered = values.to_vec();
    ordered.sort_by(f64::total_cmp);
    let middle = ordered.len() / 2;
    let median = match ordered.len() {
        0 => 0.0,
        count if count % 2 == 1 => ordered[middle],
        _ => (ordered[middle - 1] + ordered[middle]) / 2.0,
    };
    let sum = values.iter().fold(0.0, |sum, value| sum + value);
    writer.object(|writer| {
        writer.field("from", from);
        writer.field("to", to);
        writer.field(
            "average",
            round_money(sum / values.len().max(1) as f64, precision),
        );
        writer.field("median", round_money(median, precision));
        writer.field(
            "min",
            round_money(ordered.first().copied().unwrap_or(0.0), precision),
        );
        writer.field(
            "max",
            round_money(ordered.last().copied().unwrap_or(0.0), precision),
        );
        let months: Vec<_> = values
            .iter()
            .map(|value| round_money(*value, precision))
            .collect();
        writer.field("byMonth", months);
    });
}

/// A card's instalment row, such as "Principal Amount Amortization - <2/6> SHOP", as the
/// name of its plan: "6 instalments, SHOP".
fn instalment(description: &str) -> Option<String> {
    const MARK: &str = "Amortization - <";
    let digits = |text: &str| !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit());
    description.match_indices(MARK).find_map(|(place, _)| {
        let (count, rest) = description[place + MARK.len()..].split_once('>')?;
        let (number, count) = count.split_once('/')?;
        (digits(number) && digits(count))
            .then(|| format!("{count} instalments, {}", rest.trim_start_matches(space)))
    })
}

impl Json for Excluded {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            writer.field("reason", &self.reason);
            if self.account.is_empty() {
                writer.field("description", &self.detail);
            } else {
                writer.field("description", format!("{} ({})", self.account, self.detail));
            }
            writer.field("amount", round_money(self.amount, self.precision));
            writer.field("from", self.months.iter().min());
            writer.field("to", self.months.iter().max());
        });
    }
}
