//! The database of a new, empty ledger. It starts at change 1 with no imported history.

use std::fs::OpenOptions;
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;

use agentexpense_core::ledger::{ACCOUNTS, FORECAST, MANIFEST, STATEMENTS};
use rusqlite::{Connection, OpenFlags, TransactionBehavior, params};
use serde_json::{Map, Value};

use super::{CREATE_SCHEMA, Result, SCHEMA_VERSION, invalid, projection, rows, same_json};

/// Create `database`, which must not exist, from a manifest without extensions, account
/// declarations and empty row documents. The caller validates the opened store and removes
/// the file after an error.
pub fn create(
    database: &Path,
    documents: &Map<String, Value>,
    incarnation: &str,
    time: &str,
    message: &str,
) -> Result<()> {
    let manifest = documents
        .get(MANIFEST)
        .ok_or_else(|| invalid("A new ledger needs its settings"))?;
    let extensions = manifest["extensions"].as_object();
    if !documents.contains_key(ACCOUNTS) || extensions.is_none_or(|listed| !listed.is_empty()) {
        return Err(invalid(
            "A new ledger needs account declarations and no extensions",
        ));
    }
    for (path, body) in documents {
        let rows =
            matches!(path.as_str(), FORECAST | STATEMENTS) || path.starts_with("data/expenses/");
        if !matches!(path.as_str(), MANIFEST | ACCOUNTS)
            && !(rows && body.as_array().is_some_and(Vec::is_empty))
        {
            return Err(invalid(format!("A new ledger starts empty: {path}")));
        }
    }

    OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(database)?;
    let mut db = Connection::open_with_flags(database, OpenFlags::SQLITE_OPEN_READ_WRITE)?;
    db.pragma_update(None, "foreign_keys", true)?;
    db.pragma_update(None, "synchronous", "FULL")?;
    let mode: String = db.pragma_update_and_check(None, "journal_mode", "WAL", |row| row.get(0))?;
    if mode != "wal" {
        return Err(invalid("Could not enable SQLite WAL"));
    }
    db.execute_batch(CREATE_SCHEMA)?;
    let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
    tx.execute(
        "INSERT INTO changes(number,incarnation,time,actor,kind,message)
         VALUES (1,?,?,'application','baseline',?)",
        params![incarnation, time, message],
    )?;
    tx.execute(
        "INSERT INTO ledger_state VALUES (1,?,?,3,?,1)",
        params![rows::text(&manifest["id"])?, incarnation, SCHEMA_VERSION],
    )?;
    tx.execute(
        "INSERT INTO change_items(change_number,position,object_kind,after)
         VALUES (1,0,'ledger','{\"format\":3}')",
        [],
    )?;
    let mut settings = manifest.clone();
    settings["extensions"] = Value::Null;
    tx.execute(
        "INSERT INTO ledger_settings(singleton,body) VALUES (1,?)",
        [settings.to_string()],
    )?;
    for (path, body) in documents.iter().filter(|(path, _)| *path != MANIFEST) {
        rows::document(&tx, path, body)?;
    }
    let stored = projection::documents(&tx)?;
    if stored.len() != documents.len()
        || documents
            .iter()
            .any(|(path, body)| !stored.get(path).is_some_and(|row| same_json(body, row)))
    {
        return Err(invalid("The new ledger does not match its settings"));
    }
    tx.commit()?;
    db.close().map_err(|(_, error)| error)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::super::{identity, setup_status};
    use super::*;
    use serde_json::json;

    const ID: &str = "00000000-0000-0000-0000-000000000001";
    const INCARNATION: &str = "00000000-0000-0000-0000-000000000002";

    fn folder(name: &str) -> std::path::PathBuf {
        let root = std::env::temp_dir().join(format!("ae-create-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir(&root).unwrap();
        root
    }

    fn documents() -> Map<String, Value> {
        let value = json!({
            MANIFEST: {"format": 2, "id": ID, "name": "Example", "defaultCurrency": "EUR", "extensions": {}},
            ACCOUNTS: {"commodities": ["EUR"], "accounts": {}},
            "data/expenses/2026.json": [],
            FORECAST: [],
            STATEMENTS: [],
        });
        value.as_object().unwrap().clone()
    }

    #[test]
    fn a_new_database_is_private_and_starts_at_change_one() {
        use std::os::unix::fs::PermissionsExt;

        let folder = folder("new");
        let path = folder.join("ledger.sqlite3");
        create(
            &path,
            &documents(),
            INCARNATION,
            "2026-11-05T00:00:00Z",
            "Create",
        )
        .unwrap();
        assert_eq!(
            identity(&path).unwrap(),
            (ID.to_owned(), INCARNATION.to_owned(), 1)
        );
        assert_eq!(path.metadata().unwrap().permissions().mode() & 0o777, 0o600);
        let db = Connection::open(&path).unwrap();
        super::super::check_schema(&db).unwrap();
        assert_eq!(projection::documents(&db).unwrap(), documents());
        // A second creation never touches an existing database.
        assert!(create(&path, &documents(), INCARNATION, "t", "Again").is_err());
        assert_eq!(identity(&path).unwrap().2, 1);
        std::fs::remove_dir_all(folder).unwrap();
    }

    #[test]
    fn setup_reads_a_statement_without_entries_and_accounts_in_declaration_order() {
        let folder = folder("setup");
        let path = folder.join("ledger.sqlite3");
        create(&path, &documents(), INCARNATION, "t", "Create").unwrap();
        assert_eq!(
            setup_status(&path, ID, INCARNATION).unwrap(),
            (true, vec![])
        );
        assert!(setup_status(&path, ID, "another incarnation").is_err());

        // Exercise the statement gate independently of entries. An ordinary
        // statement import would also record entries for its rows.
        let mut db = Connection::open(&path).unwrap();
        let tx = db.transaction().unwrap();
        tx.execute_batch(
            r#"INSERT INTO accounts(id,position,name,body) VALUES
                 (1,2,'Assets:Cash','{"kind":"cash"}'),
                 (2,1,'Equity:Opening Balances','{}'),
                 (3,0,'Liabilities:Card','{"kind":"card"}');
               INSERT INTO object_ids VALUES ('aaaaaaaaaaaaaaaa','statement');
               INSERT INTO statements(id,position,account_id,body) VALUES
                 ('aaaaaaaaaaaaaaaa',0,3,'{"id":"aaaaaaaaaaaaaaaa","kind":"card",
                 "start":"2026-01-01","end":"2026-01-31","rows":0,"credits":"0.00"}');"#,
        )
        .unwrap();
        assert_eq!(
            setup_status(&path, ID, INCARNATION).unwrap(),
            (true, vec![])
        );
        tx.commit().unwrap();
        assert_eq!(
            setup_status(&path, ID, INCARNATION).unwrap(),
            (false, vec!["Liabilities:Card".into(), "Assets:Cash".into()])
        );
        drop(db);
        std::fs::remove_dir_all(folder).unwrap();
    }

    #[test]
    fn a_new_ledger_holds_no_rows_or_extensions() {
        let folder = folder("refused");
        let path = folder.join("ledger.sqlite3");
        for (name, body) in [
            (
                "data/expenses/2026.json",
                json!([{"id": "0000000000000001"}]),
            ),
            ("data/trash.json", json!([])),
            (ACCOUNTS, Value::Null),
        ] {
            let mut documents = documents();
            if body.is_null() {
                documents.remove(name);
            } else {
                documents.insert(name.into(), body);
            }
            assert!(create(&path, &documents, INCARNATION, "t", "Create").is_err());
        }
        let mut listed = documents();
        listed[MANIFEST]["extensions"] = json!({"fuel": {"ask": true}});
        assert!(create(&path, &listed, INCARNATION, "t", "Create").is_err());
        assert!(!path.exists());
        std::fs::remove_dir_all(folder).unwrap();
    }
}
