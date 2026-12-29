//! Integer minor units provide an independent oracle for the decimal ledger.
use agentexpense_core::documents::ancillary;
use agentexpense_core::money::{BalanceLine, CostPer, Decimal, balance};
use proptest::prelude::*;

fn fixed(units: i64, scale: u32) -> String {
    if scale == 0 {
        return units.to_string();
    }
    let divisor = 10_i64.pow(scale);
    let sign = if units < 0 { "-" } else { "" };
    let magnitude = units.abs();
    format!(
        "{sign}{}.{:0width$}",
        magnitude / divisor,
        magnitude % divisor,
        width = scale as usize
    )
}

fn amount(units: i64, scale: u32) -> Decimal {
    Decimal::parse(&fixed(units, scale)).unwrap()
}

fn posting<'a>(amount: &'a Decimal, commodity: &'a str) -> BalanceLine<'a> {
    BalanceLine {
        amount,
        commodity,
        cost: None,
    }
}

/// The words Python's `[^\W\d_]+` finds after `casefold`: İ becomes i and a combining dot.
#[test]
fn extra_costs_are_found_by_whole_words() {
    for extra in ["Tax", "Late FEES", "İTax", "Tax2", "Food:Diſcount"] {
        assert!(ancillary(extra), "{extra}");
    }
    for main in ["Tax½", "Taxi", "Coffee", "Roundings"] {
        assert!(!ancillary(main), "{main}");
    }
}

proptest! {
    #[test]
    fn split_payment_balances_and_a_one_unit_edit_is_detected(
        items in prop::collection::vec(-1_000_000_i64..=1_000_000, 1..16),
        scale in 0..=4_u32,
    ) {
        let total: i64 = items.iter().sum();
        let parts: Vec<_> = items.iter().map(|&n| amount(n, scale)).collect();
        let lines = || parts.iter().map(|n| posting(n, "EUR"));
        let paid = amount(-total, scale);
        prop_assert!(balance(lines().chain([posting(&paid, "EUR")])).is_empty());

        let edited = amount(1 - total, scale);
        let residual = balance(lines().chain([posting(&edited, "EUR")]));
        prop_assert_eq!(residual["EUR"].fixed(), fixed(1, scale));
    }

    #[test]
    fn transfer_needs_an_explicit_cost_and_reverses_exactly(
        quantity in 1..=1_000_000_i64,
        price in 1..=1_000_000_i64,
        scale in 0..=4_u32,
        reverse in any::<bool>(),
    ) {
        let signed = if reverse { -quantity } else { quantity };
        let source = amount(-signed, 2);
        let received = amount(signed * price, scale + 2);
        let rate = amount(price, scale);
        let total = amount(quantity * price, scale + 2);
        let separate = balance([posting(&source, "GBP"), posting(&received, "EUR")]);
        prop_assert_eq!(separate.len(), 2);
        prop_assert_eq!(separate["GBP"].fixed(), fixed(-signed, 2));
        prop_assert_eq!(separate["EUR"].fixed(), fixed(signed * price, scale + 2));

        for (cost, kind) in [(&rate, CostPer::Unit), (&total, CostPer::Total)] {
            let mut debit = posting(&source, "GBP");
            debit.cost = Some((cost, "EUR", kind));
            prop_assert!(balance([debit, posting(&received, "EUR")]).is_empty());
        }
    }

    #[test]
    fn correction_replaces_the_original_even_when_precision_changes(
        original in -1_000_000_i64..=1_000_000,
        corrected in -1_000_000_i64..=1_000_000,
        scale in 0..=6_u32,
    ) {
        let old = amount(original, 2);
        let new = amount(corrected, scale);
        let result = old.add(&new).add(&old.clone().negate());
        let precision = scale.max(2);
        prop_assert_eq!(result.fixed(), fixed(corrected * 10_i64.pow(precision - scale), precision));
    }
}
