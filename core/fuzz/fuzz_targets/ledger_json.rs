#![no_main]

use agentexpense_core::{canonical_text, parse_json, validate_json_slice};
use libfuzzer_sys::fuzz_target;

fuzz_target!(|bytes: &[u8]| {
    let _ = validate_json_slice(bytes);
    let Ok(input) = std::str::from_utf8(bytes) else {
        return;
    };
    let permissive = parse_json(input, false);
    if let Ok(value) = parse_json(input, true) {
        assert_eq!(permissive.unwrap(), value);
        for flat in [false, true] {
            let text = canonical_text(input, flat).unwrap();
            assert_eq!(parse_json(&text, true).unwrap(), value);
            assert_eq!(canonical_text(&text, flat).unwrap(), text);
        }
    }
});
