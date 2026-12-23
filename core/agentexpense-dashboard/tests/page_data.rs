//! Every byte of the page data for `fixtures/page-data`: a ledger with several currencies,
//! halfway amounts, refunds, points, investments, month-end schedules and accented names.
//!
//! After an intended change, build the ledger as of 2026-11-04 with
//! `scripts/ledger/build_dashboard_data.py` and update the expected files from its output.

use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};

fn output() -> PathBuf {
    let name = format!("agentexpense-page-data-{}", std::process::id());
    std::env::temp_dir().join(name)
}

#[test]
fn page_data_matches_the_expected_files() {
    let application = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let fixture = application.join("fixtures/page-data");
    let output = output();
    let built = agentexpense_dashboard::build(
        &fixture.join("ledger"),
        &output,
        &application,
        "2026-11-04",
        "2026-11-04T06:30:00.000Z",
    )
    .unwrap();
    let expected = |name: &str| fs::read_to_string(fixture.join("expected").join(name)).unwrap();
    let published = |name: &str| {
        let file = |suffix| fs::read(output.join(format!("public/data/{name}.json.{suffix}")));
        let (mut gzip, mut brotli) = (String::new(), Vec::new());
        flate2::read::GzDecoder::new(&*file("gz").unwrap())
            .read_to_string(&mut gzip)
            .unwrap();
        brotli::BrotliDecompress(&mut &*file("br").unwrap(), &mut brotli).unwrap();
        assert_eq!(gzip.as_bytes(), brotli, "{name}");
        gzip
    };
    let same = |name: &str, actual: &str, expected: &str| {
        let line = actual
            .lines()
            .zip(expected.lines())
            .position(|(a, b)| a != b);
        assert!(actual == expected, "{name} differs from line {line:?}");
    };
    for name in [
        "dashboard",
        "pending-transactions",
        "add-patterns",
        "fuel-log",
    ] {
        let file = format!("{name}.json");
        let actual = fs::read_to_string(output.join("app/data").join(&file)).unwrap();
        same(name, &actual, &expected(&file));
    }
    for name in ["dashboard", "add-patterns"] {
        let file = format!("public/{name}.json");
        same(&file, &published(name), &expected(&file));
    }
    assert_eq!(built.pending, 3);
    fs::remove_dir_all(output).unwrap();
}
