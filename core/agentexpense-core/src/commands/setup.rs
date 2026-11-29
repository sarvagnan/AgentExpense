//! W6 setup and maintenance commands.

use serde::Deserialize;
use serde_json::{Value, json};

use super::{Context, MANIFEST, Plan, Receipt, Refusal, Snapshot, missing_facts, settings_plan};
use crate::documents::scalars::whitespace;

#[derive(Debug, Deserialize)]
#[serde(rename_all = "snake_case", tag = "action")]
pub enum Command {
    ChangeName { name: String },
}

#[derive(Debug, Deserialize)]
pub struct State {
    pub change_id: String,
    pub canonical_manifest: bool,
}

pub(super) fn plan(
    command: Command,
    mut snapshot: Snapshot,
    context: Context,
) -> Result<Plan, Refusal> {
    match command {
        Command::ChangeName { name } => {
            let name = name.trim_matches(|c| c != '\u{feff}' && whitespace(c));
            if name.is_empty() || name.contains(['\r', '\n']) {
                return Err(Refusal::new("invalid_name", "Enter a name on one line"));
            }
            let mut manifest = snapshot.manifest()?;
            let state = snapshot.setup.as_ref().ok_or_else(missing_facts)?;
            let paths = if state.canonical_manifest
                && manifest.get("name").and_then(Value::as_str) == Some(name)
            {
                json!([])
            } else {
                json!([{"path": MANIFEST, "status": "modified"}])
            };
            manifest.insert("name".into(), json!(name));
            let message = format!("Change ledger name\n\nDraft: {}", context.operation_id);
            let mut audit = context.audit_row("change");
            audit.extend([
                ("actor".into(), json!(context.actor)),
                ("message".into(), json!(message)),
                ("change_id".into(), json!(state.change_id)),
                ("commit".into(), Value::Null),
                ("entries".into(), json!([])),
                ("rules".into(), json!([])),
                ("paths".into(), paths),
                ("note".into(), json!("Settings via dashboard")),
            ]);
            let receipt = Receipt {
                operation_id: context.operation_id.clone(),
                request_hash: None,
                result: json!({"name": name}),
            };
            Ok(settings_plan(
                snapshot, manifest, audit, message, receipt, context,
            ))
        }
    }
}
