//! Checked writer and exports for the isolated format 3 candidate.

/// Identifies a format 3 database independently of its SQLite schema version.
pub const APPLICATION_ID: i64 = 0x4145_5833;
pub const SCHEMA_VERSION: i64 = 2;
pub const CREATE_SCHEMA: &str = include_str!("schema_v3.sql");

mod evidence;
pub use evidence::EvidenceBusy;
mod export;
mod history;
mod projection;
mod rows;
mod verify;

use std::collections::BTreeSet;
use std::fs;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::time::Duration;

use agentexpense_core::commands::{Plan, Versions};
use agentexpense_core::ledger::{ACCOUNTS, FORECAST, MANIFEST, SETTINGS, STATEMENTS, TRASH};
use rusqlite::{Connection, OpenFlags, TransactionBehavior};
use serde_json::{Map, Value};

use super::{DOMAINS, FUEL_LOG, PRICE_BOOK, PRICE_OPTIONS, domain};
use crate::write::{ApplyError, WriteStore};

pub(super) const RECONCILIATIONS: &str = "data/statements/";

fn is_reconciliation(path: &str) -> bool {
    path.strip_prefix(RECONCILIATIONS)
        .is_some_and(|name| name.ends_with("-reconciliation.json") && !name.contains('/'))
}

pub type Error = Box<dyn std::error::Error + Send + Sync>;
pub type Result<T> = std::result::Result<T, Error>;

fn invalid(message: impl Into<String>) -> Error {
    std::io::Error::new(std::io::ErrorKind::InvalidData, message.into()).into()
}

// JSON field order determines compatibility bytes and the rendering of declarations.
fn same_json(a: &Value, b: &Value) -> bool {
    match (a, b) {
        (Value::Object(a), Value::Object(b)) => {
            a.len() == b.len()
                && a.iter()
                    .zip(b)
                    .all(|((key, a), (other, b))| key == other && same_json(a, b))
        }
        (Value::Array(a), Value::Array(b)) => {
            a.len() == b.len() && a.iter().zip(b).all(|(a, b)| same_json(a, b))
        }
        _ => a == b,
    }
}

/// Services shared with the format 2 host. The forecast and audit adapters are
/// pure functions. They reuse the existing calendar expansion and audit schema.
pub trait Compatibility {
    fn application(&self) -> &Path;
    fn forecast(&self, rule: &Value) -> Result<verify::Forecast>;
    fn audit_line(&self, row: &Value) -> Result<Vec<u8>>;
    fn sha256(&self, data: &[u8]) -> Result<String>;
    fn file_sha256(&self, path: &Path) -> Result<String>;
    fn render(&self, projection: &Path) -> Result<Vec<u8>>;
    fn fault(&self, _point: &str) -> Result<()> {
        Ok(())
    }
}

pub struct Format3<H> {
    db: Connection,
    database: (PathBuf, u64, u64),
    root: PathBuf,
    host: H,
    baseline: Option<(String, i64, verify::Checked)>,
    request_hash: Option<String>,
}

fn state(db: &Connection) -> Result<(String, String, i64)> {
    Ok(db.query_row(
        "SELECT uuid,incarnation,change_number FROM ledger_state WHERE singleton=1 AND format=3 AND schema_version=?",
        [SCHEMA_VERSION], |r| Ok((r.get(0)?,r.get(1)?,r.get(2)?)),
    )?)
}

fn check_header(db: &Connection) -> Result<()> {
    let number = |name| db.pragma_query_value(None, name, |r| r.get::<_, i64>(0));
    if number("application_id")? != APPLICATION_ID
        || number("user_version")? != SCHEMA_VERSION
        || db.pragma_query_value(None, "journal_mode", |r| r.get::<_, String>(0))? != "wal"
    {
        return Err(invalid("Expected a format 3 WAL database"));
    }
    Ok(())
}

pub fn identity(path: &Path) -> Result<(String, String, i64)> {
    let db = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    db.busy_timeout(Duration::from_secs(2))?;
    check_header(&db)?;
    state(&db)
}

fn versions(db: &Connection, keys: impl IntoIterator<Item = impl AsRef<str>>) -> Result<Versions> {
    let (uuid, incarnation, current) = state(db)?;
    let mut statement =
        db.prepare_cached("SELECT change_number FROM domain_versions WHERE domain=?")?;
    let mut result = Versions::new();
    for key in keys {
        let key = key.as_ref();
        let number = if key == "ledger" {
            current
        } else {
            statement.query_row([key], |r| r.get(0))?
        };
        result.insert(
            key.to_owned(),
            format!(
                "{uuid}/{incarnation}/{SCHEMA_VERSION}/{}/{number}",
                env!("CARGO_PKG_VERSION")
            ),
        );
    }
    Ok(result)
}

impl<H: Compatibility> Format3<H> {
    /// Open an explicit candidate. This never discovers or activates a writer.
    pub fn open(database: &Path, root: &Path, host: H) -> Result<Self> {
        let file = fs::metadata(database)?;
        let db = Connection::open_with_flags(database, OpenFlags::SQLITE_OPEN_READ_WRITE)?;
        db.busy_timeout(Duration::from_secs(2))?;
        db.pragma_update(None, "foreign_keys", true)?;
        db.pragma_update(None, "synchronous", "FULL")?;
        check_header(&db)?;
        versions(&db, DOMAINS)?;
        Ok(Self {
            db,
            database: (database.canonicalize()?, file.dev(), file.ino()),
            root: root.canonicalize()?,
            host,
            baseline: None,
            request_hash: None,
        })
    }

    /// Read the document and revision inputs for a planner from one snapshot.
    pub fn snapshot(&self) -> Result<(Versions, Map<String, Value>)> {
        let read = self.db.unchecked_transaction()?;
        let versions = versions(&read, DOMAINS.into_iter().chain(["ledger"]))?;
        let docs = projection::documents(&read)?;
        read.commit()?;
        Ok((versions, docs))
    }

    /// Exact definitions for the setup validators, including the stored built-in definition.
    pub fn extension_definitions(&self) -> Result<std::collections::BTreeMap<String, String>> {
        let mut query = self
            .db
            .prepare_cached("SELECT path, CAST(raw AS TEXT) FROM extension_documents")?;
        Ok(query
            .query_map([], |row| Ok((row.get(0)?, row.get(1)?)))?
            .collect::<rusqlite::Result<_>>()?)
    }

    /// For a command that does not already supply a fingerprint in its plan.
    /// The caller hashes the request before planning, independently of the clock.
    pub fn request_fingerprint(&self, request: &[u8]) -> Result<String> {
        self.host.sha256(request)
    }

    pub fn set_request_hash(&mut self, hash: String) {
        self.request_hash = Some(hash);
    }

    pub fn recover_evidence(&self) -> Result<()> {
        let _guard = evidence::guard(&self.root)?;
        writable(&self.root, &self.database)?;
        evidence::recover(&self.db, &self.root, &self.host, None)
    }

    pub fn validate(&mut self) -> Result<()> {
        let _guard = evidence::guard(&self.root)?;
        let read = self.db.unchecked_transaction()?;
        let integrity: String = read.pragma_query_value(None, "integrity_check", |r| r.get(0))?;
        if integrity != "ok"
            || read.query_row(
                "SELECT EXISTS(SELECT 1 FROM pragma_foreign_key_check)",
                [],
                |row| row.get::<_, bool>(0),
            )?
        {
            return Err(invalid("SQLite integrity check failed"));
        }
        let (_, incarnation, number) = state(&read)?;
        let docs = projection::documents(&read)?;
        let files = projection::other_files(&read, false)?;
        let checked = verify::candidate(&docs, &files, &self.host, None)?;
        evidence::verify_export(&read, &self.root, &self.host)?;
        let review_objects = evidence::review_index(&read)?;
        read.commit()?;
        evidence::review_objects(review_objects, &self.root, None, false)?;
        self.baseline = Some((incarnation, number, checked));
        Ok(())
    }

    pub fn receipts(&self, operation: &str) -> Result<Vec<Value>> {
        history::receipts(&self.db, operation)
    }

    pub fn publish(&self, output: &Path) -> Result<PathBuf> {
        export::publish(&self.db, &self.root, output, &self.host, false)
    }

    pub fn backup(&self, output: &Path) -> Result<PathBuf> {
        export::publish(&self.db, &self.root, output, &self.host, true)
    }

    pub fn drain_writer(&mut self) -> Result<()> {
        self.db
            .transaction_with_behavior(TransactionBehavior::Immediate)?
            .commit()?;
        Ok(())
    }

    /// Called after fencing writes. Drain transactions and file operations before
    /// comparing the current revision to the imported baseline.
    pub fn check_switch_back(&mut self, expected_uuid: &str) -> Result<()> {
        let _guard = evidence::guard(&self.root)?;
        let tx = self
            .db
            .transaction_with_behavior(TransactionBehavior::Immediate)?;
        let (uuid, incarnation, number) = state(&tx)?;
        if uuid != expected_uuid {
            return Err(invalid(
                "The format 2 recovery copy belongs to another ledger",
            ));
        }
        let baseline: bool = tx.query_row(
            "SELECT EXISTS(SELECT 1 FROM changes WHERE number=1 AND kind='baseline' AND incarnation=?)",
            [incarnation],
            |row| row.get(0),
        )?;
        if number != 1 || !baseline {
            return Err(invalid(
                "Format 3 has committed changes or was restored from a backup. Export the current format 2 projection as a new commit, or see migrations/README.md for disaster recovery and how to inventory what restoring the checkpoint would discard.",
            ));
        }
        tx.commit()?;
        Ok(())
    }

    pub fn review_revision(&self, audit_id: &str) -> Result<Option<Value>> {
        history::review_revision(&self.db, audit_id)
    }

    pub fn review_diff(&self, audit_id: &str, position: i64) -> Result<Option<String>> {
        history::review_diff(&self.db, audit_id, position)
    }

    pub fn review_source(&self, revision: &str, path: &str) -> Result<Option<Vec<u8>>> {
        history::review_source(&self.db, &self.root, revision, path)
    }

    pub fn legacy_revisions(&self, unrecorded: bool) -> Result<Vec<String>> {
        history::legacy_revisions(&self.db, unrecorded)
    }
}

fn writable(root: &Path, database: &(PathBuf, u64, u64)) -> Result<()> {
    let private = root.join(".format3");
    if private.join("pending").exists() || private.join("update").exists() {
        return Err(invalid("The ledger is in format 3 maintenance"));
    }
    let (path, dev, ino) = database;
    if !fs::metadata(path).is_ok_and(|file| (file.dev(), file.ino()) == (*dev, *ino)) {
        return Err(invalid(
            "The format 3 database was replaced. Reopen the ledger.",
        ));
    }
    Ok(())
}

impl<H: Compatibility> WriteStore for &mut Format3<H> {
    type Error = Error;
    type Receipt = Value;

    fn versions(&self, expected: &Versions) -> Result<Versions> {
        let read = self.db.unchecked_transaction()?;
        versions(&read, expected.keys())
    }

    fn apply(self, plan: Plan) -> std::result::Result<Value, ApplyError<Error>> {
        self.write(plan).map(|(result, _, _)| result)
    }
}

impl<H: Compatibility> Format3<H> {
    /// The receipt's result, the revision of the change that recorded it, and whether this call made it.
    pub fn write(
        &mut self,
        plan: Plan,
    ) -> std::result::Result<(Value, String, bool), ApplyError<Error>> {
        type Outcome = std::result::Result<(Value, String, bool), ApplyError<Error>>;
        fn backend(result: Result<Outcome>) -> Outcome {
            result.map_err(ApplyError::Backend)?
        }
        let mut evidence_guard = None;
        let result = backend((|| {
            writable(&self.root, &self.database)?;
            let op = &plan.receipt.operation_id;
            if op.len() != 32
                || !op
                    .bytes()
                    .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
            {
                return Err(invalid("Expected a 32-hex operation ID"));
            }
            let hash = plan
                .receipt
                .request_hash
                .clone()
                .or(self.request_hash.take())
                .filter(|s| !s.is_empty())
                .ok_or_else(|| invalid("A request fingerprint is required"))?;
            if let Some(receipt) = history::receipt(&self.db, op, &hash)? {
                if !plan.evidence.is_empty() {
                    self.recover_evidence()?;
                }
                return Ok(Ok((receipt.0, receipt.1, false)));
            }

            let mut prepared = None;
            if !plan.evidence.is_empty() {
                let guard = evidence::guard(&self.root)?;
                writable(&self.root, &self.database)?;
                evidence_guard = Some(guard);
                evidence::recover(&self.db, &self.root, &self.host, Some(op))?;
                if let Some(receipt) = history::receipt(&self.db, op, &hash)? {
                    return Ok(Ok((receipt.0, receipt.1, false)));
                }
                prepared = Some(evidence::Prepared::copy(
                    &mut self.db,
                    &self.root,
                    op,
                    &plan.evidence,
                    &self.host,
                )?);
            }

            let tx = self
                .db
                .transaction_with_behavior(TransactionBehavior::Immediate)?;
            writable(&self.root, &self.database)?;
            if let Some(receipt) = history::receipt(&tx, op, &hash)? {
                return Ok(Ok((receipt.0, receipt.1, false)));
            }
            if plan.versions.is_empty() || versions(&tx, plan.versions.keys())? != plan.versions {
                return Ok(Err(ApplyError::Stale));
            }
            tx.pragma_update(None, "defer_foreign_keys", true)?;
            let (uuid, incarnation, number) = state(&tx)?;
            let before = projection::documents(&tx)?;
            let originals = projection::other_files(&tx, false)?;
            let baseline = match self.baseline.as_ref() {
                Some((key, at, checked)) if key == &incarnation && *at == number => checked,
                _ => &verify::candidate(&before, &originals, &self.host, None)?,
            };
            let mut candidate = before.clone();
            let mut files = originals.clone();
            let mut affected = BTreeSet::new();
            let mut change = history::Change::start(&tx, &plan)?;
            let mut changed_objects = false;
            let mut changed_extensions = false;
            if let Some(prepared) = &prepared {
                prepared.destinations(&tx)?;
            }
            for (path, body) in &plan.documents {
                match path.as_str() {
                    MANIFEST | ACCOUNTS | FORECAST | STATEMENTS | SETTINGS | TRASH => (),
                    FUEL_LOG | PRICE_OPTIONS => {
                        files.insert(path.clone(), serde_json::to_vec(body)?);
                        continue;
                    }
                    _ if is_reconciliation(path) => {
                        evidence::checked_path(&self.root, path)?;
                        if originals.contains_key(path) {
                            return Err(invalid("This reconciliation file already exists"));
                        }
                        let encoded = agentexpense_core::canonical_text(&body.to_string(), false)?;
                        files.insert(path.clone(), encoded.into_bytes());
                        continue;
                    }
                    _ if path.starts_with("extensions/") => {
                        evidence::checked_path(&self.root, path)?;
                        files.insert(path.clone(), serde_json::to_vec(body)?);
                        changed_extensions = true;
                        continue;
                    }
                    _ if path.starts_with("data/expenses/") => (),
                    _ => return Err(invalid(format!("Unsupported document: {path}"))),
                }
                let old = before.get(path);
                if old.is_some_and(|old| same_json(old, body)) {
                    continue;
                }
                affected.insert(domain(path));
                if path == MANIFEST {
                    if body["id"] != uuid {
                        return Err(invalid("Manifest UUID cannot change"));
                    }
                    changed_extensions |=
                        old.is_none_or(|v| !same_json(&v["extensions"], &body["extensions"]));
                }
                if !matches!(path.as_str(), MANIFEST | ACCOUNTS | SETTINGS) {
                    changed_objects = true;
                }
                if matches!(path.as_str(), MANIFEST | ACCOUNTS | SETTINGS) || old.is_none() {
                    change.item("document", None, Some(path), old, Some(body))?;
                }
                candidate.insert(path.clone(), body.clone());
            }
            for (path, body) in &plan.text_files {
                evidence::checked_path(&self.root, path)?;
                if path.starts_with("extensions/") && !path.ends_with(".json") {
                    return Err(invalid("Expected a JSON extension definition"));
                }
                changed_extensions |= path.starts_with("extensions/");
                files.insert(path.clone(), body.as_bytes().to_vec());
            }
            if changed_extensions
                && candidate[MANIFEST]["extensions"].get("fuel").is_some()
                && !files.contains_key(super::BUILTIN)
            {
                files.insert(
                    super::BUILTIN.into(),
                    std::fs::read(self.host.application().join(&super::BUILTIN[1..]))?,
                );
            }
            let checked = verify::candidate(&candidate, &files, &self.host, Some(baseline))?;
            for (path, data) in &files {
                if originals.get(path) == Some(data) {
                    continue;
                }
                if path == super::BUILTIN {
                    tx.execute(
                        "INSERT INTO extension_documents VALUES (?,?)",
                        rusqlite::params![path, data],
                    )?;
                } else {
                    rows::replace_file(
                        &tx,
                        path,
                        data,
                        verify::prices_active(&candidate[MANIFEST]),
                    )?;
                }
                let value = |bytes: &[u8]| -> Result<Value> {
                    if path == PRICE_BOOK {
                        Ok(Value::String(std::str::from_utf8(bytes)?.into()))
                    } else {
                        Ok(agentexpense_core::parse_json(
                            std::str::from_utf8(bytes)?,
                            true,
                        )?)
                    }
                };
                change.item(
                    "file",
                    None,
                    Some(path),
                    originals.get(path).map(|b| value(b)).transpose()?.as_ref(),
                    Some(&value(data)?),
                )?;
                affected.insert(domain(path));
            }
            for (path, body) in &candidate {
                if before.get(path).is_none_or(|v| !same_json(v, body)) {
                    rows::document(&tx, path, body)?;
                }
            }
            if changed_extensions {
                rows::sync_extensions(&tx, &candidate, &files, &self.host)?;
                affected.insert("extensions");
            }
            if changed_objects {
                rows::sync_objects(&tx, &mut change, &before, &candidate)?;
            }
            for (path, body) in &plan.documents {
                let paths = crate::check_evidence(&self.root, path, body)
                    .map_err(|error| invalid(error.message(|path| format!("{path:?}"))))?;
                for path in paths {
                    evidence::checked_path(&self.root, &path)?;
                }
            }
            self.host.fault("rows")?;
            // Verify the projection agrees with the checked input even after lowering it to SQL rows.
            let projected = projection::documents(&tx)?;
            if projected.len() != candidate.len()
                || candidate.iter().any(|(path, value)| {
                    projected.get(path).is_none_or(|row| !same_json(value, row))
                })
            {
                return Err(invalid(
                    "The normalized candidate does not match the checked documents",
                ));
            }
            for event in &plan.audit {
                change.audit(event, &self.host)?;
                affected.insert("audit");
                if event["message_evidence"]
                    .as_array()
                    .is_some_and(|a| !a.is_empty())
                {
                    affected.insert("evidence");
                }
            }
            if let Some(prepared) = prepared {
                prepared.switch(&tx, &mut change)?;
                affected.insert("evidence");
            }
            self.host.fault("audit")?;
            let number = change.number;
            change.finish(&plan, &hash, affected)?;
            self.host.fault("receipt")?;
            tx.commit()?;
            let revision = format!("{incarnation}-{number:020}");
            self.baseline = Some((incarnation, number, checked));
            self.host.fault("committed")?;
            if evidence_guard.is_some() {
                evidence::recover(&self.db, &self.root, &self.host, None)?;
            }
            Ok(Ok((plan.receipt.result, revision, true)))
        })());
        if result.is_err() && evidence_guard.is_some() {
            evidence::recover(&self.db, &self.root, &self.host, None)
                .map_err(ApplyError::Backend)?;
        }
        result
    }
}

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
