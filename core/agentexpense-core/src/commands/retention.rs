//! W4 retention commands.

use indexmap::IndexMap;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};

use super::{Context, Plan, Receipt, Refusal, Snapshot, missing_facts, settings_plan};

#[derive(Debug, Deserialize)]
#[serde(rename_all = "snake_case", tag = "action")]
pub enum Command {
    SetTimeLimits {
        limits: Limits,
        confirmation_token: Option<Value>,
        reason: String,
        request_hash: String,
    },
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(transparent)]
pub struct Limits(IndexMap<Limit, u32>);

#[derive(Debug, Deserialize, Serialize, Hash, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Limit {
    DeleteDays,
    TrashDays,
    SavedHours,
}

impl Limits {
    fn valid(&self) -> bool {
        self.0.len() == 3
            && self.0.iter().all(|(key, value)| match key {
                Limit::DeleteDays | Limit::TrashDays => [1, 3, 7, 14, 30].contains(value),
                Limit::SavedHours => [12, 24, 72, 168].contains(value),
            })
    }
}

/// Format 2 supplies history, expiry and coverage facts from the existing
/// checked preview. Confirmation is decided against those facts in the planner.
#[derive(Debug, Deserialize)]
pub struct State {
    pub before: Value,
    pub after: Limits,
    pub remove_now: Vec<Value>,
    pub move_to_trash: Vec<Value>,
    pub deletable_again: Vec<Value>,
    pub confirmation_token: Option<String>,
}

pub(super) fn plan(
    command: Command,
    mut snapshot: Snapshot,
    context: Context,
) -> Result<Plan, Refusal> {
    match command {
        Command::SetTimeLimits {
            limits,
            confirmation_token,
            reason,
            request_hash,
        } => {
            if !limits.valid() {
                return Err(Refusal::new(
                    "invalid_limits",
                    "Choose one of the offered time limits",
                ));
            }
            let state = snapshot
                .retention
                .take()
                .filter(|state| state.after == limits)
                .ok_or_else(missing_facts)?;
            if let Some(token) = state.confirmation_token.as_deref()
                && Some(token) != confirmation_token.as_ref().and_then(Value::as_str)
            {
                return Err(Refusal::new(
                    "confirmation_required",
                    "Confirm the items affected by these time limits before saving.",
                ));
            }
            let saved_local = context.saved_local.as_deref().ok_or_else(missing_facts)?;
            let message = format!(
                "Change time limits via dashboard\n\nSaved: {saved_local}\nEntry: none\nReason: {}\nDraft: {}\nAdded-by: user (retention)",
                json!(reason),
                context.operation_id
            );
            let mut manifest = snapshot.manifest()?;
            manifest.insert("retention".into(), json!(limits));
            let result = json!({"limits": limits});
            let mut audit = context.audit_row("retention");
            audit.extend([
                ("retention_action".into(), json!("settings-changed")),
                ("operation_id".into(), json!(context.operation_id)),
                ("request_hash".into(), json!(request_hash)),
                ("selected".into(), json!([])),
                (
                    "details".into(),
                    json!({
                        "before": state.before,
                        "after": limits,
                        "remove_now": state.remove_now,
                        "move_to_trash": state.move_to_trash,
                        "deletable_again": state.deletable_again,
                        "reason": reason,
                    }),
                ),
                ("result".into(), result.clone()),
                ("client_time".into(), json!(context.client_time)),
                ("client_zone".into(), json!(context.client_zone)),
            ]);
            let receipt = Receipt {
                operation_id: context.operation_id.clone(),
                request_hash: Some(request_hash),
                result,
            };
            Ok(settings_plan(
                snapshot, manifest, audit, message, receipt, context,
            ))
        }
    }
}
