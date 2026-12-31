use indexmap::IndexMap;
use serde::Serialize;
use serde_json::{Number, Value};

use super::scalars::{Day, NonemptyText, code, hex, kebab, whitespace};
use crate::decoding::{choice, closed, fields, optional, read, record, require};
use crate::{Decode, Definitions, FieldError};

const FORMAT: i64 = 2;

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Manifest {
    pub format: i64,
    pub id: String,
    pub name: String,
    pub default_currency: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub locale: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub time_zone: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub start_date: Option<Day>,
    pub modules: Modules,
    pub extensions: IndexMap<String, ExtensionSettings>,
    pub review: Review,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub retention: Option<Retention>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub audit_start: Option<AuditStart>,
}

impl Decode for Manifest {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        let mut fields = fields(value)?;
        let format = read::<Number>(&mut fields, "format")?;
        let version = format.as_i64();
        if version.is_some_and(|n| (0..FORMAT).contains(&n)) {
            return Err(FieldError::new(format!(
                "This ledger uses format {format}. Convert it with AgentExpense 0.3.17 first (docs/VERSIONS.md)."
            ))
            .at("format"));
        }
        if version == Some(3) {
            return Err(FieldError::new(
                "This ledger is in SQLite. Use this command on an export or hand edit.",
            )
            .at("format"));
        }
        if version != Some(FORMAT) {
            let reason = if format.as_str().starts_with('-') {
                "Invalid ledger format.".to_owned()
            } else {
                format!(
                    "This app reads format {FORMAT}; this ledger uses format {format}; a newer AgentExpense is needed."
                )
            };
            return Err(FieldError::new(reason).at("format"));
        }
        let id = read::<String>(&mut fields, "id")?;
        let widths = [8, 4, 4, 4, 12];
        require(
            id.len() == 36
                && id
                    .split('-')
                    .zip(widths)
                    .all(|(part, width)| hex(&part.to_ascii_lowercase(), width)),
            "Expected a UUID",
        )
        .map_err(|e| e.at("id"))?;
        let name = read::<String>(&mut fields, "name")?;
        require(
            name.chars().any(|c| !whitespace(c)),
            "Expected a nonempty name",
        )
        .map_err(|e| e.at("name"))?;
        let default_currency = read::<String>(&mut fields, "defaultCurrency")?;
        require(
            code(regex_end(&default_currency)),
            "Expected a commodity code",
        )
        .map_err(|e| e.at("defaultCurrency"))?;
        let locale = optional::<String>(&mut fields, "locale")?;
        if let Some(locale) = &locale {
            require(valid_locale(regex_end(locale)), "Expected a locale")
                .map_err(|e| e.at("locale"))?;
        }
        let time_zone = optional::<String>(&mut fields, "timeZone")?;
        if let Some(zone) = &time_zone {
            require(valid_zone(regex_end(zone)), "Expected a time zone name")
                .map_err(|e| e.at("timeZone"))?;
        }
        let start_date = optional(&mut fields, "startDate")?;
        let modules = optional(&mut fields, "modules")?.unwrap_or_default();
        let extensions: IndexMap<String, ExtensionSettings> = read(&mut fields, "extensions")?;
        require(
            extensions.keys().all(|name| kebab(regex_end(name))),
            "Expected kebab-case extension names",
        )
        .map_err(|e| e.at("extensions"))?;
        let review = optional(&mut fields, "review")?.unwrap_or_default();
        let retention = optional(&mut fields, "retention")?;
        let audit_start = optional(&mut fields, "auditStart")?;
        closed(fields)?;
        Ok(Self {
            format: FORMAT,
            id,
            name,
            default_currency,
            locale,
            time_zone,
            start_date,
            modules,
            extensions,
            review,
            retention,
            audit_start,
        })
    }
}

// Python's stdlib regular expressions allow a final newline before the $ anchor.
fn regex_end(text: &str) -> &str {
    text.strip_suffix('\n').unwrap_or(text)
}

/// The form of an IANA name. The server checks that the zone exists when it saves one.
fn valid_zone(value: &str) -> bool {
    value.split('/').all(|part| {
        !part.is_empty()
            && part
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_+-".contains(&b))
    })
}

fn valid_locale(value: &str) -> bool {
    let lower = value.to_ascii_lowercase();
    if [
        "en-gb-oed",
        "i-ami",
        "i-bnn",
        "i-default",
        "i-enochian",
        "i-hak",
        "i-klingon",
        "i-lux",
        "i-mingo",
        "i-navajo",
        "i-pwn",
        "i-tao",
        "i-tay",
        "i-tsu",
        "sgn-be-fr",
        "sgn-be-nl",
        "sgn-ch-de",
        "art-lojban",
        "cel-gaulish",
        "no-bok",
        "no-nyn",
        "zh-guoyu",
        "zh-hakka",
        "zh-min",
        "zh-min-nan",
        "zh-xiang",
    ]
    .contains(&lower.as_str())
    {
        return true;
    }
    let mut parts = lower.split('-').peekable();
    let letters = |s: &str, min, max| {
        (min..=max).contains(&s.len()) && s.bytes().all(|b| b.is_ascii_alphabetic())
    };
    let alnum = |s: &str, min, max| {
        (min..=max).contains(&s.len()) && s.bytes().all(|b| b.is_ascii_alphanumeric())
    };
    let language = parts.next().unwrap_or_default();
    if language == "x" {
        return parts.peek().is_some() && parts.all(|p| alnum(p, 1, 8));
    }
    if !letters(language, 2, 8) {
        return false;
    }
    if language.len() <= 3 {
        for _ in 0..3 {
            if parts.next_if(|part| letters(part, 3, 3)).is_none() {
                break;
            }
        }
    }
    parts.next_if(|part| letters(part, 4, 4));
    parts.next_if(|part| {
        letters(part, 2, 2) || (part.len() == 3 && part.bytes().all(|b| b.is_ascii_digit()))
    });
    while parts
        .next_if(|part| {
            alnum(part, 5, 8) || (alnum(part, 4, 4) && part.as_bytes()[0].is_ascii_digit())
        })
        .is_some()
    {}
    while let Some(part) = parts.next() {
        if part == "x" {
            return parts.peek().is_some() && parts.all(|p| alnum(p, 1, 8));
        }
        if !alnum(part, 1, 1) || parts.next_if(|part| alnum(part, 2, 8)).is_none() {
            return false;
        }
        while parts.next_if(|part| alnum(part, 2, 8)).is_some() {}
    }
    true
}

choice!(Weekday {
    Monday => "Monday", Tuesday => "Tuesday", Wednesday => "Wednesday", Thursday => "Thursday",
    Friday => "Friday", Saturday => "Saturday", Sunday => "Sunday",
});

#[derive(Debug, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct Modules {
    pub investments: Investments,
    pub history: History,
    pub weekly_review: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub weekly_review_day: Option<Weekday>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub weekly_review_enabled_on: Option<Day>,
}

impl Decode for Modules {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        let mut fields = fields(value)?;
        let model = Self {
            investments: optional(&mut fields, "investments")?.unwrap_or_default(),
            history: optional(&mut fields, "history")?.unwrap_or_default(),
            weekly_review: optional(&mut fields, "weeklyReview")?.unwrap_or_default(),
            weekly_review_day: optional(&mut fields, "weeklyReviewDay")?,
            weekly_review_enabled_on: optional(&mut fields, "weeklyReviewEnabledOn")?,
        };
        closed(fields)?;
        Ok(model)
    }
}

#[derive(Debug, Serialize)]
#[serde(untagged)]
pub enum Investments {
    Disabled(bool),
    Enabled(Prices),
}

impl Default for Investments {
    fn default() -> Self {
        Self::Enabled(Prices::default())
    }
}

impl Decode for Investments {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        if value.as_bool() == Some(false) {
            return Ok(Self::Disabled(false));
        }
        Prices::decode(value)
            .map(Self::Enabled)
            .map_err(|_| FieldError::new("Expected false or investment settings"))
    }
}

macro_rules! nullable_setting {
    ($name:ident, $field:ident, $key:literal) => {
        #[derive(Debug, Default, Serialize)]
        pub struct $name {
            #[serde(rename = $key)]
            pub $field: Option<NonemptyText>,
        }
        impl Decode for $name {
            fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
                let mut fields = fields(value)?;
                let model = Self {
                    $field: optional(&mut fields, $key)?.flatten(),
                };
                closed(fields)?;
                Ok(model)
            }
        }
    };
}

nullable_setting!(Prices, prices, "prices");
nullable_setting!(History, old_ledger, "oldLedger");
nullable_setting!(Review, storage_key, "storageKey");

record!(ExtensionSettings { ask: bool => "ask" });

#[derive(Debug, Serialize)]
#[serde(transparent)]
pub struct Limit<const HOURS: bool>(Value);

impl<const HOURS: bool> Decode for Limit<HOURS> {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        // validate_manifest uses Python equality for untyped enum members.
        let number = value
            .as_f64()
            .or_else(|| value.as_bool().map(|b| f64::from(u8::from(b))));
        let options: &[f64] = if HOURS {
            &[12., 24., 72., 168.]
        } else {
            &[1., 3., 7., 14., 30.]
        };
        require(
            number.is_some_and(|n| options.contains(&n)),
            "Expected a supported time limit",
        )?;
        Ok(Self(value.clone()))
    }
}

record!(Retention { delete_days: Limit<false> => "delete_days", trash_days: Limit<false> => "trash_days", saved_hours: Limit<true> => "saved_hours" });

record!(AuditStart { after: Option<String> => "after" } check |audit: &AuditStart| require(
    audit.after.as_deref().is_none_or(|id| hex(regex_end(id), 40)), "Expected a commit ID").map_err(|e| e.at("after")));
