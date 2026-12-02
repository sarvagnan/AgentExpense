//! Financial checks on a candidate whose document models have already passed.

mod membership;
mod strict;

use std::collections::{HashMap, HashSet};
use std::sync::Arc;

use indexmap::IndexMap;
use serde_json::Value;

use crate::documents::{Accounts, Entry, Forecast, Posting, Statements, Trash};
use crate::ledger::{ACCOUNTS, DocumentError, FORECAST, LedgerChecks, MANIFEST, STATEMENTS};
use crate::{Decode, Definitions, FieldError};

pub use membership::MembershipError;
pub use strict::{HistoryIndex, StrictError};

pub type RawDocuments = IndexMap<String, Arc<Value>>;

pub struct Documents {
    pub accounts: Accounts,
    pub years: IndexMap<String, Vec<Arc<Entry>>>,
    pub rules: Forecast,
    pub statements: Statements,
    pub start_date: Option<String>,
    raw: RawDocuments,
    locations: HashMap<String, (usize, usize)>,
}

impl Documents {
    pub fn decode(
        raw: serde_json::Map<String, Value>,
        extensions: &Definitions,
        start_date: Option<String>,
        previous: Option<&Self>,
    ) -> Result<Self, FieldError> {
        Self::decode_shared(
            raw.into_iter()
                .map(|(path, value)| (path, Arc::new(value)))
                .collect(),
            extensions,
            start_date,
            previous,
        )
    }

    /// The caller may share immutable documents with its validated baseline.
    /// Pass previous models only when the entry extension definitions agree.
    pub fn decode_shared(
        raw: RawDocuments,
        extensions: &Definitions,
        start_date: Option<String>,
        previous: Option<&Self>,
    ) -> Result<Self, FieldError> {
        // CPython's Decimal also has exponent limits. Keep exceptional spans
        // with the reference context, including its underflow and trap behavior.
        for (path, value) in &raw {
            if !previous
                .and_then(|old| old.raw.get(path))
                .is_some_and(|old| Arc::ptr_eq(old, value))
            {
                Self::check_decimal_context(value)?;
            }
        }
        let read = |path: &str| {
            raw.get(path)
                .map(|value| value.as_ref().clone())
                .ok_or_else(|| FieldError::new("Missing document").at(path))
        };
        let mut years = IndexMap::new();
        let mut locations = HashMap::new();
        for (path, value) in &raw {
            if !path.starts_with("data/expenses/") {
                continue;
            }
            let array = value
                .as_array()
                .ok_or_else(|| FieldError::new("Expected a year array").at(path))?;
            let unchanged =
                previous.filter(|old| old.raw.get(path).is_some_and(|old| Arc::ptr_eq(old, value)));
            let mut entries = Vec::with_capacity(array.len());
            for (row, raw_entry) in array.iter().enumerate() {
                let saved = unchanged
                    .map(|old| Arc::clone(&old.years[path][row]))
                    .or_else(|| {
                        previous.and_then(|old| {
                            let id = raw_entry.get("id")?.as_str()?;
                            let &(year, index) = old.locations.get(id)?;
                            let (old_path, entries) = old.years.get_index(year)?;
                            (&old.raw[old_path][index] == raw_entry)
                                .then(|| Arc::clone(&entries[index]))
                        })
                    });
                let entry = match saved {
                    Some(entry) => entry,
                    None => Arc::new(
                        Entry::decode_with(raw_entry.clone(), extensions)
                            .map_err(|e| e.at(row).at(path))?,
                    ),
                };
                locations.insert(entry.id.to_string(), (years.len(), row));
                entries.push(entry);
            }
            years.insert(path.clone(), entries);
        }
        Ok(Self {
            accounts: Accounts::decode(read(ACCOUNTS)?)?,
            years,
            rules: Forecast::decode(read(FORECAST)?)?,
            statements: Statements::decode(read(STATEMENTS)?)?,
            start_date,
            raw,
            locations,
        })
    }

    pub fn document(&self, path: &str) -> Option<&Value> {
        self.raw.get(path).map(Arc::as_ref)
    }

    pub fn raw(&self) -> &RawDocuments {
        &self.raw
    }

    pub fn validate_models(
        &self,
        trash: Option<&Trash>,
        currencies: &[String],
    ) -> Result<(), DocumentError> {
        LedgerChecks {
            accounts: &self.accounts,
            years: &self.years,
            forecast: &self.rules,
            statements: &self.statements,
            trash,
        }
        .validate(currencies)
    }

    pub fn check_decimal_context(value: &Value) -> Result<(), FieldError> {
        if outside_decimal_context(value) {
            return Err(FieldError::new(
                "Amount may exceed the Python decimal exponent range",
            ));
        }
        Ok(())
    }

    /// Refresh the cached wire value after a validated, committed rename.
    pub fn rename_manifest(&mut self, name: String) {
        Arc::make_mut(&mut self.raw[MANIFEST])["name"] = Value::String(name);
    }

    fn rows(&self) -> impl Iterator<Item = (&Entry, &Value)> {
        self.years.iter().flat_map(|(path, rows)| {
            rows.iter()
                .map(Arc::as_ref)
                .zip(self.raw[path].as_array().expect("decoded year"))
        })
    }

    fn entries(&self) -> Vec<&Entry> {
        let mut entries: Vec<_> = self.years.values().flatten().map(Arc::as_ref).collect();
        entries.sort_by_key(|entry| &*entry.date);
        entries
    }

    fn raw_row(&self, id: &str) -> Option<&Value> {
        let &(year, row) = self.locations.get(id)?;
        let (path, _) = self.years.get_index(year)?;
        Some(&self.raw[path][row])
    }

    fn has_row(&self, id: &str, row: &Value) -> bool {
        self.raw_row(id)
            .is_some_and(|saved| std::ptr::eq(saved, row) || saved == row)
    }

    pub fn check_membership(&self, previous: Option<&Self>) -> Result<Value, MembershipError> {
        membership::check(self, previous)
    }

    /// `forecast` uses the same calendar expansion as the journal writer. Its
    /// output is checked lazily, after actual postings, in strict-check order.
    pub fn check_strict<E>(
        &self,
        baseline: Option<(&Self, &HistoryIndex)>,
        account_order: &[String],
        prices: Option<&str>,
        forecast: impl FnMut(usize) -> Result<Vec<(String, Vec<Posting>)>, E>,
        repr: impl Fn(&str) -> String,
    ) -> Result<Result<HistoryIndex, StrictError>, E> {
        strict::check(self, baseline, account_order, prices, forecast, repr)
    }

    pub fn check_price_coverage<E>(
        &self,
        lines: &str,
        configured: bool,
        mut split: impl FnMut(&str) -> Result<Vec<String>, E>,
        repr: impl Fn(&str) -> String,
    ) -> Result<Result<(), String>, E> {
        use crate::documents::BalanceKind::Investment;

        let mut first_held = IndexMap::new();
        if configured {
            for entry in self.entries() {
                for posting in &entry.postings.0 {
                    if self
                        .accounts
                        .accounts
                        .get(&posting.account)
                        .and_then(|a| a.balance_kind())
                        == Some(Investment)
                        && posting
                            .cost
                            .as_ref()
                            .is_some_and(|c| c.commodity != posting.commodity)
                        && !posting.amount.value.is_zero()
                    {
                        first_held
                            .entry(&*posting.commodity)
                            .or_insert(&*entry.date);
                    }
                }
            }
        }
        let mut priced = HashSet::new();
        for line in strict::lines(lines).filter(|line| !line.is_empty() && !line.starts_with(';')) {
            let parts = split(line)?;
            if parts.len() < 5 || parts[0] != "P" {
                return Ok(Err(format!("Unrecognized price directive: {}", repr(line))));
            }
            if first_held
                .get(parts[2].as_str())
                .is_some_and(|&day| parts[1].as_str() <= day)
            {
                priced.insert(parts[2].clone());
            }
        }
        for (commodity, day) in first_held {
            if !priced.contains(commodity) {
                return Ok(Err(format!(
                    "{commodity}: no price on or before first unit holding {day}"
                )));
            }
        }
        Ok(Ok(()))
    }
}

// This leaves room for the product of two stored amounts and for the running sum.
fn outside_decimal_context(value: &Value) -> bool {
    match value {
        Value::String(text) if text.len() > 400_000 => {
            let amount = text.strip_prefix('-').unwrap_or(text);
            amount
                .bytes()
                .next()
                .is_some_and(|digit| digit.is_ascii_digit())
                && amount
                    .bytes()
                    .all(|byte| byte.is_ascii_digit() || byte == b'.')
        }
        Value::Array(values) => values.iter().any(outside_decimal_context),
        Value::Object(values) => values.values().any(outside_decimal_context),
        _ => false,
    }
}
