#![no_main]

use agentexpense_core::money::Decimal;
use libfuzzer_sys::fuzz_target;

fuzz_target!(|s: &str| {
    if let Some(amount) = Decimal::parse(s) {
        assert_eq!(amount.fixed(), s);
        assert!(amount.add(&amount.clone().negate()).is_zero());
    }
});
