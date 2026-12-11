use std::cell::Cell;
use std::fs::{self, DirBuilder, File, OpenOptions, TryLockError};
use std::io::Write;
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use rusqlite::{Connection, OpenFlags, backup::Backup, types::ValueRef};

use super::{Compatibility, Result, SCHEMA_VERSION, evidence, invalid, projection, state};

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
            .iter()
            .enumerate()
            .map(|(index, column)| {
                let mut prefix = Vec::with_capacity(column.len() + 4);
                if index > 0 {
                    prefix.push(b',');
                }
                serde_json::to_writer(&mut prefix, column)?;
                prefix.push(b':');
                let is_json = matches!(*column, "body" | "before" | "after" | "result");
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
                    ValueRef::Real(n) => {
                        if n.is_finite() {
                            serde_json::to_writer(&mut out, &n)?;
                        } else {
                            out.extend_from_slice(b"null");
                        }
                    }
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

fn scan_inventory(root: &Path, dir: &Path, out: &mut Vec<(String, u64)>) -> Result<bool> {
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        let path = entry.path();
        let meta = fs::symlink_metadata(&path)?;
        let ftype = meta.file_type();
        if ftype.is_symlink() {
            return Ok(false);
        }
        if ftype.is_dir() {
            if !scan_inventory(root, &path, out)? {
                return Ok(false);
            }
        } else if ftype.is_file() {
            let rel = path
                .strip_prefix(root)
                .map_err(|_| invalid("Invalid projection path"))?;
            let rel_str = rel
                .components()
                .map(|c| c.as_os_str().to_string_lossy().into_owned())
                .collect::<Vec<_>>()
                .join("/");
            if rel_str == PROJECTION_COMPLETE_MARKER || rel_str == NO_EVIDENCE_MARKER {
                continue;
            }
            out.push((rel_str, meta.len()));
        } else {
            return Ok(false);
        }
    }
    Ok(true)
}

fn collect_inventory(root: &Path, dir: &Path, out: &mut Vec<(String, u64)>) -> Result<()> {
    if !scan_inventory(root, dir, out)? {
        return Err(invalid(
            "Projection contains unsupported symlink or special file",
        ));
    }
    Ok(())
}

fn is_complete_projection(generation: &Path) -> Result<bool> {
    match fs::symlink_metadata(generation) {
        Ok(meta) if meta.file_type().is_dir() => (),
        _ => return Ok(false),
    }
    let marker = generation.join(PROJECTION_COMPLETE_MARKER);
    let table_file = generation.join("ledger-format3.json");
    let journal_file = generation.join("expense_ledger.ledger");
    for required in [&marker, &table_file, &journal_file] {
        match fs::symlink_metadata(required) {
            Ok(meta) if meta.file_type().is_file() && meta.len() > 0 => (),
            _ => return Ok(false),
        }
    }
    let Ok(raw) = fs::read(&marker) else {
        return Ok(false);
    };
    let Ok(parsed) = serde_json::from_slice::<serde_json::Value>(&raw) else {
        return Ok(false);
    };
    let Some(obj) = parsed.as_object() else {
        return Ok(false);
    };
    if obj.get("format").and_then(serde_json::Value::as_u64) != Some(3) {
        return Ok(false);
    }
    let Some(mode) = obj.get("mode").and_then(serde_json::Value::as_str) else {
        return Ok(false);
    };
    if !matches!(mode, "full" | "no-evidence") {
        return Ok(false);
    }
    let no_ev_path = generation.join(NO_EVIDENCE_MARKER);
    let has_no_evidence = match fs::symlink_metadata(&no_ev_path) {
        Ok(meta) if meta.file_type().is_file() => true,
        Ok(_) => return Ok(false),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => false,
        Err(_) => return Ok(false),
    };
    if (mode == "no-evidence") != has_no_evidence {
        return Ok(false);
    }
    let Some(file_count) = obj.get("file_count").and_then(serde_json::Value::as_u64) else {
        return Ok(false);
    };
    let Some(total_bytes) = obj.get("total_bytes").and_then(serde_json::Value::as_u64) else {
        return Ok(false);
    };
    if file_count == 0 {
        return Ok(false);
    }
    let Some(files) = obj.get("files").and_then(serde_json::Value::as_array) else {
        return Ok(false);
    };
    if files.len() as u64 != file_count {
        return Ok(false);
    }
    let mut expected: Vec<(String, u64)> = Vec::with_capacity(files.len());
    let mut sum_bytes: u64 = 0;
    let mut has_manifest = false;
    let mut has_table = false;
    let mut has_journal = false;
    for entry in files {
        let Some(pair) = entry.as_array() else {
            return Ok(false);
        };
        if pair.len() != 2 {
            return Ok(false);
        }
        let Some(rel) = pair[0].as_str() else {
            return Ok(false);
        };
        let Some(expected_size) = pair[1].as_u64() else {
            return Ok(false);
        };
        if evidence::checked_path(generation, rel).is_err() {
            return Ok(false);
        }
        sum_bytes = sum_bytes.saturating_add(expected_size);
        if rel == "ledger.json" {
            has_manifest = true;
        } else if rel == "ledger-format3.json" {
            has_table = true;
        } else if rel == "expense_ledger.ledger" {
            has_journal = true;
        }
        expected.push((rel.to_owned(), expected_size));
    }
    if sum_bytes != total_bytes || !has_manifest || !has_table || !has_journal {
        return Ok(false);
    }
    expected.sort_by(|a, b| a.0.cmp(&b.0));
    let mut actual: Vec<(String, u64)> = Vec::with_capacity(expected.len());
    let Ok(clean) = scan_inventory(generation, generation, &mut actual) else {
        return Ok(false);
    };
    if !clean {
        return Ok(false);
    }
    actual.sort_by(|a, b| a.0.cmp(&b.0));
    if actual != expected {
        return Ok(false);
    }
    let Some(expected_table) = obj
        .get("ledger_format3_sha256")
        .and_then(serde_json::Value::as_str)
    else {
        return Ok(false);
    };
    let Some(expected_journal) = obj
        .get("journal_sha256")
        .and_then(serde_json::Value::as_str)
    else {
        return Ok(false);
    };
    let Ok(actual_table) = evidence::sha256_file(&table_file) else {
        return Ok(false);
    };
    let Ok(actual_journal) = evidence::sha256_file(&journal_file) else {
        return Ok(false);
    };
    Ok(actual_table == expected_table && actual_journal == expected_journal)
}

fn write(root: &Path, path: &str, data: &[u8], durable: bool) -> Result<()> {
    let path = evidence::checked_path(root, path)?;
    fs::create_dir_all(path.parent().expect("file has a parent"))?;
    let mut out = OpenOptions::new()
        .create_new(true)
        .write(true)
        .mode(0o600)
        .open(path)?;
    out.write_all(data)?;
    if durable {
        out.sync_all()?;
    }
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
    include_evidence: bool,
) -> Result<PathBuf> {
    let with_evidence = backup || include_evidence;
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
    let mut guard = if with_evidence {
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
    let generation = evidence::checked_path(output, &format!("{incarnation}-{number:020}"))?;
    static SEQUENCE: AtomicU64 = AtomicU64::new(0);
    if generation.is_dir() {
        if backup != generation.join("ledger.sqlite3").is_file() {
            return Err(invalid(
                "Backup and compatibility exports require separate outputs",
            ));
        }
        if backup {
            read.commit()?;
            return Ok(generation);
        }
        if is_complete_projection(&generation)? {
            if with_evidence && generation.join(NO_EVIDENCE_MARKER).is_file() {
                return Err(invalid(
                    "Full and evidence-free exports require separate outputs",
                ));
            }
            read.commit()?;
            return Ok(generation);
        }
        // Incomplete or corrupted projection (e.g. after power loss): quarantine and rebuild
        // only after acquiring the exclusive generation lock so active readers are not disrupted.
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
        let quarantine = output.join(format!(
            ".stage-incomplete-{}-{}",
            std::process::id(),
            SEQUENCE.fetch_add(1, Ordering::Relaxed)
        ));
        fs::rename(&generation, &quarantine)?;
        drop(dir_lock);
        fs::remove_dir_all(&quarantine)?;
    }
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
    let (evidence_files, review_objects) = if with_evidence {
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
    if with_evidence {
        evidence::copy_export(evidence_files, root, &stage.0, host, !backup)?;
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
            write(&stage.0, &path, &bytes, backup)?;
        }
    }
    let journal = host.render(&stage.0)?;
    write(&stage.0, "expense_ledger.ledger", &journal, backup)?;
    write(&stage.0, "ledger-format3.json", &table_data, backup)?;
    if !with_evidence {
        write(&stage.0, NO_EVIDENCE_MARKER, b"", false)?;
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
            "mode": if with_evidence { "full" } else { "no-evidence" },
            "ledger_format3_sha256": evidence::sha256_bytes(&table_data),
            "journal_sha256": evidence::sha256_bytes(&journal),
            "file_count": file_count,
            "total_bytes": total_bytes,
            "files": inventory,
        });
        let marker_bytes = serde_json::to_vec(&marker)?;
        // Sync only the completion manifest (1 fsync) rather than every projected file.
        write(&stage.0, PROJECTION_COMPLETE_MARKER, &marker_bytes, true)?;
    }
    host.fault("export_staged")?;
    match fs::rename(&stage.0, &generation) {
        Ok(()) => {
            File::open(output)?.sync_all()?;
        }
        Err(_) if generation.is_dir() => (),
        Err(error) => return Err(error.into()),
    }
    host.fault("export_published")?;
    Ok(generation)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::sqlite::format3::{CREATE_SCHEMA, Format3, schema_version};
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

        fn sha256(&self, data: &[u8]) -> Result<String> {
            Ok(evidence::sha256_bytes(data))
        }

        fn file_sha256(&self, path: &Path) -> Result<String> {
            evidence::sha256_file(path)
        }

        fn render(&self, _: &Path) -> Result<Vec<u8>> {
            Ok(b"; stub journal\n".to_vec())
        }
    }

    fn seed_ledger(root: &Path) -> (PathBuf, Format3<StubHost>) {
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
        let store = Format3::open(&db_path, root, StubHost).unwrap();
        (db_path, store)
    }

    #[test]
    fn publish_projection_modes_and_output_guards() {
        let _forks = evidence::tests::FORKS
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let root = std::env::temp_dir().join(format!("ae-export-modes-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let (_db_path, store) = seed_ledger(&root);

        // Evidence-free export does not require or block on evidence::guard(root).
        let held_guard = evidence::guard(&root).unwrap();
        let no_ev_dir = root.join("out-no-evidence");
        let no_ev = store.publish_projection(&no_ev_dir, false).unwrap();
        assert!(no_ev.join("ledger.json").is_file());
        assert!(no_ev.join("expense_ledger.ledger").is_file());
        assert!(no_ev.join("ledger-format3.json").is_file());
        assert!(no_ev.join(NO_EVIDENCE_MARKER).is_file());
        assert!(no_ev.join(PROJECTION_COMPLETE_MARKER).is_file());
        assert!(!no_ev.join("Bills").exists());
        drop(held_guard);

        // Requesting a full export into an evidence-free output dir must fail.
        let err = store.publish_projection(&no_ev_dir, true).unwrap_err();
        assert!(
            err.to_string()
                .contains("Full and evidence-free exports require separate outputs"),
            "unexpected error: {err}"
        );

        // Full compatibility export writes Bills/ and no .no-evidence marker.
        let full_dir = root.join("out-full");
        let full = store.publish(&full_dir).unwrap();
        assert_eq!(
            fs::read(full.join("Bills/2026/receipt.txt")).unwrap(),
            b"fictional receipt"
        );
        assert!(!full.join(NO_EVIDENCE_MARKER).exists());
        assert!(full.join(PROJECTION_COMPLETE_MARKER).is_file());
        assert!(!full.join("ledger.sqlite3").exists());
        // Evidence-free request can reuse an already-published full export.
        assert_eq!(store.publish_projection(&full_dir, false).unwrap(), full);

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
        assert!(store.publish(&backup_dir).is_err());

        // Silence unused import warning for schema_version when running clippy.
        let _ = schema_version;
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn incomplete_projection_without_marker_or_corrupt_table_is_rebuilt() {
        let _forks = evidence::tests::FORKS
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let root = std::env::temp_dir().join(format!("ae-export-complete-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let (_db_path, store) = seed_ledger(&root);

        let out_dir = root.join("out-full");
        let full = store.publish(&out_dir).unwrap();
        let expected_tables = fs::read(full.join("ledger-format3.json")).unwrap();
        let expected_marker: serde_json::Value =
            serde_json::from_slice(&fs::read(full.join(PROJECTION_COMPLETE_MARKER)).unwrap())
                .unwrap();
        assert_eq!(expected_marker["format"], 3);
        assert_eq!(expected_marker["mode"], "full");
        assert_eq!(
            expected_marker["ledger_format3_sha256"],
            evidence::sha256_bytes(&expected_tables)
        );
        assert!(is_complete_projection(&full).unwrap());

        // Case 1: missing .projection-complete + truncated table -> must be rebuilt cleanly.
        fs::remove_file(full.join(PROJECTION_COMPLETE_MARKER)).unwrap();
        fs::write(full.join("ledger-format3.json"), b"").unwrap();
        assert!(!is_complete_projection(&full).unwrap());
        let rebuilt = store.publish(&out_dir).unwrap();
        assert_eq!(rebuilt, full);
        assert!(rebuilt.join(PROJECTION_COMPLETE_MARKER).is_file());
        assert_eq!(
            fs::read(rebuilt.join("ledger-format3.json")).unwrap(),
            expected_tables
        );

        // Case 2: corrupted ledger-format3.json with stale marker -> must be rebuilt cleanly.
        fs::write(rebuilt.join("ledger-format3.json"), b"{\"corrupt\":true}").unwrap();
        assert!(!is_complete_projection(&rebuilt).unwrap());
        let rebuilt_again = store.publish(&out_dir).unwrap();
        assert_eq!(rebuilt_again, full);
        assert_eq!(
            fs::read(rebuilt_again.join("ledger-format3.json")).unwrap(),
            expected_tables
        );

        // Case 3: truncated .projection-complete -> must be rebuilt cleanly.
        fs::write(rebuilt_again.join(PROJECTION_COMPLETE_MARKER), b"").unwrap();
        assert!(!is_complete_projection(&rebuilt_again).unwrap());
        let rebuilt_third = store.publish(&out_dir).unwrap();
        assert_eq!(rebuilt_third, full);
        assert!(is_complete_projection(&rebuilt_third).unwrap());

        // Case 4: missing ledger.json or evidence file with intact marker/table/journal -> must fail & rebuild.
        fs::remove_file(rebuilt_third.join("ledger.json")).unwrap();
        assert!(!is_complete_projection(&rebuilt_third).unwrap());
        // Holding a shared reader lock prevents quarantine from disrupting the active reader.
        let reader_lock = File::open(&rebuilt_third).unwrap();
        reader_lock.lock_shared().unwrap();
        assert!(store.publish(&out_dir).is_err());
        drop(reader_lock);
        let rebuilt_fourth = store.publish(&out_dir).unwrap();
        assert_eq!(rebuilt_fourth, full);
        assert!(rebuilt_fourth.join("ledger.json").is_file());
        assert!(rebuilt_fourth.join("Bills/2026/receipt.txt").is_file());
        assert!(is_complete_projection(&rebuilt_fourth).unwrap());

        // Case 5: extra unrecorded file inside projection must be rejected & rebuilt.
        fs::create_dir_all(rebuilt_fourth.join("data/expenses")).unwrap();
        fs::write(rebuilt_fourth.join("data/expenses/extra.json"), b"[]").unwrap();
        assert!(!is_complete_projection(&rebuilt_fourth).unwrap());
        let rebuilt_fifth = store.publish(&out_dir).unwrap();
        assert_eq!(rebuilt_fifth, full);
        assert!(!rebuilt_fifth.join("data/expenses/extra.json").exists());
        assert!(is_complete_projection(&rebuilt_fifth).unwrap());

        fs::remove_dir_all(root).unwrap();
    }
}
