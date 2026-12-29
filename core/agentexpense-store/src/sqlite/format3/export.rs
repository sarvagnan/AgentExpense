use std::fs::{self, DirBuilder, File, OpenOptions, TryLockError};
use std::io::Write;
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use rusqlite::{Connection, OpenFlags, backup::Backup, types::ValueRef};

use super::{Compatibility, Format3, Result, SCHEMA_VERSION, evidence, invalid, projection, state};

fn quote(name: &str) -> String {
    format!("\"{}\"", name.replace('"', "\"\""))
}

fn push_hex(out: &mut Vec<u8>, bytes: &[u8]) {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    out.reserve(bytes.len() * 2);
    for &byte in bytes {
        out.push(HEX[(byte >> 4) as usize]);
        out.push(HEX[(byte & 0x0f) as usize]);
    }
}

fn tables(db: &Connection) -> Result<Vec<u8>> {
    let mut out = Vec::with_capacity(64 * 1024);
    write!(
        out,
        "{{\"format\":3,\"schema_version\":{SCHEMA_VERSION},\"tables\":{{"
    )?;
    let names = db
        .prepare(
            "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*'
         AND name NOT IN ('evidence_operations','backup_pins') ORDER BY name",
        )?
        .query_map([], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for (table_index, name) in names.into_iter().enumerate() {
        if table_index > 0 {
            out.push(b',');
        }
        serde_json::to_writer(&mut out, &name)?;
        out.extend_from_slice(b":[");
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
        let columns: Vec<(Vec<u8>, bool)> = query
            .column_names()
            .enumerate()
            .map(|(index, column)| {
                let mut prefix = Vec::with_capacity(column.len() + 4);
                if index > 0 {
                    prefix.push(b',');
                }
                serde_json::to_writer(&mut prefix, column)?;
                prefix.push(b':');
                let is_json = matches!(column, "body" | "before" | "after" | "result");
                Ok((prefix, is_json))
            })
            .collect::<Result<_>>()?;
        let mut rows = query.query([])?;
        let mut first_row = true;
        while let Some(row) = rows.next()? {
            if !first_row {
                out.push(b',');
            }
            first_row = false;
            out.push(b'{');
            for (index, (prefix, is_json)) in columns.iter().enumerate() {
                out.extend_from_slice(prefix);
                match row.get_ref(index)? {
                    ValueRef::Null => out.extend_from_slice(b"null"),
                    ValueRef::Integer(n) => serde_json::to_writer(&mut out, &n)?,
                    ValueRef::Real(n) => serde_json::to_writer(&mut out, &n)?,
                    ValueRef::Text(s) if *is_json => {
                        agentexpense_core::validate_json_slice(s)?;
                        out.extend_from_slice(s);
                    }
                    ValueRef::Text(s) => {
                        serde_json::to_writer(&mut out, std::str::from_utf8(s)?)?;
                    }
                    ValueRef::Blob(bytes) => {
                        out.extend_from_slice(b"{\"hex\":\"");
                        push_hex(&mut out, bytes);
                        out.extend_from_slice(b"\"}");
                    }
                }
            }
            out.push(b'}');
        }
        out.push(b']');
    }
    out.extend_from_slice(b"}}");
    Ok(out)
}

const NO_EVIDENCE_MARKER: &str = ".no-evidence";
const PROJECTION_COMPLETE_MARKER: &str = ".projection-complete";

fn collect_inventory(root: &Path, dir: &Path, out: &mut Vec<(String, u64)>) -> Result<()> {
    for entry in fs::read_dir(dir)? {
        let path = entry?.path();
        let meta = fs::symlink_metadata(&path)?;
        let ftype = meta.file_type();
        if ftype.is_dir() {
            collect_inventory(root, &path, out)?;
        } else if ftype.is_file() {
            let rel = path
                .strip_prefix(root)
                .map_err(|_| invalid("Invalid projection path"))?;
            let rel_str = rel
                .components()
                .map(|c| c.as_os_str().to_string_lossy().into_owned())
                .collect::<Vec<_>>()
                .join("/");
            if rel_str != PROJECTION_COMPLETE_MARKER && rel_str != NO_EVIDENCE_MARKER {
                out.push((rel_str, meta.len()));
            }
        } else {
            return Err(invalid(
                "Projection contains unsupported symlink or special file",
            ));
        }
    }
    Ok(())
}

pub(super) fn write(root: &Path, path: &str, data: &[u8]) -> Result<()> {
    let path = evidence::checked_path(root, path)?;
    fs::create_dir_all(path.parent().expect("file has a parent"))?;
    let mut out = OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(path)?;
    out.write_all(data)?;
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
    store: &Format3<impl Compatibility>,
    output: &Path,
    backup: bool,
    include_evidence: bool,
    rebuild_generation: Option<&str>,
) -> Result<PathBuf> {
    let Format3 {
        db,
        schema_version,
        root,
        host,
        ..
    } = store;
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
    let mut guard = if include_evidence {
        Some(evidence::guard(root)?)
    } else {
        None
    };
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
    let name = format!("{incarnation}-{number:020}");
    let generation = evidence::checked_path(output, &name)?;
    let replace = generation.is_dir();
    if replace {
        if backup != generation.join("ledger.sqlite3").is_file() {
            return Err(invalid(
                "Backup and compatibility exports require separate outputs",
            ));
        }
        if backup || !include_evidence || rebuild_generation != Some(&name) {
            if !backup && include_evidence && generation.join(NO_EVIDENCE_MARKER).is_file() {
                return Err(invalid(
                    "Full and evidence-free exports require separate outputs",
                ));
            }
            read.commit()?;
            return Ok(generation);
        }
    }
    static STAGES: AtomicU64 = AtomicU64::new(0);
    let stage = loop {
        let number = STAGES.fetch_add(1, Ordering::Relaxed);
        let path = output.join(format!(".stage-{}-{number}", std::process::id()));
        match DirBuilder::new().mode(0o700).create(&path) {
            Ok(()) => break Staging(path),
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => (),
            Err(error) => return Err(error.into()),
        }
    };
    let (evidence_files, review_objects) = if include_evidence {
        (
            evidence::export_files(&read)?,
            evidence::review_index(&read)?,
        )
    } else {
        (Vec::new(), Vec::new())
    };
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
    if include_evidence {
        evidence::copy_export(evidence_files, root, &stage.0, !backup)?;
        if let (Some(pins), Some(writer)) = (pins, writer) {
            pins.release(&writer, schema_version)?;
        }
        drop(guard);
        evidence::review_objects(review_objects, root, Some(&stage.0), !backup)?;
    }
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
    write(&stage.0, "ledger-format3.json", &table_data)?;
    if !include_evidence {
        write(&stage.0, NO_EVIDENCE_MARKER, b"")?;
    }
    if backup {
        fs::rename(stage.0.join(".backup-db"), stage.0.join("ledger.sqlite3"))?;
        sync(&stage.0)?;
    } else {
        let mut inventory = Vec::new();
        collect_inventory(&stage.0, &stage.0, &mut inventory)?;
        inventory.sort_by(|a, b| a.0.cmp(&b.0));
        let file_count = inventory.len() as u64;
        let total_bytes: u64 = inventory.iter().map(|(_, size)| *size).sum();
        let marker = serde_json::json!({
            "format": 3,
            "mode": if include_evidence { "full" } else { "no-evidence" },
            "ledger_format3_sha256": evidence::sha256_bytes(&table_data),
            "journal_sha256": evidence::sha256_bytes(&journal),
            "file_count": file_count,
            "total_bytes": total_bytes,
            "files": inventory,
        });
        let marker_bytes = serde_json::to_vec(&marker)?;
        // Sync only the completion manifest (1 fsync) rather than every projected file.
        write(&stage.0, PROJECTION_COMPLETE_MARKER, &marker_bytes)?;
        File::open(stage.0.join(PROJECTION_COMPLETE_MARKER))?.sync_all()?;
    }
    host.fault("export_staged")?;
    if replace {
        let dir_lock = File::open(&generation)?;
        match dir_lock.try_lock() {
            Ok(()) => (),
            Err(TryLockError::WouldBlock) => {
                return Err(invalid(
                    "An export is in use. Retry after its reader finishes.",
                ));
            }
            Err(error) => return Err(error.into()),
        }
        // A crash between the two renames leaves no generation, and the next read publishes one.
        let mut damaged = stage.0.clone().into_os_string();
        damaged.push("-damaged");
        fs::rename(&generation, &damaged)?;
        fs::rename(&stage.0, &generation)?;
        fs::remove_dir_all(&damaged)?;
    } else {
        fs::rename(&stage.0, &generation)?;
    }
    File::open(output)?.sync_all()?;
    host.fault("export_published")?;
    Ok(generation)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::sqlite::format3::CREATE_SCHEMA;
    use rusqlite::params;

    struct StubHost;

    impl Compatibility for StubHost {
        fn application(&self) -> &Path {
            Path::new(".")
        }

        fn forecast(&self, _: &serde_json::Value) -> Result<super::super::verify::Forecast> {
            unreachable!()
        }

        fn audit_line(&self, _: &serde_json::Value) -> Result<Vec<u8>> {
            unreachable!()
        }

        fn render(&self, _: &Path) -> Result<Vec<u8>> {
            Ok(b"; stub journal\n".to_vec())
        }
    }

    fn seed_ledger(root: &Path) -> Format3<StubHost> {
        fs::create_dir_all(root.join("Bills/2026")).unwrap();
        let bill = root.join("Bills/2026/receipt.txt");
        fs::write(&bill, b"fictional receipt").unwrap();
        let digest = evidence::sha256_bytes(b"fictional receipt");
        let db_path = root.join("ledger.sqlite3");
        let db = Connection::open(&db_path).unwrap();
        db.pragma_update(None, "journal_mode", "WAL").unwrap();
        db.execute_batch(CREATE_SCHEMA).unwrap();
        db.execute_batch(
            "INSERT INTO changes(number,incarnation,time,actor,kind,message)
             VALUES (1,'00000000-0000-0000-0000-000000000001','2026-01-01T00:00:00Z','application','baseline','init');
             INSERT INTO ledger_state(singleton,uuid,incarnation,format,schema_version,change_number)
             VALUES (1,'00000000-0000-0000-0000-000000000002','00000000-0000-0000-0000-000000000001',3,3,1);
             INSERT INTO ledger_settings(singleton,body)
             VALUES (1,'{\"format\":2,\"name\":\"Fictional\",\"defaultCurrency\":\"USD\",\"extensions\":{}}');
             INSERT INTO documents(path) VALUES ('data/recurring-settings.json'),('data/trash.json');",
        )
        .unwrap();
        db.execute(
            "INSERT INTO evidence_files(path,sha256,byte_size,lifecycle,created_change)
             VALUES ('Bills/2026/receipt.txt',?,?, 'live', 1)",
            params![digest, 17u64],
        )
        .unwrap();
        drop(db);
        Format3::open(&db_path, root, StubHost).unwrap()
    }

    #[test]
    fn publish_projection_modes_and_output_guards() {
        let _forks = evidence::tests::FORKS
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let root = std::env::temp_dir().join(format!("ae-export-modes-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let store = seed_ledger(&root);

        // Evidence-free export does not require or block on evidence::guard(root).
        let held_guard = evidence::guard(&root).unwrap();
        let no_ev_dir = root.join("out-no-evidence");
        let no_ev = store.publish_projection(&no_ev_dir, false, None).unwrap();
        assert!(no_ev.join("ledger.json").is_file());
        assert!(no_ev.join("expense_ledger.ledger").is_file());
        assert!(no_ev.join("ledger-format3.json").is_file());
        assert!(no_ev.join(NO_EVIDENCE_MARKER).is_file());
        assert!(no_ev.join(PROJECTION_COMPLETE_MARKER).is_file());
        assert!(!no_ev.join("Bills").exists());
        drop(held_guard);

        let error = store
            .publish_projection(&no_ev_dir, true, None)
            .unwrap_err();
        assert_eq!(
            error.to_string(),
            "Full and evidence-free exports require separate outputs"
        );
        assert!(no_ev.join(NO_EVIDENCE_MARKER).is_file());

        let full_dir = root.join("out-full");
        fs::create_dir(&full_dir).unwrap();
        fs::write(full_dir.join(".stage-new"), b"stray file").unwrap();
        fs::write(full_dir.join(".stage-replaced"), b"stray file").unwrap();
        let full = store.publish_projection(&full_dir, true, None).unwrap();
        assert_eq!(
            store.publish_projection(&full_dir, false, None).unwrap(),
            full
        );
        assert_eq!(
            fs::read(full.join("Bills/2026/receipt.txt")).unwrap(),
            b"fictional receipt"
        );
        assert!(!full.join(NO_EVIDENCE_MARKER).exists());
        assert!(full.join(PROJECTION_COMPLETE_MARKER).is_file());
        assert!(!full.join("ledger.sqlite3").exists());

        // Durable backup export writes ledger.sqlite3 + Bills/ and refuses mixing with publish.
        let backup_dir = root.join("out-backup");
        let backup = store.backup(&backup_dir).unwrap();
        assert!(backup.join("ledger.sqlite3").is_file());
        assert_eq!(
            fs::read(backup.join("Bills/2026/receipt.txt")).unwrap(),
            b"fictional receipt"
        );
        assert!(!backup.join(NO_EVIDENCE_MARKER).exists());
        assert!(!backup.join(PROJECTION_COMPLETE_MARKER).exists());
        assert!(store.publish_projection(&backup_dir, true, None).is_err());

        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn rebuilding_a_projection_requires_an_exclusive_generation_lock() {
        let _forks = evidence::tests::FORKS
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let root = std::env::temp_dir().join(format!("ae-export-complete-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let store = seed_ledger(&root);

        let out_dir = root.join("out-full");
        let full = store.publish_projection(&out_dir, true, None).unwrap();
        let table = full.join("ledger-format3.json");
        let expected_tables = fs::read(&table).unwrap();
        let marker = full.join(PROJECTION_COMPLETE_MARKER);
        let expected_marker = fs::read(&marker).unwrap();
        let parsed: serde_json::Value = serde_json::from_slice(&expected_marker).unwrap();
        assert_eq!(parsed["format"], 3);
        assert_eq!(parsed["mode"], "full");
        assert_eq!(
            parsed["ledger_format3_sha256"],
            evidence::sha256_bytes(&expected_tables)
        );

        let name = full.file_name().unwrap().to_str().unwrap();
        let rebuild = Some(name);
        fs::remove_file(&marker).unwrap();
        fs::write(&table, b"").unwrap();
        let reader_lock = File::open(&full).unwrap();
        reader_lock.lock_shared().unwrap();
        let error = store
            .publish_projection(&out_dir, true, rebuild)
            .unwrap_err();
        assert_eq!(
            error.to_string(),
            "An export is in use. Retry after its reader finishes."
        );
        assert!(!marker.exists());
        assert_eq!(fs::read(&table).unwrap(), b"");
        drop(reader_lock);

        assert_eq!(
            store.publish_projection(&out_dir, true, rebuild).unwrap(),
            full
        );
        assert_eq!(fs::read(&table).unwrap(), expected_tables);
        assert_eq!(fs::read(&marker).unwrap(), expected_marker);
        fs::remove_dir_all(root).unwrap();
    }
}
