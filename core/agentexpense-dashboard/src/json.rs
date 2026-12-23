//! JSON text as `JSON.stringify` writes it, indented by two spaces or compact.

use std::borrow::Cow;

use agentexpense_core::documents::Line;
use serde_json::Value;

pub struct Writer {
    out: Vec<u8>,
    indented: bool,
    depth: usize,
    empty: bool,
}

pub trait Json {
    fn write(&self, writer: &mut Writer);
}

/// The indented document `app/data/` holds, with its final newline.
pub fn pretty(value: &impl Json) -> Vec<u8> {
    let mut text = text(value, true);
    text.push(b'\n');
    text
}

pub fn compact(value: &impl Json) -> Vec<u8> {
    text(value, false)
}

fn text(value: &impl Json, indented: bool) -> Vec<u8> {
    let mut writer = Writer {
        out: Vec::with_capacity(64 * 1024),
        indented,
        depth: 0,
        empty: true,
    };
    value.write(&mut writer);
    writer.out
}

impl Writer {
    pub fn object(&mut self, body: impl FnOnce(&mut Self)) {
        self.nested(b'{', b'}', body);
    }

    pub fn array(&mut self, body: impl FnOnce(&mut Self)) {
        self.nested(b'[', b']', body);
    }

    pub fn field(&mut self, key: &str, value: impl Json) {
        self.key(key);
        value.write(self);
    }

    /// A key whose value the caller writes next.
    pub fn key(&mut self, key: &str) {
        self.separate();
        self.string(key);
        self.out
            .extend_from_slice(if self.indented { b": " } else { b":" });
    }

    pub fn item(&mut self, value: impl Json) {
        self.element();
        value.write(self);
    }

    /// The place of an item the caller writes next.
    pub fn element(&mut self) {
        self.separate();
    }

    fn nested(&mut self, open: u8, close: u8, body: impl FnOnce(&mut Self)) {
        self.out.push(open);
        self.depth += 1;
        self.empty = true;
        body(self);
        self.depth -= 1;
        if !self.empty {
            self.line();
        }
        self.empty = false;
        self.out.push(close);
    }

    fn separate(&mut self) {
        if !self.empty {
            self.out.push(b',');
        }
        self.empty = false;
        self.line();
    }

    fn line(&mut self) {
        if self.indented {
            self.out.push(b'\n');
            for _ in 0..self.depth {
                self.out.extend_from_slice(b"  ");
            }
        }
    }

    fn string(&mut self, text: &str) {
        serde_json::to_writer(&mut self.out, text).expect("a string is JSON");
    }
}

/// A number as JavaScript prints it: the shortest digits that read back the same.
pub fn number(value: f64) -> String {
    if value == 0.0 {
        return "0".into();
    }
    if value.fract() == 0.0 && value.abs() < 1e15 {
        return format!("{}", value as i64);
    }
    let text = format!("{:e}", value.abs());
    let (mantissa, exponent) = text.split_once('e').expect("exponent form");
    let digits = mantissa.replace('.', "");
    let point = exponent.parse::<i32>().expect("an exponent") + 1;
    let count = digits.len() as i32;
    let body = match point {
        1..=21 if count <= point => digits + &"0".repeat((point - count) as usize),
        1..=21 => {
            let (whole, fraction) = digits.split_at(point as usize);
            format!("{whole}.{fraction}")
        }
        -5..=0 => format!("0.{}{digits}", "0".repeat(-point as usize)),
        _ => {
            let (first, rest) = digits.split_at(1);
            let dot = if rest.is_empty() { "" } else { "." };
            let sign = if point > 0 { "+" } else { "-" };
            format!("{first}{dot}{rest}e{sign}{}", (point - 1).abs())
        }
    };
    if value < 0.0 {
        format!("-{body}")
    } else {
        body
    }
}

/// JavaScript lists keys that are array indexes first, in ascending order.
pub fn key_order<T>(entries: &mut [T], key: impl Fn(&T) -> &str) {
    let index = |key: &str| {
        key.parse::<u32>()
            .ok()
            .filter(|n| *n < u32::MAX && n.to_string() == key)
    };
    if entries.iter().any(|entry| index(key(entry)).is_some()) {
        entries.sort_by_key(|entry| index(key(entry)).map_or((true, 0), |n| (false, n)));
    }
}

impl<T: Json + ?Sized> Json for &T {
    fn write(&self, writer: &mut Writer) {
        (**self).write(writer);
    }
}

impl Json for str {
    fn write(&self, writer: &mut Writer) {
        writer.string(self);
    }
}

impl Json for String {
    fn write(&self, writer: &mut Writer) {
        writer.string(self);
    }
}

impl Json for Cow<'_, str> {
    fn write(&self, writer: &mut Writer) {
        writer.string(self);
    }
}

impl Json for Line {
    fn write(&self, writer: &mut Writer) {
        writer.string(self);
    }
}

impl Json for bool {
    fn write(&self, writer: &mut Writer) {
        writer
            .out
            .extend_from_slice(if *self { b"true" } else { b"false" });
    }
}

impl Json for f64 {
    fn write(&self, writer: &mut Writer) {
        if self.is_finite() {
            writer.out.extend_from_slice(number(*self).as_bytes());
        } else {
            writer.out.extend_from_slice(b"null");
        }
    }
}

impl Json for usize {
    fn write(&self, writer: &mut Writer) {
        writer.out.extend_from_slice(self.to_string().as_bytes());
    }
}

impl<T: Json> Json for Option<T> {
    fn write(&self, writer: &mut Writer) {
        match self {
            Some(value) => value.write(writer),
            None => writer.out.extend_from_slice(b"null"),
        }
    }
}

impl<T: Json> Json for [T] {
    fn write(&self, writer: &mut Writer) {
        writer.array(|writer| {
            for item in self {
                writer.item(item);
            }
        });
    }
}

impl<T: Json> Json for Vec<T> {
    fn write(&self, writer: &mut Writer) {
        self.as_slice().write(writer);
    }
}

impl Json for Value {
    fn write(&self, writer: &mut Writer) {
        match self {
            Value::Null => writer.out.extend_from_slice(b"null"),
            Value::Bool(value) => value.write(writer),
            // A parsed number is a double in JavaScript, whatever its spelling was.
            Value::Number(value) => value
                .as_str()
                .parse::<f64>()
                .expect("a JSON number")
                .write(writer),
            Value::String(value) => value.write(writer),
            Value::Array(items) => items.write(writer),
            Value::Object(map) => {
                let mut entries: Vec<_> = map.iter().collect();
                key_order(&mut entries, |entry| entry.0);
                writer.object(|writer| {
                    for (key, value) in entries {
                        writer.field(key, value);
                    }
                });
            }
        }
    }
}
