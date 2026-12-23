//! `pending-transactions.json`: the entries that wait in Review.

use std::borrow::Cow;

use indexmap::IndexMap;

use crate::Result;
use crate::accounts::Book;
use crate::js::{compact, fixed2};
use crate::json::{Json, Writer, key_order};
use crate::store::Store;
use crate::transactions::{Posting, Transaction, value_in};

pub struct Review<'a>(Vec<Pending<'a>>);

struct Pending<'a> {
    transaction: &'a Transaction<'a>,
    currency: &'a str,
    amount: f64,
    kind: &'static str,
    account: &'a str,
    source_type: &'a str,
}

impl<'a> Review<'a> {
    pub fn new(rows: &'a [Cow<'a, Transaction<'a>>], store: &'a Store<'a>) -> Result<Self> {
        rows.iter()
            .filter(|row| row.pending())
            .filter_map(|row| Pending::new(row, store).transpose())
            .collect::<Result<_>>()
            .map(Self)
    }

    pub fn len(&self) -> usize {
        self.0.len()
    }
}

impl<'a> Pending<'a> {
    /// An entry's row, unless no category or income account in it can be reviewed.
    fn new(transaction: &'a Transaction<'a>, store: &'a Store<'a>) -> Result<Option<Self>> {
        let book = &store.book;
        let points = transaction.only_points();
        let Some(reviewed) = transaction
            .postings
            .iter()
            .find(|posting| posting.points == points && (posting.expense() || posting.income()))
        else {
            return Ok(None);
        };
        let default = store.source.default_currency();
        let currency = transaction.currency(book, store.locale(), default);
        let money = || {
            transaction
                .postings
                .iter()
                .filter(|posting| !posting.points)
        };
        let (kind, amount) = if points {
            ("Points", -reviewed.amount)
        } else if reviewed.expense() {
            let charged = transaction.charged(currency)?;
            let sum = charged.iter().fold(0.0, |sum, (_, amount)| sum + amount);
            let foreign = money().any(|posting| posting.expense() && posting.currency != currency);
            (
                if reviewed.amount >= 0.0 {
                    "Expense"
                } else {
                    "Refund"
                },
                if foreign { fixed2(sum) } else { sum },
            )
        } else {
            let mut sum = 0.0;
            for posting in money().filter(|posting| posting.income()) {
                sum += value_in(posting, currency)?;
            }
            ("Income", sum)
        };
        Ok(Some(Self {
            transaction,
            currency,
            amount,
            kind,
            account: &reviewed.account,
            source_type: source_type(&transaction.postings, book),
        }))
    }
}

/// The card that the entry is on, else the bank account that paid.
fn source_type<'a>(postings: &'a [Posting<'a>], book: &Book<'a>) -> &'a str {
    let of_kind = |kind| {
        postings
            .iter()
            .filter(move |posting| book.kind(&posting.account) == Some(kind))
    };
    if let Some(card) = of_kind("card").next() {
        return book.own_label(&card.account).unwrap_or("Card");
    }
    of_kind("bank")
        .find(|posting| posting.amount < 0.0)
        .or_else(|| of_kind("bank").next())
        .map_or("Derived", |bank| book.label(&bank.account))
}

struct Counts<'a>(IndexMap<&'a str, usize>);

impl<'a> Counts<'a> {
    fn of(names: impl Iterator<Item = &'a str>) -> Self {
        let mut counts = IndexMap::new();
        for name in names {
            *counts.entry(name).or_default() += 1;
        }
        Self(counts)
    }
}

impl Json for Counts<'_> {
    fn write(&self, writer: &mut Writer) {
        let mut counts: Vec<_> = self.0.iter().collect();
        key_order(&mut counts, |(name, _)| name);
        writer.object(|writer| {
            for (name, count) in counts {
                writer.field(name, *count);
            }
        });
    }
}

/// Money added up by currency, so no total ever mixes two.
struct Sums<'a>(IndexMap<&'a str, f64>);

impl<'a> Sums<'a> {
    fn of(rows: &[Pending<'a>], value: impl Fn(f64) -> f64) -> Self {
        let mut sums = IndexMap::new();
        for row in rows.iter().filter(|row| row.kind != "Points") {
            *sums.entry(row.currency).or_insert(0.0) += value(row.amount);
        }
        Self(sums)
    }
}

impl Json for Sums<'_> {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            for (currency, sum) in &self.0 {
                writer.field(currency, fixed2(*sum));
            }
        });
    }
}

impl Json for Review<'_> {
    fn write(&self, writer: &mut Writer) {
        let rows = &self.0;
        writer.object(|writer| {
            writer.key("meta");
            writer.object(|writer| {
                writer.field("ledger", "data/expenses/*.json");
                writer.field("pendingTransactionCount", rows.len());
                writer.field("pendingNetAmount", Sums::of(rows, |amount| amount));
                writer.field("pendingAbsoluteAmount", Sums::of(rows, f64::abs));
                writer.field("byKind", Counts::of(rows.iter().map(|row| row.kind)));
                writer.field(
                    "bySource",
                    Counts::of(rows.iter().map(|row| row.source_type)),
                );
            });
            writer.field("transactions", rows);
        });
    }
}

impl Json for Pending<'_> {
    fn write(&self, writer: &mut Writer) {
        let transaction = self.transaction;
        let source = transaction.source();
        writer.object(|writer| {
            writer.field("id", &transaction.id);
            if let Some(id) = transaction.store_id {
                writer.field("storeId", id);
            }
            writer.field("date", &transaction.date);
            writer.field("originalDate", &transaction.date);
            writer.field("description", &transaction.description);
            writer.key("pattern");
            if source.ends_with(".pdf") {
                transaction.description.to_uppercase().write(writer);
            } else {
                transaction.description.write(writer);
            }
            writer.field("amount", self.amount.abs());
            writer.field("currency", self.currency);
            writer.field("signedAmount", self.amount);
            writer.field("kind", self.kind);
            writer.field("currentAccount", self.account);
            writer.field("source", source);
            writer.field("sourceType", self.source_type);
            writer.field("sourceReference", transaction.reference());
            let end = transaction.statement().and_then(|row| row.end.as_deref());
            writer.field("statementEnd", compact(end.unwrap_or_default()));
            let classification = transaction.classification();
            writer.key("classification");
            if classification.is_empty() {
                "Pending classification".write(writer);
            } else {
                classification.write(writer);
            }
        });
    }
}
