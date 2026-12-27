//! Strict decoding and Pydantic-style paths without an additional path dependency.

use std::fmt;
use std::hash::Hash;

use indexmap::{IndexMap, IndexSet};
use serde::Serialize;
use serde_json::map::{Entry, Map};
use serde_json::{Number, Value};

#[derive(Debug, PartialEq, Eq)]
pub struct FieldError {
    pub field: String,
    pub reason: String,
}

impl FieldError {
    pub fn new(reason: impl Into<String>) -> Self {
        Self {
            field: String::new(),
            reason: reason.into(),
        }
    }

    pub fn at(mut self, part: impl fmt::Display) -> Self {
        self.field = if self.field.is_empty() {
            part.to_string()
        } else {
            format!("{part}.{}", self.field)
        };
        self
    }
}

impl fmt::Display for FieldError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.field, self.reason)
    }
}

impl std::error::Error for FieldError {}

pub type Definitions = IndexMap<String, crate::documents::ExtensionDefinition>;

pub trait Decode: Sized {
    fn decode(value: &Value) -> Result<Self, FieldError> {
        Self::decode_with(value, &Definitions::new())
    }

    fn decode_with(value: &Value, definitions: &Definitions) -> Result<Self, FieldError>;
}

impl Decode for Value {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        Ok(value.clone())
    }
}

impl Decode for String {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        match value {
            Value::String(text) => Ok(text.clone()),
            _ => Err(FieldError::new("Input should be a valid string")),
        }
    }
}

impl Decode for bool {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        value
            .as_bool()
            .ok_or_else(|| FieldError::new("Input should be a valid boolean"))
    }
}

impl<T: Decode> Decode for Option<T> {
    fn decode_with(value: &Value, definitions: &Definitions) -> Result<Self, FieldError> {
        if value.is_null() {
            Ok(None)
        } else {
            T::decode_with(value, definitions).map(Some)
        }
    }
}

impl Decode for Number {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        match value {
            Value::Number(n) if !n.as_str().contains(['.', 'e', 'E']) => Ok(n.clone()),
            _ => Err(FieldError::new("Input should be a valid integer")),
        }
    }
}

impl<T: Decode> Decode for Vec<T> {
    fn decode_with(value: &Value, definitions: &Definitions) -> Result<Self, FieldError> {
        let Value::Array(items) = value else {
            return Err(FieldError::new("Input should be a valid list"));
        };
        items
            .iter()
            .enumerate()
            .map(|(index, value)| T::decode_with(value, definitions).map_err(|e| e.at(index)))
            .collect()
    }
}

fn object(value: &Value) -> Result<&Map<String, Value>, FieldError> {
    match value {
        Value::Object(map) => Ok(map),
        _ => Err(FieldError::new("Input should be a valid dictionary")),
    }
}

impl<K: Decode + Eq + Hash, V: Decode> Decode for IndexMap<K, V> {
    fn decode_with(value: &Value, definitions: &Definitions) -> Result<Self, FieldError> {
        object(value)?
            .iter()
            .map(|(key, value)| {
                let parsed_key = K::decode_with(&Value::String(key.clone()), definitions)
                    .map_err(|e| e.at("[key]").at(key))?;
                let parsed_value = V::decode_with(value, definitions).map_err(|e| e.at(key))?;
                Ok((parsed_key, parsed_value))
            })
            .collect()
    }
}

#[derive(Debug, Serialize)]
#[serde(transparent)]
pub struct Unique<T>(pub Vec<T>);

impl<T: Decode + Eq + Hash> Decode for Unique<T> {
    fn decode_with(value: &Value, definitions: &Definitions) -> Result<Self, FieldError> {
        let items = Vec::<T>::decode_with(value, definitions)?;
        let seen: IndexSet<_> = items.iter().collect();
        require(seen.len() == items.len(), "items must be unique")?;
        Ok(Self(items))
    }
}

#[derive(Debug, Serialize)]
#[serde(transparent)]
pub struct NonEmpty<T>(pub Vec<T>);

impl<T: Decode> Decode for NonEmpty<T> {
    fn decode_with(value: &Value, definitions: &Definitions) -> Result<Self, FieldError> {
        let items = Vec::<T>::decode_with(value, definitions)?;
        require(!items.is_empty(), "List should have at least 1 item")?;
        Ok(Self(items))
    }
}

/// An object's members, taken by name. Stored documents keep the declared order, so a
/// read normally finds the next member without hashing keys or shifting the others.
pub(crate) struct Fields<'a> {
    passed: Vec<(&'a String, &'a Value)>,
    rest: serde_json::map::Iter<'a>,
}

impl<'a> Fields<'a> {
    pub(crate) fn take(&mut self, key: &str) -> Option<&'a Value> {
        if let Some(index) = self.passed.iter().position(|(name, _)| *name == key) {
            return Some(self.passed.remove(index).1);
        }
        for (name, value) in self.rest.by_ref() {
            if name == key {
                return Some(value);
            }
            self.passed.push((name, value));
        }
        None
    }
}

pub(crate) fn fields(value: &Value) -> Result<Fields<'_>, FieldError> {
    Ok(Fields {
        passed: Vec::new(),
        rest: object(value)?.iter(),
    })
}

pub(crate) fn read<T: Decode>(fields: &mut Fields<'_>, key: &str) -> Result<T, FieldError> {
    read_with(fields, key, &Definitions::new())
}

pub(crate) fn read_with<T: Decode>(
    fields: &mut Fields<'_>,
    key: &str,
    definitions: &Definitions,
) -> Result<T, FieldError> {
    let value = fields
        .take(key)
        .ok_or_else(|| FieldError::new("Field required").at(key))?;
    T::decode_with(value, definitions).map_err(|error| error.at(key))
}

pub(crate) fn optional<T: Decode>(
    fields: &mut Fields<'_>,
    key: &str,
) -> Result<Option<T>, FieldError> {
    fields
        .take(key)
        .map(|value| T::decode(value).map_err(|error| error.at(key)))
        .transpose()
}

pub(crate) fn closed(fields: Fields<'_>) -> Result<(), FieldError> {
    match fields.passed.into_iter().chain(fields.rest).next() {
        Some((field, _)) => Err(FieldError::new("Extra inputs are not permitted").at(field)),
        None => Ok(()),
    }
}

pub(crate) fn require(ok: bool, reason: impl Into<String>) -> Result<(), FieldError> {
    if ok {
        Ok(())
    } else {
        Err(FieldError::new(reason))
    }
}

// The layout formatter already recognizes JSON delimiters and string escapes.
// Reuse its scanner. Plain text, literals and short whole numbers are decoded here;
// serde_json validates and decodes every other scalar and words its errors.
// Walking the original object members preserves duplicate-key diagnostics and
// avoids treating a user key as serde_json's arbitrary-precision number marker.
pub fn parse_json(source: &str, reject_duplicates: bool) -> Result<Value, FieldError> {
    use crate::canonical::Input;
    fn text(encoded: &str) -> Result<String, FieldError> {
        let text = &encoded[1..encoded.len() - 1];
        if text.bytes().all(|byte| byte >= b' ' && byte != b'\\') {
            return Ok(text.to_owned());
        }
        serde_json::from_str(encoded).map_err(|e| FieldError::new(e.to_string()))
    }
    fn scalar(text: &str) -> Result<Value, FieldError> {
        match text {
            "null" => return Ok(Value::Null),
            "true" => return Ok(Value::Bool(true)),
            "false" => return Ok(Value::Bool(false)),
            _ => (),
        }
        // Every whole number of up to 19 digits fits, and prints as it was written.
        if text.len() <= 19
            && text.bytes().all(|byte| byte.is_ascii_digit())
            && (text == "0" || !text.starts_with('0'))
            && let Ok(number) = text.parse::<u64>()
        {
            return Ok(number.into());
        }
        serde_json::from_str(text).map_err(|e| FieldError::new(e.to_string()))
    }
    fn parse(
        input: &mut Input<'_>,
        reject_duplicates: bool,
        depth: usize,
        members: usize,
    ) -> Result<Value, FieldError> {
        let invalid = || FieldError::new("Invalid JSON");
        if depth > 768 {
            return Err(FieldError::new("JSON is nested too deeply"));
        }
        match input.next() {
            Some(b'{') => {
                input.take(b'{');
                let mut map = Map::with_capacity(members);
                if !input.take(b'}') {
                    loop {
                        let encoded = input.string().map_err(|_| invalid())?;
                        let key = text(encoded)?;
                        if !input.take(b':') {
                            return Err(invalid());
                        }
                        let item = parse(input, reject_duplicates, depth + 1, 0)
                            .map_err(|e| e.at(&key))?;
                        match map.entry(key) {
                            Entry::Occupied(member) if reject_duplicates => {
                                let key = member.key();
                                return Err(FieldError::new(format!(
                                    "Duplicate JSON key: {key:?}"
                                ))
                                .at(key));
                            }
                            Entry::Occupied(mut member) => {
                                member.insert(item);
                            }
                            Entry::Vacant(member) => {
                                member.insert(item);
                            }
                        }
                        if input.take(b'}') {
                            break;
                        }
                        if !input.take(b',') {
                            return Err(invalid());
                        }
                    }
                }
                Ok(Value::Object(map))
            }
            Some(b'[') => {
                input.take(b'[');
                let mut items = Vec::new();
                if !input.take(b']') {
                    // Rows of one list usually have as many members as the row before.
                    let mut members = 0;
                    loop {
                        let item = parse(input, reject_duplicates, depth + 1, members)
                            .map_err(|e| e.at(items.len()))?;
                        members = item.as_object().map_or(0, |row| row.len().min(32));
                        items.push(item);
                        if input.take(b']') {
                            break;
                        }
                        if !input.take(b',') {
                            return Err(invalid());
                        }
                    }
                }
                Ok(Value::Array(items))
            }
            Some(b'"') => {
                let encoded = input.string().map_err(|_| invalid())?;
                text(encoded).map(Value::String)
            }
            Some(_) => scalar(input.scalar()),
            None => Err(invalid()),
        }
    }
    let mut input = Input(source);
    let value = parse(&mut input, reject_duplicates, 0, 0)?;
    require(input.next().is_none(), "Trailing data after JSON value")?;
    Ok(value)
}

macro_rules! record {
    ($(#[$meta:meta])* $name:ident { $($member:ident : $ty:ty => $key:literal),* $(,)? } $(check $check:expr)?) => {
        $(#[$meta])*
        #[derive(Debug, serde::Serialize)]
        pub struct $name {
            $(#[serde(rename = $key)] pub $member: $ty,)*
        }
        impl $crate::Decode for $name {
            fn decode_with(value: &serde_json::Value, definitions: &$crate::Definitions) -> Result<Self, $crate::FieldError> {
                let mut fields = $crate::decoding::fields(value)?;
                let model = Self {
                    $($member: $crate::decoding::read_with(&mut fields, $key, definitions)?,)*
                };
                $crate::decoding::closed(fields)?;
                $(($check)(&model)?;)?
                Ok(model)
            }
        }
    };
}

macro_rules! choice {
    ($name:ident { $($variant:ident => $key:literal),+ $(,)? }) => {
        #[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize)]
        pub enum $name {
            $(#[serde(rename = $key)] $variant,)+
        }
        impl $crate::Decode for $name {
            fn decode_with(value: &serde_json::Value, _: &$crate::Definitions) -> Result<Self, $crate::FieldError> {
                match value.as_str() {
                    $(Some($key) => Ok(Self::$variant),)+
                    _ => Err($crate::FieldError::new(concat!("Expected one of: ", $($key, " "),+))),
                }
            }
        }
    };
}

pub(crate) use {choice, record};

#[cfg(test)]
mod tests {
    use super::parse_json;

    #[test]
    fn detects_escaped_duplicate_keys_with_a_path() {
        let json = r#"{"rows":[{"key":1,"k\u0065y":2}]}"#;
        let error = parse_json(json, true).unwrap_err();
        assert_eq!(error.field, "rows.0.key");
        assert_eq!(parse_json(json, false).unwrap()["rows"][0]["key"], 2);
    }

    #[test]
    fn keeps_large_integers_and_ordinary_keys() {
        let json = r#"{"$serde_json::private::Number":"text","long":1234567890123456789012345678901234567890}"#;
        assert_eq!(parse_json(json, true).unwrap().to_string(), json);
    }
}
