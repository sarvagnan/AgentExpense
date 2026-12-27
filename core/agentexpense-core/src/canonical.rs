use std::fmt;

/// The encoder output has an unexpected token or mismatched delimiter.
#[derive(Debug, PartialEq, Eq)]
pub struct InvalidJson;

impl fmt::Display for InvalidJson {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("expected encoded JSON")
    }
}

impl std::error::Error for InvalidJson {}

/// Format one encoded JSON value in the ledger's canonical layout.
///
/// The input comes from a JSON encoder with printable Unicode left unescaped.
/// Object order and the encoded scalar spellings are preserved. The formatter
/// recognises JSON structure and leaves scalar validation to the encoder.
pub fn canonical_text(json: &str, flat: bool) -> Result<String, InvalidJson> {
    let mut input = Input(json);
    let value = input.value()?;
    if input.next().is_some() {
        return Err(InvalidJson);
    }
    let mut layout = Layout {
        flat,
        output: String::with_capacity(json.len() + 1),
    };
    layout.value(&value, 0, false);
    layout.output.push('\n');
    Ok(layout.output)
}

enum Value<'a> {
    Scalar(&'a str),
    Array(Vec<Value<'a>>),
    Object(Vec<(&'a str, Value<'a>)>),
}

impl Value<'_> {
    fn plain(&self) -> bool {
        match self {
            Self::Scalar(_) => true,
            Self::Array(items) => items.is_empty(),
            Self::Object(items) => items.is_empty(),
        }
    }
}

pub(crate) struct Input<'a>(pub(crate) &'a str);

impl<'a> Input<'a> {
    pub(crate) fn next(&mut self) -> Option<u8> {
        let bytes = self.0.as_bytes();
        let start = bytes
            .iter()
            .position(|byte| !matches!(byte, b' ' | b'\t' | b'\n' | b'\r'))
            .unwrap_or(bytes.len());
        self.0 = &self.0[start..];
        bytes.get(start).copied()
    }

    pub(crate) fn take(&mut self, byte: u8) -> bool {
        if self.next() != Some(byte) {
            return false;
        }
        self.0 = &self.0[1..];
        true
    }

    pub(crate) fn string(&mut self) -> Result<&'a str, InvalidJson> {
        if self.next() != Some(b'"') {
            return Err(InvalidJson);
        }
        let bytes = self.0.as_bytes();
        let mut index = 1;
        while let Some(byte) = bytes.get(index) {
            index += match byte {
                b'"' => {
                    let (string, remaining) = self.0.split_at(index + 1);
                    self.0 = remaining;
                    return Ok(string);
                }
                b'\\' => 2,
                _ => 1,
            };
        }
        Err(InvalidJson)
    }

    fn items<T>(
        &mut self,
        end: u8,
        mut item: impl FnMut(&mut Self) -> Result<T, InvalidJson>,
    ) -> Result<Vec<T>, InvalidJson> {
        let mut items = Vec::new();
        if self.take(end) {
            return Ok(items);
        }
        loop {
            items.push(item(self)?);
            if self.take(end) {
                return Ok(items);
            }
            if !self.take(b',') {
                return Err(InvalidJson);
            }
        }
    }

    fn member(&mut self) -> Result<(&'a str, Value<'a>), InvalidJson> {
        let key = self.string()?;
        if !self.take(b':') {
            return Err(InvalidJson);
        }
        Ok((key, self.value()?))
    }

    pub(crate) fn scalar(&mut self) -> &'a str {
        let end = self
            .0
            .bytes()
            .position(|byte| matches!(byte, b',' | b']' | b'}' | b' ' | b'\t' | b'\n' | b'\r'))
            .unwrap_or(self.0.len());
        let (scalar, remaining) = self.0.split_at(end);
        self.0 = remaining;
        scalar
    }

    fn value(&mut self) -> Result<Value<'a>, InvalidJson> {
        match self.next() {
            Some(b'{') => {
                self.0 = &self.0[1..];
                self.items(b'}', Self::member).map(Value::Object)
            }
            Some(b'[') => {
                self.0 = &self.0[1..];
                self.items(b']', Self::value).map(Value::Array)
            }
            Some(b'"') => self.string().map(Value::Scalar),
            Some(b'-' | b'0'..=b'9' | b't' | b'f' | b'n') => Ok(Value::Scalar(self.scalar())),
            _ => Err(InvalidJson),
        }
    }
}

struct Layout {
    flat: bool,
    output: String,
}

impl Layout {
    fn line(&mut self, level: usize) {
        self.output.push('\n');
        for _ in 0..level {
            self.output.push_str("  ");
        }
    }

    fn item(&mut self, index: usize, level: usize, compact: bool) {
        if index > 0 {
            self.output.push(',');
        }
        if !compact {
            self.line(level);
        } else if index > 0 {
            self.output.push(' ');
        }
    }

    fn array(&mut self, items: &[Value<'_>], level: usize, compact: bool, postings: bool) {
        self.output.push('[');
        for (index, value) in items.iter().enumerate() {
            self.item(index, level + 1, compact);
            self.value(value, level + 1, compact || postings);
        }
        if !items.is_empty() && !compact {
            self.line(level);
        }
        self.output.push(']');
    }

    fn value(&mut self, value: &Value<'_>, level: usize, compact: bool) {
        match value {
            Value::Scalar(text) => self.output.push_str(text),
            Value::Array(items) => self.array(items, level, compact, false),
            Value::Object(items) => {
                let compact = compact || self.flat && items.iter().all(|(_, value)| value.plain());
                self.output.push('{');
                for (index, (key, value)) in items.iter().enumerate() {
                    self.item(index, level + 1, compact);
                    self.output.push_str(key);
                    self.output.push_str(": ");
                    match value {
                        Value::Array(postings) if *key == r#""postings""# => {
                            self.array(postings, level + 1, compact, true);
                        }
                        _ => self.value(value, level + 1, compact),
                    }
                }
                if !items.is_empty() && !compact {
                    self.line(level);
                }
                self.output.push('}');
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preserves_key_order_and_packs_postings_only() {
        let input = r#"{"rows":[{"amount":"1.00000000000000000007","note":"é\"\\[]"}],
                     "postings":[{"cost":{"per":"unit","amount":"0.00003"}}],"empty":[]}"#;
        let expected = r#"{
  "rows": [
    {"amount": "1.00000000000000000007", "note": "é\"\\[]"}
  ],
  "postings": [
    {"cost": {"per": "unit", "amount": "0.00003"}}
  ],
  "empty": []
}
"#;
        assert_eq!(canonical_text(input, true).unwrap(), expected);
    }

    #[test]
    fn flattens_only_objects_with_plain_values_when_requested() {
        let input = r#"{"scalars":{"b":-1e-07,"a":null},"nested":[["a","b"]],"empty":{"list":[]}}"#;
        let flat = canonical_text(input, true).unwrap();
        let expanded = canonical_text(input, false).unwrap();
        assert!(flat.contains(r#""scalars": {"b": -1e-07, "a": null}"#));
        assert!(flat.contains(r#""empty": {"list": []}"#));
        assert!(expanded.contains("\"scalars\": {\n    \"b\": -1e-07,\n    \"a\": null\n  }"));
        assert!(expanded.contains("\"nested\": [\n    [\n      \"a\",\n      \"b\"\n    ]\n  ]"));
        assert_eq!(canonical_text("{}", false).unwrap(), "{}\n");
    }

    #[test]
    fn rejects_invalid_structure() {
        for input in ["", r#"{"a" 0}"#, "[0,]", "\"unfinished", "null null"] {
            assert_eq!(canonical_text(input, true), Err(InvalidJson));
        }
    }
}
