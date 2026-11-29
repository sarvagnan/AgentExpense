//! Disposable SQLite shadow of a format 2 ledger. Financial writers still use format 2.

pub mod format3;
mod projection;
pub use projection::{Details, ReviewEntry, RulePreview};

use std::collections::{BTreeMap, BTreeSet};
use std::fs::{self, DirBuilder, OpenOptions};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::time::Duration;

use agentexpense_core::documents::Day;
use agentexpense_core::ledger::{ACCOUNTS, FORECAST, MANIFEST, SETTINGS, STATEMENTS, TRASH};
use agentexpense_core::money::Decimal;
use agentexpense_core::{Decode, canonical_text, parse_json};
use rusqlite::{Connection, OpenFlags, OptionalExtension, TransactionBehavior, params};
use serde_json::Value;

const SCHEMA: i64 = 1;
const CORE: &str = env!("CARGO_PKG_VERSION");
const DOMAINS: [&str; 8] = [
    "accounts",
    "extensions",
    "entries",
    "rules",
    "statements",
    "audit",
    "prices",
    "evidence",
];
const PRICE_BOOK: &str = "data/prices/mutual-funds.prices";
const PRICE_OPTIONS: &str = "data/prices/fund-sources.json";
const FUEL_LOG: &str = "data/fuel-log.json";
const BUILTIN: &str = "@extensions/fuel.json";
const CURRENCIES: &str = "@schema/currencies.json";

type Result<T> = std::result::Result<T, Box<dyn std::error::Error + Send + Sync>>;
type Files = BTreeMap<String, String>;

pub fn database(root: &Path) -> PathBuf {
    root.join("drafts/format2-shadow-v1.sqlite3")
}

fn domain(path: &str) -> &'static str {
    match path {
        FORECAST => "rules",
        STATEMENTS => "statements",
        _ if path.starts_with(format3::RECONCILIATIONS) => "statements",
        PRICE_BOOK | PRICE_OPTIONS => "prices",
        FUEL_LOG | TRASH => "entries",
        _ if path.starts_with("data/expenses/") => "entries",
        _ if path.starts_with("data/additions/") => "audit",
        _ if path.starts_with("extensions/") || path == BUILTIN => "extensions",
        _ if path.starts_with("Bills/") || path.starts_with("data/trash-files/") => "evidence",
        _ => "accounts",
    }
}

fn source(root: &Path, application: &Path, path: &str) -> PathBuf {
    path.strip_prefix('@')
        .map_or_else(|| root.join(path), |local| application.join(local))
}

fn add_file(files: &mut Files, base: &Path, path: &str) -> Result<()> {
    match fs::metadata(base.join(path.trim_start_matches('@'))) {
        Ok(m) if m.is_file() => {
            files.insert(
                path.into(),
                format!(
                    "{}/{}/{}/{}/{}/{}/{}",
                    m.dev(),
                    m.ino(),
                    m.size(),
                    m.mtime(),
                    m.mtime_nsec(),
                    m.ctime(),
                    m.ctime_nsec()
                ),
            );
        }
        Ok(_) => return Err("Expected a format 2 source file".into()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
        Err(e) => return Err(e.into()),
    }
    Ok(())
}

fn walk(files: &mut Files, root: &Path, folder: &str, suffix: Option<&str>) -> Result<()> {
    let items = match fs::read_dir(root.join(folder)) {
        Ok(items) => items,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(e) => return Err(e.into()),
    };
    for item in items {
        let item = item?;
        let path = format!(
            "{folder}/{}",
            item.file_name()
                .into_string()
                .map_err(|_| "Non-UTF-8 source path")?
        );
        if let Some(suffix) = suffix {
            if path.ends_with(suffix) {
                add_file(files, root, &path)?;
            }
        } else if item.file_type()?.is_dir() {
            walk(files, root, &path, None)?;
        } else if item.file_type()?.is_file() {
            add_file(files, root, &path)?;
        }
    }
    Ok(())
}

fn signatures(root: &Path, application: &Path, evidence: bool) -> Result<Files> {
    let mut files = Files::new();
    for path in [
        MANIFEST,
        ACCOUNTS,
        FORECAST,
        STATEMENTS,
        SETTINGS,
        TRASH,
        PRICE_BOOK,
        PRICE_OPTIONS,
        FUEL_LOG,
    ] {
        add_file(&mut files, root, path)?;
    }
    for path in [BUILTIN, CURRENCIES] {
        add_file(&mut files, application, path)?;
    }
    walk(&mut files, root, "data/expenses", Some(".json"))?;
    walk(&mut files, root, "data/additions", Some(".jsonl"))?;
    walk(&mut files, root, "extensions", Some(".json"))?;
    if evidence {
        walk(&mut files, root, "Bills", None)?;
        walk(&mut files, root, "data/trash-files", None)?;
    }
    Ok(files)
}

fn connection(path: &Path, flags: OpenFlags) -> Result<Connection> {
    let c = Connection::open_with_flags(path, flags)?;
    c.busy_timeout(Duration::from_secs(2))?;
    c.execute_batch("PRAGMA foreign_keys=ON; PRAGMA synchronous=FULL;")?;
    Ok(c)
}

fn stored(c: &Connection, evidence: bool) -> Result<Files> {
    let mut query = c.prepare(
        "SELECT path, signature FROM source_files
        WHERE ?1 OR (path NOT GLOB 'Bills/*' AND path NOT GLOB 'data/trash-files/*')",
    )?;
    Ok(query
        .query_map([evidence], |r| Ok((r.get(0)?, r.get(1)?)))?
        .collect::<rusqlite::Result<_>>()?)
}

fn ready(c: &Connection) -> rusqlite::Result<bool> {
    c.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE name='ledger')",
        [],
        |r| r.get(0),
    )
}

fn changes<'a>(files: &'a Files, old: &'a Files) -> BTreeSet<&'a str> {
    files
        .keys()
        .chain(old.keys())
        .filter(|&path| files.get(path) != old.get(path))
        .map(String::as_str)
        .collect()
}

fn typed(path: &str) -> bool {
    matches!(
        path,
        MANIFEST | ACCOUNTS | FORECAST | STATEMENTS | SETTINGS | TRASH | CURRENCIES
    ) || path.starts_with("data/expenses/")
        || domain(path) == "extensions"
}

fn check_version(c: &Connection) -> Result<()> {
    let version: Option<(i64, String)> = c
        .query_row("SELECT schema_version, core_version FROM ledger", [], |r| {
            Ok((r.get(0)?, r.get(1)?))
        })
        .optional()?;
    if version.is_some_and(|version| version != (SCHEMA, CORE.into())) {
        return Err("Unsupported format 2 shadow version".into());
    }
    Ok(())
}

/// Caller holds the source ledger lock (or owns a sealed review/export copy).
pub fn refresh(root: &Path, application: &Path, inventory: bool) -> Result<()> {
    DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(root.join("drafts"))?;
    let path = database(root);
    OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .open(&path)?;
    let mut c = connection(
        &path,
        OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_CREATE,
    )?;
    let mode: String = c.pragma_update_and_check(None, "journal_mode", "WAL", |r| r.get(0))?;
    if mode != "wal" {
        return Err("SQLite shadow requires WAL mode".into());
    }
    let tx = c.transaction_with_behavior(TransactionBehavior::Immediate)?;
    if !ready(&tx)? {
        tx.execute_batch(include_str!("schema.sql"))?;
    }
    check_version(&tx)?;
    let mut old = stored(&tx, false)?;
    let mut files = signatures(root, application, false)?;
    let validate = changes(&files, &old).iter().any(|path| typed(path));
    let evidence = inventory || validate;
    if evidence {
        old = stored(&tx, true)?;
        walk(&mut files, root, "Bills", None)?;
        walk(&mut files, root, "data/trash-files", None)?;
    }
    let changed = changes(&files, &old);
    if changed.is_empty() {
        return Ok(());
    }
    let mut domains: BTreeSet<_> = changed.iter().map(|path| domain(path)).collect();
    let snapshot = validate
        .then(|| super::load_with_documents(root, application))
        .transpose()?;
    if let Some((snapshot, _)) = &snapshot {
        let uuid = &snapshot.ledger().manifest.id;
        tx.execute("INSERT INTO ledger VALUES (1, ?1, lower(hex(randomblob(16))), ?2, ?3, 0)
            ON CONFLICT(singleton) DO UPDATE SET uuid=excluded.uuid, incarnation=excluded.incarnation
            WHERE uuid != excluded.uuid", params![uuid, SCHEMA, CORE])?;
    }
    if changed.contains(MANIFEST) {
        let before: Option<String> = tx
            .query_row(
                "SELECT body -> '$.extensions' FROM ledger_settings WHERE path=?1",
                [MANIFEST],
                |r| r.get(0),
            )
            .optional()?
            .flatten();
        let after = fs::read_to_string(root.join(MANIFEST))?;
        let extensions: Option<String> =
            tx.query_row("SELECT ?1 -> '$.extensions'", [&after], |r| r.get(0))?;
        if before != extensions {
            domains.insert("extensions");
        }
    }
    // Delete all changed rows first, so moving an ID between year files is atomic.
    for path in &changed {
        tx.execute("DELETE FROM source_files WHERE path=?1", [path])?;
    }
    for path in &changed {
        let Some(signature) = files.get(*path) else {
            continue;
        };
        tx.execute(
            "INSERT INTO source_files VALUES (?1, ?2)",
            params![path, signature],
        )?;
        if let Some(value) = snapshot.as_ref().and_then(|(_, docs)| docs.get(*path)) {
            insert_document(&tx, path, &value.to_string())?;
        } else {
            insert_other(&tx, path, &source(root, application, path))?;
        }
    }
    if let Some((snapshot, _)) = snapshot {
        projection::refresh(&tx, &snapshot, &domains)?;
    }
    if signatures(root, application, evidence)? != files {
        return Err("Format 2 files changed during SQLite refresh".into());
    }
    tx.execute("UPDATE ledger SET change_number=change_number+1", [])?;
    for d in DOMAINS {
        tx.execute(
            "INSERT INTO domain_changes SELECT ?1, change_number FROM ledger WHERE true
            ON CONFLICT(domain) DO UPDATE SET change_number=excluded.change_number WHERE ?2",
            params![d, domains.contains(d)],
        )?;
    }
    tx.commit()?;
    Ok(())
}

fn insert_document(c: &Connection, path: &str, data: &str) -> Result<()> {
    let sql = match path {
        ACCOUNTS => "
            INSERT INTO commodity_directives SELECT ?1, key, value FROM json_each(?2, '$.commodities');
            INSERT INTO accounts(path,position,name,body)
                SELECT ?1, row_number() OVER (ORDER BY id)-1, key, value FROM json_each(?2,'$.accounts');
            INSERT INTO account_aliases SELECT name,j.key,j.value FROM accounts,json_each(body,'$.aliases') j;",
        FORECAST => "
            INSERT INTO rules(path,position,id,body)
                SELECT ?1, key, value ->> '$.id', json_set(value,'$.postings',null,'$.bill',null,'$.notes',null,'$.evidence',null,
                    '$.references.\"order-id\"',null,'$.origin.\"entry-ids\"',null,'$.removal.\"entry-ids\"',null) FROM json_each(?2);
            INSERT INTO rule_postings(rule_id,position,body)
                SELECT r.value ->> '$.id', p.key, p.value FROM json_each(?2) r,json_each(r.value,'$.postings') p;
            INSERT INTO rule_bills
                SELECT value ->> '$.id', value -> '$.bill' FROM json_each(?2) WHERE value ->> '$.bill' IS NOT NULL;
            INSERT INTO rule_lists SELECT r.value ->> '$.id', f.path, j.key, j.value
                FROM json_each(?2) r, list_fields f, json_each(r.value,f.path) j WHERE f.owner='rule';",
        STATEMENTS => "
            INSERT INTO statements(path,position,id,body) SELECT ?1,key,value ->> '$.id',
                CASE WHEN value ->> '$.kind' = 'bank' THEN json_set(value,'$.members',null) ELSE value END
                FROM json_each(?2);
            INSERT INTO statement_memberships(statement_id,position,body) SELECT s.value ->> '$.id',m.key,json_set(m.value,'$.\"review-candidates\"',null)
                FROM json_each(?2) s,json_each(s.value,'$.members') m;
            INSERT INTO statement_review_candidates SELECT s.value ->> '$.id',m.key,j.key,j.value
                FROM json_each(?2) s,json_each(s.value,'$.members') m,json_each(m.value,'$.\"review-candidates\"') j;",
        TRASH => "INSERT INTO trash(path,position,id,body) SELECT ?1,key,value ->> '$.id',value FROM json_each(?2);",
        SETTINGS => "
            INSERT INTO never_automatic SELECT ?1,key,value FROM json_each(?2,'$.\"never-automatic\"');",
        _ => "
            INSERT INTO entries(path,position,id,body) SELECT ?1,key,value ->> '$.id',
                json_set(value,'$.postings',null,'$.extensions',null,'$.notes',null,'$.evidence',null,
                    '$.\"possible-duplicate-of\"',null,'$.references.\"order-id\"',null) FROM json_each(?2);
            INSERT INTO entry_postings(entry_id,position,body)
                SELECT e.value ->> '$.id',p.key,p.value FROM json_each(?2) e,json_each(e.value,'$.postings') p;
            INSERT INTO entry_extensions SELECT e.value ->> '$.id',
                row_number() OVER (PARTITION BY e.key ORDER BY x.id)-1,x.key,
                CASE x.type WHEN 'null' THEN 'null' ELSE e.value -> x.fullkey END
                FROM json_each(?2) e,json_each(e.value,'$.extensions') x;
            INSERT INTO entry_lists SELECT e.value ->> '$.id', f.path, j.key, j.value
                FROM json_each(?2) e, list_fields f, json_each(e.value,f.path) j WHERE f.owner='entry';
            INSERT INTO duplicate_links SELECT e.value ->> '$.id',j.key,j.value ->> '$.id',j.value ->> '$.reason'
                FROM json_each(?2) e,json_each(e.value,'$.\"possible-duplicate-of\"') j;",
    };
    if path == ACCOUNTS {
        let accounts = parse_json(data, true)?;
        for directive in accounts["commodities"]
            .as_array()
            .ok_or("Expected commodity directives")?
        {
            let symbol = directive
                .as_str()
                .and_then(agentexpense_core::ledger::commodity_symbol)
                .ok_or("Expected validated commodity directive")?;
            c.execute(
                "INSERT OR IGNORE INTO commodities VALUES (?1,?2)",
                params![path, symbol],
            )?;
        }
    }
    for statement in sql.split_terminator(';') {
        let mut query = c.prepare(statement)?;
        // Every statement can use the same numbered bindings.
        if query.parameter_count() > 0 {
            query.raw_bind_parameter(1, path)?;
        }
        if query.parameter_count() == 2 {
            query.raw_bind_parameter(2, data)?;
        }
        query.raw_execute()?;
    }
    Ok(())
}

fn insert_other(c: &Connection, path: &str, file: &Path) -> Result<()> {
    match domain(path) {
        "evidence" => {
            c.execute(
                "INSERT INTO evidence_files VALUES (?1,?2)",
                params![path, fs::metadata(file)?.len()],
            )?;
        }
        "audit" => {
            let mut insert = c.prepare("INSERT INTO audit_events VALUES (?1,?2,?3,?4)")?;
            let input = fs::read(file)?;
            for (position, line) in input.split_inclusive(|b| *b == b'\n').enumerate() {
                let text = std::str::from_utf8(line)?.trim();
                let id = (!text.is_empty())
                    .then(|| parse_json(text, true))
                    .transpose()?
                    .and_then(|row| row["id"].as_str().map(str::to_owned));
                insert.execute(params![path, position, line, id])?;
            }
        }
        "prices" if path == PRICE_BOOK => {
            c.execute("INSERT INTO price_book VALUES (?1)", [path])?;
            let mut insert = c.prepare("INSERT INTO price_lines VALUES (?1,?2,?3,?4,?5,?6,?7)")?;
            let input = fs::read(file)?;
            for (position, line) in input.split_inclusive(|b| *b == b'\n').enumerate() {
                let text = std::str::from_utf8(line)?.trim();
                let key = price_key(text)?;
                let (day, instrument, quote, amount) = key.map_or(
                    (None, None, None, None),
                    |(day, [instrument, quote, amount])| {
                        (Some(day), Some(instrument), Some(quote), Some(amount))
                    },
                );
                insert.execute(params![
                    path, position, line, day, instrument, quote, amount
                ])?;
            }
        }
        _ if path != CURRENCIES => {
            let body = fs::read_to_string(file)?;
            let value = parse_json(&body, true)?;
            let table = match path {
                MANIFEST => "ledger_settings",
                FUEL_LOG if value["entries"].as_array().is_some() => "auxiliary",
                FUEL_LOG => return Err("Expected fuel log entries".into()),
                PRICE_OPTIONS if value.as_object().is_some() => "price_source_options",
                PRICE_OPTIONS => return Err("Expected price source options".into()),
                _ => "extensions",
            };
            c.execute(
                &format!("INSERT INTO {table} VALUES (?1,?2)"),
                params![path, body],
            )?;
        }
        _ => (),
    }
    Ok(())
}

fn price_key(text: &str) -> Result<Option<(String, [&str; 3])>> {
    if text.is_empty() || text.starts_with([';', '#', '*']) {
        return Ok(None);
    }
    let mut fields = Vec::new();
    let mut rest = text;
    while !rest.is_empty() {
        let end = if let Some(quoted) = rest.strip_prefix('"') {
            quoted.find('"').ok_or("Unclosed price symbol")? + 2
        } else {
            rest.find(char::is_whitespace).unwrap_or(rest.len())
        };
        fields.push(&rest[..end]);
        rest = rest[end..].trim_start();
    }
    let ["P", day, instrument, first, second] = fields[..] else {
        return Err("Unsupported price line".into());
    };
    let (amount, quote) = if Decimal::parse(first).is_some() {
        (first, second)
    } else {
        (second, first)
    };
    if Decimal::parse(amount).is_none() {
        return Err("Expected exact decimal price".into());
    }
    let delimiter = |c| matches!(c, '-' | '/' | '.');
    let (year, rest) = day.split_once(delimiter).ok_or("Expected price date")?;
    let separator = day.as_bytes()[year.len()] as char;
    let (month, day) = rest.split_once(separator).ok_or("Expected price date")?;
    let day = format!(
        "{:04}-{:02}-{:02}",
        year.parse::<u16>()?,
        month.parse::<u8>()?,
        day.parse::<u8>()?
    );
    Day::decode(Value::String(day.clone()))?;
    Ok(Some((
        day,
        [
            instrument.trim_matches('"'),
            quote.trim_matches('"'),
            amount,
        ],
    )))
}

pub struct Read(Connection, (u64, u64));

fn database_id(path: &Path) -> std::io::Result<(u64, u64)> {
    fs::metadata(path).map(|m| (m.dev(), m.ino()))
}

impl Read {
    /// Check format 2 file identities against the same database snapshot used for the query.
    /// Evidence file bytes are never queried by these three projections.
    pub fn current(
        root: &Path,
        application: &Path,
        sealed: bool,
        projections_only: bool,
    ) -> Result<Option<Self>> {
        let file = database(root);
        let identity = match database_id(&file) {
            Ok(identity) => identity,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(error) => return Err(error.into()),
        };
        // The server has closed and checkpointed a sealed grant before handoff.
        // The read-only MCP process must never create WAL sidecars.
        let uri;
        let path = if sealed {
            use std::fmt::Write;
            uri = file.as_os_str().as_encoded_bytes().iter().fold(
                String::from("file:"),
                |mut uri, byte| {
                    write!(uri, "%{byte:02X}").expect("formatting into a String");
                    uri
                },
            ) + "?immutable=1";
            Path::new(&uri)
        } else {
            &file
        };
        let c = connection(
            path,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI,
        )?;
        c.execute_batch("BEGIN")?;
        // A different process may be creating the database. Let the caller wait on the source lock.
        if !ready(&c)? {
            return Ok(None);
        }
        check_version(&c)?;
        let database_files = stored(&c, false)?;
        let source_files = signatures(root, application, false)?;
        let current = if projections_only && !sealed {
            // Today's live indexed projections do not read prices. Exports and
            // sealed readers still require an exact signature for every domain.
            changes(&source_files, &database_files)
                .iter()
                .all(|path| domain(path) == "prices")
        } else {
            database_files == source_files
        };
        Ok((database_id(&file).ok() == Some(identity) && current).then_some(Self(c, identity)))
    }

    pub fn version(&self, domains: &[String]) -> Result<(String, Vec<i64>)> {
        let identity: String = self.0.query_row(
            "SELECT uuid || ':' || incarnation || ':' || schema_version
            || ':' || core_version FROM ledger",
            [],
            |r| r.get(0),
        )?;
        let mut stmt = self
            .0
            .prepare("SELECT change_number FROM domain_changes WHERE domain=?1")?;
        let changes = domains
            .iter()
            .map(|d| stmt.query_row([d], |r| r.get(0)))
            .collect::<rusqlite::Result<_>>()?;
        let (device, inode) = self.1;
        Ok((format!("{identity}:{device}:{inode}"), changes))
    }

    pub fn check(&self) -> Result<()> {
        let integrity: String = self.0.query_row("PRAGMA quick_check", [], |r| r.get(0))?;
        let mut foreign_keys = self.0.prepare("PRAGMA foreign_key_check")?;
        if integrity != "ok" || foreign_keys.exists([])? {
            return Err("SQLite shadow failed integrity checks".into());
        }
        Ok(())
    }

    pub fn counts(&self) -> Result<BTreeMap<&'static str, i64>> {
        [
            "accounts",
            "entries",
            "rules",
            "statements",
            "trash",
            "price_lines",
            "evidence_files",
        ]
        .into_iter()
        .map(|table| {
            let count = self
                .0
                .query_row(&format!("SELECT COUNT(*) FROM {table}"), [], |r| r.get(0))?;
            Ok((table, count))
        })
        .collect()
    }

    pub fn export(&self) -> Result<BTreeMap<String, Vec<u8>>> {
        let mut output = BTreeMap::new();
        for path in stored(&self.0, false)?
            .into_keys()
            .filter(|p| !p.starts_with('@'))
        {
            let bytes = match path.as_str() {
                PRICE_BOOK => self.lines("price_lines", &path)?,
                p if domain(p) == "audit" => self.lines("audit_events", &path)?,
                MANIFEST | FUEL_LOG | PRICE_OPTIONS => {
                    let table = match path.as_str() {
                        MANIFEST => "ledger_settings",
                        FUEL_LOG => "auxiliary",
                        _ => "price_source_options",
                    };
                    let body = self.0.query_row(
                        &format!("SELECT body FROM {table} WHERE path=?1"),
                        [&path],
                        |r| r.get::<_, String>(0),
                    )?;
                    if path == MANIFEST {
                        canonical_text(&body, false)?.into_bytes()
                    } else {
                        body.into_bytes()
                    }
                }
                p if domain(p) == "extensions" => self
                    .0
                    .query_row("SELECT body FROM extensions WHERE path=?1", [&path], |r| {
                        r.get::<_, String>(0)
                    })?
                    .into_bytes(),
                _ => canonical_text(&self.document(&path)?, true)?.into_bytes(),
            };
            output.insert(path, bytes);
        }
        Ok(output)
    }

    fn document(&self, path: &str) -> Result<String> {
        let sql = match path {
            SETTINGS => "SELECT json_object('never-automatic',
                json((SELECT json_group_array(prefix ORDER BY position) FROM never_automatic WHERE path=?1)))",
            ACCOUNTS => "SELECT json_object(
                'commodities', json((SELECT json_group_array(directive ORDER BY position) FROM commodity_directives WHERE path=?1)),
                'accounts', json((SELECT json_group_object(name,json(document) ORDER BY position) FROM account_documents WHERE path=?1)))",
            _ => {
                let (table, column) = match path {
                    TRASH => ("trash", "body"),
                    FORECAST => ("rule_documents", "document"),
                    STATEMENTS => ("statement_documents", "document"),
                    _ => ("entry_documents", "document"),
                };
                return Ok(self.0.query_row(&format!(
                    "SELECT json_group_array(json({column}) ORDER BY position) FROM {table} WHERE path=?1"),
                    [path], |r| r.get(0))?);
            }
        };
        Ok(self.0.query_row(sql, [path], |r| r.get(0))?)
    }

    fn lines(&self, table: &str, path: &str) -> Result<Vec<u8>> {
        let mut stmt = self.0.prepare(&format!(
            "SELECT raw FROM {table} WHERE path=?1 ORDER BY position"
        ))?;
        let mut output = Vec::new();
        let mut rows = stmt.query([path])?;
        while let Some(row) = rows.next()? {
            output.extend_from_slice(row.get_ref(0)?.as_blob()?);
        }
        Ok(output)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn prices_keep_exact_amount_and_normalize_the_lookup_date() {
        let key = price_key(r#"P 2026/9/2 "Fictional Fund" INR 10.0000"#).unwrap();
        assert_eq!(
            key,
            Some(("2026-09-02".into(), ["Fictional Fund", "INR", "10.0000"]))
        );
        assert!(price_key("P 2026/2/30 FUND 1.0 INR").is_err());
        assert_eq!(price_key("* Fictional prices").unwrap(), None);
    }
}
