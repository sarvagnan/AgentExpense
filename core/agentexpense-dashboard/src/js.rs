//! The JavaScript number and text rules the published figures and orders keep.

use std::borrow::Cow;
use std::cmp::Ordering;
use std::collections::HashSet;

use icu_collator::options::CollatorOptions;
use icu_collator::{Collator, CollatorBorrowed};

/// `localeCompare` in English, which has no tailoring of the root order.
pub struct Locale(CollatorBorrowed<'static>);

impl Locale {
    pub fn new() -> Self {
        Self(
            Collator::try_new(Default::default(), CollatorOptions::default())
                .expect("compiled collation data"),
        )
    }

    pub fn compare(&self, a: &str, b: &str) -> Ordering {
        self.0.compare(a, b)
    }
}

/// The order of `sort()` and `<`: UTF-16 units, which differs from UTF-8 after U+D7FF.
pub fn unit_order(a: &str, b: &str) -> Ordering {
    if a.is_ascii() || b.is_ascii() {
        a.cmp(b)
    } else {
        a.encode_utf16().cmp(b.encode_utf16())
    }
}

/// The distinct names in that order.
pub fn sorted<'a>(names: impl IntoIterator<Item = &'a str>) -> Vec<&'a str> {
    let distinct: HashSet<_> = names.into_iter().collect();
    let mut names: Vec<_> = distinct.into_iter().collect();
    names.sort_by(|a, b| unit_order(a, b));
    names
}

/// The characters `\s` and `trim` match.
pub fn space(c: char) -> bool {
    matches!(
        c,
        '\t'..='\r'
            | ' '
            | '\u{a0}'
            | '\u{1680}'
            | '\u{2000}'..='\u{200a}'
            | '\u{2028}'
            | '\u{2029}'
            | '\u{202f}'
            | '\u{205f}'
            | '\u{3000}'
            | '\u{feff}'
    )
}

/// Each run of space as one blank, without any at the ends.
pub fn compact(text: &str) -> Cow<'_, str> {
    let mut previous = ' ';
    let tidy = text.chars().all(|c| {
        let kept = !space(c) || (c == ' ' && previous != ' ');
        previous = c;
        kept
    }) && (text.is_empty() || previous != ' ');
    if tidy {
        return Cow::Borrowed(text);
    }
    let words: Vec<_> = text.split(space).filter(|word| !word.is_empty()).collect();
    Cow::Owned(words.join(" "))
}

/// A stored decimal as the dashboard's number: its digits over a power of ten.
pub fn decimal(text: &str) -> f64 {
    let Some((whole, fraction)) = text.split_once('.') else {
        return zero(text.parse().expect("validated decimal"));
    };
    let digits: f64 = [whole, fraction].concat().parse().expect("digits");
    let scale: f64 = format!("1e{}", fraction.len()).parse().expect("a power");
    zero(digits / scale)
}

fn zero(value: f64) -> f64 {
    if value == 0.0 { 0.0 } else { value }
}

/// `Number(value.toFixed(2))`. An exact half goes away from zero, unlike Rust's formatting.
pub fn fixed2(value: f64) -> f64 {
    let size = value.abs();
    let eighths = size * 8.0;
    let half = eighths % 2.0 == 1.0;
    let text = if half {
        let cents = (eighths as u128 * 25).div_ceil(2);
        format!("{}.{:02}", cents / 100, cents % 100)
    } else {
        format!("{size:.2}")
    };
    text.parse::<f64>().expect("decimal text").copysign(value)
}

/// The dashboard's rounding, with the existing cent shortcut's treatment of near halves.
pub fn round_money(value: f64, precision: i32) -> f64 {
    if value.fract() == 0.0 {
        return zero(value);
    }
    if precision != 2 {
        let scale = 10f64.powi(precision);
        return zero((value * scale).round() / scale);
    }
    let size = value.abs();
    if size < 1e8 {
        let scaled = size * 100.0;
        let floor = scaled.floor();
        let rest = scaled - floor;
        if !(0.49999..=0.50001).contains(&rest) {
            let rounded = (if rest >= 0.5 { floor + 1.0 } else { floor }) / 100.0;
            return zero(rounded.copysign(value));
        }
    }
    zero(fixed2(value))
}
