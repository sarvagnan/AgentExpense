use std::collections::{BTreeMap, BTreeSet};

use agentexpense_core::ledger::{
    ACCOUNTS, FORECAST, MANIFEST, SETTINGS, STATEMENTS, TRASH, commodity_symbol,
};
use rusqlite::{Connection, params};
use serde_json::{Map, Value};

use super::super::{BUILTIN, FUEL_LOG, PRICE_BOOK, PRICE_OPTIONS, price_key};
use super::evidence::cite;
use super::{Compatibility, Result, invalid};

pub(super) fn items(value: &Value) -> &[Value] {
    value.as_array().map_or(&[], Vec::as_slice)
}

pub(super) fn text(value: &Value) -> Result<&str> {
    value.as_str().ok_or_else(|| invalid("Expected text"))
}

fn object(value: &Value) -> Result<&Map<String, Value>> {
    value.as_object().ok_or_else(|| invalid("Expected object"))
}

fn ordered_list(db: &Connection, table: &str, values: &[Value]) -> Result<()> {
    db.execute(&format!("DELETE FROM {table}"), [])?;
    let mut insert = db.prepare(&format!("INSERT INTO {table} VALUES (?,?)"))?;
    for (position, value) in values.iter().enumerate() {
        insert.execute(params![position, text(value)?])?;
    }
    Ok(())
}

fn accounts(db: &Connection, value: &Value) -> Result<()> {
    db.execute("DELETE FROM commodity_directives", [])?;
    db.execute("DELETE FROM commodities", [])?;
    for (position, directive) in items(&value["commodities"]).iter().enumerate() {
        let directive = text(directive)?;
        let symbol =
            commodity_symbol(directive).ok_or_else(|| invalid("Invalid commodity directive"))?;
        db.execute("INSERT OR IGNORE INTO commodities VALUES (?)", [symbol])?;
        db.execute(
            "INSERT INTO commodity_directives VALUES (?,?,?)",
            params![position, directive, symbol],
        )?;
    }
    let accounts = object(&value["accounts"])?;
    let old = db
        .prepare("SELECT id,name,body,position FROM accounts")?
        .query_map([], |row| {
            Ok((
                row.get::<_, i64>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, usize>(3)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut next: i64 = old.iter().map(|row| row.0).max().unwrap_or(0);
    for (id, name, _, position) in &old {
        match accounts.keys().position(|key| key == name) {
            None => {
                db.execute("DELETE FROM account_aliases WHERE account_id=?", [id])?;
                db.execute("DELETE FROM accounts WHERE id=?", [id])?;
            }
            Some(index) if index != *position => {
                db.execute("UPDATE accounts SET position=-1-position WHERE id=?", [id])?;
            }
            _ => (),
        }
    }
    for (position, (name, value)) in accounts.iter().enumerate() {
        let mut body = value.clone();
        if body.get("aliases").is_some() {
            body["aliases"] = Value::Null;
        }
        let current = old.iter().find(|row| row.1 == *name);
        let id = if let Some(row) = current {
            row.0
        } else {
            next += 1;
            next
        };
        db.execute(
            "INSERT INTO accounts(id,position,name,body) VALUES (?,?,?,?)
             ON CONFLICT(id) DO UPDATE SET position=excluded.position,body=excluded.body
             WHERE accounts.position != excluded.position OR accounts.body != excluded.body",
            params![id, position, name, body.to_string()],
        )?;
        let aliases = items(&value["aliases"])
            .iter()
            .map(text)
            .collect::<Result<Vec<_>>>()?;
        let existing = db
            .prepare_cached(
                "SELECT alias FROM account_aliases WHERE account_id=? ORDER BY position",
            )?
            .query_map([id], |row| row.get::<_, String>(0))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        if existing != aliases {
            db.execute("DELETE FROM account_aliases WHERE account_id=?", [id])?;
            for (index, alias) in aliases.iter().enumerate() {
                db.execute(
                    "INSERT INTO account_aliases VALUES (?,?,?)",
                    params![id, index, alias],
                )?;
            }
        }
    }
    Ok(())
}

fn extensions(
    db: &Connection,
    manifest: &Value,
    files: &BTreeMap<String, Vec<u8>>,
    host: &impl Compatibility,
) -> Result<()> {
    let listed = object(&manifest["extensions"])?;
    let old = db
        .prepare("SELECT name FROM extensions")?
        .query_map([], |row| row.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for name in &old {
        db.execute("DELETE FROM extension_fields WHERE extension=?", [name])?;
        if !listed.contains_key(name) {
            db.execute("DELETE FROM extensions WHERE name=?", [name])?;
        }
    }
    db.execute("UPDATE extensions SET position=-1-position", [])?;
    for (position, (name, options)) in listed.iter().enumerate() {
        let path = if name == "fuel" {
            BUILTIN.into()
        } else {
            format!("extensions/{name}.json")
        };
        let raw = files
            .get(&path)
            .ok_or_else(|| invalid(format!("Missing definition {path}")))?;
        db.execute(
            "INSERT INTO extensions VALUES (?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET
             position=excluded.position,ask=excluded.ask,definition_sha256=excluded.definition_sha256",
            params![name,position,options["ask"].as_bool().unwrap_or(false),path,host.sha256(raw)?],
        )?;
        let definition: Value = serde_json::from_slice(raw)?;
        for (index, (key, body)) in object(&definition["fields"])?.iter().enumerate() {
            db.execute(
                "INSERT INTO extension_fields VALUES (?,?,?,?)",
                params![name, index, key, body.to_string()],
            )?;
        }
    }
    Ok(())
}

pub(super) fn replace_file(
    db: &Connection,
    path: &str,
    data: &[u8],
    prices_active: bool,
) -> Result<()> {
    let table = match path {
        PRICE_OPTIONS => "price_source_options",
        FUEL_LOG => "auxiliary",
        _ if super::is_reconciliation(path) => {
            db.execute("INSERT INTO auxiliary VALUES (?,?)", params![path, data])?;
            return Ok(());
        }
        _ if path.starts_with("extensions/") => "extension_documents",
        PRICE_BOOK => {
            db.execute("INSERT OR IGNORE INTO price_book VALUES (?)", [path])?;
            db.execute("DELETE FROM price_lines WHERE path=?", [path])?;
            let mut insert = db.prepare_cached("INSERT INTO price_lines VALUES (?,?,?,?,?,?,?)")?;
            for (index, raw) in data.split_inclusive(|&byte| byte == b'\n').enumerate() {
                let parsed = std::str::from_utf8(raw)
                    .map_err(Into::into)
                    .and_then(|line| price_key(line.trim()));
                match parsed {
                    Ok(Some((day, [instrument, quote, amount]))) => {
                        insert
                            .execute(params![path, index, raw, day, instrument, quote, amount])?;
                    }
                    Ok(None) => {
                        insert.execute(params![
                            path,
                            index,
                            raw,
                            None::<String>,
                            None::<String>,
                            None::<String>,
                            None::<String>
                        ])?;
                    }
                    Err(_) if !prices_active => {
                        insert.execute(params![
                            path,
                            index,
                            raw,
                            None::<String>,
                            None::<String>,
                            None::<String>,
                            None::<String>
                        ])?;
                    }
                    Err(error) => return Err(error),
                }
            }
            return Ok(());
        }
        _ => return Err(invalid(format!("Unsupported file: {path}"))),
    };
    db.execute(
        &format!(
            "INSERT INTO {table} VALUES (?,?) ON CONFLICT(path) DO UPDATE SET raw=excluded.raw"
        ),
        params![path, data],
    )?;
    Ok(())
}

pub(super) fn document(db: &Connection, path: &str, value: &Value) -> Result<()> {
    if path == MANIFEST {
        let mut body = value.clone();
        body["extensions"] = Value::Null;
        db.execute(
            "UPDATE ledger_settings SET body=? WHERE singleton=1",
            [body.to_string()],
        )?;
        return Ok(());
    }
    db.execute("INSERT OR IGNORE INTO documents VALUES (?)", [path])?;
    match path {
        ACCOUNTS => accounts(db, value),
        SETTINGS => ordered_list(db, "never_automatic", items(&value["never-automatic"])),
        _ => Ok(()), // Row families are applied together so an ID can move between documents.
    }
}

pub(super) fn sync_extensions(
    db: &Connection,
    manifest: &Value,
    files: &BTreeMap<String, Vec<u8>>,
    host: &impl Compatibility,
) -> Result<()> {
    extensions(db, manifest, files, host)
}

use super::history::Change;

struct Object<'a> {
    kind: &'static str,
    path: &'a str,
    pos: usize,
    day_pos: usize,
    body: &'a Value,
}

fn objects<'a>(
    docs: impl IntoIterator<Item = (&'a String, &'a Value)>,
) -> Result<BTreeMap<&'a str, Object<'a>>> {
    let mut result = BTreeMap::new();
    for (path, document) in docs {
        let kind = match path.as_str() {
            FORECAST => "rule",
            STATEMENTS => "statement",
            TRASH => "trash",
            _ if path.starts_with("data/expenses/") => "entry",
            _ => continue,
        };
        let mut day = Value::Null;
        let mut day_pos = 0;
        for (pos, body) in items(document).iter().enumerate() {
            if body["date"] != day {
                day = body["date"].clone();
                day_pos = 0;
            }
            let id = text(if kind == "trash" {
                &body["entry"]["id"]
            } else {
                &body["id"]
            })?;
            if result
                .insert(
                    id,
                    Object {
                        kind,
                        path,
                        pos,
                        day_pos,
                        body,
                    },
                )
                .is_some()
            {
                return Err(invalid("Duplicate ledger object ID"));
            }
            day_pos += 1;
        }
    }
    Ok(result)
}

fn clear(db: &Connection, id: &str, object: &Object) -> Result<()> {
    let kind = object.kind;
    let (key, id, tables): (&str, &str, &[&str]) = match kind {
        "entry" => (
            "entry_id",
            id,
            &[
                "evidence_citations",
                "entry_notes",
                "entry_order_ids",
                "entry_postings",
                "entry_extensions",
                "duplicate_links",
            ],
        ),
        "rule" => {
            db.execute("DELETE FROM evidence_citations WHERE bill_id=?", [id])?;
            (
                "rule_id",
                id,
                &[
                    "evidence_citations",
                    "rule_notes",
                    "rule_order_ids",
                    "rule_postings",
                    "rule_origin_entries",
                    "rule_removal_entries",
                    "rule_bills",
                ],
            )
        }
        "statement" => (
            "statement_id",
            id,
            &[
                "evidence_citations",
                "card_statement_rows",
                "statement_review_candidates",
                "balance_statement_rows",
            ],
        ),
        _ => (
            "trash_id",
            text(&object.body["id"])?,
            &["evidence_citations"],
        ),
    };
    for table in tables {
        db.execute(&format!("DELETE FROM {table} WHERE {key}=?"), [id])?;
    }
    let sql = match kind {
        "entry" => "DELETE FROM entries WHERE id=?",
        "rule" => "DELETE FROM rules WHERE id=?",
        "statement" => "DELETE FROM statements WHERE id=?",
        _ => "DELETE FROM trash WHERE operation_id=?",
    };
    db.execute(sql, [id])?;
    Ok(())
}

fn lists(db: &Connection, kind: &str, id: &str, row: &Value, body: &mut Value) -> Result<()> {
    for (table, path, column) in [
        ("notes", "/notes", "note"),
        ("order_ids", "/references/order-id", "value"),
        ("origin_entries", "/origin/entry-ids", "entry_id"),
        ("removal_entries", "/removal/entry-ids", "entry_id"),
    ] {
        if let Some(value) = body.pointer_mut(path) {
            *value = Value::Null;
            let sql =
                format!("INSERT INTO {kind}_{table}({kind}_id,position,{column}) VALUES (?,?,?)");
            for (i, item) in items(row.pointer(path).unwrap_or(&Value::Null))
                .iter()
                .enumerate()
            {
                db.execute(&sql, params![id, i, text(item)?])?;
            }
        }
    }
    body["postings"] = Value::Null;
    body["evidence"] = Value::Null;
    let sql = format!(
        "INSERT INTO {kind}_postings({kind}_id,position,account_id,body) VALUES (?,?,(SELECT id FROM accounts WHERE name=?),?)"
    );
    for (i, posting) in items(&row["postings"]).iter().enumerate() {
        let mut body = posting.clone();
        body["account"] = Value::Null;
        db.execute(
            &sql,
            params![id, i, text(&posting["account"])?, body.to_string()],
        )?;
    }
    citations(db, kind, id, &row["evidence"])
}

fn citations(db: &Connection, kind: &str, id: &str, values: &Value) -> Result<()> {
    for (i, label) in items(values).iter().enumerate() {
        let path = text(label)?;
        cite(db, kind, id, i, path, path, None)?;
    }
    Ok(())
}

fn write_object(
    db: &Connection,
    change: i64,
    id: &str,
    object: &Object,
    provenance: Option<(Option<i64>, Option<String>, Option<String>)>,
) -> Result<()> {
    let Object {
        kind,
        path,
        pos,
        day_pos,
        body: row,
    } = *object;
    let mut body = row.clone();
    match kind {
        "entry" => {
            lists(db, kind, id, row, &mut body)?;
            body["extensions"] = Value::Null;
            body["possible-duplicate-of"] = Value::Null;
            db.execute(
                "INSERT INTO entries(id,path,position,day_position,body) VALUES (?,?,?,?,?)",
                params![id, path, pos, day_pos, body.to_string()],
            )?;
            for (name, group) in self::object(&row["extensions"])? {
                if !group.is_null() {
                    db.execute(
                        "INSERT INTO entry_extensions VALUES (?,?,?)",
                        params![id, name, group.to_string()],
                    )?;
                }
            }
            for (i, link) in items(&row["possible-duplicate-of"]).iter().enumerate() {
                db.execute(
                    "INSERT INTO duplicate_links VALUES (?,?,?,?)",
                    params![id, i, text(&link["id"])?, text(&link["reason"])?],
                )?;
            }
        }
        "rule" => {
            lists(db, kind, id, row, &mut body)?;
            body["bill"] = Value::Null;
            db.execute(
                "INSERT INTO rules(id,position,body) VALUES (?,?,?)",
                params![id, pos, body.to_string()],
            )?;
            if !row["bill"].is_null() {
                let mut bill = row["bill"].clone();
                bill["evidence"] = Value::Null;
                db.execute(
                    "INSERT INTO rule_bills(rule_id,body) VALUES (?,?)",
                    params![id, bill.to_string()],
                )?;
                citations(db, "bill", id, &row["bill"]["evidence"])?;
            }
        }
        "statement" => {
            let (_, revision, audit) = provenance.unwrap_or((None, None, None));
            body["source"] = Value::Null;
            body["account"] = Value::Null;
            if row["kind"] == "bank" {
                body["members"] = Value::Null;
            }
            db.execute(
                "INSERT INTO statements(id,position,account_id,body,filed_revision,filed_audit_id)
                VALUES (?,?,(SELECT id FROM accounts WHERE name=?),?,?,?)",
                params![
                    id,
                    pos,
                    text(&row["account"])?,
                    body.to_string(),
                    revision,
                    audit
                ],
            )?;
            let path = text(&row["source"])?;
            cite(db, kind, id, 0, path, path, None)?;
            for (i, member) in items(&row["members"]).iter().enumerate() {
                let mut body = member.clone();
                body["review-candidates"] = Value::Null;
                db.execute(
                    "INSERT INTO balance_statement_rows(statement_id,position,body) VALUES (?,?,?)",
                    params![id, i, body.to_string()],
                )?;
                for (j, entry) in items(&member["review-candidates"]).iter().enumerate() {
                    db.execute(
                        "INSERT INTO statement_review_candidates VALUES (?,?,?,?)",
                        params![id, i, j, text(entry)?],
                    )?;
                }
            }
        }
        _ => {
            let operation = text(&row["id"])?;
            let (removal, revision, audit) = provenance.unwrap_or((Some(change), None, None));
            db.execute("INSERT INTO trash(operation_id,position,entry_id,body,removal_change,removal_revision,removal_audit_id)
                VALUES (?,?,?,?,?,?,?)", params![operation,pos,id,body.to_string(),removal,revision,audit])?;
            let mut moved = BTreeMap::new();
            for (i, file) in items(&row["files"]).iter().enumerate() {
                let old = text(&file["original"])?;
                let new = text(&file["stored"])?;
                cite(db, kind, operation, i, old, new, Some("original"))?;
                moved.insert(old, new);
            }
            for (i, file) in items(&row["kept"]).iter().enumerate() {
                let path = text(&file["path"])?;
                cite(db, kind, operation, i, path, path, Some("kept"))?;
            }
            for (i, label) in items(&row["entry"]["evidence"]).iter().enumerate() {
                let path = text(label)?;
                cite(
                    db,
                    kind,
                    operation,
                    i,
                    path,
                    moved.get(path).copied().unwrap_or(path),
                    Some("entry"),
                )?;
            }
        }
    }
    Ok(())
}

pub(super) fn sync_objects(
    db: &Connection,
    change: &mut Change<'_>,
    old: &agentexpense_core::save::RawDocuments,
    docs: &agentexpense_core::save::RawDocuments,
) -> Result<()> {
    use rusqlite::OptionalExtension;
    let (before, after) = (
        objects(
            old.iter()
                .filter(|(path, _)| docs.contains_key(*path))
                .map(|(path, value)| (path, value.as_ref())),
        )?,
        objects(docs.iter().map(|(path, value)| (path, value.as_ref())))?,
    );
    let ids: BTreeSet<_> = before.keys().chain(after.keys()).copied().collect();
    let mut pending = Vec::new();
    for id in ids {
        let (old, new) = (before.get(id), after.get(id));
        if matches!((old,new),(Some(a),Some(b)) if a.path == b.path && a.pos == b.pos && a.day_pos == b.day_pos && super::same_json(a.body, b.body))
        {
            continue;
        }
        let provenance = match old {
            Some(o) if o.kind == "statement" => Some(db.query_row(
                "SELECT NULL,filed_revision,filed_audit_id FROM statements WHERE id=?", [id],
                |r| Ok((r.get(0)?,r.get(1)?,r.get(2)?)))?),
            Some(o) if o.kind == "trash" => Some(db.query_row(
                "SELECT removal_change,removal_revision,removal_audit_id FROM trash WHERE entry_id=?", [id],
                |r| Ok((r.get(0)?,r.get(1)?,r.get(2)?)))?),
            _ => None,
        };
        if let Some(o) = old {
            clear(db, id, o)?;
        }
        let kind = new.or(old).expect("object exists").kind;
        let current: Option<String> = db
            .query_row("SELECT kind FROM object_ids WHERE id=?", [id], |r| r.get(0))
            .optional()?;
        let selected = new.map_or("retired", |o| o.kind);
        match current.as_deref() {
            None => {
                db.execute("INSERT INTO object_ids VALUES (?,?)", params![id, selected])?;
                if selected == "entry" {
                    db.execute("INSERT INTO entry_origins(entry_id,first_root,addition_change,addition_time)
                        SELECT ?1,0,?2,time FROM changes WHERE number=?2", params![id,change.number])?;
                }
            }
            Some(existing) if existing == selected => (),
            Some("entry" | "trash") if matches!(selected, "entry" | "trash") => {
                db.execute(
                    "UPDATE object_ids SET kind=? WHERE id=?",
                    params![selected, id],
                )?;
            }
            Some(_) if selected == "retired" => {
                db.execute("UPDATE object_ids SET kind='retired' WHERE id=?", [id])?;
            }
            _ => return Err(invalid("Ledger object ID is already reserved")),
        }
        let value =
            |row: &Object| serde_json::json!({"path":row.path,"position":row.pos,"value":row.body});
        change.item(
            kind,
            Some(id),
            new.or(old).map(|o| o.path),
            old.map(value).as_ref(),
            new.map(value).as_ref(),
        )?;
        pending.push((id, new, provenance));
    }
    for (id, new, provenance) in pending {
        if let Some(row) = new {
            write_object(db, change.number, id, row, provenance)?;
        }
    }
    // Rebuild only card memberships whose indexed order or membership changed.
    let card_rows = "
        SELECT s.id, row_number() OVER (PARTITION BY s.id ORDER BY e.day,e.day_position)-1 AS position,e.id AS entry_id
        FROM statements s JOIN entries e ON e.statement_end=s.end
        WHERE s.kind='card' AND s.account_id IN (
            SELECT p.account_id FROM entry_postings p WHERE p.entry_id=e.id)";
    // Materialize the desired rows once so SQLite can index the membership lookup.
    db.execute(
        &format!(
            "WITH wanted AS MATERIALIZED ({card_rows}) DELETE FROM card_statement_rows AS current
        WHERE NOT EXISTS (SELECT 1 FROM wanted
            WHERE wanted.id=current.statement_id AND wanted.position=current.position
              AND wanted.entry_id=current.entry_id)"
        ),
        [],
    )?;
    db.execute(
        &format!("INSERT INTO card_statement_rows {card_rows} ON CONFLICT DO NOTHING"),
        [],
    )?;
    Ok(())
}
