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
    // A native revision token '<incarnation>-<number>' (20 digits); legacy revisions are commit IDs.
    if let Some((incarnation, number)) = revision
        .rsplit_once('-')
        .filter(|(_, number)| number.len() == 20)
        .and_then(|(incarnation, number)| Some((incarnation, number.parse::<i64>().ok()?)))
    {
        let known = db
            .query_row(
                "SELECT incarnation=? FROM changes WHERE number=?",
                params![incarnation, number],
                |r| r.get::<_, bool>(0),
            )
            .optional()?;
        if known != Some(true) {
            return Err(invalid("invalid_revision"));
        }
        return evidence::native_source(db, root, path, number);
    }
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

pub(super) fn legacy_revisions(db: &Connection) -> Result<Vec<String>> {
    Ok(db
        .prepare_cached("SELECT commit_id FROM legacy_revisions ORDER BY position")?
        .query_map([], |r| r.get(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?)
}

pub(super) fn change(db: &Connection, number: i64) -> Result<Option<Value>> {
    let Some(mut change) = db
        .query_row(
            "SELECT json_object('number',number,'incarnation',incarnation,'time',time,'local_time',local_time,
                 'local_zone',local_zone,'actor',actor,'kind',kind,'message',message,'operation_id',operation_id,
                 'checkpoint',checkpoint) FROM changes WHERE number=?",
            [number],
            |r| r.get::<_, String>(0),
        )
        .optional()?
        .map(|row| serde_json::from_str::<Value>(&row))
        .transpose()?
    else {
        return Ok(None);
    };
    let items = db
        .prepare_cached(
            "SELECT json_object('kind',object_kind,'id',object_id,'path',path,'before',json(before),'after',json(after))
             FROM change_items WHERE change_number=? ORDER BY position",
        )?
        .query_map([number], |r| r.get::<_, String>(0))?
        .map(|row| Ok(serde_json::from_str::<Value>(&row?)?))
        .collect::<Result<Vec<_>>>()?;
    change["items"] = Value::Array(items);
    Ok(Some(change))
}

/// Legacy commits without an actor and not attributed since: (commit, change ID, message).
pub(super) fn unattributed(db: &Connection) -> Result<Vec<(String, Option<String>, String)>> {
    Ok(db
        .prepare_cached(
            "SELECT u.commit_id,r.change_id,r.message FROM unrecorded_revisions u JOIN legacy_revisions r USING(commit_id)
             WHERE NOT EXISTS (SELECT 1 FROM audit_events a WHERE a.kind='change' AND a.resolved_revision=u.commit_id)
             ORDER BY r.position",
        )?
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?
        .collect::<rusqlite::Result<Vec<_>>>()?)
}

/// The native recheck: only receipts this writer recorded, with the revision of their change.
/// Imported rows never change after activation; the Python seam matches them under the ledger lock.
pub(super) fn receipt(
    db: &Connection,
    operation: &str,
    hash: &str,
) -> Result<Option<(Value, String)>> {
    let row = db
        .query_row(
            "SELECT r.request_hash,r.result,c.incarnation||'-'||format('%020d',c.number) FROM operation_receipts r
             LEFT JOIN audit_events e ON r.audit_id=e.id
             LEFT JOIN changes c ON c.number=coalesce(e.change_number,
                 (SELECT max(number) FROM changes WHERE operation_id=r.operation_id))
             WHERE r.kind='format3' AND r.operation_id=?",
            [operation],
            |r| {
                Ok((
                    r.get::<_, Option<String>>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, Option<String>>(2)?,
                ))
            },
        )
        .optional()?;
    let Some((previous, result, revision)) = row else {
        return Ok(None);
    };
    if previous.as_deref() != Some(hash) {
        return Err(invalid(
            "Operation ID already belongs to a different request",
        ));
    }
    let revision = revision.ok_or_else(|| invalid("A receipt without its change"))?;
    Ok(Some((serde_json::from_str(&result)?, revision)))
}

/// Every receipt for an operation, native or imported, with the change that recorded it.
pub(super) fn receipts(db: &Connection, operation: &str) -> Result<Vec<Value>> {
    let mut query = db.prepare_cached(
        "SELECT r.kind,r.request_hash,e.body,r.result,c.number,c.incarnation FROM operation_receipts r
         LEFT JOIN audit_events e ON r.audit_id=e.id
         LEFT JOIN changes c ON c.number=coalesce(e.change_number, CASE WHEN r.kind='format3'
             THEN (SELECT max(number) FROM changes WHERE operation_id=r.operation_id) END)
         WHERE r.operation_id=? ORDER BY r.kind",
    )?;
    let rows = query.query_map([operation], |r| {
        Ok((
            r.get::<_, Option<String>>(0)?,
            r.get::<_, Option<String>>(1)?,
            r.get::<_, Option<String>>(2)?,
            r.get::<_, String>(3)?,
            r.get::<_, Option<i64>>(4)?,
            r.get::<_, Option<String>>(5)?,
        ))
    })?;
    rows.map(|row| {
        let (kind, hash, audit, result, number, incarnation) = row?;
        Ok(json!({
            "kind": kind, "request_hash": hash,
            "audit": audit.map(|body| serde_json::from_str::<Value>(&body)).transpose()?,
            "result": serde_json::from_str::<Value>(&result)?,
            "change_number": number, "incarnation": incarnation,
        }))
    })
    .collect()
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
        // An attributed legacy commit keeps its link in the row's resolved_revision column.
        let commit = fields.shift_remove("commit");
        let capture = fields.shift_remove("review_capture");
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
            "INSERT INTO audit_events(id,legacy_year,legacy_position,raw,body,change_number,resolved_revision)
             SELECT ?1,?2,coalesce(max(legacy_position)+1,0),?3,?4,?5,
                 (SELECT commit_id FROM unrecorded_revisions WHERE commit_id=?6 AND ?7='change')
             FROM audit_events WHERE legacy_year=?2",
            params![id, year, raw, row.to_string(), self.number,
                    commit.as_ref().and_then(Value::as_str), row["kind"].as_str()],
        )?;
        if let Some(capture) = capture.filter(|_| row["kind"] == "change") {
            review_capture(db, id, &capture)?;
        }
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

#[cfg(test)]
mod tests {
    use super::*;

    fn database() -> Connection {
        let db = Connection::open_in_memory().unwrap();
        db.execute_batch(super::super::CREATE_SCHEMA).unwrap();
        db.execute_batch(
            "PRAGMA foreign_keys=OFF;
             INSERT INTO changes(number,incarnation,time,actor,kind,message) VALUES (1,'first','t','application','baseline','');
             INSERT INTO changes(number,incarnation,time,actor,kind,message,operation_id) VALUES (2,'second','t','user','change','', 'op');
             INSERT INTO audit_events(id,legacy_year,legacy_position,raw,body,change_number)
                 VALUES ('a1',2026,0,X'',json_object('kind','retention','id','a1','time','t'),1);
             INSERT INTO operation_receipts VALUES ('retention','old','a1',NULL,'{\"kept\":1}');
             INSERT INTO operation_receipts VALUES ('review-action','old',NULL,'h','{}');
             INSERT INTO operation_receipts VALUES ('format3','op',NULL,'key','{\"saved\":2}');",
        )
        .unwrap();
        db
    }

    #[test]
    fn receipts_carry_kind_hash_audit_and_recorded_change() {
        let db = database();
        let imported = receipts(&db, "old").unwrap();
        assert_eq!(imported.len(), 2);
        assert_eq!(imported[0]["kind"], "retention");
        assert_eq!(imported[0]["request_hash"], Value::Null);
        assert_eq!(imported[0]["audit"]["id"], "a1");
        assert_eq!(imported[0]["result"]["kept"], 1);
        assert_eq!(
            (
                imported[0]["change_number"].as_i64(),
                imported[0]["incarnation"].as_str()
            ),
            (Some(1), Some("first"))
        );
        assert_eq!(imported[1]["audit"], Value::Null);
        let native = receipts(&db, "op").unwrap();
        assert_eq!(
            (
                native[0]["change_number"].as_i64(),
                native[0]["incarnation"].as_str()
            ),
            (Some(2), Some("second"))
        );
    }

    #[test]
    fn native_recheck_ignores_imported_rows_and_refuses_another_key() {
        let db = database();
        assert_eq!(receipt(&db, "old", "anything").unwrap(), None);
        let (result, revision) = receipt(&db, "op", "key").unwrap().unwrap();
        assert_eq!(
            (result["saved"].as_i64(), revision.as_str()),
            (Some(2), "second-00000000000000000002")
        );
        assert!(receipt(&db, "op", "other").is_err());
        assert_eq!(receipt(&db, "new", "key").unwrap(), None);
    }
}

/// An attributed legacy change keeps the review diff and evidence its recovery copy had.
/// The caller wrote each available object under the review evidence folder first.
fn review_capture(db: &Connection, id: &str, capture: &Value) -> Result<()> {
    for (position, patch) in rows::items(&capture["diffs"]).iter().enumerate() {
        db.execute(
            "INSERT INTO review_diffs VALUES (?,?,?)",
            params![id, position as i64, patch.as_str()],
        )?;
    }
    for item in rows::items(&capture["evidence"]) {
        let digest = item["sha256"].as_str();
        if let (Some(digest), Some(size)) = (digest, item["size"].as_u64()) {
            db.execute(
                "INSERT OR IGNORE INTO review_objects VALUES (?,?)",
                params![digest, size],
            )?;
        }
        db.execute(
            "INSERT OR IGNORE INTO review_evidence VALUES (?,?,?,?)",
            params![
                rows::text(&item["revision"])?,
                rows::text(&item["path"])?,
                digest,
                rows::text(&item["status"])?
            ],
        )?;
    }
    Ok(())
}
