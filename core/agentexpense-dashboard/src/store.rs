//! The ledger as the published files read it.

use std::collections::HashSet;
use std::fs;
use std::path::Path;

use agentexpense_core::documents::{BankStatement, CardStatement, Entry, Posting, Statement};
use agentexpense_core::ledger::Ledger;
use agentexpense_store::load_ledger;
use serde_json::{Map, Value, json};

use crate::accounts::Book;
use crate::js::{Locale, space};
use crate::json::{Json, Writer};
use crate::rules::{History, Recurring};
use crate::transactions::Transaction;
use crate::{Result, audit};

/// The documents and settings that everything else borrows from.
pub struct Source {
    pub ledger: Ledger,
    /// `ledger.json` with its defaults filled in.
    pub manifest: Map<String, Value>,
    /// The listed extensions with their fields, for entry details and Edit entry.
    pub extensions: Vec<Value>,
    pub minor_units: Value,
    pub audit: Vec<Value>,
    pub prices: Vec<Prices>,
    pub locale: Locale,
}

impl Source {
    pub fn read(root: &Path, application: &Path) -> Result<Self> {
        let ledger = load_ledger(root, application)?;
        let locale = Locale::new();
        let mut manifest = match read_json(&root.join("ledger.json"))? {
            Value::Object(manifest) => manifest,
            _ => return Err("ledger.json is not an object".into()),
        };
        let extensions = extensions(root, application, &manifest)?;
        complete(&mut manifest);
        let prices = if manifest["modules"]["investments"] == false {
            Vec::new()
        } else {
            match fs::read_to_string(root.join("data/prices/mutual-funds.prices")) {
                Ok(text) => prices(&text, &locale)?,
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => Vec::new(),
                Err(error) => return Err(error.into()),
            }
        };
        Ok(Self {
            manifest,
            extensions,
            minor_units: read_json(&application.join("schema/currency-minor-units.json"))?,
            audit: audit::read(root)?,
            prices,
            locale,
            ledger,
        })
    }

    pub fn default_currency(&self) -> &str {
        &self.ledger.manifest.default_currency
    }

    pub fn money_precision(&self, currency: &str) -> i32 {
        // Preserve fractional allocations and forecast averages in whole-unit currencies.
        self.minor_units[currency].as_i64().unwrap_or(2).max(2) as i32
    }

    pub fn has_fuel(&self) -> bool {
        self.ledger.manifest.extensions.contains_key("fuel")
    }
}

/// The dashboard's view of the entries and rules.
pub struct Store<'a> {
    pub source: &'a Source,
    pub book: Book<'a>,
    pub transactions: Vec<Transaction<'a>>,
    pub rules: Vec<Recurring<'a>>,
}

impl<'a> Store<'a> {
    pub fn new(source: &'a Source) -> Result<Self> {
        let book = Book::new(&source.ledger.accounts);
        let transactions = source
            .ledger
            .years
            .values()
            .flatten()
            .filter(|entry| !only_asserts(entry))
            .map(|entry| Transaction::new(entry, &book))
            .collect();
        let rules = source
            .ledger
            .forecast
            .0
            .iter()
            .map(|rule| Recurring::new(rule, &book))
            .collect::<Result<_>>()?;
        Ok(Self {
            source,
            book,
            transactions,
            rules,
        })
    }

    pub fn history(&self, ignored: &HashSet<&str>) -> History<'_> {
        if self.rules.iter().any(Recurring::varies) {
            History::new(&self.transactions, &self.book, ignored)
        } else {
            History::default()
        }
    }

    pub fn locale(&self) -> &'a Locale {
        &self.source.locale
    }
}

/// An entry that only states balances. One that moves nothing but asserts nothing still counts.
fn only_asserts(entry: &Entry) -> bool {
    entry
        .postings
        .0
        .iter()
        .all(|posting| posting.assertion.is_some() && posting.amount.value.is_zero())
}

pub fn read_json(path: &Path) -> Result<Value> {
    let text = fs::read_to_string(path)?;
    serde_json::from_str(&text).map_err(|error| format!("{}: {error}", path.display()).into())
}

/// The defaults the pages rely on, written into the published manifest.
fn complete(manifest: &mut Map<String, Value>) {
    let given = manifest.get("modules").cloned().unwrap_or_default();
    let investments = if given["investments"] == false {
        json!(false)
    } else {
        json!({"prices": given["investments"]["prices"]})
    };
    let mut modules = json!({
        "investments": investments,
        "history": {"oldLedger": given["history"]["oldLedger"]},
        "weeklyReview": given.get("weeklyReview").filter(|v| !v.is_null()).unwrap_or(&json!(false)),
    });
    for key in ["weeklyReviewDay", "weeklyReviewEnabledOn"] {
        if let Some(value) = given.get(key) {
            modules[key] = value.clone();
        }
    }
    manifest.insert("modules".into(), modules);
    let mut review = json!({"storageKey": null});
    if let Some(Value::Object(given)) = manifest.get("review") {
        for (key, value) in given {
            review[key] = value.clone();
        }
    }
    manifest.insert("review".into(), review);
}

fn extensions(
    root: &Path,
    application: &Path,
    manifest: &Map<String, Value>,
) -> Result<Vec<Value>> {
    let Some(Value::Object(listed)) = manifest.get("extensions") else {
        return Ok(Vec::new());
    };
    listed
        .iter()
        .map(|(name, settings)| {
            // Staged inputs hold a built-in definition as it was at the commit.
            let definition = [
                root.join(format!("extensions/{name}.json")),
                root.join(format!("@extensions/{name}.json")),
                application.join(format!("extensions/{name}.json")),
            ]
            .into_iter()
            .find(|path| path.is_file())
            .ok_or_else(|| format!("extensions/{name}.json is missing"))?;
            let definition = read_json(&definition)?;
            let mut published = Map::new();
            published.insert("name".into(), name.clone().into());
            for (key, value) in [
                ("ask", settings.get("ask")),
                ("description", definition.get("description")),
                ("fields", definition.get("fields")),
            ] {
                if let Some(value) = value {
                    published.insert(key.into(), value.clone());
                }
            }
            Ok(Value::Object(published))
        })
        .collect()
}

pub struct Prices {
    commodity: String,
    currency: String,
    dates: Vec<String>,
    values: Vec<f64>,
}

impl Json for Prices {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            writer.field("commodity", &self.commodity);
            writer.field("currency", &self.currency);
            writer.field("dates", &self.dates);
            writer.field("navs", &self.values);
        });
    }
}

fn prices(text: &str, locale: &Locale) -> Result<Vec<Prices>> {
    let mut series: Vec<Prices> = Vec::new();
    for line in text.split('\n') {
        let line = line.strip_suffix('\r').unwrap_or(line);
        let content = line.trim_start_matches(space);
        if content.is_empty() || content.starts_with(';') {
            continue;
        }
        let (date, commodity, price, currency) =
            price_line(line).ok_or_else(|| format!("Unexpected price line: {line}"))?;
        let place = series
            .iter()
            .position(|item| item.commodity == commodity && item.currency == currency);
        let item = match place {
            Some(place) => &mut series[place],
            None => {
                series.push(Prices {
                    commodity: commodity.to_owned(),
                    currency: currency.to_owned(),
                    dates: Vec::new(),
                    values: Vec::new(),
                });
                series.last_mut().expect("just added")
            }
        };
        item.dates.push(date.to_owned());
        item.values.push(price);
    }
    series.sort_by(|a, b| locale.compare(&a.commodity, &b.commodity));
    match series
        .iter()
        .find(|item| !item.dates.is_sorted_by(|a, b| a < b))
    {
        Some(item) => Err(format!("Prices for {} are not in date order", item.commodity).into()),
        None => Ok(series),
    }
}

/// `P 2026-01-31 "FUND A" 12.5 INR`, with optional quotes around a name without spaces.
fn price_line(line: &str) -> Option<(&str, &str, f64, &str)> {
    let parts: Vec<_> = line.split(' ').collect();
    let ["P", date, commodity, price, currency] = parts[..] else {
        return None;
    };
    let commodity = commodity.strip_prefix('"').unwrap_or(commodity);
    let commodity = commodity.strip_suffix('"').unwrap_or(commodity);
    let digits = |text: &str| !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit());
    let day: Vec<_> = date.split('-').collect();
    let dated = day.iter().map(|part| part.len()).eq([4, 2, 2]) && day.iter().all(|p| digits(p));
    (dated
        && !commodity.is_empty()
        && !commodity.contains('"')
        && plain_number(price)
        && currency.len() == 3
        && currency.bytes().all(|b| b.is_ascii_uppercase()))
    .then_some((date, commodity, price.parse().ok()?, currency))
}

/// Digits with an optional fraction, and no sign.
pub fn plain_number(text: &str) -> bool {
    let digits = |text: &str| !text.is_empty() && text.bytes().all(|b| b.is_ascii_digit());
    match text.split_once('.') {
        Some((whole, fraction)) => digits(whole) && digits(fraction),
        None => digits(text),
    }
}

/// What filed statements confirm, for the Accounts tables. Amounts keep the stored text;
/// readers add them in minor units.
pub struct Facts<'a> {
    pub balances: Vec<Balance<'a>>,
    pub cards: Vec<Card<'a>>,
}

pub struct Balance<'a> {
    account: &'a str,
    date: &'a str,
    amount: &'a str,
    currency: &'a str,
    entry: &'a str,
}

pub struct Card<'a> {
    account: &'a str,
    start: &'a str,
    end: &'a str,
    due: String,
    currency: &'a str,
}

impl<'a> Facts<'a> {
    pub fn new(store: &Store<'a>) -> Result<Self> {
        let source = store.source;
        let mut balances = Vec::new();
        let mut cards = Vec::new();
        for statement in &source.ledger.statements {
            match statement {
                Statement::Card(CardStatement {
                    account,
                    start,
                    end,
                    total_due,
                    ..
                }) => {
                    cards.push(Card {
                        account,
                        start,
                        end,
                        due: total_due.text.clone(),
                        currency: account_currency(&store.book, account)?,
                    });
                }
                Statement::Bank(bank) if bank.source_balance_style.is_some() => cards.push(Card {
                    account: &bank.account,
                    start: &bank.start,
                    end: &bank.end,
                    due: negate(&bank.closing_balance.text),
                    currency: account_currency(&store.book, &bank.account)?,
                }),
                Statement::Bank(bank) => balances.push(confirmed(source, bank)?),
            }
        }
        for balance in &balances {
            if store.book.currency(balance.account) != Some(balance.currency) {
                return Err(format!(
                    "{}: statement fact in the account's currency",
                    balance.account
                )
                .into());
            }
        }
        let misplaced = cards
            .iter()
            .map(|card| (card.account, false))
            .chain(balances.iter().map(|balance| (balance.account, true)))
            .find(|(account, bank)| {
                let kind = store.book.kind(account);
                kind != Some("card") && !(*bank && kind == Some("bank"))
            });
        if let Some((account, _)) = misplaced {
            return Err(format!("{account}: statement fact on a statement account").into());
        }
        let locale = &source.locale;
        balances.sort_by(|a, b| {
            a.date
                .cmp(b.date)
                .then_with(|| locale.compare(a.account, b.account))
                .then_with(|| locale.compare(a.currency, b.currency))
        });
        cards.sort_by(|a, b| {
            a.end
                .cmp(b.end)
                .then_with(|| locale.compare(a.account, b.account))
                .then_with(|| locale.compare(a.currency, b.currency))
        });
        Ok(Self { balances, cards })
    }
}

fn account_currency<'a>(book: &Book<'a>, account: &str) -> Result<&'a str> {
    book.currency(account)
        .ok_or_else(|| format!("{account}: statement account has no currency").into())
}

/// The entry that states the balance a bank statement closes with.
fn confirmed<'a>(source: &'a Source, bank: &'a BankStatement) -> Result<Balance<'a>> {
    let found = bank.assertion_id.as_ref().and_then(|id| {
        let entries = source.ledger.years.values().flatten();
        let entry = entries.into_iter().find(|entry| entry.id == *id)?;
        let stated =
            |posting: &&Posting| posting.account == bank.account && posting.assertion.is_some();
        let posting = entry.postings.0.iter().find(stated)?;
        Some((entry, posting.assertion.as_ref()?))
    });
    let Some((entry, assertion)) = found else {
        let id = &*bank.id;
        return Err(format!("Statement {id} has no closing balance assertion").into());
    };
    if !only_asserts(entry) {
        return Err(
            "A confirmed balance is an assertion-only entry; strict hledger checks verify its amount"
                .into(),
        );
    }
    Ok(Balance {
        account: &bank.account,
        date: &entry.date,
        amount: &assertion.amount.text,
        currency: &assertion.commodity,
        entry: &entry.id,
    })
}

fn negate(text: &str) -> String {
    match text.strip_prefix('-') {
        Some(positive) => positive.to_owned(),
        None if text.bytes().all(|b| matches!(b, b'0' | b'.')) => text.to_owned(),
        None => format!("-{text}"),
    }
}

impl Json for Balance<'_> {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            writer.field("account", self.account);
            writer.field("date", self.date);
            writer.field("amount", self.amount);
            writer.field("currency", self.currency);
            writer.field("entryId", self.entry);
        });
    }
}

impl Json for Card<'_> {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            writer.field("account", self.account);
            writer.field("start", self.start);
            writer.field("end", self.end);
            writer.field("totalDue", &self.due);
            writer.field("currency", self.currency);
        });
    }
}
