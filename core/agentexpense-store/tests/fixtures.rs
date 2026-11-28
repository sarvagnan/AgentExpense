use std::fs;
use std::path::Path;

#[test]
fn opens_every_checked_in_format_two_ledger() {
    let application = Path::new(env!("CARGO_MANIFEST_DIR")).join("../..");
    let mut ledgers = 0;
    for child in fs::read_dir(application.join("fixtures/ledgers")).unwrap() {
        let root = child.unwrap().path();
        if root.join("ledger.json").is_file() {
            let snapshot = agentexpense_store::load(&root, &application).unwrap();
            assert_eq!(snapshot.ledger().manifest.format, 2);
            assert!(
                snapshot
                    .ledger()
                    .years
                    .keys()
                    .all(|path| path.starts_with("data/expenses/"))
            );
            ledgers += 1;
        }
    }
    assert!(ledgers > 0);
}
