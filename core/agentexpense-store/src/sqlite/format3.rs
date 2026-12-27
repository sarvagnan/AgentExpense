//! Checked writer and exports for the SQLite ledger.

/// Identifies a format 3 database independently of its SQLite schema version.
pub const APPLICATION_ID: i64 = 0x4145_5833;
pub const SCHEMA_VERSION: i64 = 3;
/// Changing the schema needs a migration (migrations/README.md).
pub const CREATE_SCHEMA: &str = include_str!("schema.sql");

mod create;
pub use create::create;
mod evidence;
pub use evidence::{EvidenceBusy, sha256_bytes, sha256_file};
mod export;
mod history;
mod projection;
mod rows;
mod verify;

use std::cell::Cell;
use std::collections::{BTreeSet, HashSet};
use std::fs;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::{Arc, OnceLock};
use std::time::Duration;

use agentexpense_core::commands::{Plan, Versions};
use agentexpense_core::ledger::{ACCOUNTS, FORECAST, MANIFEST, SETTINGS, STATEMENTS, TRASH};
use agentexpense_core::save::RawDocuments;
use indexmap::IndexMap;
use rusqlite::{Connection, OpenFlags, TransactionBehavior};
use serde_json::value::RawValue;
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

fn same_documents(projected: &Map<String, Value>, expected: &RawDocuments) -> bool {
    projected.len() == expected.len()
        && expected
            .iter()
            .all(|(path, value)| projected.get(path).is_some_and(|row| same_json(value, row)))
}

/// Services of the Python host. The forecast and audit adapters are
/// pure functions. They reuse the existing calendar expansion and audit schema.
pub trait Compatibility {
    fn application(&self) -> &Path;
    fn forecast(&self, rule: &Value) -> Result<verify::Forecast>;
    fn audit_line(&self, row: &Value) -> Result<Vec<u8>>;
    fn sha256(&self, data: &[u8]) -> Result<String>;
    fn file_sha256(&self, path: &Path) -> Result<String>;
    fn render(&self, projection: &Path) -> Result<Vec<u8>>;
    fn write_progress(&self, _stage: &str) {}
    fn fault(&self, _point: &str) -> Result<()> {
        Ok(())
    }
}

pub struct Format3<H> {
    db: Connection,
    database: (PathBuf, u64, u64),
    root: PathBuf,
    host: H,
    baseline: Option<Baseline>,
    request_hash: Option<String>,
    schema_version: Cell<i64>,
}

struct Baseline {
    incarnation: String,
    change: i64,
    data_version: i64,
    schema_version: i64,
    currencies: Vec<u8>,
    checked: verify::Checked,
}

fn state(db: &Connection) -> Result<(String, String, i64)> {
    Ok(db.query_row(
        "SELECT uuid,incarnation,change_number FROM ledger_state WHERE singleton=1 AND format=3 AND schema_version=?",
        [SCHEMA_VERSION], |r| Ok((r.get(0)?,r.get(1)?,r.get(2)?)),
    )?)
}

fn data_version(db: &Connection) -> Result<i64> {
    Ok(db.pragma_query_value(None, "data_version", |row| row.get(0))?)
}

fn schema_version(db: &Connection) -> Result<i64> {
    Ok(db.pragma_query_value(None, "schema_version", |row| row.get(0))?)
}

fn check_schema_version(db: &Connection, expected: &Cell<i64>) -> Result<()> {
    let current = schema_version(db)?;
    if current != expected.get() {
        check_schema(db)?;
        expected.set(current);
    }
    Ok(())
}

fn check_schema(db: &Connection) -> Result<()> {
    type Objects = Vec<(String, String, String, Option<String>)>;
    fn objects(db: &Connection) -> Result<Objects> {
        let mut query = db.prepare(
            "SELECT type,name,tbl_name,sql FROM main.sqlite_schema
             WHERE NOT (type='table' AND name GLOB 'sqlite_stat*') ORDER BY type,name",
        )?;
        Ok(query
            .query_map([], |row| {
                Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?))
            })?
            .collect::<rusqlite::Result<_>>()?)
    }

    static EXPECTED: OnceLock<Objects> = OnceLock::new();
    if EXPECTED.get().is_none() {
        let reference = Connection::open_in_memory()?;
        reference.execute_batch(CREATE_SCHEMA)?;
        let _ = EXPECTED.set(objects(&reference)?);
    }
    let expected = EXPECTED.get().expect("loaded application schema");
    let actual = objects(db)?;
    if &actual != expected {
        let (kind, name, _, _) = actual
            .iter()
            .find(|object| !expected.contains(object))
            .or_else(|| expected.iter().find(|object| !actual.contains(object)))
            .expect("schemas differ");
        return Err(invalid(format!(
            "The format 3 database does not match the application schema ({kind} {name:?}). Restore a known-good format 3 snapshot before reopening."
        )));
    }
    Ok(())
}

fn other_schema(version: i64) -> String {
    let step = if version < SCHEMA_VERSION {
        "run make upgrade-ledger"
    } else {
        "a newer AgentExpense is needed"
    };
    format!(
        "The ledger's database has schema {version} and this release needs {SCHEMA_VERSION}; {step}."
    )
}

fn check_header(db: &Connection) -> Result<()> {
    let number = |name| db.pragma_query_value(None, name, |r| r.get::<_, i64>(0));
    let version = number("user_version")?;
    if number("application_id")? == APPLICATION_ID && version != SCHEMA_VERSION {
        return Err(invalid(other_schema(version)));
    }
    if number("application_id")? != APPLICATION_ID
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

/// Read both parts of setup recovery from one committed snapshot. Entries in
/// Trash and old entry origins do not close setup.
pub fn setup_status(database: &Path, uuid: &str, incarnation: &str) -> Result<(bool, Vec<String>)> {
    let db = Connection::open_with_flags(database, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    db.busy_timeout(Duration::from_secs(2))?;
    check_header(&db)?;
    let read = db.unchecked_transaction()?;
    let (current_uuid, current_incarnation, _) = state(&read)?;
    if current_uuid != uuid || current_incarnation != incarnation {
        return Err(invalid(
            "The format 3 database was replaced. Reopen the ledger.",
        ));
    }
    let fresh = read.query_row(
        "SELECT NOT EXISTS (SELECT 1 FROM entries) AND NOT EXISTS (SELECT 1 FROM statements)",
        [],
        |row| row.get(0),
    )?;
    let accounts = read
        .prepare("SELECT name FROM accounts WHERE kind <> '' ORDER BY position")?
        .query_map([], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?;
    read.commit()?;
    Ok((fresh, accounts))
}

type CommittedRead = (
    String,
    IndexMap<String, Box<RawValue>>,
    Vec<String>,
    Vec<(String, Option<String>, String)>,
    Vec<(String, bool, Option<String>, Option<i64>)>,
);

pub enum Selection<'a> {
    Documents(Option<&'a [String]>),
    Entry(&'a str),
    CorrectionForm(&'a str),
}

impl Selection<'_> {
    fn read(self, db: &Connection) -> Result<IndexMap<String, Box<RawValue>>> {
        match self {
            Self::Documents(paths) => projection::selected_text(db, paths),
            Self::Entry(id) => projection::edit(db, id, false),
            Self::CorrectionForm(id) => projection::edit(db, id, true),
        }
    }
}

/// Capture web read inputs together from WAL without opening a compatibility export.
pub fn committed_read(
    database: &Path,
    selection: Selection<'_>,
    audit: bool,
    entry_origins: bool,
    cutover: bool,
) -> Result<CommittedRead> {
    let db = Connection::open_with_flags(database, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    db.busy_timeout(Duration::from_secs(2))?;
    check_header(&db)?;
    let read = db.unchecked_transaction()?;
    let (_, incarnation, number) = state(&read)?;
    let documents = selection.read(&read)?;
    let audit = if audit {
        let mut query = read.prepare(
            "SELECT CAST(raw AS TEXT) FROM audit_events WHERE length(raw)>0
             ORDER BY legacy_year,legacy_position",
        )?;
        query
            .query_map([], |row| row.get(0))?
            .collect::<rusqlite::Result<_>>()?
    } else {
        Vec::new()
    };
    let unrecorded = if cutover {
        history::unattributed(&read)?
    } else {
        Vec::new()
    };
    let entry_origins = if entry_origins {
        read.prepare(
            "SELECT e.entry_id,e.first_root,e.addition_time,r.position FROM entry_origins e
             LEFT JOIN legacy_revisions r ON r.commit_id=e.first_revision",
        )?
        .query_map([], |row| {
            Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?))
        })?
        .collect::<rusqlite::Result<_>>()?
    } else {
        Vec::new()
    };
    read.commit()?;
    Ok((
        format!("{incarnation}-{number:020}"),
        documents,
        audit,
        unrecorded,
        entry_origins,
    ))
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
    /// Open the store at `database`. The caller has found the ledger.
    pub fn open(database: &Path, root: &Path, host: H) -> Result<Self> {
        let file = fs::metadata(database)?;
        let db = Connection::open_with_flags(database, OpenFlags::SQLITE_OPEN_READ_WRITE)?;
        db.busy_timeout(Duration::from_secs(2))?;
        db.pragma_update(None, "foreign_keys", true)?;
        db.pragma_update(None, "synchronous", "FULL")?;
        check_header(&db)?;
        let read = db.unchecked_transaction()?;
        versions(&read, DOMAINS)?;
        check_schema(&read)?;
        let schema_version = schema_version(&read)?;
        read.commit()?;
        Ok(Self {
            db,
            database: (database.canonicalize()?, file.dev(), file.ino()),
            root: root.canonicalize()?,
            host,
            baseline: None,
            request_hash: None,
            schema_version: Cell::new(schema_version),
        })
    }

    /// Read the document and revision inputs for a planner from one snapshot.
    pub fn snapshot(
        &self,
        selection: Selection<'_>,
    ) -> Result<(Versions, IndexMap<String, Box<RawValue>>, i64)> {
        let read = self.db.unchecked_transaction()?;
        let versions = versions(&read, DOMAINS.into_iter().chain(["ledger"]))?;
        let version = data_version(&read)?;
        let docs = selection.read(&read)?;
        read.commit()?;
        Ok((versions, docs, version))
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
        let _guard = evidence::write_guard(&self.root, |stage| self.host.write_progress(stage))?;
        writable(&self.root, &self.database)?;
        evidence::recover(&self.db, &self.schema_version, &self.root, &self.host, None)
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
        check_schema_version(&read, &self.schema_version)?;
        let version = data_version(&read)?;
        let docs = projection::shared_documents(&read)?;
        let files = projection::other_files(&read, false)?;
        let currencies = verify::currencies(&self.host)?;
        let checked = verify::candidate(docs, &files, &self.host, None, &currencies)?;
        evidence::verify_export(&read, &self.root, &self.host)?;
        let review_objects = evidence::review_index(&read)?;
        read.commit()?;
        evidence::review_objects(review_objects, &self.root, None, false)?;
        self.baseline = Some(Baseline {
            incarnation,
            change: number,
            data_version: version,
            schema_version: self.schema_version.get(),
            currencies,
            checked,
        });
        Ok(())
    }

    pub fn receipts(&self, operation: &str) -> Result<Vec<Value>> {
        history::receipts(&self.db, operation)
    }

    pub fn publish(&self, output: &Path) -> Result<PathBuf> {
        self.publish_projection(output, true)
    }

    pub fn publish_projection(&self, output: &Path, include_evidence: bool) -> Result<PathBuf> {
        export::publish(
            &self.db,
            &self.schema_version,
            &self.root,
            output,
            &self.host,
            false,
            include_evidence,
        )
    }

    /// Stage dashboard inputs with the revision read in the same transaction.
    pub fn dashboard_inputs(&self, output: &Path) -> Result<String> {
        writable(&self.root, &self.database)?;
        let read = self.db.unchecked_transaction()?;
        let (_, incarnation, number) = state(&read)?;
        check_schema_version(&read, &self.schema_version)?;
        projection::dashboard_files(&read, output, &self.host)?;
        read.commit()?;
        writable(&self.root, &self.database)?;
        Ok(format!("{incarnation}-{number:020}"))
    }

    pub fn backup(&self, output: &Path) -> Result<PathBuf> {
        export::publish(
            &self.db,
            &self.schema_version,
            &self.root,
            output,
            &self.host,
            true,
            true,
        )
    }

    pub fn drain_writer(&mut self) -> Result<()> {
        self.db
            .transaction_with_behavior(TransactionBehavior::Immediate)?
            .commit()?;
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

    pub fn legacy_revisions(&self) -> Result<Vec<String>> {
        history::legacy_revisions(&self.db)
    }

    pub fn unattributed(&self) -> Result<Vec<(String, Option<String>, String)>> {
        history::unattributed(&self.db)
    }

    /// One numbered change with its items, for inspection (`format3_review.py history --change N`).
    pub fn change(&self, number: i64) -> Result<Option<Value>> {
        history::change(&self.db, number)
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
        self.write(plan, None).map(|(result, _, _)| result)
    }
}

impl<H: Compatibility> Format3<H> {
    /// The receipt's result, the revision of the change that recorded it, and whether this call made it.
    pub fn write(
        &mut self,
        plan: Plan,
        planned_data_version: Option<i64>,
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
            if schema_version(&self.db)? == self.schema_version.get()
                && let Some(receipt) = history::receipt(&self.db, op, &hash)?
            {
                if !plan.evidence.is_empty() {
                    self.recover_evidence()?;
                }
                return Ok(Ok((receipt.0, receipt.1, false)));
            }

            let mut prepared = None;
            if !plan.evidence.is_empty() {
                let guard =
                    evidence::write_guard(&self.root, |stage| self.host.write_progress(stage))?;
                writable(&self.root, &self.database)?;
                evidence_guard = Some(guard);
                evidence::recover(
                    &self.db,
                    &self.schema_version,
                    &self.root,
                    &self.host,
                    Some(op),
                )?;
                if let Some(receipt) = history::receipt(&self.db, op, &hash)? {
                    return Ok(Ok((receipt.0, receipt.1, false)));
                }
                prepared = Some(evidence::Prepared::copy(
                    &self.db,
                    &self.schema_version,
                    &self.root,
                    op,
                    &plan.evidence,
                    &self.host,
                )?);
            }

            let tx = evidence::write_transaction(&self.db, &self.schema_version)?;
            writable(&self.root, &self.database)?;
            let schema_version = self.schema_version.get();
            if self
                .baseline
                .as_ref()
                .is_some_and(|saved| saved.schema_version != schema_version)
            {
                self.baseline = None;
            }
            if let Some(receipt) = history::receipt(&tx, op, &hash)? {
                return Ok(Ok((receipt.0, receipt.1, false)));
            }
            let version = data_version(&tx)?;
            if planned_data_version.is_some_and(|planned| planned != version)
                || plan.versions.is_empty()
                || versions(&tx, plan.versions.keys())? != plan.versions
            {
                return Ok(Err(ApplyError::Stale));
            }
            tx.pragma_update(None, "defer_foreign_keys", true)?;
            let (uuid, incarnation, number) = state(&tx)?;
            // The tokens pin the validated documents to this SQLite transaction.
            // data_version also drops the cache after any other connection writes.
            let currencies = verify::currencies(&self.host)?;
            let warm = self.baseline.as_ref().filter(|saved| {
                saved.incarnation == incarnation
                    && saved.change == number
                    && saved.data_version == version
                    && saved.currencies == currencies
            });
            let originals = projection::other_files(&tx, false)?;
            let baseline = match warm {
                Some(saved) => &saved.checked,
                None => &verify::candidate(
                    projection::shared_documents(&tx)?,
                    &originals,
                    &self.host,
                    None,
                    &currencies,
                )?,
            };
            let before = baseline.documents.raw();
            let mut updates = RawDocuments::new();
            let mut files = originals.clone();
            let mut affected = BTreeSet::new();
            let mut change = history::Change::start(&tx, &plan)?;
            let mut changed_objects = false;
            let mut changed_extensions = false;
            if let Some(prepared) = &prepared {
                prepared.destinations(&tx, change.number)?;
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
                    change.item(
                        "document",
                        None,
                        Some(path),
                        old.map(Arc::as_ref),
                        Some(body),
                    )?;
                }
                updates.insert(path.clone(), Arc::new(body.clone()));
            }
            for (path, body) in &plan.text_files {
                evidence::checked_path(&self.root, path)?;
                if path.starts_with("extensions/") && !path.ends_with(".json") {
                    return Err(invalid("Expected a JSON extension definition"));
                }
                changed_extensions |= path.starts_with("extensions/");
                files.insert(path.clone(), body.as_bytes().to_vec());
            }
            let manifest = updates.get(MANIFEST).unwrap_or(&before[MANIFEST]);
            if changed_extensions
                && manifest["extensions"].get("fuel").is_some()
                && !files.contains_key(super::BUILTIN)
            {
                files.insert(
                    super::BUILTIN.into(),
                    std::fs::read(self.host.application().join(&super::BUILTIN[1..]))?,
                );
            }
            let rename = if warm.is_some()
                && updates.len() == 1
                && !changed_extensions
                && files == originals
                && let Some(after) = updates.get(MANIFEST)
            {
                verify::rename(&before[MANIFEST], after)?
            } else {
                None
            };
            let merged = || {
                let mut docs = before.clone();
                docs.extend(updates.clone());
                docs
            };
            let checked = if rename.is_none() {
                Some(verify::candidate(
                    merged(),
                    &files,
                    &self.host,
                    Some(baseline),
                    &currencies,
                )?)
            } else {
                None
            };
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
                    rows::replace_file(&tx, path, data, verify::prices_active(manifest))?;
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
            for (path, body) in &updates {
                rows::document(&tx, path, body)?;
            }
            if changed_extensions {
                rows::sync_extensions(&tx, manifest, &files, &self.host)?;
                affected.insert("extensions");
            }
            if changed_objects {
                rows::sync_objects(&tx, &mut change, before, &updates)?;
            }
            // A statement PDF can occur in many rows. Check each distinct file
            // against the live filesystem on this save, even for unchanged rows.
            let mut files_checked = HashSet::new();
            let mut paths_checked = HashSet::new();
            for (path, body) in &plan.documents {
                let paths = crate::evidence::check_evidence_with(&self.root, path, body, |file| {
                    files_checked.contains(file)
                        || (file.is_file() && files_checked.insert(file.to_owned()))
                })
                .map_err(|error| invalid(error.message(|path| format!("{path:?}"))))?;
                for path in paths {
                    if !paths_checked.contains(&path) {
                        evidence::checked_path(&self.root, &path)?;
                        paths_checked.insert(path);
                    }
                }
            }
            self.host.fault("rows")?;
            // Verify the projection agrees with the checked input even after lowering it to SQL rows.
            // accounts and extensions are shared by multiple queries in format3_projection.sql.
            let full = changed_extensions || updates.contains_key(ACCOUNTS);
            let matches = if full {
                same_documents(
                    &projection::documents(&tx)?,
                    checked.as_ref().expect("checked ledger").documents.raw(),
                )
            } else {
                let paths = updates.keys().cloned().collect::<Vec<_>>();
                let matches = same_documents(&projection::selected(&tx, Some(&paths))?, &updates);
                if cfg!(test) || std::env::var_os("EXPENSES_STORE_CHECK_ALL").is_some() {
                    let renamed;
                    let expected = match checked.as_ref() {
                        Some(checked) => checked.documents.raw(),
                        None => {
                            renamed = merged();
                            &renamed
                        }
                    };
                    if same_documents(&projection::documents(&tx)?, expected) != matches {
                        return Err(invalid(
                            "Scoped and full format 3 projection checks disagree",
                        ));
                    }
                }
                matches
            };
            if !matches {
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
            if let Some(checked) = checked {
                self.baseline = Some(Baseline {
                    incarnation,
                    change: number,
                    data_version: version,
                    schema_version,
                    currencies,
                    checked,
                });
            } else if let Some(saved) = &mut self.baseline {
                saved
                    .checked
                    .documents
                    .rename_manifest(rename.expect("checked rename"));
                saved.change = number;
            }
            self.host.fault("committed")?;
            if evidence_guard.is_some() {
                evidence::recover(&self.db, &self.schema_version, &self.root, &self.host, None)?;
            }
            Ok(Ok((plan.receipt.result, revision, true)))
        })());
        if result.is_err() && evidence_guard.is_some() {
            evidence::recover(&self.db, &self.schema_version, &self.root, &self.host, None)
                .map_err(ApplyError::Backend)?;
        }
        result
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rusqlite::Connection;
    use sha2::{Digest, Sha256};

    #[test]
    fn schema_text_is_pinned_to_the_version() {
        // SQLite stores CREATE text verbatim. Change it only with a schema version bump and migration.
        let expected = match SCHEMA_VERSION {
            3 => "5401046dbcdf002e00868e654492be7d7f2ac25f005f469400969cf5309b724d", // pragma: allowlist secret (schema checksum)
            _ => panic!("Pin the new format 3 schema hash after adding its migration"),
        };
        assert_eq!(format!("{:x}", Sha256::digest(CREATE_SCHEMA)), expected);
    }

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
