//! `dashboard.json`: every row, the totals of each month and the forecast.

use std::borrow::Cow;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

use indexmap::IndexMap;
use serde_json::Value;

use crate::Result;
use crate::audit::{Provenance, provenance};
use crate::forecast::{Expected, Forecast};
use crate::js::{round_money, sorted, unit_order};
use crate::json::{Json, Writer};
use crate::records::{Record, Row};
use crate::rules::Day;
use crate::store::{Facts, Source, Store};
use crate::transactions::Transaction;

pub struct Page<'a> {
    pub store: &'a Store<'a>,
    pub records: Vec<Record<'a>>,
    provenance: HashMap<&'a str, Provenance<'a>>,
    facts: Facts<'a>,
    forecasts: Vec<Forecast<'a>>,
    months: Vec<Month>,
    groups: Vec<Group<'a>>,
    generated: String,
    today: String,
    first_month: String,
    last_month: String,
}

/// Every transaction, with one that several currencies funded split between them.
pub fn split<'a>(
    transactions: impl IntoIterator<Item = &'a Transaction<'a>>,
    store: &Store<'a>,
) -> Result<Vec<Cow<'a, Transaction<'a>>>> {
    let mut rows = Vec::new();
    for transaction in transactions {
        rows.extend(transaction.funded(&store.book)?);
    }
    Ok(rows)
}

impl<'a> Page<'a> {
    pub fn new(
        store: &'a Store<'a>,
        rows: &'a [Cow<'a, Transaction<'a>>],
        expected: &'a [Expected<'a>],
        today: &str,
        generated: &str,
    ) -> Result<Self> {
        let records = rows
            .iter()
            .map(|row| Record::new(row, store))
            .collect::<Result<Vec<_>>>()?;
        let mut ids = HashSet::new();
        if !records
            .iter()
            .all(|record| ids.insert(&record.transaction.id))
        {
            return Err("Dashboard entry IDs are unique".into());
        }
        let planned = expected
            .iter()
            .map(|row| Ok((row, Record::new(&row.transaction, store)?)))
            .collect::<Result<Vec<_>>>()?;
        let recurring: HashSet<_> = planned
            .iter()
            .flat_map(|(_, record)| record.allocations.iter().map(|(account, _)| *account))
            .collect();
        let months = months(&records, &recurring, today, store.source);

        let mut currencies = vec![store.source.default_currency()];
        currencies.extend(planned.iter().map(|(_, record)| record.currency));
        currencies.extend(
            records
                .iter()
                .filter(|r| r.kind != "Points")
                .map(|r| r.currency),
        );
        let mut by_currency: HashMap<_, Vec<_>> = HashMap::new();
        for item in planned {
            by_currency.entry(item.1.currency).or_default().push(item);
        }
        let forecasts = sorted(currencies)
            .into_iter()
            .map(|currency| {
                let items = by_currency.remove(currency).unwrap_or_default();
                Forecast::new(
                    currency,
                    items,
                    &records,
                    &recurring,
                    today,
                    store.source.money_precision(currency),
                )
            })
            .collect();
        let current = &today[..7];
        let mut calendar: BTreeSet<_> = records.iter().map(Record::month).collect();
        calendar.insert(current);
        Ok(Self {
            first_month: calendar.first().expect("this month").to_string(),
            last_month: calendar.last().expect("this month").to_string(),
            groups: groups(&records, store.source),
            provenance: provenance(&store.source.audit),
            facts: Facts::new(store)?,
            months,
            forecasts,
            records,
            store,
            generated: generated.to_owned(),
            today: today.to_owned(),
        })
    }

    pub fn write_meta(&self, writer: &mut Writer, minor_units: bool) {
        let source = self.store.source;
        writer.object(|writer| {
            if minor_units {
                writer.field("currencyMinorUnits", &source.minor_units);
            }
            writer.field("ledger", Value::Object(source.manifest.clone()));
            writer.field("accounts", &self.store.book);
            writer.field("extensions", &source.extensions);
            writer.field("generatedAt", &self.generated);
            writer.field("today", &self.today);
            writer.field("defaultMonth", &self.today[..7]);
            writer.field("firstMonth", &self.first_month);
            writer.field("lastMonth", &self.last_month);
            writer.field("transactionCount", self.records.len());
        });
    }

    /// The parts that the page and its wire form hold alike.
    pub fn write_forecasts(&self, writer: &mut Writer) {
        writer.field("forecasts", &self.forecasts);
        writer.field("prices", &self.store.source.prices);
    }

    pub fn write_facts(&self, writer: &mut Writer) {
        writer.field("confirmedBalances", &self.facts.balances);
        writer.field("cardStatements", &self.facts.cards);
    }

    /// Who added the row's entry and how, if the audit log has it.
    pub fn provenance_of(&self, record: &Record<'_>) -> Option<&Provenance<'a>> {
        let transaction = record.transaction;
        self.provenance
            .get(transaction.store_id.unwrap_or(&transaction.id))
    }
}

impl Json for Page<'_> {
    fn write(&self, writer: &mut Writer) {
        let default = self.store.source.default_currency();
        writer.object(|writer| {
            writer.key("meta");
            self.write_meta(writer, true);
            writer.field("months", &self.months);
            // One currency's forecast for readers that know of no other, never a mixed sum.
            let forecast = self.forecasts.iter().find(|item| item.currency == default);
            writer.field("forecast", forecast);
            self.write_forecasts(writer);
            writer.field("reimbursementGroups", &self.groups);
            self.write_facts(writer);
            writer.key("transactions");
            writer.array(|writer| {
                for (sequence, record) in self.records.iter().enumerate() {
                    writer.item(Row {
                        record,
                        sequence,
                        provenance: self.provenance_of(record),
                        store: self.store,
                    });
                }
            });
        });
    }
}

struct Group<'a> {
    id: &'a str,
    currency: &'a str,
    precision: i32,
    label: &'a str,
    purchases: f64,
    received: f64,
    payment_date: &'a str,
}

fn groups<'a>(records: &[Record<'a>], source: &Source) -> Vec<Group<'a>> {
    let mut groups = IndexMap::new();
    for record in records {
        let Some((id, label)) = record.group() else {
            continue;
        };
        let group = groups.entry((id, record.currency)).or_insert(Group {
            id,
            currency: record.currency,
            precision: source.money_precision(record.currency),
            label,
            purchases: 0.0,
            received: 0.0,
            payment_date: "",
        });
        if record.reimbursement > 0.0 {
            group.purchases += record.reimbursement;
        } else if record.reimbursement < 0.0 {
            group.received -= record.reimbursement;
            group.payment_date = &record.transaction.date;
        }
    }
    groups.into_values().collect()
}

impl Json for Group<'_> {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            writer.field("id", self.id);
            writer.field("currency", self.currency);
            writer.field("label", self.label);
            writer.field("purchases", round_money(self.purchases, self.precision));
            writer.field("received", round_money(self.received, self.precision));
            writer.field(
                "outstanding",
                round_money(self.purchases - self.received, self.precision),
            );
            writer.field("paymentDate", self.payment_date);
        });
    }
}

/// Spending by category and day, with refunds as negative spending.
#[derive(Clone, Default)]
struct Summary {
    total: f64,
    count: usize,
    pending: usize,
    categories: IndexMap<String, f64>,
    daily: BTreeMap<usize, f64>,
}

impl Summary {
    fn add(&mut self, record: &Record<'_>, day: usize) {
        self.total += record.spent;
        self.count += 1;
        self.pending += usize::from(record.transaction.pending());
        match self.categories.get_mut(record.category) {
            Some(sum) => *sum += record.spent,
            None => {
                self.categories
                    .insert(record.category.to_owned(), record.spent);
            }
        }
        *self.daily.entry(day).or_default() += record.spent;
    }

    fn write(&self, writer: &mut Writer, precision: i32) {
        writer.field("total", round_money(self.total, precision));
        writer.field("count", self.count);
        writer.field("pending", self.pending);
        self.write_parts(writer, precision);
    }

    fn write_parts(&self, writer: &mut Writer, precision: i32) {
        let mut categories: Vec<_> = self
            .categories
            .iter()
            .map(|(category, amount)| (category, round_money(*amount, precision)))
            .collect();
        categories.sort_by(|a, b| b.1.total_cmp(&a.1));
        writer.key("categories");
        writer.array(|writer| {
            for (category, amount) in categories {
                writer.element();
                writer.object(|writer| {
                    writer.field("category", category);
                    writer.field("amount", amount);
                });
            }
        });
        writer.key("daily");
        writer.array(|writer| {
            for (day, amount) in &self.daily {
                writer.element();
                writer.object(|writer| {
                    writer.field("day", *day);
                    writer.field("amount", round_money(*amount, precision));
                });
            }
        });
    }
}

/// One currency's month, against the month before it.
struct Month {
    month: String,
    currency: String,
    precision: i32,
    spending: Summary,
    income: f64,
    investments: f64,
    recurring: f64,
    before: Option<(String, Summary)>,
}

impl Json for Month {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            writer.field("month", &self.month);
            writer.field("currency", &self.currency);
            // A month with nothing in it has no currency, and lists its totals first.
            let empty = self.currency.is_empty();
            if !empty {
                self.spending.write(writer, self.precision);
            } else {
                writer.field("total", 0.0);
            }
            writer.field("income", round_money(self.income, self.precision));
            writer.field("investments", round_money(self.investments, self.precision));
            writer.field("recurring", round_money(self.recurring, self.precision));
            if empty {
                writer.field("count", self.spending.count);
                writer.field("pending", self.spending.pending);
                self.spending.write_parts(writer, self.precision);
            }
            writer.key("comparison");
            match &self.before {
                None => None::<bool>.write(writer),
                Some((month, spending)) => writer.object(|writer| {
                    writer.field("month", month);
                    spending.write(writer, self.precision);
                }),
            }
        });
    }
}

#[derive(Default)]
struct Bucket {
    /// Whether anything happened by today.
    begun: bool,
    spending: Summary,
    /// The month's spending up to the day of the month that today is.
    to_date: Summary,
    whole: Summary,
    income: f64,
    investments: f64,
    recurring: f64,
}

fn months(
    records: &[Record<'_>],
    recurring: &HashSet<&str>,
    today: &str,
    source: &Source,
) -> Vec<Month> {
    let current = &today[..7];
    let today_day = day_of_month(today);
    let mut buckets: HashMap<(&str, &str), Bucket> = HashMap::new();
    for record in records.iter().filter(|record| record.kind != "Points") {
        let bucket = buckets
            .entry((record.month(), record.currency))
            .or_default();
        let day = day_of_month(&record.transaction.date);
        if record.spends() {
            bucket.whole.add(record, day);
            if day <= today_day {
                bucket.to_date.add(record, day);
            }
        }
        if record.month() != current || *record.transaction.date <= *today {
            bucket.begun = true;
            if record.spends() {
                bucket.spending.add(record, day);
                bucket.recurring += record.recurring(recurring);
            } else if record.kind == "Income" {
                bucket.income += record.amount;
            } else if record.kind == "Investment" {
                bucket.investments += record.amount;
            }
        }
    }
    let mut rows: Vec<_> = buckets
        .iter()
        .filter(|(_, bucket)| bucket.begun)
        .map(|(&(month, currency), bucket)| {
            let before = previous_month(month);
            let earlier = buckets.get(&(before.as_str(), currency)).map(|bucket| {
                if month == current {
                    bucket.to_date.clone()
                } else {
                    bucket.whole.clone()
                }
            });
            Month {
                month: month.to_owned(),
                currency: currency.to_owned(),
                precision: source.money_precision(currency),
                spending: bucket.spending.clone(),
                income: bucket.income,
                investments: bucket.investments,
                recurring: bucket.recurring,
                before: earlier.map(|summary| (before, summary)),
            }
        })
        .collect();
    rows.sort_by(|a, b| (a.month.cmp(&b.month)).then_with(|| unit_order(&a.currency, &b.currency)));
    if !rows.iter().any(|row| row.month == current) {
        let place = rows.partition_point(|row| *row.month <= *current);
        let empty = Month {
            month: current.to_owned(),
            currency: String::new(),
            precision: source.money_precision(""),
            spending: Summary::default(),
            income: 0.0,
            investments: 0.0,
            recurring: 0.0,
            before: None,
        };
        rows.insert(place, empty);
    }
    rows
}

pub fn day_of_month(date: &str) -> usize {
    date[8..10].parse().expect("a checked day")
}

fn previous_month(month: &str) -> String {
    let day = Day::new(&format!("{month}-01")).after(-1, None);
    day.to_string()[..7].to_owned()
}
