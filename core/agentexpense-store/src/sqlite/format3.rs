//! Schema of the isolated format 3 candidate.

/// Identifies a format 3 database independently of its SQLite schema version.
pub const APPLICATION_ID: i64 = 0x4145_5833;
pub const SCHEMA_VERSION: i64 = 1;
pub const CREATE_SCHEMA: &str = include_str!("schema_v3.sql");

#[cfg(test)]
mod tests {
    use super::*;
    use rusqlite::Connection;

    #[test]
    fn bundled_sqlite_accepts_the_format_three_schema_and_enforces_links() {
        let db = Connection::open_in_memory().unwrap();
        db.execute_batch("PRAGMA foreign_keys=ON;").unwrap();
        db.execute_batch(CREATE_SCHEMA).unwrap();
        for (pragma, expected) in [
            ("application_id", APPLICATION_ID),
            ("user_version", SCHEMA_VERSION),
            ("foreign_keys", 1),
        ] {
            assert_eq!(
                db.pragma_query_value(None, pragma, |row| row.get::<_, i64>(0))
                    .unwrap(),
                expected
            );
        }
        let untyped: i64 = db
            .query_row(
                "SELECT count(*) FROM pragma_table_list
                 WHERE name NOT GLOB 'sqlite_*' AND type='table' AND NOT strict",
                [],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(untyped, 0);
        assert!(
            db.execute(
                "INSERT INTO entry_origins(entry_id,first_root) VALUES ('0000000000000001',0)",
                [],
            )
            .is_err()
        );
    }
}
