//! Stored entries as the dashboard counts them, and whose money each one moved (`currency.mjs`).

use std::borrow::Cow;
use std::cmp::Ordering;

use agentexpense_core::documents::{Entry, Line, StatementRow, Status};
use agentexpense_core::money::CostPer;
use serde_json::Value;

use crate::Result;
use crate::accounts::Book;
use crate::js::{Locale, compact, decimal, fixed2, unit_order};
use crate::json::{Json, Writer};

type Stored = agentexpense_core::documents::Posting;

#[derive(Clone, Debug)]
pub struct Posting<'a> {
    pub account: Cow<'a, str>,
    pub amount: f64,
    pub currency: &'a str,
    pub points: bool,
    /// The money the posting's cost comes to, signed as its quantity.
    pub cost: Option<(&'a str, f64)>,
}

impl<'a> Posting<'a> {
    pub fn new(posting: &'a Stored, book: &Book<'_>) -> Self {
        let amount = decimal(&posting.amount.text);
        Self {
            account: compact(&posting.account),
            amount,
            currency: &posting.commodity,
            points: book.is_points(&posting.commodity),
            cost: posting.cost.as_ref().map(|cost| {
                let value = decimal(&cost.amount.text);
                let total = match cost.per {
                    CostPer::Total => value,
                    CostPer::Unit => value * amount,
                };
                let sign = if amount == 0.0 { 0.0 } else { amount.signum() };
                (&*cost.commodity, fixed2(sign * total.abs()))
            }),
        }
    }

    pub fn expense(&self) -> bool {
        self.account.starts_with("Expenses:")
    }

    pub fn income(&self) -> bool {
        self.account.starts_with("Income:")
    }

    /// Points without a cost in money pay for nothing the pages can value.
    pub fn only_points(&self) -> bool {
        self.points && self.cost.is_none()
    }

    pub fn write_fields(&self, writer: &mut Writer) {
        writer.field("account", &self.account);
        writer.field("amount", self.amount);
        writer.field("currency", self.currency);
        self.write_extras(writer);
    }

    pub fn write_extras(&self, writer: &mut Writer) {
        if self.points {
            writer.field("points", true);
        }
        if let Some((currency, cost)) = self.cost {
            writer.field("costCurrency", currency);
            writer.field("cost", cost);
        }
    }
}

impl Json for Posting<'_> {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| self.write_fields(writer));
    }
}

/// An actual entry, one funding currency's share of it, or a forecast occurrence.
#[derive(Clone)]
pub struct Transaction<'a> {
    pub id: Cow<'a, str>,
    /// The entry this row is one currency's share of.
    pub store_id: Option<&'a str>,
    pub date: Cow<'a, str>,
    pub description: Cow<'a, str>,
    pub sources: &'a [Line],
    pub postings: Vec<Posting<'a>>,
    /// The extensions' groups by name: null when the entry has none.
    pub extensions: Value,
    /// The stored entry. A forecast occurrence has none.
    pub entry: Option<&'a Entry>,
}

impl<'a> Transaction<'a> {
    pub fn new(entry: &'a Entry, book: &Book<'_>) -> Self {
        Self {
            id: Cow::Borrowed(&entry.id),
            store_id: None,
            date: Cow::Borrowed(&entry.date),
            description: compact(&entry.description),
            sources: &entry.evidence,
            postings: postings(&entry.postings.0, book),
            extensions: serde_json::to_value(&entry.extensions).expect("groups are JSON"),
            entry: Some(entry),
        }
    }

    pub fn only_points(&self) -> bool {
        self.postings.iter().all(Posting::only_points)
    }

    /// The posting that paid (or was paid): the one the row's currency comes from.
    pub fn payment(&self, book: &Book<'_>, locale: &Locale) -> Option<&Posting<'a>> {
        if self.only_points() {
            return self
                .postings
                .iter()
                .find(|posting| book.kind(&posting.account) == Some("points"));
        }
        let mut candidates: Vec<_> = self
            .postings
            .iter()
            .filter(|posting| {
                !matches!(
                    posting.account.split(':').next(),
                    Some("Expenses" | "Income")
                ) && funding(posting, book)
            })
            .collect();
        let value = |posting: &Posting<'a>| match posting.cost {
            Some((currency, cost)) if posting.points => (currency, cost.abs()),
            _ => (posting.currency, posting.amount.abs()),
        };
        candidates.sort_by(|a, b| {
            let (a, b) = (value(a), value(b));
            if a.0 == b.0 {
                b.1.partial_cmp(&a.1).unwrap_or(Ordering::Equal)
            } else {
                locale.compare(a.0, b.0)
            }
        });
        candidates
            .iter()
            .find(|posting| posting.amount < 0.0)
            .or(candidates.first())
            .copied()
    }

    pub fn currency(&self, book: &Book<'a>, locale: &Locale, fallback: &'a str) -> &'a str {
        self.payment(book, locale)
            .map_or(fallback, |posting| funding_currency(posting, book))
    }

    /// One row for each currency that funds an independent part of the entry. Every
    /// posting belongs to one row, so no account balance counts a posting twice.
    pub fn funded(&self, book: &Book<'a>) -> Result<Vec<Cow<'_, Self>>> {
        if self.postings.len() < 3
            || !self
                .postings
                .iter()
                .any(|posting| posting.expense() || posting.income())
        {
            return Ok(vec![Cow::Borrowed(self)]);
        }
        let mut expenses = self
            .postings
            .iter()
            .filter(|posting| !posting.points && posting.expense())
            .peekable();
        let paid = expenses.peek().is_some() && !expenses.all(|posting| posting.amount <= 0.0);
        let mut currencies: Vec<&str> = self
            .postings
            .iter()
            .filter(|posting| {
                !posting.expense()
                    && !posting.income()
                    && funding(posting, book)
                    && if paid {
                        posting.amount < 0.0
                    } else {
                        posting.amount > 0.0
                    }
            })
            .map(|posting| funding_currency(posting, book))
            .collect();
        currencies.sort_by(|a, b| unit_order(a, b));
        currencies.dedup();
        if currencies.len() < 2 {
            return Ok(vec![Cow::Borrowed(self)]);
        }
        let mut groups = vec![Vec::new(); currencies.len()];
        for posting in &self.postings {
            let place = |currency: &str| currencies.iter().position(|code| *code == currency);
            let group = if posting.only_points() {
                Some(0)
            } else {
                posting
                    .cost
                    .and_then(|(currency, _)| place(currency))
                    .or_else(|| place(posting.currency))
            };
            let Some(group) = group else {
                return Err(format!(
                    "Cannot determine funding currency for {}: {}",
                    self.id, posting.account
                )
                .into());
            };
            groups[group].push(posting.clone());
        }
        let store_id = self.entry.map(|entry| &*entry.id);
        Ok(currencies
            .into_iter()
            .zip(groups)
            .map(|(currency, postings)| {
                Cow::Owned(Self {
                    id: format!("{}-{currency}", self.id).into(),
                    store_id,
                    postings,
                    ..self.clone()
                })
            })
            .collect())
    }

    /// What each expense posting cost in the row's currency. A foreign expense takes its
    /// share of the money that actually left, not of the rounded cost on its posting.
    pub fn charged(&self, currency: &str) -> Result<Vec<(&str, f64)>> {
        let expenses: Vec<_> = self
            .postings
            .iter()
            .filter(|posting| !posting.points && posting.expense())
            .collect();
        let foreign: Vec<_> = expenses
            .iter()
            .filter(|posting| posting.currency != currency)
            .collect();
        if foreign.is_empty() {
            return Ok(expenses
                .iter()
                .map(|posting| (&*posting.account, posting.amount))
                .collect());
        }
        let native = expenses
            .iter()
            .filter(|posting| posting.currency == currency)
            .fold(0.0, |sum, posting| sum + posting.amount);
        let mut moved = 0.0;
        for posting in &self.postings {
            if !posting.expense()
                && (posting.currency == currency
                    || posting.cost.is_some_and(|(code, _)| code == currency))
            {
                moved += value_in(posting, currency)?;
            }
        }
        let remaining = -moved - native;
        // One original currency shares the charge by amount. Several need their stated
        // costs as weights, still reconciled to the charge.
        let single = foreign
            .iter()
            .all(|posting| posting.currency == foreign[0].currency);
        let weight = |posting: &Posting<'_>| {
            if single {
                Ok(posting.amount)
            } else {
                value_in(posting, currency)
            }
        };
        let mut total = 0.0;
        for posting in &foreign {
            total += weight(posting)?;
        }
        if total == 0.0 && remaining != 0.0 {
            return Err(format!("Cannot allocate {currency} charge for {}", self.id).into());
        }
        let rate = if total == 0.0 { 0.0 } else { remaining / total };
        expenses
            .iter()
            .map(|posting| {
                let amount = if posting.currency == currency {
                    posting.amount
                } else {
                    weight(posting)? * rate
                };
                Ok((&*posting.account, amount))
            })
            .collect()
    }

    pub fn statement(&self) -> Option<&'a StatementRow> {
        self.entry?.statement.as_ref()
    }

    /// The first identifier of the entry's statement row, which the pages show as its reference.
    pub fn reference(&self) -> String {
        self.statement()
            .and_then(|row| {
                row.serial
                    .as_ref()
                    .map(ToString::to_string)
                    .or_else(|| row.source_row.as_ref().map(ToString::to_string))
                    .or_else(|| row.page.as_ref().map(ToString::to_string))
                    .or_else(|| row.source_page.as_ref().map(ToString::to_string))
            })
            .map_or_else(String::new, |text| compact(&text).into_owned())
    }

    pub fn classification(&self) -> Cow<'a, str> {
        compact(
            self.entry
                .and_then(|entry| entry.classification.as_deref())
                .unwrap_or_default(),
        )
    }

    pub fn pending(&self) -> bool {
        self.entry
            .is_some_and(|entry| entry.status == Status::Pending)
    }

    pub fn source(&self) -> &'a str {
        self.sources
            .first()
            .map_or("Derived ledger entry", |source| source)
    }

    /// The stored entry with the dashboard's names and numbers in it.
    pub fn document(&self, link: Option<(&str, &str)>) -> TransactionDocument<'_, 'a> {
        let mut stored =
            serde_json::to_value(self.entry.expect("an actual entry")).expect("an entry is JSON");
        if let Some((id, occurrence)) = link {
            stored["rule"] = serde_json::json!({"id": id, "occurrence": occurrence});
        }
        TransactionDocument {
            transaction: self,
            stored,
        }
    }
}

pub struct TransactionDocument<'t, 'a> {
    transaction: &'t Transaction<'a>,
    stored: Value,
}

impl Json for TransactionDocument<'_, '_> {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            for (key, value) in self.stored.as_object().expect("an entry object") {
                match key.as_str() {
                    "description" => writer.field(key, &self.transaction.description),
                    "postings" => writer.field(key, &self.transaction.postings),
                    _ => writer.field(key, value),
                }
            }
            writer.field("sources", self.transaction.sources);
        });
    }
}

pub fn postings<'a>(stored: &'a [Stored], book: &Book<'_>) -> Vec<Posting<'a>> {
    stored
        .iter()
        .map(|posting| Posting::new(posting, book))
        .collect()
}

fn funding(posting: &Posting<'_>, book: &Book<'_>) -> bool {
    !matches!(book.kind(&posting.account), Some("investment" | "person")) && !posting.only_points()
}

pub fn funding_currency<'a>(posting: &Posting<'a>, book: &Book<'a>) -> &'a str {
    match posting.cost {
        Some((currency, _)) if posting.points => currency,
        _ => book.currency(&posting.account).unwrap_or(posting.currency),
    }
}

/// The posting's amount in a currency, by its cost when it is held in another commodity.
pub fn value_in(posting: &Posting<'_>, currency: &str) -> Result<f64> {
    if posting.amount == 0.0 {
        return Ok(0.0);
    }
    if posting.currency == currency {
        return Ok(posting.amount);
    }
    match posting.cost {
        Some((code, cost)) if code == currency => Ok(cost),
        _ => Err(format!(
            "Missing {currency} cost for {} ({})",
            posting.account, posting.currency
        )
        .into()),
    }
}
