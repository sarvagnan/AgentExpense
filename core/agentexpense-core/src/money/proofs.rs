//! Bounded decimal proofs against signed integer coefficients.
//! Unwind bounds include the final loop condition. Keep unwinding checks enabled.

use super::Decimal;

fn digit() -> u8 {
    let d: u8 = kani::any();
    kani::assume(d <= 9);
    d
}

fn small_coefficient(d: &Decimal) -> i32 {
    let n = match d.units.as_slice() {
        [] => 0,
        [u] => {
            assert!(*u >= 1 && *u <= 9);
            i32::from(*u)
        }
        [u, t] => {
            assert!(*t >= 1 && *t <= 9 && *u <= 9);
            10 * i32::from(*t) + i32::from(*u)
        }
        _ => panic!("unexpected coefficient length"),
    };
    if d.negative { -n } else { n }
}

fn one_digit(scale: i64) -> (Decimal, i32) {
    let unit = digit();
    let negative: bool = kani::any();
    let n = i32::from(unit);
    let mut x = Decimal {
        units: vec![unit],
        negative,
        scale,
    };
    x.trim();
    (x, if negative { -n } else { n })
}

#[kani::proof]
#[kani::unwind(3)]
fn signed_addition_with_carry_and_borrow() {
    let (x, a) = one_digit(2);
    let (y, b) = one_digit(2);
    let sum = x.add(&y);
    assert!(sum.scale == 2 && small_coefficient(&sum) == a + b);
    assert!(sum.is_zero() == (a + b == 0));
}

#[kani::proof]
#[kani::unwind(3)]
fn mixed_scale_addition() {
    let (x, a) = one_digit(1);
    let (y, b) = one_digit(2);
    let sum = x.add(&y);
    assert!(sum.scale == 2 && small_coefficient(&sum) == 10 * a + b);
}

#[kani::proof]
#[kani::unwind(3)]
fn signed_product() {
    let (x, a) = one_digit(2);
    let (y, b) = one_digit(1);
    let result = x.multiply(&y);
    assert!(result.scale == 3 && small_coefficient(&result) == a * b);
}

#[kani::proof]
#[kani::unwind(3)]
fn rounding_to_even() {
    let ones = digit();
    let tens = digit();
    kani::assume(tens != 0);
    let negative: bool = kani::any();
    let x = Decimal {
        units: vec![ones, tens],
        negative,
        scale: 2,
    };
    let y = x.rounded(1);
    let mut expected = i32::from(tens);
    if ones > 5 || (ones == 5 && tens % 2 == 1) {
        expected += 1;
    }
    if negative {
        expected = -expected;
    }
    assert!(y.scale == 0 || y.scale == 1);
    let factor = if y.scale == 0 { 10 } else { 1 };
    assert!(small_coefficient(&y) * factor == expected);
}

// Derive the integer oracle before trimming, including positive and negative zero.
fn cents() -> (Decimal, i32) {
    let units: u8 = kani::any();
    let tens: u8 = kani::any();
    let negative: bool = kani::any();
    kani::assume(units < 10 && tens < 10);
    let magnitude = 10 * i32::from(tens) + i32::from(units);
    let mut amount = Decimal {
        units: vec![units, tens],
        negative,
        scale: 2,
    };
    amount.trim();
    (amount, if negative { -magnitude } else { magnitude })
}

fn check_cents_result(d: &Decimal, expected: i32, scale: i64) {
    assert!(d.scale == scale);
    assert!(d.is_zero() == (expected == 0));
    assert!(d.is_negative() == (expected < 0));
    let v = expected.unsigned_abs();
    let n = if v == 0 {
        0
    } else if v < 10 {
        1
    } else if v < 100 {
        2
    } else if v < 1000 {
        3
    } else {
        4
    };
    assert!(d.units.len() == n);
    if n >= 1 {
        assert!(u32::from(d.units[0]) == v % 10);
    }
    if n >= 2 {
        assert!(u32::from(d.units[1]) == v / 10 % 10);
    }
    if n >= 3 {
        assert!(u32::from(d.units[2]) == v / 100 % 10);
    }
    if n >= 4 {
        assert!(u32::from(d.units[3]) == v / 1000);
    }
}

#[kani::proof]
#[kani::unwind(4)]
fn two_digit_cents_addition() {
    let (a, x) = cents();
    let (b, y) = cents();
    check_cents_result(&a.add(&b), x + y, 2);
}

// Fix the width per harness to avoid exploring every vector length at once.
// The four nonzero width pairs and the zero case cover all signed cents in -99..=99.
fn factor(width: u8) -> (Decimal, i32) {
    let tens: u8 = kani::any();
    let digit: u8 = kani::any();
    let negative = kani::any();
    kani::assume(tens > 0 && tens < 10 && digit < 10);
    let (units, n) = match width {
        0 => (vec![], 0),
        1 => (vec![tens], i32::from(tens)),
        2 => (vec![digit, tens], 10 * i32::from(tens) + i32::from(digit)),
        _ => unreachable!(),
    };
    (
        Decimal {
            units,
            negative,
            scale: 2,
        },
        if negative { -n } else { n },
    )
}

fn check_product(left: u8, right: u8) {
    let (a, x) = factor(left);
    let (b, y) = factor(right);
    check_cents_result(&a.multiply(&b), x * y, 4);
}

#[kani::proof]
#[kani::unwind(5)]
fn two_by_two() {
    check_product(2, 2);
}

#[kani::proof]
#[kani::unwind(4)]
fn one_by_two() {
    check_product(1, 2);
}

#[kani::proof]
#[kani::unwind(4)]
fn two_by_one() {
    check_product(2, 1);
}

#[kani::proof]
#[kani::unwind(3)]
fn one_by_one() {
    check_product(1, 1);
}

#[kani::proof]
#[kani::unwind(3)]
fn zero_product() {
    let (a, _) = cents();
    let (z, _) = factor(0);
    check_cents_result(&a.multiply(&z), 0, 4);
    check_cents_result(&z.multiply(&a), 0, 4);
}
