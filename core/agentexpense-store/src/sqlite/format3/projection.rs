use std::collections::BTreeMap;

use agentexpense_core::canonical_text;
use agentexpense_core::ledger::MANIFEST;
use rusqlite::Connection;
use serde_json::{Map, Value};

use super::super::PRICE_BOOK;
use super::Result;

pub(super) fn documents(db: &Connection) -> Result<Map<String, Value>> {
    selected(db, None)
}

pub(super) fn selected(db: &Connection, paths: Option<&[String]>) -> Result<Map<String, Value>> {
    let paths = paths.map(serde_json::to_string).transpose()?;
    let mut statement = db.prepare_cached(include_str!("../format3_projection.sql"))?;
    let mut rows = statement.query([paths])?;
    let mut result = Map::new();
    while let Some(row) = rows.next()? {
        result.insert(
            row.get(0)?,
            serde_json::from_str(row.get_ref(1)?.as_str()?)?,
        );
    }
    Ok(result)
}

pub(super) fn other_files(db: &Connection, audit: bool) -> Result<BTreeMap<String, Vec<u8>>> {
    let mut result: BTreeMap<String, Vec<u8>> = BTreeMap::new();
    let mut query = db.prepare_cached(
        "SELECT path, raw FROM extension_documents
         UNION ALL SELECT path,raw FROM auxiliary
         UNION ALL SELECT path,raw FROM price_source_options
         UNION ALL SELECT path,x'' FROM price_book",
    )?;
    let mut rows = query.query([])?;
    while let Some(row) = rows.next()? {
        result.insert(row.get(0)?, row.get(1)?);
    }
    if let Some(book) = result.get_mut(PRICE_BOOK) {
        let mut query =
            db.prepare_cached("SELECT raw FROM price_lines WHERE path=? ORDER BY position")?;
        let mut rows = query.query([PRICE_BOOK])?;
        while let Some(row) = rows.next()? {
            book.extend(row.get_ref(0)?.as_blob()?);
        }
    }
    if audit {
        let mut query = db.prepare_cached(
            "SELECT y.year,a.raw FROM legacy_audit y LEFT JOIN audit_events a ON a.legacy_year=y.year
             ORDER BY y.year,a.legacy_position",
        )?;
        let mut rows = query.query([])?;
        while let Some(row) = rows.next()? {
            let year: i64 = row.get(0)?;
            let bytes = result
                .entry(format!("data/additions/{year:04}.jsonl"))
                .or_default();
            if let Some(line) = row.get::<_, Option<Vec<u8>>>(1)? {
                bytes.extend(line);
            }
        }
    }
    Ok(result)
}

pub(super) fn files(db: &Connection) -> Result<BTreeMap<String, Vec<u8>>> {
    let mut files = other_files(db, true)?;
    for (path, body) in documents(db)? {
        let data = canonical_text(&serde_json::to_string(&body)?, path != MANIFEST)?;
        files.insert(path, data.into_bytes());
    }
    Ok(files)
}
