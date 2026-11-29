use agentexpense_core::commands::Plan;
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::Value;

use super::{Compatibility, Result, evidence, invalid, rows, verify::audit_year};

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
    position: usize,
}

impl<'a> Change<'a> {
    pub fn start(db: &'a Connection, plan: &Plan) -> Result<Self> {
        audit_year(&plan.time)?;
        let clock = plan.audit.iter().find(|e| e["client_time"].is_string());
        let kind = plan
            .audit
            .first()
            .and_then(|row| row["kind"].as_str())
            .unwrap_or("write");
        let actor = serde_json::to_value(plan.actor)?;
        let number = db.query_row(
            "INSERT INTO changes(number,incarnation,time,local_time,local_zone,actor,kind,message,operation_id)
             SELECT change_number+1,incarnation,?1,?2,?3,?4,?5,?6,?7 FROM ledger_state RETURNING number",
            params![plan.time, clock.and_then(|e| e["client_time"].as_str()), clock.and_then(|e| e["client_zone"].as_str()),
                    actor.as_str(), kind, plan.message.as_deref().unwrap_or_default(),plan.receipt.operation_id],
            |row| row.get(0),
        )?;
        Ok(Self {
            db,
            number,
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
        let raw = host.audit_line(row)?;
        let encoded = std::str::from_utf8(&raw)?;
        if !encoded.ends_with('\n')
            || serde_json::from_str::<Value>(encoded)? != *row
            || encoded[..encoded.len() - 1].contains(['\n', '\r'])
        {
            return Err(invalid("Invalid encoded audit line"));
        }
        let id = rows::text(&row["id"])?;
        let year = audit_year(rows::text(&row["time"])?)?;
        let db = self.db;
        if row["kind"] == "change"
            && db
                .query_row(
                    "SELECT 1 FROM audit_events WHERE kind='change' AND
             (recorded_change_id=? OR recorded_commit_id=?) LIMIT 1",
                    params![row["change_id"].as_str(), row["commit"].as_str()],
                    |_| Ok(()),
                )
                .optional()?
                .is_some()
        {
            return Err(invalid("Duplicate recorded change"));
        }
        let previous = db.query_row("SELECT raw FROM audit_events WHERE legacy_year=? ORDER BY legacy_position DESC LIMIT 1",
            [year], |r| r.get::<_, Vec<u8>>(0)).optional()?;
        if previous.is_some_and(|line| !line.ends_with(b"\n")) {
            return Err(invalid("Audit log has an incomplete final line"));
        }
        db.execute("INSERT OR IGNORE INTO legacy_audit VALUES (?)", [year])?;
        db.execute(
            "INSERT INTO audit_events(id,legacy_year,legacy_position,raw,body,change_number,resolved_revision)
             SELECT ?1,?2,coalesce(max(legacy_position)+1,0),?3,?4,?5,
               (SELECT commit_id FROM legacy_revisions WHERE commit_id=?6)
             FROM audit_events WHERE legacy_year=?2",
            params![id,year,raw,row.to_string(),self.number,row["commit"].as_str()],
        )?;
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
            Some(row),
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
                plan.audit.first().and_then(|row| row["id"].as_str()),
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
