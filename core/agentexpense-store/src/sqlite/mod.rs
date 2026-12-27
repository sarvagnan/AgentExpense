//! The SQLite ledger and the file names its tables hold.

pub mod format3;

use agentexpense_core::Decode;
use agentexpense_core::documents::Day;
use agentexpense_core::ledger::{FORECAST, STATEMENTS, TRASH};
use agentexpense_core::money::Decimal;
use serde_json::Value;

const DOMAINS: [&str; 8] = [
    "accounts",
    "extensions",
    "entries",
    "rules",
    "statements",
    "audit",
    "prices",
    "evidence",
];
const PRICE_BOOK: &str = "data/prices/mutual-funds.prices";
const PRICE_OPTIONS: &str = "data/prices/fund-sources.json";
const FUEL_LOG: &str = "data/fuel-log.json";
const BUILTIN: &str = "@extensions/fuel.json";
const CURRENCIES: &str = "@schema/currencies.json";

type Result<T> = std::result::Result<T, Box<dyn std::error::Error + Send + Sync>>;

fn domain(path: &str) -> &'static str {
    match path {
        FORECAST => "rules",
        STATEMENTS => "statements",
        _ if path.starts_with(format3::RECONCILIATIONS) => "statements",
        PRICE_BOOK | PRICE_OPTIONS => "prices",
        FUEL_LOG | TRASH => "entries",
        _ if path.starts_with("data/expenses/") => "entries",
        _ if path.starts_with("data/additions/") => "audit",
        _ if path.starts_with("extensions/") || path == BUILTIN => "extensions",
        _ if path.starts_with("Bills/") || path.starts_with("data/trash-files/") => "evidence",
        _ => "accounts",
    }
}

fn price_key(text: &str) -> Result<Option<(String, [&str; 3])>> {
    if text.is_empty() || text.starts_with([';', '#', '*']) {
        return Ok(None);
    }
    let mut fields = Vec::new();
    let mut rest = text;
    while !rest.is_empty() {
        let end = if let Some(quoted) = rest.strip_prefix('"') {
            quoted.find('"').ok_or("Unclosed price symbol")? + 2
        } else {
            rest.find(char::is_whitespace).unwrap_or(rest.len())
        };
        fields.push(&rest[..end]);
        rest = rest[end..].trim_start();
    }
    let ["P", day, instrument, first, second] = fields[..] else {
        return Err("Unsupported price line".into());
    };
    let (amount, quote) = if Decimal::parse(first).is_some() {
        (first, second)
    } else {
        (second, first)
    };
    if Decimal::parse(amount).is_none() {
        return Err("Expected exact decimal price".into());
    }
    let delimiter = |c| matches!(c, '-' | '/' | '.');
    let (year, rest) = day.split_once(delimiter).ok_or("Expected price date")?;
    let separator = day.as_bytes()[year.len()] as char;
    let (month, day) = rest.split_once(separator).ok_or("Expected price date")?;
    let day = format!(
        "{:04}-{:02}-{:02}",
        year.parse::<u16>()?,
        month.parse::<u8>()?,
        day.parse::<u8>()?
    );
    Day::decode(&Value::String(day.clone()))?;
    Ok(Some((
        day,
        [
            instrument.trim_matches('"'),
            quote.trim_matches('"'),
            amount,
        ],
    )))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn prices_keep_exact_amount_and_normalize_the_lookup_date() {
        let key = price_key(r#"P 2026/9/2 "Fictional Fund" INR 10.0000"#).unwrap();
        assert_eq!(
            key,
            Some(("2026-09-02".into(), ["Fictional Fund", "INR", "10.0000"]))
        );
        assert!(price_key("P 2026/2/30 FUND 1.0 INR").is_err());
        assert_eq!(price_key("* Fictional prices").unwrap(), None);
    }
}
