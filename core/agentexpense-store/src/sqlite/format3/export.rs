use std::fs::{self, DirBuilder, File, OpenOptions};
use std::io::Write;
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use rusqlite::{Connection, types::ValueRef};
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
         AND name!='evidence_operations' ORDER BY name",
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
    root: &Path,
    output: &Path,
    host: &impl Compatibility,
) -> Result<PathBuf> {
    let _guard = evidence::guard(root)?;
    let read = db.unchecked_transaction()?;
    let (_, incarnation, number) = state(&read)?;
    fs::create_dir_all(output)?;
    let generation = evidence::checked_path(output, &format!("{incarnation}-{number:020}"))?;
    if generation.is_dir() {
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
    let files = projection::files(&read)?;
    let table_data = tables(&read)?;
    let evidence_files = evidence::export_files(&read)?;
    read.commit()?;
    evidence::copy_export(evidence_files, root, &stage.0, host)?;
    drop(_guard);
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
    sync(&stage.0)?;
    host.fault("export_staged")?;
    match fs::rename(&stage.0, &generation) {
        Ok(()) => File::open(output)?.sync_all()?,
        Err(_) if generation.is_dir() => (),
        Err(error) => return Err(error.into()),
    }
    Ok(generation)
}
