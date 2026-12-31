use std::cell::Cell;
use std::fs::{self, DirBuilder, File, OpenOptions, TryLockError};
use std::io::{ErrorKind, Read, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

use agentexpense_core::commands::EvidenceOperation;
use rusqlite::{Connection, OptionalExtension, Transaction, TransactionBehavior, params};
use sha2::{Digest, Sha256};

use super::{Compatibility, Result, check_schema_version, invalid};

const PRIVATE: &str = "drafts/format3-evidence";
const REVIEW_OBJECTS: &str = ".format3/review-evidence";
const MAX_REVIEW_BYTES: u64 = 25 * 1024 * 1024;

fn evidence_path(path: &str) -> bool {
    path.starts_with("Bills/") || path.starts_with("data/trash-files/")
}

pub(super) fn checked_path(root: &Path, name: &str) -> Result<PathBuf> {
    let mut path = root.to_owned();
    if name.is_empty()
        || name.split('/').any(|part| matches!(part, "" | "." | ".."))
        || !Path::new(name)
            .components()
            .all(|part| matches!(part, Component::Normal(_)))
    {
        return Err(invalid("Unsafe relative path"));
    }
    for part in Path::new(name) {
        path.push(part);
        if path.is_symlink() {
            return Err(invalid("Evidence must not traverse a symbolic link"));
        }
    }
    Ok(path)
}

pub fn sha256_bytes(data: &[u8]) -> String {
    format!("{:x}", Sha256::digest(data))
}

pub fn sha256_file(path: &Path) -> Result<String> {
    let mut file = File::open(path)?;
    let mut hasher = Sha256::new();
    std::io::copy(&mut file, &mut hasher)?;
    Ok(format!("{:x}", hasher.finalize()))
}

fn dirs(path: &Path) -> Result<()> {
    dirs_mode(path, true)
}

fn dirs_mode(path: &Path, durable: bool) -> Result<()> {
    if path.is_dir() {
        return Ok(());
    }
    let parent = path
        .parent()
        .ok_or_else(|| invalid("Missing directory parent"))?;
    dirs_mode(parent, durable)?;
    match DirBuilder::new().mode(0o700).create(path) {
        Ok(()) if durable => File::open(parent)?.sync_all()?,
        Ok(()) => (),
        Err(error) if error.kind() == ErrorKind::AlreadyExists && path.is_dir() => (),
        Err(error) => return Err(error.into()),
    }
    Ok(())
}

/// Another holder (an export, a backup or a write) kept the evidence guard past the bounded wait.
#[derive(Debug)]
pub struct EvidenceBusy;

impl std::fmt::Display for EvidenceBusy {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("Evidence files are busy. Retry when the current export or save finishes.")
    }
}

impl std::error::Error for EvidenceBusy {}

const GUARD_WAIT: Duration = Duration::from_secs(10);

pub(super) fn guard(root: &Path) -> Result<File> {
    guard_within(root, GUARD_WAIT, |_| {})
}

pub(super) fn write_guard(root: &Path, progress: impl Fn(&str)) -> Result<File> {
    guard_within(root, GUARD_WAIT, progress)
}

/// Release the Python GIL before waiting: a writer holding the guard may call Python.
fn guard_within(root: &Path, wait: Duration, progress: impl Fn(&str)) -> Result<File> {
    let path = checked_path(root, &format!("{PRIVATE}/lock"))?;
    dirs(path.parent().expect("lock has a parent"))?;
    let file = OpenOptions::new()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .mode(0o600)
        .open(path)?;
    let deadline = Instant::now() + wait;
    let mut pause = Duration::from_millis(5);
    let mut waited = false;
    loop {
        if waited && Instant::now() >= deadline {
            return Err(Box::new(EvidenceBusy));
        }
        match file.try_lock() {
            Ok(()) => {
                if waited {
                    progress("Writing");
                }
                return Ok(file);
            }
            Err(TryLockError::WouldBlock) => {
                let now = Instant::now();
                if now >= deadline {
                    return Err(Box::new(EvidenceBusy));
                }
                if !waited {
                    progress("Waiting for the ledger");
                    waited = true;
                }
                std::thread::sleep(pause.min(deadline.saturating_duration_since(Instant::now())));
                pause = (pause * 2).min(Duration::from_millis(200));
            }
            Err(TryLockError::Error(error)) => return Err(error.into()),
        }
    }
}

const BACKUP_LEASE: &str = "backup-pin-";

pub(super) fn write_transaction<'db>(
    db: &'db Connection,
    schema_version: &Cell<i64>,
) -> Result<Transaction<'db>> {
    // The write lock keeps the checked schema in effect until this phase finishes.
    let tx = Transaction::new_unchecked(db, TransactionBehavior::Immediate)?;
    check_schema_version(&tx, schema_version)?;
    Ok(tx)
}

pub(super) struct BackupPin {
    path: PathBuf,
    _lease: File,
}

impl BackupPin {
    /// The caller holds the evidence guard and has anchored the read inside
    /// a short writer transaction.
    pub fn register(db: &Connection, root: &Path, files: &[(String, String, u64)]) -> Result<Self> {
        static SEQUENCE: AtomicU64 = AtomicU64::new(0);
        let job = format!(
            "{BACKUP_LEASE}{}-{}",
            std::process::id(),
            SEQUENCE.fetch_add(1, Ordering::Relaxed)
        );
        let path = checked_path(root, &format!("{PRIVATE}/{job}"))?;
        let lease = OpenOptions::new()
            .create_new(true)
            .read(true)
            .write(true)
            .mode(0o600)
            .open(&path)?;
        lease.try_lock()?;
        File::open(path.parent().expect("backup pin has a parent"))?.sync_all()?;
        let mut insert = db.prepare_cached("INSERT INTO backup_pins VALUES (?,?,?)")?;
        for (path, digest, _) in files {
            insert.execute(params![job, path, digest])?;
        }
        Ok(Self {
            path,
            _lease: lease,
        })
    }

    pub fn release(self, db: &Connection, schema_version: &Cell<i64>) -> Result<()> {
        let tx = write_transaction(db, schema_version)?;
        tx.execute(
            "DELETE FROM backup_pins WHERE job=?",
            [self.path.file_name().and_then(|name| name.to_str())],
        )?;
        tx.commit()?;
        unlink(&self.path)
    }
}

pub(super) fn prune_pins(db: &Connection, schema_version: &Cell<i64>, root: &Path) -> Result<()> {
    for file in fs::read_dir(checked_path(root, PRIVATE)?)? {
        let file = file?;
        let job = file.file_name();
        let Some(job) = job.to_str().filter(|name| name.starts_with(BACKUP_LEASE)) else {
            continue;
        };
        if !file.file_type()?.is_file() {
            return Err(invalid("Invalid backup pin lease"));
        }
        let lease = match OpenOptions::new().read(true).write(true).open(file.path()) {
            Ok(lease) => lease,
            Err(error) if error.kind() == ErrorKind::NotFound => continue,
            Err(error) => return Err(error.into()),
        };
        if lease.try_lock().is_ok() {
            let tx = write_transaction(db, schema_version)?;
            tx.execute("DELETE FROM backup_pins WHERE job=?", [job])?;
            tx.commit()?;
            unlink(&file.path())?;
        }
    }
    Ok(())
}

pub(super) fn cite(
    db: &Connection,
    kind: &str,
    owner: &str,
    position: usize,
    label: &str,
    path: &str,
    role: Option<&str>,
) -> Result<()> {
    let file = if evidence_path(path) {
        Some(
            db.query_row(
                "SELECT id FROM evidence_files WHERE path=? AND lifecycle!='retired'",
                [path],
                |r| r.get::<_, i64>(0),
            )
            .optional()?
            .ok_or_else(|| invalid(format!("Missing evidence: {path}")))?,
        )
    } else {
        None
    };
    db.execute(&format!("INSERT INTO evidence_citations({kind}_id,position,source,file_id,trash_role) VALUES (?,?,?,?,?)"),
        params![owner,position,label,file,role])?;
    Ok(())
}

fn identity(path: &Path) -> Result<(String, u64)> {
    let stat = fs::metadata(path)?;
    if !stat.is_file() {
        return Err(invalid("Evidence must be a regular file"));
    }
    Ok((sha256_file(path)?, stat.len()))
}

fn verify(path: &Path, digest: &str, size: u64) -> Result<()> {
    if identity(path)? != (digest.into(), size) {
        Err(invalid("Evidence hash or size changed"))
    } else {
        Ok(())
    }
}

struct Intent {
    id: String,
    input: Option<PathBuf>,
    old: Option<String>,
    new: Option<String>,
    digest: String,
    size: u64,
}

pub(super) struct Prepared(Vec<Intent>);

impl Prepared {
    pub fn copy(
        db: &Connection,
        schema_version: &Cell<i64>,
        root: &Path,
        operation: &str,
        operations: &[EvidenceOperation],
        host: &impl Compatibility,
    ) -> Result<Self> {
        use std::collections::BTreeSet;
        let mut paths = BTreeSet::new();
        let mut intents = Vec::new();
        for (position, action) in operations.iter().enumerate() {
            let (upload, old, new) = match action {
                EvidenceOperation::Copy { upload, target } => (Some(upload), None, Some(target)),
                EvidenceOperation::Move { source, target } => (None, Some(source), Some(target)),
                EvidenceOperation::Remove { path } => (None, Some(path), None),
            };
            for path in old.into_iter().chain(new) {
                if !evidence_path(path) || !paths.insert(path) {
                    return Err(invalid("Repeated or invalid evidence operation path"));
                }
                checked_path(root, path)?;
            }
            let id = format!("{operation}-{position}");
            let input = if let Some(upload) = upload {
                if !upload.starts_with("drafts/") || upload.starts_with(&format!("{PRIVATE}/")) {
                    return Err(invalid("Evidence upload must be in the draft workspace"));
                }
                Some(checked_path(root, upload)?)
            } else {
                old.map(|path| checked_path(root, path)).transpose()?
            };
            let (digest, size) = identity(input.as_ref().expect("every operation has input"))?;
            intents.push(Intent {
                id,
                input,
                old: old.cloned(),
                new: new.cloned(),
                digest,
                size,
            });
        }

        let tx = write_transaction(db, schema_version)?;
        for op in &intents {
            let saved = tx.query_row(
                "SELECT old_path,new_path,anticipated_sha256,byte_size FROM evidence_operations WHERE id=? AND state='intent'",
                [&op.id], |r| Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?)),
            ).optional()?;
            if let Some(saved) = saved {
                if saved != (op.old.clone(), op.new.clone(), op.digest.clone(), op.size) {
                    return Err(invalid("Evidence request changed after preparation"));
                }
                continue;
            }
            if let Some(path) = &op.new
                && let file = checked_path(root, path)?
                && file.exists()
            {
                // On a disk that ignores case, the new name can be a file this save removes.
                for old in intents.iter().filter_map(|other| other.old.as_ref()) {
                    if owns_install(&checked_path(root, old)?, &file)? {
                        return Err(invalid("Evidence destination already exists"));
                    }
                }
                // A running backup still reads this retired file; recovery then removes it.
                if tx.query_row(
                    "SELECT EXISTS(SELECT 1 FROM evidence_operations WHERE old_path=? AND state='switched')",
                    [path],
                    |r| r.get::<_, bool>(0),
                )? {
                    return Err(Box::new(EvidenceBusy));
                }
                // A file someone put there with the same bytes becomes the evidence.
                let recorded = tx.query_row(
                    "SELECT EXISTS(SELECT 1 FROM evidence_files WHERE path=? AND lifecycle!='retired')",
                    [path],
                    |r| r.get::<_, bool>(0),
                )?;
                if recorded || verify(&file, &op.digest, op.size).is_err() {
                    return Err(invalid("Evidence destination already exists"));
                }
            }
            tx.execute(
                "INSERT INTO evidence_operations(id,old_path,new_path,anticipated_sha256,byte_size,state)
                 VALUES (?,?,?,?,?,'intent') ON CONFLICT(id) DO UPDATE SET old_path=excluded.old_path,
                 new_path=excluded.new_path,anticipated_sha256=excluded.anticipated_sha256,byte_size=excluded.byte_size,state='intent'
                 WHERE evidence_operations.state='cancelled'",
                params![op.id,op.old,op.new,op.digest,op.size],
            )?;
        }
        tx.commit()?;
        host.fault("evidence_intent")?;
        for op in &intents {
            let Some(new) = &op.new else {
                continue;
            };
            let stage = checked_path(root, &format!("{PRIVATE}/{}", op.id))?;
            let final_path = checked_path(root, new)?;
            if final_path.exists() {
                if verify(&final_path, &op.digest, op.size).is_err() {
                    return Err(invalid("Evidence destination is occupied by another file"));
                }
                File::open(&final_path)?.sync_all()?;
                File::open(final_path.parent().expect("evidence parent"))?.sync_all()?;
                continue;
            }
            if verify(&stage, &op.digest, op.size).is_err() {
                unlink(&stage)?;
                let mut destination = OpenOptions::new()
                    .write(true)
                    .create_new(true)
                    .mode(0o600)
                    .open(&stage)?;
                std::io::copy(
                    &mut File::open(op.input.as_ref().expect("copy input"))?,
                    &mut destination,
                )?;
                destination.sync_all()?;
                verify(&stage, &op.digest, op.size)?;
                File::open(stage.parent().expect("stage has parent"))?.sync_all()?;
            }
            host.fault("evidence_staged")?;
            let parent = final_path.parent().expect("checked evidence path");
            dirs(parent)?;
            fs::hard_link(&stage, &final_path).map_err(|error| {
                if error.kind() == ErrorKind::AlreadyExists {
                    invalid(format!("Evidence destination already exists: {new}. Move the existing file aside or choose a different destination."))
                } else {
                    error.into()
                }
            })?;
            File::open(parent)?.sync_all()?;
            host.fault("evidence_installed")?;
        }
        Ok(Self(intents))
    }

    pub fn destinations(&self, db: &Connection, change: i64) -> Result<()> {
        for op in &self.0 {
            if let Some(path) = &op.new {
                let life = if path.starts_with("Bills/") {
                    "live"
                } else {
                    "trash"
                };
                let id: i64 = db.query_row(
                    "INSERT INTO evidence_files(path,sha256,byte_size,lifecycle,created_change) VALUES (?,?,?,?,?) RETURNING id",
                    params![path,op.digest,op.size,life,change], |r| r.get(0))?;
                db.execute(
                    "UPDATE evidence_operations SET file_id=? WHERE id=?",
                    params![id, op.id],
                )?;
            }
        }
        Ok(())
    }

    pub fn switch(&self, db: &Connection, change: &mut super::history::Change<'_>) -> Result<()> {
        for op in &self.0 {
            if let Some(path) = &op.old {
                let updated = db.execute(
                    "UPDATE evidence_files SET lifecycle='retired',retired_change=? WHERE path=? AND sha256=? AND byte_size=?
                     AND lifecycle!='retired' AND NOT EXISTS (SELECT 1 FROM evidence_citations c WHERE file_id=evidence_files.id)",
                    params![change.number,path,op.digest,op.size],
                )?;
                if updated != 1 {
                    return Err(invalid("Cannot retire changed or cited evidence"));
                }
            }
            if let Some(path) = &op.new
                && !db.query_row(
                    "SELECT EXISTS(SELECT 1 FROM evidence_files f JOIN evidence_citations c ON c.file_id=f.id
                     WHERE f.path=? AND f.lifecycle!='retired')", [path], |r| r.get::<_, bool>(0))?
            {
                return Err(invalid("New evidence has no citation"));
            }
            db.execute(
                "UPDATE evidence_operations SET state='switched',change_number=? WHERE id=?",
                params![change.number, op.id],
            )?;
            let file = |path: &str| serde_json::json!({"path":path,"sha256":op.digest,"byte_size":op.size});
            change.item(
                "evidence",
                Some(&op.id),
                op.new.as_deref().or(op.old.as_deref()),
                op.old.as_deref().map(file).as_ref(),
                op.new.as_deref().map(file).as_ref(),
            )?;
        }
        Ok(())
    }
}

fn unlink(path: &Path) -> Result<()> {
    match fs::remove_file(path) {
        Ok(()) => File::open(path.parent().expect("file has a parent"))?.sync_all()?,
        Err(error) if error.kind() == ErrorKind::NotFound => (),
        Err(error) => return Err(error.into()),
    }
    Ok(())
}

fn owns_install(stage: &Path, path: &Path) -> Result<bool> {
    let origin = match fs::metadata(stage) {
        Ok(origin) => origin,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(false),
        Err(error) => return Err(error.into()),
    };
    let installed = fs::metadata(path)?;
    Ok((origin.dev(), origin.ino()) == (installed.dev(), installed.ino()))
}

/// With the file guard held, discard abandoned copies and finish committed deletions.
/// Keep a retry's own durable intent so it can reuse verified bytes.
pub(super) fn recover(
    db: &Connection,
    schema_version: &Cell<i64>,
    root: &Path,
    host: &impl Compatibility,
    retry: Option<&str>,
) -> Result<()> {
    prune_pins(db, schema_version, root)?;
    let tx = write_transaction(db, schema_version)?;
    let mut query = tx.prepare(
        "SELECT id,old_path,new_path,anticipated_sha256,byte_size,state
        FROM evidence_operations WHERE state IN ('intent','switched') ORDER BY id",
    )?;
    let pending = query
        .query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, Option<String>>(1)?,
                r.get::<_, Option<String>>(2)?,
                r.get::<_, String>(3)?,
                r.get::<_, u64>(4)?,
                r.get::<_, String>(5)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    drop(query);
    for (id, old, new, digest, size, state) in pending {
        let switched = state == "switched";
        if !switched && id.rsplit_once('-').map(|(op, _)| op) == retry {
            continue;
        }
        let stage = checked_path(root, &format!("{PRIVATE}/{id}"))?;
        if let Some(path) = if switched { old } else { new } {
            if switched
                && tx.query_row(
                    "SELECT EXISTS(SELECT 1 FROM backup_pins WHERE path=? AND sha256=?)",
                    params![path, digest],
                    |row| row.get::<_, bool>(0),
                )?
            {
                continue;
            }
            let path = checked_path(root, &path)?;
            // A cancelled copy may only remove a hard link it installed.
            if path.exists() && (switched || owns_install(&stage, &path)?) {
                verify(&path, &digest, size)?;
                if switched {
                    archive(root, &path, &digest, size)?;
                }
                unlink(&path)?;
                host.fault("evidence_removed")?;
            }
            // Retired bytes stay readable by revision token (`native_source`) and travel with backups.
            if switched && checked_path(root, &format!("{REVIEW_OBJECTS}/{digest}"))?.exists() {
                tx.execute(
                    "INSERT OR IGNORE INTO review_objects VALUES (?,?)",
                    params![digest, size],
                )?;
            }
        }
        unlink(&stage)?;
        tx.execute(
            "UPDATE evidence_operations SET state=? WHERE id=?",
            params![if switched { "finished" } else { "cancelled" }, id],
        )?;
    }
    Ok(tx.commit()?)
}

pub(super) fn export_files(db: &Connection) -> Result<Vec<(String, String, u64)>> {
    Ok(db.prepare("SELECT path,sha256,byte_size FROM evidence_files WHERE lifecycle!='retired' ORDER BY path")?
        .query_map([], |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?)))?
        .collect::<rusqlite::Result<_>>()?)
}

pub(super) fn copy_export(
    files: Vec<(String, String, u64)>,
    root: &Path,
    target: &Path,
    share: bool,
) -> Result<()> {
    for (path, digest, size) in files {
        let source = checked_path(root, &path)?;
        let output = checked_path(target, &path)?;
        dirs_mode(output.parent().expect("evidence path has parent"), !share)?;
        if !share || !link_export(&source, &output)? {
            fs::copy(source, &output)?;
        }
        verify(&output, &digest, size)?;
    }
    Ok(())
}

fn link_export(source: &Path, output: &Path) -> Result<bool> {
    match fs::hard_link(source, output) {
        Ok(()) => Ok(true),
        Err(error)
            if matches!(
                error.kind(),
                ErrorKind::CrossesDevices | ErrorKind::Unsupported
            ) =>
        {
            Ok(false)
        }
        Err(error) => Err(error.into()),
    }
}

pub(super) fn verify_export(db: &Connection, root: &Path) -> Result<()> {
    for (path, digest, size) in export_files(db)? {
        verify(&checked_path(root, &path)?, &digest, size)?;
    }
    Ok(())
}

/// Link a retired file's verified bytes into the review archive before it is unlinked (guard held).
fn archive(root: &Path, path: &Path, digest: &str, size: u64) -> Result<()> {
    let target = checked_path(root, &format!("{REVIEW_OBJECTS}/{digest}"))?;
    if size > MAX_REVIEW_BYTES || target.exists() {
        return Ok(());
    }
    let parent = target.parent().expect("review object path has a parent");
    dirs(parent)?;
    if !link_export(path, &target)? {
        // Copy under a temporary name, so a stop mid-copy never leaves a short object at the final name.
        let partial = target.with_extension("partial");
        fs::copy(path, &partial)?;
        File::open(&partial)?.sync_all()?;
        fs::rename(&partial, &target)?;
    }
    File::open(parent)?.sync_all()?;
    Ok(())
}

/// The bytes of `path` as of change `number`: live files are read in place, retired ones from the archive.
pub(super) fn native_source(
    db: &Connection,
    root: &Path,
    path: &str,
    number: i64,
) -> Result<Option<Vec<u8>>> {
    let row = db.query_row(
        "SELECT sha256,byte_size,lifecycle FROM evidence_files WHERE path=?1 AND created_change<=?2
         AND coalesce(retired_change>?2,1) ORDER BY id DESC LIMIT 1",
        params![path, number], |r| Ok((r.get::<_, String>(0)?, r.get::<_, u64>(1)?, r.get::<_, String>(2)?)),
    ).optional()?;
    let Some((digest, size, lifecycle)) = row else {
        return Err(invalid("evidence_unavailable"));
    };
    if size > MAX_REVIEW_BYTES {
        return Ok(None);
    }
    if lifecycle != "retired"
        && let Ok(bytes) = verified(&checked_path(root, path)?, &digest, size)
    {
        return Ok(Some(bytes));
    }
    review_object(root, &digest, size)
        .map(Some)
        .map_err(|_| invalid("evidence_unavailable"))
}

pub(super) fn review_object(root: &Path, digest: &str, size: u64) -> Result<Vec<u8>> {
    if digest.len() != 64
        || !digest
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        || size > MAX_REVIEW_BYTES
    {
        return Err(invalid("Invalid review evidence identity"));
    }
    verified(
        &checked_path(root, &format!("{REVIEW_OBJECTS}/{digest}"))?,
        digest,
        size,
    )
}

fn verified(path: &Path, digest: &str, size: u64) -> Result<Vec<u8>> {
    let metadata = fs::metadata(path)?;
    if !metadata.is_file() || metadata.len() != size {
        return Err(invalid("Invalid review evidence file"));
    }
    let mut bytes = Vec::with_capacity(size as usize);
    File::open(path)?.take(size + 1).read_to_end(&mut bytes)?;
    if bytes.len() as u64 != size || format!("{:x}", Sha256::digest(&bytes)) != digest {
        return Err(invalid("Review evidence digest differs"));
    }
    Ok(bytes)
}

pub(super) fn review_index(db: &Connection) -> Result<Vec<(String, u64)>> {
    Ok(db
        .prepare("SELECT sha256,byte_size FROM review_objects ORDER BY sha256")?
        .query_map([], |row| Ok((row.get(0)?, row.get(1)?)))?
        .collect::<rusqlite::Result<_>>()?)
}

pub(super) fn review_objects(
    files: Vec<(String, u64)>,
    root: &Path,
    destination: Option<&Path>,
    share: bool,
) -> Result<()> {
    for (digest, size) in files {
        let bytes = review_object(root, &digest, size)?;
        if let Some(destination) = destination {
            let name = format!("{REVIEW_OBJECTS}/{digest}");
            let path = checked_path(destination, &name)?;
            dirs_mode(
                path.parent().expect("review object path has a parent"),
                !share,
            )?;
            if share && link_export(&checked_path(root, &name)?, &path)? {
                continue;
            }
            OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(path)?
                .write_all(&bytes)?;
        }
    }
    Ok(())
}

#[cfg(test)]
pub(super) mod tests {
    use super::*;
    use crate::sqlite::format3::schema_version;
    use std::cell::Cell;

    struct Host(Cell<&'static str>);
    impl Compatibility for Host {
        fn application(&self) -> &Path {
            unreachable!()
        }
        fn forecast(&self, _: &serde_json::Value) -> Result<super::super::verify::Forecast> {
            unreachable!()
        }
        fn audit_line(&self, _: &serde_json::Value) -> Result<Vec<u8>> {
            unreachable!()
        }
        fn render(&self, _: &Path) -> Result<Vec<u8>> {
            unreachable!()
        }
        fn fault(&self, point: &str) -> Result<()> {
            if self.0.get() == "exit after removal" && point == "evidence_removed" {
                std::process::exit(91);
            }
            if point == self.0.get() {
                Err(invalid(point))
            } else {
                Ok(())
            }
        }
    }

    #[test]
    fn interrupted_copy_resumes_and_cleanup_waits_for_the_switch() {
        let root = std::env::temp_dir().join(format!("ae-evidence-{}", std::process::id()));
        let _guard = guard(&root).unwrap();
        let old = "Bills/example";
        let new = "data/trash-files/example";
        fs::create_dir(root.join("Bills")).unwrap();
        fs::write(root.join(old), b"abc").unwrap();
        let host = Host(Cell::new(""));
        let mut db = Connection::open(root.join("test.sqlite")).unwrap();
        db.execute_batch(super::super::CREATE_SCHEMA).unwrap();
        let version = Cell::new(schema_version(&db).unwrap());
        db.execute_batch(
            "INSERT INTO changes(number,incarnation,time,actor,kind,message) VALUES (1,'first','t','application','baseline','')",
        )
        .unwrap();
        db.execute(
            "INSERT INTO evidence_files(path,sha256,byte_size,lifecycle,created_change) VALUES (?,?,3,'live',1)",
            params![old, sha256_file(&root.join(old)).unwrap()],
        )
        .unwrap();
        let operation = [EvidenceOperation::Move {
            source: old.into(),
            target: new.into(),
        }];
        for point in ["evidence_intent", "evidence_staged", "evidence_installed"] {
            host.0.set(point);
            assert!(Prepared::copy(&db, &version, &root, "retry", &operation, &host).is_err());
            assert!(root.join(old).exists());
            assert_eq!(
                db.query_row("SELECT count(*) FROM evidence_files", [], |r| r
                    .get::<_, i64>(0))
                    .unwrap(),
                1
            );
        }
        host.0.set("");
        let prepared = Prepared::copy(&db, &version, &root, "retry", &operation, &host).unwrap();
        let tx = db.transaction().unwrap();
        prepared.destinations(&tx, 1).unwrap();
        tx.rollback().unwrap();
        db.execute_batch(
            "CREATE TRIGGER mark_cleanup AFTER UPDATE ON evidence_operations
             BEGIN DELETE FROM evidence_files; END;",
        )
        .unwrap();
        assert!(recover(&db, &version, &root, &host, None).is_err());
        assert!(root.join(new).exists());
        db.execute_batch("DROP TRIGGER mark_cleanup").unwrap();
        recover(&db, &version, &root, &host, None).unwrap();
        assert!(root.join(old).exists());
        assert!(!root.join(new).exists());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_copy_adopts_an_identical_file_but_never_one_waiting_for_removal() {
        let root = std::env::temp_dir().join(format!("format3-adopt-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let _guard = guard(&root).unwrap();
        let (upload, target) = ("drafts/upload.pdf", "Bills/filed.pdf");
        fs::create_dir(root.join("Bills")).unwrap();
        fs::write(root.join(upload), b"abc").unwrap();
        let db = Connection::open(root.join("test.sqlite")).unwrap();
        db.execute_batch(super::super::CREATE_SCHEMA).unwrap();
        let version = Cell::new(schema_version(&db).unwrap());
        let host = Host(Cell::new(""));
        let copy = [EvidenceOperation::Copy {
            upload: upload.into(),
            target: target.into(),
        }];
        let run = |id| Prepared::copy(&db, &version, &root, id, &copy, &host);

        fs::write(root.join(target), b"abd").unwrap();
        assert!(run("other").is_err());
        assert_eq!(fs::read(root.join(target)).unwrap(), b"abd");

        fs::write(root.join(target), b"abc").unwrap();
        let before = fs::metadata(root.join(target)).unwrap().ino();
        run("same").unwrap();
        run("same").unwrap();
        // Giving up the save leaves the person's own file in place.
        recover(&db, &version, &root, &host, None).unwrap();
        assert_eq!(fs::metadata(root.join(target)).unwrap().ino(), before);

        db.execute(
            "INSERT INTO evidence_operations(id,old_path,anticipated_sha256,byte_size,state)
             VALUES ('removed-0',?,?,3,'switched')",
            params![target, sha256_bytes(b"abc")],
        )
        .unwrap();
        assert!(run("later").err().unwrap().is::<EvidenceBusy>());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_move_to_another_name_of_the_same_file_keeps_the_file() {
        // A disk that ignores case gives one file both names. A hard link does so on any disk.
        let root = std::env::temp_dir().join(format!("format3-alias-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        let _guard = guard(&root).unwrap();
        let (old, new) = ("Bills/receipt.PDF", "Bills/filed.pdf");
        fs::create_dir(root.join("Bills")).unwrap();
        fs::write(root.join(old), b"abc").unwrap();
        fs::hard_link(root.join(old), root.join(new)).unwrap();
        let db = Connection::open(root.join("test.sqlite")).unwrap();
        db.execute_batch(super::super::CREATE_SCHEMA).unwrap();
        let version = Cell::new(schema_version(&db).unwrap());
        let host = Host(Cell::new(""));
        let operation = [EvidenceOperation::Move {
            source: old.into(),
            target: new.into(),
        }];
        assert!(Prepared::copy(&db, &version, &root, "rename", &operation, &host).is_err());
        // Files with the same bytes can swap partners, so another operation removes the file.
        let twin = "Bills/twin.pdf";
        fs::write(root.join(twin), b"abc").unwrap();
        let swapped = [
            EvidenceOperation::Move {
                source: twin.into(),
                target: new.into(),
            },
            EvidenceOperation::Move {
                source: old.into(),
                target: "Bills/copy.pdf".into(),
            },
        ];
        assert!(Prepared::copy(&db, &version, &root, "swap", &swapped, &host).is_err());
        recover(&db, &version, &root, &host, None).unwrap();
        for name in [old, new, twin] {
            assert_eq!(fs::read(root.join(name)).unwrap(), b"abc");
        }
        fs::remove_dir_all(root).unwrap();
    }

    /// A child forked while another test holds a lease file shares that flock until it execs, so a
    /// dropped pin can briefly look live. Tests that fork and tests that check liveness take turns.
    pub(crate) static FORKS: std::sync::Mutex<()> = std::sync::Mutex::new(());

    #[test]
    fn restart_finishes_cleanup_after_the_old_file_is_unlinked() {
        const CHILD: &str = "AGENTEXPENSE_TEST_EVIDENCE_CLEANUP";
        if let Some(root) = std::env::var_os(CHILD).map(PathBuf::from) {
            let _guard = guard(&root).unwrap();
            let db = Connection::open(root.join("test.sqlite")).unwrap();
            recover(
                &db,
                &Cell::new(schema_version(&db).unwrap()),
                &root,
                &Host(Cell::new("exit after removal")),
                None,
            )
            .unwrap();
            panic!("Expected process death after unlink");
        }

        let root = std::env::temp_dir().join(format!("ae-evidence-cleanup-{}", std::process::id()));
        let lease = guard(&root).unwrap();
        let old = "Bills/example";
        fs::create_dir(root.join("Bills")).unwrap();
        fs::write(root.join(old), b"abc").unwrap();
        let stage = root.join(PRIVATE).join("operation-0");
        fs::write(&stage, b"abc").unwrap();
        let host = Host(Cell::new(""));
        let db = Connection::open(root.join("test.sqlite")).unwrap();
        db.execute_batch(super::super::CREATE_SCHEMA).unwrap();
        db.execute(
            "INSERT INTO evidence_operations(id,old_path,anticipated_sha256,byte_size,state)
             VALUES ('operation-0',?,?,3,'switched')",
            params![old, sha256_file(&root.join(old)).unwrap()],
        )
        .unwrap();
        drop(lease);
        let forks = FORKS
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let child = std::process::Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "sqlite::format3::evidence::tests::restart_finishes_cleanup_after_the_old_file_is_unlinked",
            ])
            .env(CHILD, &root)
            .output()
            .unwrap();
        drop(forks);
        assert_eq!(child.status.code(), Some(91));
        assert!(!root.join(old).exists());
        assert!(stage.exists());
        let _guard = guard(&root).unwrap();
        recover(
            &db,
            &Cell::new(schema_version(&db).unwrap()),
            &root,
            &host,
            None,
        )
        .unwrap();
        assert!(!stage.exists());
        assert_eq!(
            db.query_row("SELECT state FROM evidence_operations", [], |row| row
                .get::<_, String>(0))
                .unwrap(),
            "finished"
        );
        // The retired bytes were archived before the unlink and are indexed for backups.
        assert!(
            root.join(format!(
                "{REVIEW_OBJECTS}/ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
            ))
            .is_file()
        );
        assert_eq!(
            db.query_row("SELECT count(*) FROM review_objects", [], |r| r
                .get::<_, i64>(0))
                .unwrap(),
            1
        );
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_revision_reads_the_evidence_live_at_its_change() {
        const ABC: &str = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"; // pragma: allowlist secret (SHA-256 test vector)
        let root = std::env::temp_dir().join(format!("ae-evidence-range-{}", std::process::id()));
        fs::create_dir_all(root.join("Bills")).unwrap();
        let db = Connection::open(root.join("test.sqlite")).unwrap();
        db.execute_batch(super::super::CREATE_SCHEMA).unwrap();
        db.execute_batch(
            "INSERT INTO changes(number,incarnation,time,actor,kind,message) VALUES
             (1,'i','t','application','baseline',''),(2,'i','t','user','change',''),(3,'i','t','user','change','')",
        )
        .unwrap();
        db.execute(
            "INSERT INTO evidence_files(path,sha256,byte_size,lifecycle,created_change,retired_change)
             VALUES ('Bills/a',?,3,'retired',1,2)",
            [ABC],
        )
        .unwrap();
        let archived = root.join(format!("{REVIEW_OBJECTS}/{ABC}"));
        fs::create_dir_all(archived.parent().unwrap()).unwrap();
        fs::write(&archived, b"abc").unwrap();
        assert_eq!(
            native_source(&db, &root, "Bills/a", 1).unwrap().unwrap(),
            b"abc"
        );
        assert!(native_source(&db, &root, "Bills/a", 2).is_err());
        db.execute(
            "INSERT INTO evidence_files(path,sha256,byte_size,lifecycle,created_change) VALUES ('Bills/a',?,3,'live',3)",
            [ABC],
        )
        .unwrap();
        fs::write(root.join("Bills/a"), b"abc").unwrap();
        fs::remove_file(&archived).unwrap();
        assert_eq!(
            native_source(&db, &root, "Bills/a", 3).unwrap().unwrap(),
            b"abc"
        );
        assert!(native_source(&db, &root, "Bills/a", 1).is_err());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn guard_waits_for_another_holder_and_then_reports_busy() {
        let root = std::env::temp_dir().join(format!("ae-guard-wait-{}", std::process::id()));
        let held = guard(&root).unwrap();
        let release = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(300));
            drop(held);
        });
        let started = Instant::now();
        let stages = std::cell::RefCell::new(Vec::new());
        let progress = |stage: &str| stages.borrow_mut().push(stage.to_owned());
        let second = write_guard(&root, progress).unwrap();
        assert!(started.elapsed() >= Duration::from_millis(250));
        assert_eq!(*stages.borrow(), ["Waiting for the ledger", "Writing"]);
        release.join().unwrap();
        stages.borrow_mut().clear();
        let error = guard_within(&root, Duration::from_millis(50), progress).unwrap_err();
        assert!(error.downcast_ref::<EvidenceBusy>().is_some());
        assert_eq!(*stages.borrow(), ["Waiting for the ledger"]);
        drop(second);
        stages.borrow_mut().clear();
        drop(write_guard(&root, progress).unwrap());
        assert!(stages.borrow().is_empty());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn live_backup_pin_keeps_old_evidence_and_abandoned_pin_is_reaped() {
        let _forks = FORKS
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let root = std::env::temp_dir().join(format!("ae-backup-pin-{}", std::process::id()));
        let _guard = guard(&root).unwrap();
        let old = "Bills/example";
        fs::create_dir(root.join("Bills")).unwrap();
        fs::write(root.join(old), b"abc").unwrap();
        let host = Host(Cell::new(""));
        let digest = sha256_file(&root.join(old)).unwrap();
        let db = Connection::open(root.join("test.sqlite")).unwrap();
        db.execute_batch(super::super::CREATE_SCHEMA).unwrap();
        db.execute(
            "INSERT INTO evidence_operations(id,old_path,anticipated_sha256,byte_size,state)
             VALUES ('operation-0',?,?,3,'switched')",
            params![old, digest],
        )
        .unwrap();
        let pin = BackupPin::register(&db, &root, &[(old.into(), digest, 3)]).unwrap();
        let version = Cell::new(schema_version(&db).unwrap());
        recover(&db, &version, &root, &host, None).unwrap();
        assert!(root.join(old).is_file());
        drop(pin);
        recover(&db, &version, &root, &host, None).unwrap();
        assert!(!root.join(old).exists());
        assert_eq!(
            db.query_row("SELECT count(*) FROM backup_pins", [], |r| r
                .get::<_, i64>(0))
                .unwrap(),
            0
        );
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn sha256_helpers_match_known_vectors_across_chunk_boundaries() {
        assert_eq!(
            sha256_bytes(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855" // pragma: allowlist secret (SHA-256 test vector)
        );
        assert_eq!(
            sha256_bytes(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad" // pragma: allowlist secret (SHA-256 test vector)
        );
        let root = std::env::temp_dir().join(format!("ae-sha256-{}", std::process::id()));
        fs::create_dir_all(&root).unwrap();
        let data = vec![0x5au8; 150 * 1024 + 17];
        let path = root.join("payload.bin");
        fs::write(&path, &data).unwrap();
        assert_eq!(sha256_file(&path).unwrap(), sha256_bytes(&data));
        fs::remove_dir_all(root).unwrap();
    }
}
