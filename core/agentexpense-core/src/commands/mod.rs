//! Pure write planning against caller-pinned facts.

pub mod add_edit;
pub mod retention;
pub mod review;
pub mod rules;
pub mod setup;
pub mod statements;

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};

/// Opaque revision tokens indexed by the dependencies read by this command.
/// Format 2 uses the working revision and file identities. Format 3 can use counters.
pub type Versions = BTreeMap<String, String>;

#[derive(Debug, Deserialize)]
#[serde(rename_all = "snake_case", tag = "family", content = "command")]
pub enum Command {
    AddEdit(add_edit::Command),
    Rules(rules::Command),
    Statements(statements::Command),
    Retention(retention::Command),
    Review(review::Command),
    Setup(setup::Command),
}

#[derive(Debug, Deserialize)]
pub struct Snapshot {
    pub versions: Versions,
    /// Format 2 documents in their wire shape, preserving optional fields.
    pub documents: Map<String, Value>,
    pub add_edit: Option<add_edit::State>,
    pub retention: Option<retention::State>,
    pub review: Option<review::State>,
    pub rules: Option<rules::State>,
    pub setup: Option<setup::State>,
    pub statements: Option<statements::State>,
}

#[derive(Debug, Deserialize)]
pub struct Context {
    pub time: String,
    pub client_time: Option<String>,
    pub client_zone: Option<String>,
    pub saved_local: Option<String>,
    pub actor: Actor,
    pub operation_id: String,
    pub audit_id: String,
    /// Additional IDs allocated by the caller for families that create objects.
    #[serde(default)]
    pub new_ids: BTreeMap<String, Vec<String>>,
}

#[derive(Debug, Clone, Copy, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Actor {
    User,
    Agent,
    Reviewer,
}

impl Context {
    fn audit_row(&self, kind: &str) -> Map<String, Value> {
        Map::from_iter([
            ("version".into(), json!(1)),
            ("id".into(), json!(self.audit_id)),
            ("kind".into(), json!(kind)),
            ("time".into(), json!(self.time)),
        ])
    }
}

/// Raw plans deserialise only for maintenance replays, which never carry
/// runtime operations: a `runtime` key is refused as unknown.
#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Plan {
    pub versions: Versions,
    /// Ledger-relative replacements. The format 2 adapter uses the canonical
    /// writer for these documents and the append-only writer for audit rows.
    pub documents: Map<String, Value>,
    /// Exact text for non-document files such as price directives.
    pub text_files: BTreeMap<String, String>,
    pub audit: Vec<Value>,
    /// Staged CLI edits have no commit description.
    pub message: Option<String>,
    pub evidence: Vec<EvidenceOperation>,
    #[serde(skip_serializing_if = "Vec::is_empty", skip_deserializing)]
    pub runtime: Vec<retention::RuntimeOperation>,
    pub receipt: Receipt,
    pub actor: Actor,
    pub time: String,
}

impl Plan {
    pub fn new(versions: Versions, context: &Context, result: Value) -> Self {
        Self {
            versions,
            documents: Map::new(),
            text_files: BTreeMap::new(),
            audit: vec![],
            message: None,
            evidence: vec![],
            runtime: vec![],
            receipt: Receipt {
                operation_id: context.operation_id.clone(),
                request_hash: None,
                result,
            },
            actor: context.actor,
            time: context.time.clone(),
        }
    }
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(rename_all = "snake_case", tag = "action", deny_unknown_fields)]
pub enum EvidenceOperation {
    Copy { upload: String, target: String },
    Move { source: String, target: String },
    Remove { path: String },
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Receipt {
    pub operation_id: String,
    pub request_hash: Option<String>,
    pub result: Value,
}

#[derive(Debug, Serialize)]
pub struct Refusal {
    pub code: &'static str,
    pub message: String,
    pub details: Option<Value>,
}

impl Refusal {
    fn new(code: &'static str, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
            details: None,
        }
    }
}

/// Missing facts are a caller error. Domain refusals carry the existing
/// message and any structured details the caller exposes.
pub fn plan(command: Command, snapshot: Snapshot, context: Context) -> Result<Plan, Refusal> {
    match command {
        Command::AddEdit(command) => add_edit::plan(command, snapshot, context),
        Command::Rules(command) => rules::plan(command, snapshot, context),
        Command::Statements(command) => statements::plan(command, snapshot, context),
        Command::Retention(command) => retention::plan(command, snapshot, context),
        Command::Review(command) => review::plan(command, snapshot, context),
        Command::Setup(command) => setup::plan(command, snapshot, context),
    }
}

const MANIFEST: &str = crate::ledger::MANIFEST;

fn missing_facts() -> Refusal {
    Refusal::new(
        "missing_facts",
        "The write planner is missing required snapshot facts.",
    )
}

impl Snapshot {
    fn manifest(&mut self) -> Result<Map<String, Value>, Refusal> {
        match self.documents.remove(MANIFEST) {
            Some(Value::Object(map)) => Ok(map),
            _ => Err(missing_facts()),
        }
    }
}

fn settings_plan(
    snapshot: Snapshot,
    manifest: Map<String, Value>,
    audit: Map<String, Value>,
    message: String,
    receipt: Receipt,
    context: Context,
) -> Plan {
    let mut plan = Plan::new(snapshot.versions, &context, receipt.result);
    plan.documents
        .insert(MANIFEST.into(), Value::Object(manifest));
    plan.audit.push(Value::Object(audit));
    plan.message = Some(message);
    plan.receipt.request_hash = receipt.request_hash;
    plan
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_serialised_plan_reads_back_unchanged_and_refuses_runtime_operations() {
        let context: Context = serde_json::from_value(json!({
            "time": "2026-11-25T12:00:00+00:00", "client_time": null, "client_zone": null,
            "saved_local": null, "actor": "agent", "operation_id": "0".repeat(32),
            "audit_id": "1".repeat(32),
        }))
        .unwrap();
        let mut plan = Plan::new(
            Versions::from([("ledger".into(), "v/1".into())]),
            &context,
            json!({"entry_id": "0123456789abcdef"}),
        );
        plan.documents
            .insert(MANIFEST.into(), json!({"z": "1.50", "a": [null, {}]}));
        plan.text_files.insert(
            "data/prices/mutual-funds.prices".into(),
            "P 2026-11-25 F 1.00 C\n".into(),
        );
        plan.audit.push(json!({"version": 1, "kind": "draft"}));
        plan.message = Some("Add example via dashboard".into());
        plan.evidence = vec![
            EvidenceOperation::Copy {
                upload: "drafts/a/0".into(),
                target: "Bills/a".into(),
            },
            EvidenceOperation::Move {
                source: "Bills/b".into(),
                target: "data/trash-files/b".into(),
            },
            EvidenceOperation::Remove {
                path: "Bills/c".into(),
            },
        ];
        plan.receipt.request_hash = Some("2".repeat(64));
        let wire = serde_json::to_string(&plan).unwrap();
        let read: Plan = serde_json::from_str(&wire).unwrap();
        assert_eq!(serde_json::to_string(&read).unwrap(), wire);

        let mut runtime: Value = serde_json::from_str(&wire).unwrap();
        runtime["runtime"] = json!([{"id": "a"}]);
        assert!(serde_json::from_value::<Plan>(runtime).is_err());
    }
}
