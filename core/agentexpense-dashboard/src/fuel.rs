//! `fuel-log.json`: the ledger's fuel log, with a currency for each fill.

use std::collections::HashMap;
use std::path::Path;

use serde_json::Value;

use crate::Result;
use crate::json;
use crate::store::Store;

/// The log as the pages read it, with its text for `app/data/`.
pub struct FuelLog {
    pub text: Vec<u8>,
    pub value: Value,
}

pub fn fuel_log(root: &Path, store: &Store<'_>) -> Result<Option<FuelLog>> {
    if !store.source.has_fuel() {
        return Ok(None);
    }
    let invalid = |reason: &str| {
        format!("The fuel extension is listed; supply a valid data/fuel-log.json: {reason}")
    };
    let text = std::fs::read_to_string(root.join("data/fuel-log.json")).map_err(|error| {
        if error.kind() == std::io::ErrorKind::NotFound {
            invalid("the file is missing.")
        } else {
            invalid(&error.to_string())
        }
    })?;
    // The parser's own message would quote the file.
    let mut value: Value =
        serde_json::from_str(&text).map_err(|_| invalid("it is not valid JSON."))?;
    let entries = value
        .get_mut("entries")
        .and_then(Value::as_array_mut)
        .filter(|entries| entries.iter().all(Value::is_object))
        .ok_or_else(|| invalid("entries must be a list of objects."))?;
    if entries.is_empty() {
        let text = text.into_bytes();
        return Ok(Some(FuelLog { text, value }));
    }
    let default = store.source.default_currency();
    let currencies: HashMap<&str, &str> = store
        .transactions
        .iter()
        .map(|transaction| {
            let currency = transaction.currency(&store.book, store.locale(), default);
            (&*transaction.id, currency)
        })
        .collect();
    for item in entries {
        if item["currency"].as_str().is_none_or(str::is_empty) {
            let entry = item["entryId"].as_str().unwrap_or_default();
            item["currency"] = (*currencies.get(entry).unwrap_or(&default)).into();
        }
    }
    let text = json::pretty(&value);
    Ok(Some(FuelLog { text, value }))
}
