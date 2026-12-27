use std::collections::BTreeMap;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;
use std::sync::Arc;

use agentexpense_core::canonical_text;
use agentexpense_core::ledger::{ACCOUNTS, MANIFEST, STATEMENTS};
use agentexpense_core::save::RawDocuments;
use indexmap::IndexMap;
use rusqlite::Connection;
use serde_json::value::RawValue;
use serde_json::{Map, Value};

use super::super::{BUILTIN, FUEL_LOG, PRICE_BOOK};
use super::{Compatibility, Result, evidence};

pub(super) fn documents(db: &Connection) -> Result<Map<String, Value>> {
    selected(db, None)
}

pub(super) fn shared_documents(db: &Connection) -> Result<RawDocuments> {
    Ok(documents(db)?
        .into_iter()
        .map(|(path, body)| (path, Arc::new(body)))
        .collect())
}

pub(super) fn selected(db: &Connection, paths: Option<&[String]>) -> Result<Map<String, Value>> {
    let mut result = Map::new();
    visit_documents(db, paths, |path, json| {
        result.insert(path.into(), serde_json::from_str(json)?);
        Ok(())
    })?;
    Ok(result)
}

/// The selected documents as checked JSON text, for a caller that decodes them itself.
pub(super) fn selected_text(
    db: &Connection,
    paths: Option<&[String]>,
) -> Result<IndexMap<String, Box<RawValue>>> {
    let mut result = IndexMap::new();
    visit_documents(db, paths, |path, json| {
        result.insert(path.into(), RawValue::from_string(json.into())?);
        Ok(())
    })?;
    Ok(result)
}

/// Keep only the target for status. The form also needs every assertion in
/// document order, and the complete account and statement metadata for locks.
pub(super) fn edit(
    db: &Connection,
    id: &str,
    locks: bool,
) -> Result<IndexMap<String, Box<RawValue>>> {
    let mut result = if locks {
        selected_text(db, Some(&[ACCOUNTS.into(), STATEMENTS.into()]))?
    } else {
        IndexMap::new()
    };
    let mut statement = db.prepare_cached(concat!(
        "WITH entry_rows AS (",
        include_str!("../format3_entries.sql"),
        ") SELECT path, json_group_array(json(body) ORDER BY position)
           FROM entry_rows WHERE id IN (
               SELECT ?1 UNION SELECT entry_id FROM entry_postings INDEXED BY entry_assertion_account
               WHERE ?2 AND assertion_amount IS NOT NULL
           ) GROUP BY path",
    ))?;
    let mut rows = statement.query(rusqlite::params![id, locks])?;
    while let Some(row) = rows.next()? {
        result.insert(
            row.get(0)?,
            RawValue::from_string(row.get_ref(1)?.as_str()?.into())?,
        );
    }
    Ok(result)
}

fn visit_documents(
    db: &Connection,
    paths: Option<&[String]>,
    mut visit: impl FnMut(&str, &str) -> Result<()>,
) -> Result<()> {
    let paths = paths.map(serde_json::to_string).transpose()?;
    let mut statement = db.prepare_cached(concat!(
        "WITH entry_rows AS (",
        include_str!("../format3_entries.sql"),
        "), ",
        include_str!("../format3_projection.sql"),
    ))?;
    let mut rows = statement.query([paths])?;
    while let Some(row) = rows.next()? {
        visit(row.get_ref(0)?.as_str()?, row.get_ref(1)?.as_str()?)?;
    }
    Ok(())
}

pub(super) fn other_files(db: &Connection, audit: bool) -> Result<BTreeMap<String, Vec<u8>>> {
    collect_other_files(db, audit, false)
}

fn collect_other_files(
    db: &Connection,
    audit: bool,
    dashboard: bool,
) -> Result<BTreeMap<String, Vec<u8>>> {
    let mut result: BTreeMap<String, Vec<u8>> = BTreeMap::new();
    let mut query = db.prepare_cached(
        "SELECT path, raw FROM extension_documents
         UNION ALL SELECT path,raw FROM auxiliary WHERE NOT ?1 OR path=?2
         UNION ALL SELECT path,raw FROM price_source_options WHERE NOT ?1
         UNION ALL SELECT path,x'' FROM price_book",
    )?;
    let mut rows = query.query(rusqlite::params![dashboard, FUEL_LOG])?;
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

/// The Node builders read format 2 documents. Write only those inputs into the
/// private candidate folder, which is discarded if the build cannot publish.
pub(super) fn dashboard_files(
    db: &Connection,
    output: &Path,
    host: &impl Compatibility,
) -> Result<()> {
    let write = |path: &str, bytes: &[u8]| -> Result<()> {
        let target = evidence::checked_path(output, path)?;
        fs::create_dir_all(target.parent().expect("dashboard input has a parent"))?;
        OpenOptions::new()
            .create_new(true)
            .write(true)
            .mode(0o600)
            .open(target)?
            .write_all(bytes)?;
        Ok(())
    };
    visit_documents(db, None, |path, json| write(path, json.as_bytes()))?;
    host.fault("dashboard_documents")?;
    for (path, bytes) in collect_other_files(db, true, true)? {
        if path == BUILTIN || !path.starts_with('@') {
            write(&path, &bytes)?;
        }
    }
    Ok(())
}

pub(super) fn files(db: &Connection) -> Result<BTreeMap<String, Vec<u8>>> {
    let mut files = other_files(db, true)?;
    for (path, body) in documents(db)? {
        let data = canonical_text(&serde_json::to_string(&body)?, path != MANIFEST)?;
        files.insert(path, data.into_bytes());
    }
    Ok(files)
}
