//! Signed decimal minor units. The coefficient grows with the stored text.

use std::cmp::Ordering;
use std::fmt;

use indexmap::{IndexMap, IndexSet};

pub(crate) const BALANCE_PRECISION: usize = 200;
pub(crate) const DEFAULT_PRECISION: usize = 28;

#[derive(Clone, Debug, Default)]
pub struct Decimal {
    // Little-endian decimal digits, without high zeroes. An empty vector is zero.
    units: Vec<u8>,
    negative: bool,
    scale: i64,
}

impl Decimal {
    pub fn parse(text: &str) -> Option<Self> {
        let (negative, unsigned) = text.strip_prefix('-').map_or((false, text), |s| (true, s));
        let (whole, fraction) = unsigned.split_once('.').unwrap_or((unsigned, ""));
        if whole.is_empty()
            || (unsigned.contains('.') && fraction.is_empty())
            || (whole.len() > 1 && whole.starts_with('0'))
            || !whole
                .bytes()
                .chain(fraction.bytes())
                .all(|b| b.is_ascii_digit())
        {
            return None;
        }
        let units = fraction
            .bytes()
            .rev()
            .chain(whole.bytes().rev())
            .map(|b| b - b'0')
            .collect();
        let mut result = Self {
            units,
            negative,
            scale: fraction.len() as i64,
        };
        result.trim();
        Some(result)
    }

    pub fn is_zero(&self) -> bool {
        self.units.is_empty()
    }

    pub fn is_negative(&self) -> bool {
        self.negative && !self.is_zero()
    }

    pub fn is_positive(&self) -> bool {
        !self.negative && !self.is_zero()
    }

    pub fn is_whole(&self) -> bool {
        self.units
            .iter()
            .take(self.scale.max(0) as usize)
            .all(|&digit| digit == 0)
    }

    pub(crate) fn integer_digits(&self) -> usize {
        (self.units.len() as i64 - self.scale).max(0) as usize
    }

    fn trim(&mut self) {
        while self.units.last() == Some(&0) {
            self.units.pop();
        }
    }

    fn magnitude(&self, other: &Self) -> Ordering {
        let exponent = |x: &Self| x.units.len() as i64 - x.scale;
        match (self.is_zero(), other.is_zero()) {
            (true, true) => Ordering::Equal,
            (true, false) => Ordering::Less,
            (false, true) => Ordering::Greater,
            (false, false) => exponent(self).cmp(&exponent(other)).then_with(|| {
                let len = self.units.len().max(other.units.len());
                self.units
                    .iter()
                    .rev()
                    .chain(std::iter::repeat(&0))
                    .take(len)
                    .cmp(
                        other
                            .units
                            .iter()
                            .rev()
                            .chain(std::iter::repeat(&0))
                            .take(len),
                    )
            }),
        }
    }

    pub(crate) fn equals(&self, other: &Self) -> bool {
        self.is_negative() == other.is_negative() && self.magnitude(other) == Ordering::Equal
    }

    // Unary minus in the Python decimal context rounds, and normalizes signed zero.
    pub(crate) fn minus(&self, precision: usize) -> Self {
        let mut value = self.clone().rounded(precision);
        value.negative = !value.negative && !value.is_zero();
        value
    }

    pub fn add(&self, other: &Self) -> Self {
        let scale = self.scale.max(other.scale);
        let mut result = Self {
            scale,
            ..Self::default()
        };
        let sign_differs = self.negative != other.negative;
        let (left, right) = if sign_differs && self.magnitude(other) == Ordering::Less {
            (other, self)
        } else {
            (self, other)
        };
        let (left_pad, right_pad) = (
            (scale - left.scale) as usize,
            (scale - right.scale) as usize,
        );
        let left_digits = std::iter::repeat_n(0, left_pad).chain(left.units.iter().copied());
        let right_digits = std::iter::repeat_n(0, right_pad).chain(right.units.iter().copied());
        let len = (left.units.len() + left_pad).max(right.units.len() + right_pad);
        result.units.reserve(len + 1);
        let mut carry = 0;
        for (left, right) in left_digits
            .chain(std::iter::repeat(0))
            .zip(right_digits.chain(std::iter::repeat(0)))
            .take(len)
        {
            let digit = carry
                + i16::from(left)
                + if sign_differs {
                    -i16::from(right)
                } else {
                    i16::from(right)
                };
            result.units.push(digit.rem_euclid(10) as u8);
            carry = digit.div_euclid(10);
        }
        if carry > 0 {
            result.units.push(carry as u8);
        }
        result.trim();
        result.negative = if result.is_zero() {
            self.negative && other.negative
        } else {
            left.negative
        };
        result
    }

    pub fn multiply(&self, other: &Self) -> Self {
        let mut result = Self {
            units: Vec::new(),
            negative: self.negative != other.negative,
            scale: self.scale + other.scale,
        };
        if self.is_zero() || other.is_zero() {
            return result;
        }
        result.units.resize(self.units.len() + other.units.len(), 0);
        for (i, &left) in self.units.iter().enumerate() {
            let mut carry = 0;
            for (j, &right) in other.units.iter().enumerate() {
                let digit = left * right + carry + result.units[i + j];
                result.units[i + j] = digit % 10;
                carry = digit / 10;
            }
            result.units[i + other.units.len()] = carry;
        }
        result.trim();
        result
    }

    pub fn negate(mut self) -> Self {
        self.negative = !self.negative;
        self
    }

    /// Round a result as Python's decimal context does (nearest, ties to even).
    /// Stored coefficients and the underlying integer operations are unbounded.
    pub fn rounded(mut self, precision: usize) -> Self {
        assert!(precision > 0);
        if self.units.len() <= precision {
            return self;
        }
        let dropped = self.units.len() - precision;
        let guard = self.units[dropped - 1];
        let round_up = guard > 5
            || (guard == 5
                && (!self.units[dropped].is_multiple_of(2)
                    || self.units[..dropped - 1].iter().any(|&d| d != 0)));
        self.units.drain(..dropped);
        self.scale -= dropped as i64;
        if round_up {
            for digit in &mut self.units {
                if *digit < 9 {
                    *digit += 1;
                    return self;
                }
                *digit = 0;
            }
            self.units[precision - 1] = 1;
            self.scale -= 1;
        }
        self
    }

    pub fn fixed(&self) -> String {
        let digits = self.digits();
        let cut = digits.len() as i64 - self.scale;
        let sign = if self.negative { "-" } else { "" };
        if self.scale <= 0 {
            if self.is_zero() {
                return format!("{sign}0");
            }
            return format!("{sign}{digits}{}", "0".repeat((-self.scale) as usize));
        }
        if cut <= 0 {
            return format!("{sign}0.{}{digits}", "0".repeat((-cut) as usize));
        }
        let (whole, fraction) = digits.split_at(cut as usize);
        format!("{sign}{whole}.{fraction}")
    }

    fn digits(&self) -> String {
        if self.is_zero() {
            return "0".into();
        }
        self.units
            .iter()
            .rev()
            .map(|digit| char::from(b'0' + digit))
            .collect()
    }
}

impl fmt::Display for Decimal {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        let digits = self.digits();
        let exponent = digits.len() as i64 - 1 - self.scale;
        if self.scale >= 0 && exponent >= -6 {
            return formatter.write_str(&self.fixed());
        }
        let (first, rest) = digits.split_at(1);
        if self.negative {
            formatter.write_str("-")?;
        }
        formatter.write_str(first)?;
        if !rest.is_empty() {
            write!(formatter, ".{rest}")?;
        }
        write!(formatter, "E{exponent:+}")
    }
}

#[derive(Clone, Copy, Debug, serde::Serialize)]
#[serde(rename_all = "lowercase")]
pub enum CostPer {
    Total,
    Unit,
}

pub struct BalanceLine<'a> {
    pub amount: &'a Decimal,
    pub commodity: &'a str,
    pub cost: Option<(&'a Decimal, &'a str, CostPer)>,
}

pub fn balance<'a>(
    postings: impl IntoIterator<Item = BalanceLine<'a>>,
) -> IndexMap<&'a str, Decimal> {
    let mut totals = IndexMap::<_, Decimal>::new();
    for posting in postings {
        let (commodity, amount) = match posting.cost {
            Some((price, commodity, CostPer::Unit)) => (
                commodity,
                price.multiply(posting.amount).rounded(BALANCE_PRECISION),
            ),
            Some((price, commodity, CostPer::Total)) if posting.amount.is_negative() => {
                (commodity, price.clone().negate().rounded(BALANCE_PRECISION))
            }
            Some((price, commodity, CostPer::Total)) => (commodity, price.clone()),
            None => (posting.commodity, posting.amount.clone()),
        };
        let total = totals.entry(commodity).or_default();
        *total = total.add(&amount).rounded(BALANCE_PRECISION);
    }
    totals.retain(|_, total| !total.is_zero());
    totals
}

pub fn unbalanced<'a>(postings: impl IntoIterator<Item = BalanceLine<'a>>) -> Option<String> {
    let mut commodities = IndexSet::new();
    let residual = balance(postings.into_iter().inspect(|posting| {
        commodities.insert(posting.commodity);
        if let Some((_, commodity, _)) = posting.cost {
            commodities.insert(commodity);
        }
    }));
    if residual.is_empty() {
        return None;
    }
    let mut names: Vec<_> = residual.keys().copied().collect();
    names.sort_unstable();
    let mut message = format!(
        "the postings do not balance exactly in {}",
        names.join(", ")
    );
    if commodities.len() > 1 {
        message.push_str("; amounts in different commodities need a cost (no implicit conversion)");
    }
    Some(message)
}

#[cfg(kani)]
mod proofs;

#[cfg(test)]
mod tests {
    use super::Decimal;

    #[test]
    fn exact_operations_and_context_rounding() {
        let d = |s| Decimal::parse(s).unwrap();
        assert_eq!(d("5.001").add(&d("-0.21")).fixed(), "4.791");
        assert_eq!(d("0.210").add(&d("-0.21")).fixed(), "0.000");
        assert_eq!(d("99.9").multiply(&d("-99.9")).fixed(), "-9980.01");
        assert_eq!(d("1.245").rounded(3).fixed(), "1.24");
        assert_eq!(d("1.235").rounded(3).fixed(), "1.24");
        assert_eq!(d("99999").rounded(3).to_string(), "1.00E+5");
        assert_eq!(d("0.00000010").to_string(), "1.0E-7");
    }
}
