//! Bounded proofs for monthly and yearly occurrences in years 1 through 9999.

use super::{Day, Schedule, month_len};

// An independent Gregorian oracle counts leap years through each year.
fn days(y: u32, m: u32) -> u32 {
    if m == 2 {
        let f = |n: u32| n / 4 - n / 100 + n / 400;
        28 + f(y) - f(y - 1)
    } else {
        30 + ((m + m / 8) % 2)
    }
}

#[kani::proof]
#[kani::unwind(4)]
fn monthly_or_annual_occurrence() {
    let y: u32 = kani::any();
    let m: u32 = kani::any();
    let anchor: u32 = kani::any();
    let i: i32 = kani::any();
    kani::assume(y >= 1 && y <= 9999 && m >= 1 && m <= 12);
    kani::assume(anchor >= 1 && anchor <= 31);
    let step: i64 = if kani::any() { 12 } else { 1 };
    let start = Day(y, m, 1);
    let s = Schedule {
        start,
        step,
        anchor,
    };
    let k = i64::from(i);
    let expected = (i64::from(y) * 12 + i64::from(m) - 1) + step * k;
    // Verify the returned date and refusal, excluding destruction of recursive JSON metadata.
    let returned = std::mem::ManuallyDrop::new(s.occurrence(k));
    let result = &*returned;
    if !(12..10000 * 12).contains(&expected) {
        assert!(result.is_err());
    } else {
        let Ok(date) = result else {
            panic!("rejected valid month")
        };
        let Day(yy, mm, dd) = *date;
        assert!(yy > 0 && yy <= 9999 && mm >= 1 && mm <= 12);
        assert!(i64::from(yy) == expected / 12);
        assert!(i64::from(mm) == expected % 12 + 1);
        let last = month_len(yy, mm);
        assert!(dd == if anchor > last { last } else { anchor });
    }
}

#[kani::proof]
fn month_length_agrees_with_elapsed_leap_count() {
    let y: u32 = kani::any();
    let m: u32 = kani::any();
    kani::assume(y >= 1 && y <= 9999 && m >= 1 && m <= 12);
    assert!(month_len(y, m) == days(y, m));
}

#[kani::proof]
#[kani::unwind(14)]
fn adjacent_months_are_consecutive() {
    let y: u32 = kani::any();
    let m: u32 = kani::any();
    kani::assume(y >= 1 && y < 9999 && m >= 1 && m <= 12);
    let next = if m == 12 {
        Day(y + 1, 1, 1)
    } else {
        Day(y, m + 1, 1)
    };
    assert!(Day(y, m, days(y, m)).ordinal() + 1 == next.ordinal());
}
