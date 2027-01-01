//! Plans for the checked forecast transaction. Payment effects also serve Add and Edit.

pub mod payments;

use std::collections::{BTreeMap, BTreeSet};

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};

use super::{Context, EvidenceOperation, Plan, Refusal, Snapshot, missing_facts};
use payments::Ledger;

type Object = Map<String, Value>;
use crate::ledger::FORECAST;

#[derive(Debug, Deserialize)]
pub struct Operation {
    action: Action,
    rule_id: Option<String>,
    selected_ids: Option<BTreeSet<String>>,
    request_hash: String,
    day: String,
    stale: bool,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "kebab-case")]
enum Action {
    Made,
    Edited,
    Paused,
    Resumed,
    Ended,
    Restored,
    Removed,
    Kept,
    CatchUp,
    Backfill,
    BillSaved,
    BillRemoved,
    Skipped,
    Unskipped,
    #[serde(other)]
    Unknown,
}

impl Action {
    fn transition(&self, from: &str) -> Result<&str, Refusal> {
        match (self, from) {
            (Self::Paused, "active") => Ok("paused"),
            (Self::Resumed, "paused") | (Self::Restored, "ended" | "removed") => Ok("active"),
            (Self::Ended, "active" | "paused") => Ok("ended"),
            (Self::Unknown, _) => Err(Refusal::new("unknown_operation", "Unknown rule operation")),
            _ => Err(Refusal::new(
                "rule_lifecycle",
                "This operation does not apply to the rule lifecycle",
            )),
        }
    }
}

#[derive(Debug, Deserialize)]
pub struct State {
    ledger: Ledger,
    form: Value,
    suggestion: Option<Value>,
    backfilled: Option<Vec<Value>>,
    used_ids: BTreeSet<String>,
    context_fields: Object,
    review: Object,
    bill: Option<BillInput>,
    skip: Option<Skip>,
}

/// One due date passed over without a payment: where the rule stood, and where it moves.
#[derive(Debug, Deserialize)]
struct Skip {
    from: Due,
    to: Due,
}

#[derive(Debug, Deserialize)]
struct Due {
    date: Value,
    schedule: Value,
}

impl Due {
    fn holds(&self, rule: &Value) -> bool {
        rule["date"] == self.date && rule["schedule"] == self.schedule
    }

    fn set(self, rule: &mut Value) {
        rule["date"] = self.date;
        rule["schedule"] = self.schedule;
    }
}

#[derive(Debug, Deserialize)]
struct BillInput {
    value: Value,
    text: Value,
    files: Vec<Value>,
    copies: Vec<Copy>,
    amount_anyway: bool,
}

#[derive(Debug, Deserialize)]
struct Copy {
    upload: String,
    target: String,
}

pub(super) fn string(value: &Value) -> &str {
    value.as_str().unwrap_or("")
}

fn new_rule() -> Value {
    json!({
        "id": null, "date": null, "status": "confirmed", "description": null, "schedule": null,
        "amount": "fixed", "lifecycle": "active", "origin": null, "created": null, "removal": null,
        "bill": null, "evidence": [], "references": null, "classification": null,
        "original-amount": null, "reimbursement": null, "excluded-from-estimate": null,
        "notes": [], "postings": []
    })
}

pub(super) fn truth(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(value) => *value,
        Value::String(value) => !value.is_empty(),
        Value::Array(value) => !value.is_empty(),
        Value::Object(value) => !value.is_empty(),
        Value::Number(value) => value.as_f64() != Some(0.0),
    }
}

fn complete_schedule(schedule: &Value) -> Value {
    if !schedule.is_object() {
        return schedule.clone();
    }
    json!({"every": schedule["every"], "from": schedule["from"], "interval":
           if truth(&schedule["interval"]) { schedule["interval"].clone() } else { json!(1) },
           "anchor-day": schedule["anchor-day"]})
}

fn complete_postings(value: &mut Value) {
    if let Some(postings) = value.as_array_mut() {
        for posting in postings.iter_mut().filter(|posting| posting.is_object()) {
            *posting = json!({"account": posting["account"], "amount": posting["amount"], "commodity": posting["commodity"],
                              "cost": posting["cost"], "assert": posting["assert"],
                              "notes": if truth(&posting["notes"]) { posting["notes"].clone() } else { json!([]) }});
        }
    }
}

fn edit(rule: &mut Value, form: &Value) -> Result<(), Refusal> {
    let fields = [
        "description",
        "postings",
        "schedule",
        "date",
        "status",
        "amount",
        "notes",
        "evidence",
    ];
    let patch = form
        .as_object()
        .filter(|patch| patch.keys().all(|key| fields.contains(&key.as_str())))
        .ok_or_else(|| {
            Refusal::new(
                "rule_fields",
                "Edit description, postings, schedule, date, status, amount, notes or sources",
            )
        })?;
    for (key, value) in patch {
        rule[key] = match key.as_str() {
            "amount" if value.is_null() || value == "fixed" => {
                if !rule["bill"].is_null() {
                    return Err(Refusal::new(
                        "saved_bill",
                        "Remove the saved bill before making the amount fixed",
                    ));
                }
                json!("fixed")
            }
            "schedule" => {
                if !value.is_object() {
                    return Err(missing_facts());
                }
                complete_schedule(value)
            }
            "postings" => {
                let mut value = value.clone();
                complete_postings(&mut value);
                value
            }
            _ => value.clone(),
        };
    }
    if patch.contains_key("schedule") {
        rule["date"] = rule["schedule"]["from"].clone();
    } else if patch.contains_key("date") {
        rule["schedule"]["from"] = rule["date"].clone();
    }
    Ok(())
}

fn changes(before: &[Value], after: &[Value]) -> Vec<Value> {
    let index = |rules: &[Value]| {
        rules
            .iter()
            .map(|r| (string(&r["id"]).to_owned(), r.clone()))
            .collect::<BTreeMap<_, _>>()
    };
    let old = index(before);
    let new = index(after);
    old.keys()
        .chain(new.keys())
        .collect::<BTreeSet<_>>()
        .into_iter()
        .filter_map(|id| {
            let (before, after) = (old.get(id), new.get(id));
            (before != after).then(|| json!({"id": id, "before": before, "after": after}))
        })
        .collect()
}

pub fn amount_doubt(check: &Value) -> String {
    format!(
        "Amount check: {} {} is outside half the lowest to twice the highest of the last 6 payments ({}–{} {}); explicitly accepted.",
        string(&check["amount"]),
        string(&check["currency"]),
        string(&check["min"]),
        string(&check["max"]),
        string(&check["currency"])
    )
}

pub(super) fn plan(
    op: Operation,
    mut snapshot: Snapshot,
    context: Context,
) -> Result<Plan, Refusal> {
    if op.stale {
        return Err(Refusal::new("stale_rule", "The rule changed; reload it"));
    }
    let state = snapshot.rules.take().ok_or_else(missing_facts)?;
    let mut rules = state.ledger.rules.clone();
    let mut index = op
        .rule_id
        .as_ref()
        .and_then(|id| rules.iter().position(|r| r["id"] == *id));
    let mut bill = Value::Null;
    let mut check = Value::Null;
    match op.action {
        Action::Made => {
            let proposed = state
                .form
                .as_object()
                .ok_or_else(|| Refusal::new("rule_form", "Supply a complete rule"))?;
            let mut rule = new_rule();
            for (key, value) in proposed {
                if rule.get(key).is_some() {
                    rule[key] = value.clone();
                }
            }
            if !truth(&rule["id"]) {
                rule["id"] = json!(
                    context
                        .new_ids
                        .get("rule")
                        .and_then(|ids| ids.first())
                        .ok_or_else(missing_facts)?
                );
            } else if state.used_ids.contains(string(&rule["id"])) {
                return Err(Refusal::new("rule_id_exists", "Rule id already exists"));
            }
            if !truth(&rule["created"]) {
                rule["created"] = json!(op.day);
            }
            if !truth(&rule["origin"]) {
                rule["origin"] =
                    json!({"kind": "owner", "words": null, "entry-ids": [], "came-back": false});
            }
            rule["schedule"] = complete_schedule(&rule["schedule"]);
            complete_postings(&mut rule["postings"]);
            state.ledger.estimate(&mut rule, &state.ledger.actual)?;
            rules.push(rule);
        }
        Action::CatchUp => {
            if op.rule_id.as_ref().is_some_and(|id| !id.is_empty()) && index.is_none() {
                return Err(unknown_rule());
            }
            state.ledger.catch_up(
                &mut rules,
                op.rule_id.as_deref().filter(|id| !id.is_empty()),
                op.selected_ids.as_ref(),
            )?;
        }
        Action::Backfill => {
            rules = state.backfilled.ok_or_else(missing_facts)?;
        }
        _ => {
            if op.action == Action::Removed
                && index.is_none()
                && let Some(suggestion) = state.suggestion
            {
                index = Some(rules.len());
                rules.push(suggestion);
            }
            let rule = rules
                .get_mut(index.ok_or_else(unknown_rule)?)
                .ok_or_else(missing_facts)?;
            match op.action {
                Action::BillSaved | Action::BillRemoved => {
                    if rule["amount"] != "varies" {
                        return Err(Refusal::new("fixed_rule", "Bills need a varying rule"));
                    }
                    if op.action == Action::BillRemoved {
                        bill = std::mem::take(&mut rule["bill"]);
                        if bill.is_null() {
                            return Err(Refusal::new("missing_bill", "There is no saved bill"));
                        }
                    } else {
                        if !rule["bill"].is_null() {
                            return Err(Refusal::new(
                                "saved_bill",
                                "Remove the saved bill before replacing it",
                            ));
                        }
                        let input = state
                            .bill
                            .as_ref()
                            .ok_or_else(|| Refusal::new("bill_form", "Supply a bill"))?;
                        bill = input.value.clone();
                        check = state.ledger.amount_check(rule, &bill["amount"]);
                        if !check.is_null() && !input.amount_anyway {
                            return Err(Refusal {
                                code: "amount_check", message: "This amount is outside the recent payment range; explicitly add it anyway".into(),
                                details: Some(check),
                            });
                        }
                        rule["bill"] = bill.clone();
                    }
                }
                Action::Edited => {
                    edit(rule, &state.form)?;
                    state.ledger.estimate(rule, &state.ledger.actual)?;
                }
                Action::Removed => {
                    rule["lifecycle"] = json!("removed");
                    rule["removal"] =
                        json!({"date": op.day, "entry-ids": state.ledger.covered(rule)});
                }
                Action::Skipped | Action::Unskipped => {
                    if rule["lifecycle"] != "active" {
                        return Err(Refusal::new(
                            "rule_lifecycle",
                            "Only an active rule can skip a due date.",
                        ));
                    }
                    if !rule["bill"].is_null() {
                        return Err(Refusal::new(
                            "saved_bill",
                            "This rule has a saved bill. Remove the bill first.",
                        ));
                    }
                    if op.action == Action::Skipped {
                        let skip = state.skip.ok_or_else(missing_facts)?;
                        if !skip.from.holds(rule) {
                            return Err(missing_facts());
                        }
                        skip.to.set(rule);
                    } else {
                        let paid = |due: &Value| {
                            state.ledger.actual.iter().any(|entry| {
                                entry["rule"]["id"] == rule["id"]
                                    && entry["rule"]["occurrence"] == *due
                            })
                        };
                        let skip = state
                            .skip
                            .filter(|skip| skip.to.holds(rule) && !paid(&skip.from.date))
                            .ok_or_else(|| {
                                Refusal::new(
                                    "skip_undo",
                                    "This skip can’t be undone now. The rule or its payments changed after it.",
                                )
                            })?;
                        skip.from.set(rule);
                    }
                }
                Action::Kept => {}
                ref transition => {
                    rule["lifecycle"] = json!(transition.transition(string(&rule["lifecycle"]))?);
                }
            }
        }
    }
    let action = json!(op.action);
    let action = string(&action);
    let changes = changes(&state.ledger.rules, &rules);
    let mut result = json!({"changed": changes.len(), "changes": changes});
    let mut plan = Plan::new(snapshot.versions, &context, Value::Null);
    if changes.is_empty() {
        if matches!(op.action, Action::Backfill | Action::CatchUp) {
            plan.receipt.result = result;
            return Ok(plan);
        }
        if state.review.contains_key("review_issue_id") {
            return Err(Refusal::new("no_change", "No changes yet"));
        }
    }
    let rule = index.map(|idx| &rules[idx]);
    let mut audit = context.audit_row("rule");
    audit.extend([
        ("rule_action".into(), json!(action)),
        ("request_id".into(), json!(context.operation_id)),
        ("request_hash".into(), json!(op.request_hash)),
        ("rule_changes".into(), json!(changes)),
    ]);
    audit.extend(state.context_fields);
    audit.extend(state.review);
    if let Some(rule) = rule {
        audit.insert("rule_id".into(), rule["id"].clone());
    }
    if !bill.is_null() {
        let mut doubts = vec![];
        if !check.is_null() {
            doubts.push(amount_doubt(&check));
        }
        let input = state.bill.as_ref().ok_or_else(missing_facts)?;
        let sources = bill["evidence"].as_array().ok_or_else(missing_facts)?;
        let files = if op.action == Action::BillRemoved {
            sources
                .iter()
                .map(|source| json!({"original_name": source, "filed_path": source}))
                .collect()
        } else {
            input.files.clone()
        };
        audit.extend([
            ("bill".into(), bill.clone()),
            ("text".into(), input.text.clone()),
            ("files".into(), json!(files)),
            ("doubts".into(), json!(doubts)),
        ]);
        if !check.is_null() {
            audit.insert("amount_check".into(), check);
        }
        if op.action == Action::BillSaved {
            plan.evidence = input
                .copies
                .iter()
                .map(|copy| EvidenceOperation::Copy {
                    upload: copy.upload.clone(),
                    target: copy.target.clone(),
                })
                .collect();
            let rule = rule.ok_or_else(missing_facts)?;
            let total = format!(
                "{} {}",
                string(&bill["amount"]),
                state.ledger.commodity(rule)
            );
            let evidence = sources
                .iter()
                .filter_map(Value::as_str)
                .collect::<Vec<_>>()
                .join(", ");
            let message = [
                format!("Record {} bill via dashboard", string(&rule["description"])),
                String::new(),
                format!("Typed: {}", input.text),
                format!(
                    "Saved: {}",
                    context.saved_local.as_deref().ok_or_else(missing_facts)?
                ),
                format!(
                    "Bill: {total}, pay by {}",
                    bill["pay-by"].as_str().unwrap_or("none")
                ),
                format!(
                    "Evidence: {}",
                    if evidence.is_empty() {
                        "none"
                    } else {
                        &evidence
                    }
                ),
                format!(
                    "Agent doubts: {}",
                    doubts.first().map_or("none", String::as_str)
                ),
                format!("Draft: {}", context.operation_id),
                format!("Added-by: user (bill, rule {})", string(&rule["id"])),
            ]
            .join("\n");
            plan.message = Some(message);
            result.as_object_mut().ok_or_else(missing_facts)?.extend([
                ("outcome".into(), json!("bill")),
                ("rule_id".into(), rule["id"].clone()),
                ("description".into(), rule["description"].clone()),
                ("bill".into(), bill.clone()),
                ("sources".into(), bill["evidence"].clone()),
                ("total".into(), json!(total)),
            ]);
        }
    }
    if plan.message.is_none() {
        plan.message = Some(format!(
            "Rules: {action}\n\nRule operation: {}\nAudit: {}\nAdded-by: user (rule operation)",
            context.operation_id, context.audit_id
        ));
    }
    result["action"] = json!(action);
    result["audit_id"] = json!(context.audit_id);
    plan.receipt.result = result;
    plan.audit.push(Value::Object(audit));
    plan.documents = snapshot.documents;
    plan.documents.insert(FORECAST.into(), json!(rules));
    Ok(plan)
}

fn unknown_rule() -> Refusal {
    Refusal::new("unknown_rule", "Unknown rule")
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOVEMBER: &str = "2026-11-30";
    const DECEMBER: &str = "2026-12-31";
    const JANUARY: &str = "2027-01-31";

    fn due(date: &str) -> Value {
        json!({"date": date, "schedule": {"every": "month", "from": date, "interval": 1, "anchor-day": 31}})
    }

    fn rule(date: &str) -> Value {
        let mut rule = new_rule();
        rule["id"] = json!("rule");
        rule["description"] = json!("Willow club");
        rule["date"] = json!(date);
        rule["schedule"] = due(date)["schedule"].clone();
        rule
    }

    fn act(
        action: &str,
        rule: &Value,
        (from, to): (&str, &str),
        paid: &[&str],
        stale: bool,
    ) -> Result<Plan, Refusal> {
        let actual: Vec<_> = paid
            .iter()
            .map(|date| json!({"id": date, "rule": {"id": "rule", "occurrence": date}}))
            .collect();
        let operation = json!({"action": action, "rule_id": "rule", "selected_ids": null,
                               "request_hash": "hash", "day": "2026-12-31", "stale": stale});
        let snapshot = json!({"versions": {}, "documents": {}, "rules": {
            "ledger": {"actual": actual, "rules": [rule], "accounts": {}, "points": [], "words": {}},
            "form": null, "used_ids": [], "context_fields": {}, "review": {},
            "skip": {"from": due(from), "to": due(to)},
        }});
        let context = json!({"time": "2026-12-31T10:00:00+00:00", "actor": "user",
                             "operation_id": "operation", "audit_id": "audit"});
        plan(
            serde_json::from_value(operation).unwrap(),
            serde_json::from_value(snapshot).unwrap(),
            serde_json::from_value(context).unwrap(),
        )
    }

    fn refused(result: Result<Plan, Refusal>) -> &'static str {
        result.expect_err("a refusal").code
    }

    #[test]
    fn a_skip_moves_only_the_due_date_and_undo_returns_it() {
        let before = rule(DECEMBER);
        let skip = (DECEMBER, JANUARY);
        let plan = act("skipped", &before, skip, &[NOVEMBER], false).unwrap();
        let after = rule(JANUARY);
        assert_eq!(
            plan.documents,
            Object::from_iter([(FORECAST.into(), json!([after]))])
        );
        assert_eq!(
            plan.message.as_deref().unwrap().lines().next(),
            Some("Rules: skipped")
        );
        let changes = json!([{"id": "rule", "before": before, "after": after}]);
        assert_eq!(plan.audit.len(), 1);
        assert_eq!(plan.audit[0]["rule_action"], "skipped");
        assert_eq!(plan.audit[0]["rule_changes"], changes);
        let plan = act("unskipped", &after, skip, &[NOVEMBER], false).unwrap();
        assert_eq!(plan.documents[FORECAST], json!([before]));
        assert_eq!(plan.audit[0]["rule_action"], "unskipped");
    }

    #[test]
    fn a_skip_needs_an_active_rule_without_a_bill_at_the_version_shown() {
        let skip = (DECEMBER, JANUARY);
        for (action, date) in [("skipped", DECEMBER), ("unskipped", JANUARY)] {
            for lifecycle in ["paused", "ended", "removed"] {
                let mut rule = rule(date);
                rule["lifecycle"] = json!(lifecycle);
                assert_eq!(
                    refused(act(action, &rule, skip, &[], false)),
                    "rule_lifecycle"
                );
            }
            let mut billed = rule(date);
            billed["bill"] = json!({"amount": "40.00", "occurrence": date});
            assert_eq!(
                refused(act(action, &billed, skip, &[], false)),
                "saved_bill"
            );
            assert_eq!(
                refused(act(action, &rule(date), skip, &[], true)),
                "stale_rule"
            );
        }
    }

    #[test]
    fn undo_is_refused_once_the_schedule_or_the_skipped_date_is_settled() {
        let skip = (DECEMBER, JANUARY);
        // A payment for the skipped date leaves the next due date alone.
        let paid = act("unskipped", &rule(JANUARY), skip, &[DECEMBER], false);
        assert_eq!(refused(paid), "skip_undo");
        // A later skip or payment moved the rule on.
        let later = act("unskipped", &rule("2027-02-28"), skip, &[], false);
        assert_eq!(refused(later), "skip_undo");
        // An edit kept the date and changed how often it repeats.
        let mut edited = rule(JANUARY);
        edited["schedule"]["interval"] = json!(3);
        assert_eq!(
            refused(act("unskipped", &edited, skip, &[], false)),
            "skip_undo"
        );
    }
}
