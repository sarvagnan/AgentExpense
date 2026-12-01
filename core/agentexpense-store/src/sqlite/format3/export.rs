use std::cell::Cell;
use std::fs::{self, DirBuilder, File, OpenOptions};
use std::io::Write;
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use rusqlite::{Connection, OpenFlags, backup::Backup, types::ValueRef};
use serde_json::{Map, Value, json};

use super::{Compatibility, Result, SCHEMA_VERSION, evidence, invalid, projection, state};

fn quote(name: &str) -> String {
    format!("\"{}\"", name.replace('"', "\"\""))
}

fn tables(db: &Connection) -> Result<Value> {
    let mut result = Map::new();
    let names = db
        .prepare(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'
         AND name NOT IN ('evidence_operations','backup_pins') ORDER BY name",
        )?
        .query_map([], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for name in names {
        let table = quote(&name);
        let pk = db
            .prepare(&format!(
                "SELECT cid+1 FROM pragma_table_info({table}) WHERE pk>0 ORDER BY pk"
            ))?
            .query_map([], |r| r.get::<_, i64>(0))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        let order = pk
            .into_iter()
            .map(|i| i.to_string())
            .collect::<Vec<_>>()
            .join(",");
        let mut query = db.prepare(&format!("SELECT * FROM {table} ORDER BY {order}"))?;
        let columns = query
            .column_names()
            .iter()
            .map(|c| c.to_string())
            .collect::<Vec<_>>();
        let mut rows = query.query([])?;
        let mut array = Vec::new();
        while let Some(row) = rows.next()? {
            let mut body = Map::new();
            for (index, column) in columns.iter().enumerate() {
                let value = match row.get_ref(index)? {
                    ValueRef::Null => Value::Null,
                    ValueRef::Integer(n) => json!(n),
                    ValueRef::Real(n) => json!(n),
                    ValueRef::Text(s)
                        if matches!(column.as_str(), "body" | "before" | "after" | "result") =>
                    {
                        serde_json::from_slice(s)?
                    }
                    ValueRef::Text(s) => json!(std::str::from_utf8(s)?),
                    ValueRef::Blob(bytes) => {
                        json!({"hex":bytes.iter().map(|b| format!("{b:02x}")).collect::<String>()})
                    }
                };
                body.insert(column.clone(), value);
            }
            array.push(Value::Object(body));
        }
        result.insert(name, Value::Array(array));
    }
    Ok(json!({"format":3,"schema_version":SCHEMA_VERSION,"tables":result}))
}

fn write(root: &Path, path: &str, data: &[u8]) -> Result<()> {
    let path = evidence::checked_path(root, path)?;
    fs::create_dir_all(path.parent().expect("file has a parent"))?;
    let mut out = OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(path)?;
    out.write_all(data)?;
    out.sync_all()?;
    Ok(())
}

fn sync(root: &Path) -> Result<()> {
    for child in fs::read_dir(root)? {
        let child = child?;
        if child.file_type()?.is_dir() {
            sync(&child.path())?;
        } else {
            File::open(child.path())?.sync_all()?;
        }
    }
    File::open(root)?.sync_all()?;
    Ok(())
}

struct Staging(PathBuf);
impl Drop for Staging {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

pub(super) fn publish(
    db: &Connection,
    schema_version: &Cell<i64>,
    root: &Path,
    output: &Path,
    host: &impl Compatibility,
    backup: bool,
) -> Result<PathBuf> {
    fs::create_dir_all(output)?;
    let publisher = OpenOptions::new()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .mode(0o600)
        .open(evidence::checked_path(output, ".publish.lock")?)?;
    publisher.try_lock()?;
    for item in fs::read_dir(output)? {
        let item = item?;
        if item.file_name().as_encoded_bytes().starts_with(b".stage-") && item.file_type()?.is_dir()
        {
            fs::remove_dir_all(item.path())?;
        }
    }
    let mut guard = Some(evidence::guard(root)?);
    let writer = if backup {
        evidence::prune_pins(db, schema_version, root)?;
        let path = db
            .path()
            .ok_or_else(|| invalid("Backup requires a database path"))?;
        let writer = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_WRITE)?;
        writer.busy_timeout(std::time::Duration::from_secs(2))?;
        writer.pragma_update(None, "foreign_keys", true)?;
        writer.pragma_update(None, "synchronous", "FULL")?;
        Some(writer)
    } else {
        None
    };
    let mut anchor = writer
        .as_ref()
        .map(|writer| evidence::write_transaction(writer, schema_version))
        .transpose()?;
    let read = db.unchecked_transaction()?;
    let (_, incarnation, number) = state(&read)?;
    let generation = evidence::checked_path(output, &format!("{incarnation}-{number:020}"))?;
    if generation.is_dir() {
        if backup != generation.join("ledger.sqlite3").is_file() {
            return Err(invalid(
                "Backup and compatibility exports require separate outputs",
            ));
        }
        read.commit()?;
        return Ok(generation);
    }
    static SEQUENCE: AtomicU64 = AtomicU64::new(0);
    let stage = loop {
        let stage = output.join(format!(
            ".stage-{}-{}",
            std::process::id(),
            SEQUENCE.fetch_add(1, Ordering::Relaxed)
        ));
        match DirBuilder::new().mode(0o700).create(&stage) {
            Ok(()) => break Staging(stage),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(e.into()),
        }
    };
    let evidence_files = evidence::export_files(&read)?;
    let review_objects = evidence::review_index(&read)?;
    let pins = if let Some(anchor) = anchor.take() {
        let pins = evidence::BackupPin::register(&anchor, root, &evidence_files)?;
        anchor.commit()?;
        drop(guard.take());
        host.fault("backup_pinned")?;
        Some(pins)
    } else {
        None
    };
    drop(anchor);
    let files = projection::files(&read)?;
    let table_data = tables(&read)?;
    if backup {
        let path = stage.0.join(".backup-db");
        OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&path)?;
        let mut copy = Connection::open(&path)?;
        Backup::new(&read, &mut copy)?.step(-1)?;
        let mode: String = copy.query_row("PRAGMA journal_mode=DELETE", [], |r| r.get(0))?;
        let integrity: String = copy.query_row("PRAGMA integrity_check", [], |r| r.get(0))?;
        if mode != "delete" || integrity != "ok" || state(&copy)? != state(&read)? {
            return Err(invalid("SQLite backup failed verification"));
        }
    }
    read.commit()?;
    evidence::copy_export(evidence_files, root, &stage.0, host, !backup)?;
    if let (Some(pins), Some(writer)) = (pins, writer) {
        pins.release(&writer, schema_version)?;
    }
    drop(guard);
    evidence::review_objects(review_objects, root, Some(&stage.0), !backup)?;
    for (path, bytes) in files {
        if let Some(relative) = path.strip_prefix('@') {
            if path == super::super::BUILTIN
                && fs::read(host.application().join(relative))? != bytes
            {
                return Err(invalid(
                    "Built-in extension differs from the pinned definition",
                ));
            }
        } else {
            write(&stage.0, &path, &bytes)?;
        }
    }
    let journal = host.render(&stage.0)?;
    write(&stage.0, "expense_ledger.ledger", &journal)?;
    write(
        &stage.0,
        "ledger-format3.json",
        &serde_json::to_vec(&table_data)?,
    )?;
    if backup {
        fs::rename(stage.0.join(".backup-db"), stage.0.join("ledger.sqlite3"))?;
    }
    sync(&stage.0)?;
    host.fault("export_staged")?;
    match fs::rename(&stage.0, &generation) {
        Ok(()) => File::open(output)?.sync_all()?,
        Err(_) if generation.is_dir() => (),
        Err(error) => return Err(error.into()),
    }
    host.fault("export_published")?;
    Ok(generation)
}
