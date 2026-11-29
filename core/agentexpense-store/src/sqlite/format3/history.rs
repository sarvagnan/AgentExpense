use std::path::Path;

use agentexpense_core::commands::Plan;
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Value, json};

use super::{Compatibility, Result, evidence, invalid, rows, verify::audit_year};

pub(super) fn review_revision(db: &Connection, audit_id: &str) -> Result<Option<Value>> {
    let row = db
        .query_row(
            "SELECT r.commit_id,r.change_id,r.message FROM legacy_revisions r
         JOIN audit_events a ON a.resolved_revision=r.commit_id WHERE a.id=?",
            [audit_id],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, Option<String>>(1)?,
                    r.get::<_, String>(2)?,
                ))
            },
        )
        .optional()?;
    let Some((commit, change, message)) = row else {
        return Ok(None);
    };
    let parents = db
        .prepare_cached("SELECT parent_id FROM legacy_parents WHERE commit_id=? ORDER BY position")?
        .query_map([&commit], |r| r.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(Some(
        json!({"commit":commit,"change_id":change,"message":message,"parents":parents}),
    ))
}

pub(super) fn review_diff(
    db: &Connection,
    audit_id: &str,
    position: i64,
) -> Result<Option<String>> {
    Ok(db
        .query_row(
            "SELECT patch FROM review_diffs WHERE audit_id=? AND parent_position=?",
            params![audit_id, position],
            |r| r.get::<_, Option<String>>(0),
        )
        .optional()?
        .flatten())
}

pub(super) fn review_source(
    db: &Connection,
    root: &Path,
    revision: &str,
    path: &str,
) -> Result<Option<Vec<u8>>> {
    let row = db.query_row(
        "SELECT e.status,o.sha256,o.byte_size FROM review_evidence e LEFT JOIN review_objects o USING(sha256)
         WHERE e.revision=? AND e.path=?",
        params![revision,path], |r| Ok((r.get::<_, String>(0)?,r.get::<_, Option<String>>(1)?,r.get::<_, Option<u64>>(2)?)),
    ).optional()?;
    match row {
        Some((status, _, _)) if status == "oversized" => Ok(None),
        Some((status, Some(hash), Some(size))) if status == "available" => {
            evidence::review_object(root, &hash, size)
                .map(Some)
                .map_err(|_| invalid("evidence_unavailable"))
        }
        _ => Err(invalid("evidence_unavailable")),
    }
}

pub(super) fn legacy_revisions(db: &Connection, unrecorded: bool) -> Result<Vec<String>> {
    let sql = if unrecorded {
        "SELECT commit_id FROM unrecorded_revisions ORDER BY commit_id"
    } else {
        "SELECT commit_id FROM legacy_revisions ORDER BY position"
    };
    Ok(db
        .prepare_cached(sql)?
        .query_map([], |r| r.get(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?)
}

pub(super) fn receipt(db: &Connection, operation: &str, hash: &str) -> Result<Option<Value>> {
    let mut statement = db.prepare_cached(
        "SELECT request_hash,result FROM operation_receipts WHERE operation_id=?
         ORDER BY kind LIMIT 2",
    )?;
    let mut matches = statement.query([operation])?;
    let Some(row) = matches.next()? else {
        return Ok(None);
    };
    let previous: Option<String> = row.get(0)?;
    let result: String = row.get(1)?;
    if previous.as_deref() != Some(hash) || matches.next()?.is_some() {
        return Err(invalid(
            "Operation ID already belongs to a different request",
        ));
    }
    Ok(Some(serde_json::from_str(&result)?))
}

pub(super) struct Change<'a> {
    db: &'a Connection,
    pub number: i64,
    incarnation: String,
    position: usize,
}

fn primary_event(plan: &Plan) -> Option<&Value> {
    plan.audit
        .iter()
        .find(|row| row["kind"] == "statement")
        .or_else(|| plan.audit.first())
}

impl<'a> Change<'a> {
    pub fn start(db: &'a Connection, plan: &Plan) -> Result<Self> {
        audit_year(&plan.time)?;
        let clock = plan.audit.iter().find(|e| e["client_time"].is_string());
        let kind = primary_event(plan)
            .and_then(|row| row["kind"].as_str())
            .unwrap_or("write");
        let actor = serde_json::to_value(plan.actor)?;
        let (number, incarnation) = db.query_row(
            "INSERT INTO changes(number,incarnation,time,local_time,local_zone,actor,kind,message,operation_id)
             SELECT change_number+1,incarnation,?1,?2,?3,?4,?5,?6,?7 FROM ledger_state RETURNING number,incarnation",
            params![plan.time, clock.and_then(|e| e["client_time"].as_str()), clock.and_then(|e| e["client_zone"].as_str()),
                    actor.as_str(), kind, plan.message.as_deref().unwrap_or_default(),plan.receipt.operation_id],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?;
        Ok(Self {
            db,
            number,
            incarnation,
            position: 0,
        })
    }

    pub fn item(
        &mut self,
        kind: &str,
        id: Option<&str>,
        path: Option<&str>,
        before: Option<&Value>,
        after: Option<&Value>,
    ) -> Result<()> {
        self.db.execute(
            "INSERT INTO change_items VALUES (?,?,?,?,?,?,?)",
            params![
                self.number,
                self.position,
                kind,
                id,
                path,
                before.map(Value::to_string),
                after.map(Value::to_string)
            ],
        )?;
        self.position += 1;
        Ok(())
    }

    pub fn audit(&mut self, row: &Value, host: &impl Compatibility) -> Result<()> {
        let mut row = row.clone();
        let fields = row
            .as_object_mut()
            .ok_or_else(|| invalid("Expected an audit object"))?;
        fields.shift_remove("change_id");
        fields.shift_remove("commit");
        fields.insert("incarnation".into(), json!(self.incarnation));
        fields.insert("change_number".into(), json!(self.number));
        let raw = host.audit_line(&row)?;
        let encoded = std::str::from_utf8(&raw)?;
        if !encoded.ends_with('\n')
            || serde_json::from_str::<Value>(encoded)? != row
            || encoded[..encoded.len() - 1].contains(['\n', '\r'])
        {
            return Err(invalid("Invalid encoded audit line"));
        }
        let id = rows::text(&row["id"])?;
        let year = audit_year(rows::text(&row["time"])?)?;
        let db = self.db;
        let previous = db.query_row("SELECT raw FROM audit_events WHERE legacy_year=? ORDER BY legacy_position DESC LIMIT 1",
            [year], |r| r.get::<_, Vec<u8>>(0)).optional()?;
        if previous.is_some_and(|line| !line.ends_with(b"\n")) {
            return Err(invalid("Audit log has an incomplete final line"));
        }
        db.execute("INSERT OR IGNORE INTO legacy_audit VALUES (?)", [year])?;
        db.execute(
            "INSERT INTO audit_events(id,legacy_year,legacy_position,raw,body,change_number)
             SELECT ?1,?2,coalesce(max(legacy_position)+1,0),?3,?4,?5
             FROM audit_events WHERE legacy_year=?2",
            params![id, year, raw, row.to_string(), self.number],
        )?;
        if row["kind"] == "statement" {
            let statement = &row["statement"];
            db.execute(
                "UPDATE statements SET filed_audit_id=?1 WHERE filed_audit_id IS NULL
                 AND start=?2 AND end=?3 AND id IN (
                     SELECT statement_id FROM evidence_citations WHERE source=?4
                 )",
                params![
                    id,
                    statement["periodStart"].as_str(),
                    statement["periodEnd"].as_str(),
                    statement["source"].as_str()
                ],
            )?;
        }
        let entries = std::slice::from_ref(&row["entry_id"])
            .iter()
            .chain(rows::items(&row["entry_ids"]))
            .collect::<Vec<_>>();
        for (role, values) in [
            ("entry", entries),
            ("rule", vec![&row["rule_id"]]),
            (
                "hand-entry",
                rows::items(&row["entries"])
                    .iter()
                    .map(|value| &value["id"])
                    .collect(),
            ),
            (
                "hand-rule",
                rows::items(&row["rules"])
                    .iter()
                    .map(|value| &value["id"])
                    .collect(),
            ),
            ("selected", rows::items(&row["selected"]).iter().collect()),
        ] {
            for (position, subject) in values.iter().enumerate() {
                if let Some(subject) = subject.as_str() {
                    db.execute(
                        "INSERT INTO audit_subjects VALUES (?,?,?,?)",
                        params![id, role, position, subject],
                    )?;
                }
            }
        }
        for (position, attachment) in rows::items(&row["message_evidence"]).iter().enumerate() {
            let path = rows::text(&attachment["path"])?;
            evidence::cite(db, "audit", id, position, path, path, None)?;
        }
        self.item(
            "audit",
            Some(id),
            Some(&format!("data/additions/{year:04}.jsonl")),
            None,
            Some(&row),
        )
    }

    pub fn finish(
        self,
        plan: &Plan,
        hash: &str,
        domains: impl IntoIterator<Item = &'static str>,
    ) -> Result<()> {
        let db = self.db;
        db.execute(
            "INSERT INTO operation_receipts VALUES ('format3',?,?,?,?)",
            params![
                plan.receipt.operation_id,
                primary_event(plan).and_then(|row| row["id"].as_str()),
                hash,
                plan.receipt.result.to_string()
            ],
        )?;
        for domain in domains {
            db.execute(
                "UPDATE domain_versions SET change_number=? WHERE domain=?",
                params![self.number, domain],
            )?;
        }
        db.execute("UPDATE ledger_state SET change_number=?", [self.number])?;
        Ok(())
    }
}
