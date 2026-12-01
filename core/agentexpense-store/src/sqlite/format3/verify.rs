use std::collections::{BTreeMap, BTreeSet};

use agentexpense_core::documents::{Day, ExtensionDefinition, Manifest, Posting};
use agentexpense_core::ledger::{
    ACCOUNTS, FORECAST, Ledger, MANIFEST, SETTINGS, STATEMENTS, TRASH,
};
use agentexpense_core::save::{Documents, HistoryIndex, MembershipError};
use agentexpense_core::{Decode, Definitions, parse_json};
use serde_json::{Map, Value};

use super::super::{BUILTIN, CURRENCIES, FUEL_LOG, PRICE_BOOK, price_key};
use super::{Compatibility, Result, invalid, same_json};

pub(super) struct Checked {
    pub documents: Documents,
    pub history: HistoryIndex,
}

pub(super) fn prices_active(manifest: &Value) -> bool {
    manifest["modules"]["investments"].as_bool() != Some(false)
}

/// A rename changes no input to the cross-document checks. Still run the
/// manifest decoder and the raw value check the full candidate would apply.
pub(super) fn rename(before: &Value, after: &Value) -> Result<Option<String>> {
    let Some(name) = after.get("name") else {
        return Ok(None);
    };
    let mut expected = before.clone();
    expected["name"] = name.clone();
    if !same_json(&expected, after) {
        return Ok(None);
    }
    let manifest = Manifest::decode(after.clone())?;
    Documents::check_decimal_context(after)?;
    Ok(Some(manifest.name))
}

pub(super) fn currencies(host: &impl Compatibility) -> Result<Vec<u8>> {
    Ok(std::fs::read(host.application().join(&CURRENCIES[1..]))?)
}

pub(super) fn candidate(
    raw: &Map<String, Value>,
    files: &BTreeMap<String, Vec<u8>>,
    host: &impl Compatibility,
    previous: Option<&Checked>,
    currencies: &[u8],
) -> Result<Checked> {
    let manifest = Manifest::decode(raw[MANIFEST].clone())?;
    let mut extensions = Definitions::new();
    let mut tags = BTreeSet::new();
    for name in manifest.extensions.keys() {
        let path = if name == "fuel" {
            BUILTIN.into()
        } else {
            format!("extensions/{name}.json")
        };
        let raw = files
            .get(&path)
            .ok_or_else(|| invalid(format!("Missing definition {path}")))?;
        let def = ExtensionDefinition::decode(parse_json(std::str::from_utf8(raw)?, false)?)?;
        if &*def.name != name
            || def
                .fields
                .values()
                .any(|field| !tags.insert(field.tag().to_owned()))
        {
            return Err(invalid("Invalid extension name or duplicate journal tag"));
        }
        extensions.insert(name.clone(), def);
    }
    if let Some(fuel) = files.get(FUEL_LOG) {
        let value = parse_json(std::str::from_utf8(fuel)?, true)?;
        if !value["entries"].is_array() {
            return Err(invalid("Expected auxiliary fuel entries"));
        }
    }

    let years = raw
        .iter()
        .filter(|(path, _)| path.starts_with("data/expenses/"))
        .map(|(path, v)| Ok((path.clone(), Decode::decode_with(v.clone(), &extensions)?)))
        .collect::<Result<_>>()?;
    let ledger = Ledger {
        manifest,
        accounts: Decode::decode(raw[ACCOUNTS].clone())?,
        years,
        forecast: Decode::decode(raw[FORECAST].clone())?,
        statements: Decode::decode(raw[STATEMENTS].clone())?,
        settings: raw.get(SETTINGS).cloned().map(Decode::decode).transpose()?,
        trash: raw
            .get(TRASH)
            .cloned()
            .map(|v| Decode::decode_with(v, &extensions))
            .transpose()?,
        extensions,
    };
    let codes = serde_json::from_slice::<Vec<String>>(currencies)?;
    ledger.validate(&codes)?;

    let previous_docs = previous.map(|old| &old.documents);
    let documents = Documents::decode(
        raw.clone(),
        &ledger.extensions,
        ledger.manifest.start_date.as_ref().map(ToString::to_string),
        previous_docs,
    )?;
    let membership = documents.check_membership(previous_docs).map_err(|err| {
        if previous_docs.is_none() {
            return err;
        }
        documents.check_membership(None).err().unwrap_or_else(|| {
            MembershipError::Invalid("Incremental and full statement checks disagree".into())
        })
    });
    membership.map_err(|e| {
        invalid(match e {
            MembershipError::Invalid(message) | MembershipError::RowDate(message) => message,
            MembershipError::Unsupported(message) => message.into(),
        })
    })?;

    let prices = if prices_active(&raw[MANIFEST]) {
        files
            .get(PRICE_BOOK)
            .map(|data| std::str::from_utf8(data))
            .transpose()?
    } else {
        None
    };
    if prices_active(&raw[MANIFEST]) {
        let configured = raw[MANIFEST]["modules"]["investments"]["prices"]
            .as_str()
            .is_some();
        documents
            .check_price_coverage(
                prices.unwrap_or_default(),
                configured,
                |line| {
                    let (day, [instrument, quote, amount]) =
                        price_key(line)?.ok_or_else(|| invalid("Invalid price directive"))?;
                    Ok::<_, super::Error>(vec![
                        "P".into(),
                        day,
                        instrument.into(),
                        amount.into(),
                        quote.into(),
                    ])
                },
                |s| format!("{s:?}"),
            )?
            .map_err(invalid)?;
    }

    let order = raw[ACCOUNTS]["accounts"]
        .as_object()
        .ok_or_else(|| invalid("Missing accounts"))?
        .keys()
        .cloned()
        .collect::<Vec<_>>();
    let history = documents
        .check_strict(
            previous.map(|old| (&old.documents, &old.history)),
            &order,
            prices,
            |index| host.forecast(&raw[FORECAST][index]),
            |s| format!("{s:?}"),
        )?
        .map_err(|error| {
            invalid(
                serde_json::to_value(error).expect("serializable strict error")["message"]
                    .as_str()
                    .unwrap_or("Strict check failed"),
            )
        })?;
    Ok(Checked { documents, history })
}

pub(super) fn audit_year(time: &str) -> Result<i64> {
    let date = time
        .get(..10)
        .ok_or_else(|| invalid("Missing audit date"))?;
    Day::decode(Value::String(date.into()))?;
    Ok(date[..4].parse()?)
}

pub type Forecast = Vec<(String, Vec<Posting>)>;
