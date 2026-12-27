use std::ops::Deref;

use serde::Serialize;
use serde_json::{Number as JsonNumber, Value};

use crate::decoding::require;
use crate::money::Decimal;
use crate::{Decode, Definitions, FieldError};

pub(crate) fn whitespace(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{001c}'..='\u{001f}' | '\u{feff}')
}

pub(crate) fn note(s: &str) -> bool {
    !s.contains(['\r', '\n'])
}

pub(crate) fn line(s: &str) -> bool {
    !s.is_empty() && note(s)
}

pub(crate) fn code(s: &str) -> bool {
    !s.is_empty() && !s.contains(|c| whitespace(c) || matches!(c, '"' | ';' | '=' | '@'))
}

pub(crate) fn kebab(s: &str) -> bool {
    s.as_bytes().first().is_some_and(u8::is_ascii_lowercase)
        && s.split('-').all(|part| {
            !part.is_empty()
                && part
                    .bytes()
                    .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit())
        })
}

pub(crate) fn hex(s: &str, len: usize) -> bool {
    s.len() == len
        && s.bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn digit_group(s: &[u8], length: usize) -> Option<u32> {
    if s.len() != length || !s.iter().all(u8::is_ascii_digit) {
        return None;
    }
    Some(s.iter().fold(0, |n, b| n * 10 + u32::from(b - b'0')))
}

pub(crate) fn month_len(year: u32, month: u32) -> u32 {
    match month {
        4 | 6 | 9 | 11 => 30,
        2 if year.is_multiple_of(4) && (!year.is_multiple_of(100) || year.is_multiple_of(400)) => {
            29
        }
        2 => 28,
        _ => 31,
    }
}

pub(crate) fn day_parts(s: &str) -> Option<(u32, u32, u32)> {
    let s = s.as_bytes();
    if s.len() != 10 || s[4] != b'-' || s[7] != b'-' {
        return None;
    }
    let year = digit_group(&s[..4], 4)?;
    let month = digit_group(&s[5..7], 2)?;
    let day = digit_group(&s[8..], 2)?;
    (year > 0 && (1..=12).contains(&month) && (1..=month_len(year, month)).contains(&day))
        .then_some((year, month, day))
}

fn moment(s: &str) -> bool {
    let Some((date, clock)) = s.split_once('T') else {
        return false;
    };
    if day_parts(date).is_none() {
        return false;
    }
    let time = if let Some(time) = clock.strip_suffix('Z') {
        time
    } else if let Some(cut) = clock.find(['+', '-']) {
        let Some((hour, minute)) = clock[cut + 1..].split_once(':') else {
            return false;
        };
        if !digit_group(hour.as_bytes(), 2).is_some_and(|n| n <= 23)
            || !digit_group(minute.as_bytes(), 2).is_some_and(|n| n <= 59)
        {
            return false;
        }
        &clock[..cut]
    } else {
        return false;
    };
    let (hms, fraction) = time.split_once('.').unwrap_or((time, ""));
    if (time.contains('.') && fraction.is_empty()) || !fraction.bytes().all(|b| b.is_ascii_digit())
    {
        return false;
    }
    let Ok([hour, minute, second]): Result<[&str; 3], _> =
        hms.split(':').collect::<Vec<_>>().try_into()
    else {
        return false;
    };
    let Some(hour) = digit_group(hour.as_bytes(), 2) else {
        return false;
    };
    let Some(minute) = digit_group(minute.as_bytes(), 2) else {
        return false;
    };
    let Some(second) = digit_group(second.as_bytes(), 2) else {
        return false;
    };
    (hour < 24 && minute < 60 && second < 60)
        || (hour == 24
            && minute == 0
            && second == 0
            && fraction.bytes().take(6).all(|b| b == b'0')
            && (date != "9999-12-31" || fraction.bytes().all(|b| b == b'0')))
}

fn bills_source(s: &str) -> bool {
    // The Python pattern's first character excludes only the dot.
    s.strip_prefix("Bills/").is_some_and(|path| {
        let mut chars = path.chars();
        chars.next().is_some_and(|c| c != '.') && note(chars.as_str())
    })
}

pub(super) fn statement_source(s: &str, extension: impl FnOnce(&str) -> bool) -> bool {
    s.strip_prefix("Bills/")
        .and_then(|path| path.rsplit_once('.'))
        .is_some_and(|(stem, ext)| line(stem) && extension(ext))
}

macro_rules! text_type {
    ($name:ident, $check:expr, $reason:literal) => {
        #[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize)]
        #[serde(transparent)]
        pub struct $name(String);

        impl Decode for $name {
            fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
                let text = String::decode(value)?;
                require(($check)(&text), $reason)?;
                Ok(Self(text))
            }
        }

        impl Deref for $name {
            type Target = str;
            fn deref(&self) -> &str {
                &self.0
            }
        }

        impl std::borrow::Borrow<str> for $name {
            fn borrow(&self) -> &str {
                &self.0
            }
        }

        impl std::fmt::Display for $name {
            fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
                f.write_str(&self.0)
            }
        }
    };
}

text_type!(
    Id,
    |s: &str| hex(s, 16),
    "Expected a 16-character lowercase hexadecimal ID"
);
text_type!(
    OperationId,
    |s: &str| hex(s, 32),
    "Expected a 32-character lowercase hexadecimal ID"
);
text_type!(
    Day,
    |s: &str| day_parts(s).is_some(),
    "Expected a calendar day"
);
text_type!(Moment, moment, "Expected a calendar moment with an offset");
text_type!(Line, line, "Expected a nonempty single line");
text_type!(Note, note, "Expected a single line");
text_type!(
    NonemptyText,
    |s: &str| !s.is_empty(),
    "Expected a nonempty string"
);
text_type!(
    AccountName,
    |s: &str| s.split(':').all(line),
    "Expected an account name"
);
text_type!(
    Commodity,
    |s: &str| line(s) && !s.contains('"'),
    "Expected a commodity"
);
text_type!(Code, code, "Expected a commodity code");
text_type!(Kebab, kebab, "Expected a kebab-case name");
text_type!(
    Alias,
    |s: &str| line(s) && !s.bytes().any(|b| b.is_ascii_uppercase()),
    "Expected a lowercase alias"
);
text_type!(
    Category,
    |s: &str| note(s) && s.chars().any(|c| !whitespace(c)),
    "Expected a category with non-whitespace text"
);
text_type!(
    PointsCode,
    |s: &str| s
        .strip_suffix("PTS")
        .is_some_and(|prefix| !prefix.is_empty() && prefix.bytes().all(|b| b.is_ascii_uppercase())),
    "Points codes must use uppercase ASCII letters ending in PTS, such as FERNPTS."
);
text_type!(BillPath, bills_source, "Expected a Bills path");
text_type!(
    TrashPath,
    |s: &str| s
        .strip_prefix("data/trash-files/")
        .and_then(|s| s.split_once('/'))
        .is_some_and(|(id, name)| hex(id, 32) && line(name) && !name.contains('/')),
    "Expected a Trash file path"
);
text_type!(
    PdfPath,
    |s: &str| statement_source(s, |ext| ext == "pdf"),
    "Expected a PDF path under Bills"
);
text_type!(
    StatementPath,
    |s: &str| statement_source(s, |ext| !ext.is_empty()
        && ext.bytes().all(|b| b.is_ascii_alphanumeric())),
    "Expected a statement path under Bills"
);

macro_rules! decimal_text {
    ($name:ident, $check:expr, $reason:literal) => {
        #[derive(Debug, Serialize)]
        #[serde(transparent)]
        pub struct $name {
            pub text: String,
            #[serde(skip)]
            pub value: Decimal,
        }

        impl Decode for $name {
            fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
                let text = String::decode(value)?;
                let value = Decimal::parse(&text).ok_or_else(|| FieldError::new($reason))?;
                require(($check)(&text, &value), $reason)?;
                Ok(Self { text, value })
            }
        }
    };
}

decimal_text!(
    Amount,
    |s: &str, _: &Decimal| s.contains('.'),
    "Expected signed decimal text with a decimal point"
);
decimal_text!(
    Number,
    |_: &str, _: &Decimal| true,
    "Expected signed decimal text"
);
decimal_text!(
    PositiveNumber,
    |_: &str, d: &Decimal| d.is_positive(),
    "Expected decimal text greater than zero"
);
decimal_text!(
    Unsigned,
    |s: &str, _: &Decimal| !s.starts_with('-') && s.contains('.'),
    "Expected unsigned decimal text with a decimal point"
);
decimal_text!(
    Cents,
    |s: &str, _: &Decimal| !s.starts_with('-')
        && s.split_once('.').is_some_and(|(_, part)| part.len() == 2),
    "Expected unsigned decimal text with two decimal places"
);

#[derive(Debug, Serialize)]
#[serde(transparent)]
pub struct Whole(JsonNumber);

impl Decode for Whole {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        let number = JsonNumber::decode(value)?;
        require(
            !number.as_str().starts_with('-'),
            "Input should be greater than or equal to 0",
        )?;
        Ok(Self(number))
    }
}

#[derive(Debug, Serialize)]
#[serde(transparent)]
pub struct Positive(Whole);

impl Decode for Positive {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        let number = Whole::decode(value)?;
        require(
            number.0.as_str() != "0",
            "Input should be greater than or equal to 1",
        )?;
        Ok(Self(number))
    }
}

impl std::fmt::Display for Positive {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        self.0.0.fmt(f)
    }
}

impl Positive {
    pub(crate) fn matches_count(&self, count: usize) -> bool {
        self.0.0.as_u64() == u64::try_from(count).ok()
    }
}

#[derive(Debug, Serialize)]
#[serde(transparent)]
pub struct AnchorDay(pub u32);

impl Decode for AnchorDay {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        JsonNumber::decode(value)?
            .as_u64()
            .filter(|n| (1..=31).contains(n))
            .map(|n| Self(n as u32))
            .ok_or_else(|| FieldError::new("Expected a day from 1 to 31"))
    }
}
