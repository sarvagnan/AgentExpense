//! Format 2 Add and correction plans from locked, checked inputs.

use std::collections::{BTreeMap, BTreeSet};

use serde::Deserialize;
use serde_json::{Map, Value, json};

use super::{Context, EvidenceOperation, Plan, Receipt, Refusal, Snapshot, missing_facts};

const ACCOUNTS: &str = "data/accounts.json";
const FORECAST: &str = "data/forecast.json";

type Object = Map<String, Value>;

#[derive(Debug, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Command {
    Add(Add),
    StageAdd(StageAdd),
    Edit(Edit),
    ApplyReceipt(Edit),
}

#[derive(Debug, Deserialize)]
pub struct Add {
    proposal_hash: String,
    prepared_hash: String,
    new_accounts: Vec<String>,
    required_accounts: Vec<String>,
    consent: Option<Consent>,
}

#[derive(Debug, Deserialize)]
struct Consent {
    proposal_hash: String,
    accounts: BTreeSet<String>,
}

#[derive(Debug, Deserialize)]
pub struct StageAdd {
    path: String,
    entry: Object,
}

#[derive(Debug, Deserialize)]
pub struct Edit {
    entry_id: String,
    request_hash: String,
    proposal_hash: String,
    new_accounts: Vec<String>,
    approved_accounts: BTreeSet<String>,
    reason: String,
    actor: String,
    trailer: Option<String>,
    receipt: Option<Value>,
    review: Object,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum State {
    Add(AddState),
    Correction(CorrectionState),
}

#[derive(Debug, Deserialize)]
pub struct AddState {
    entry: Object,
    audit: Object,
    payment: Payment,
    copies: Vec<Copy>,
    questions: Vec<Question>,
    doubts: Vec<String>,
    model: String,
    effort: String,
    declarations_changed: bool,
    recurring: RuleEffects,
}

#[derive(Debug, Deserialize)]
struct Payment {
    total: String,
    payment_account: String,
}

#[derive(Debug, Deserialize)]
struct Question {
    question: String,
    answer: String,
}

#[derive(Debug, Deserialize)]
struct RuleEffects {
    result: Value,
    bill_event: Option<BillEvent>,
}

#[derive(Debug, Deserialize)]
struct BillEvent {
    id: String,
    time: String,
    request_hash: String,
}

#[derive(Debug, Deserialize)]
struct Copy {
    upload: String,
    target: String,
}

#[derive(Debug, Deserialize)]
struct Move {
    source: String,
    target: String,
}

#[derive(Debug, Deserialize)]
pub struct CorrectionState {
    before: Object,
    after: Object,
    proposal: Value,
    copies: Vec<Copy>,
    moves: Vec<Move>,
    original_documents: Object,
    rule_result: RuleResult,
    rule_changes: Value,
}

#[derive(Debug, Deserialize, serde::Serialize)]
struct RuleResult {
    status: String,
    description: Option<String>,
    next_due: Option<String>,
}

pub(super) fn plan(
    command: Command,
    snapshot: Snapshot,
    context: Context,
) -> Result<Plan, Refusal> {
    match command {
        Command::Add(add) => add_plan(add, snapshot, context),
        Command::StageAdd(add) => stage_plan(add, snapshot, context),
        Command::Edit(edit) => edit_plan(edit, false, snapshot, context),
        Command::ApplyReceipt(edit) => edit_plan(edit, true, snapshot, context),
    }
}

fn stage_plan(add: StageAdd, mut snapshot: Snapshot, context: Context) -> Result<Plan, Refusal> {
    let mut entry = add.entry;
    let id = context
        .new_ids
        .get("entry")
        .and_then(|ids| ids.first())
        .ok_or_else(missing_facts)?;
    entry.insert("id".into(), json!(id));
    let rows = snapshot
        .documents
        .get_mut(&add.path)
        .and_then(Value::as_array_mut)
        .ok_or_else(missing_facts)?;
    insert_entry(rows, entry, None)?;
    let result = json!({"entry_id": id});
    let mut plan = base_plan(snapshot, context, result);
    plan.documents.retain(|path, _| path == &add.path);
    Ok(plan)
}

fn add_plan(add: Add, mut snapshot: Snapshot, context: Context) -> Result<Plan, Refusal> {
    if add.prepared_hash != add.proposal_hash {
        return Err(Refusal::new(
            "stale_proposal",
            "The form changed; check it again",
        ));
    }
    if !add.required_accounts.is_empty()
        && !add.consent.is_some_and(|consent| {
            consent.proposal_hash == add.proposal_hash
                && add
                    .required_accounts
                    .iter()
                    .all(|account| consent.accounts.contains(account))
        })
    {
        return Err(Refusal::new(
            "account_consent",
            "Approve the exact proposal before creating these accounts",
        ));
    }
    let Some(State::Add(state)) = snapshot.add_edit.take() else {
        return Err(missing_facts());
    };
    let id = text(&state.entry, "id")?;
    let date = text(&state.entry, "date")?;
    let description = text(&state.entry, "description")?;
    let evidence: Vec<String> = list(&state.entry, "evidence")?
        .iter()
        .map(|path| path.as_str().map(str::to_owned).ok_or_else(missing_facts))
        .collect::<Result<_, _>>()?;
    let mut audit = state.audit;
    let mut result = json!({
        "outcome": "ready", "entry_id": id, "description": description,
        "new_accounts": add.new_accounts, "sources": evidence,
        "total": state.payment.total, "payment_account": state.payment.payment_account
    });
    let recurring = state
        .recurring
        .result
        .as_object()
        .ok_or_else(missing_facts)?;
    let rule_changes = list(recurring, "rule_changes")?;
    if recurring.get("rule").is_some_and(|rule| !rule.is_null())
        || !list(recurring, "resume_rules")?.is_empty()
    {
        let result = result.as_object_mut().ok_or_else(missing_facts)?;
        result.extend(recurring.clone());
        result.insert(
            "weekly_review_note".into(),
            json!("The weekly review will look at this payment."),
        );
        result.insert("audit_id".into(), json!(context.audit_id));
        audit.insert("rule_changes".into(), json!(rule_changes));
    }
    if let Some(usual) = audit.get("usual_payment") {
        result["usual_payment"] = usual.clone();
    }
    audit.insert("entry_id".into(), json!(id));
    let files: Vec<Value> = list(&audit, "files")?
        .iter()
        .enumerate()
        .map(|(index, file)| {
            let mut file = json!({"original_name": file["original_name"]});
            if let Some(path) = evidence.get(index) {
                file["filed_path"] = json!(path);
            }
            file
        })
        .collect();
    audit.insert("files".into(), json!(files));

    let total = if state.payment.total.is_empty() && !state.payment.payment_account.is_empty() {
        "none"
    } else {
        &state.payment.total
    };
    let mut lines = vec![
        format!("Add {description} via dashboard"),
        String::new(),
        format!("Typed: {}", json_text(audit.get("text"))?),
        format!(
            "Saved: {}",
            context.saved_local.as_deref().ok_or_else(missing_facts)?
        ),
        format!("Total: {total}, {}", state.payment.payment_account),
        format!("Evidence: {}", evidence.join(", ")),
    ];
    for question in state.questions {
        lines.push(format!(
            "Asked: {} Answered: {}",
            json!(question.question),
            json!(question.answer)
        ));
    }
    lines.extend([
        format!(
            "Agent doubts: {}",
            or_none(
                state
                    .doubts
                    .join("; ")
                    .replace('\n', "\\n")
                    .replace('\r', "\\r")
            )
        ),
        format!("New accounts: {}", or_none(add.new_accounts.join(", "))),
        format!("Draft: {}", context.operation_id),
        if let Some(usual) = audit.get("usual_payment").and_then(Value::as_object) {
            format!(
                "Added-by: user (usual payment, rule {})",
                text(usual, "rule_id")?
            )
        } else if let Some(finished_by) = audit.get("finished_by").and_then(Value::as_object) {
            let reason = text(finished_by, "reason")?
                .replace('\n', "\\n")
                .replace('\r', "\\r");
            format!("Added-by: user (finished by hand: {reason})")
        } else {
            format!(
                "Added-by: dashboard agent ({}, {})",
                state.model, state.effort
            )
        },
    ]);

    let expense_path = expense_path(date)?;
    snapshot.documents.retain(|path, _| {
        path == &expense_path
            || (path == ACCOUNTS && state.declarations_changed)
            || (path == FORECAST && !rule_changes.is_empty())
    });
    let rows = snapshot
        .documents
        .get_mut(&expense_path)
        .and_then(Value::as_array_mut)
        .ok_or_else(missing_facts)?;
    insert_entry(rows, state.entry, None)?;
    let paid_bill = state.recurring.bill_event.map(|bill| {
        json!({
            "version": 1, "id": bill.id, "kind": "rule", "time": bill.time,
            "rule_action": "bill-paid", "rule_id": recurring["rule"]["id"],
            "request_id": context.operation_id, "request_hash": bill.request_hash,
            "rule_changes": rule_changes, "bill": recurring["paid_bill"],
            "text": audit["text"], "files": audit["files"], "doubts": audit["doubts"],
            "entry_id": audit["entry_id"],
        })
    });
    let mut plan = base_plan(snapshot, context, result);
    plan.message = Some(lines.join("\n"));
    plan.evidence = copies(state.copies).collect();
    plan.audit.push(Value::Object(audit));
    plan.audit.extend(paid_bill);
    Ok(plan)
}

fn edit_plan(
    edit: Edit,
    is_receipt: bool,
    mut snapshot: Snapshot,
    context: Context,
) -> Result<Plan, Refusal> {
    if edit.new_accounts.iter().collect::<BTreeSet<_>>() != edit.approved_accounts.iter().collect()
    {
        return Err(Refusal::new(
            "account_consent",
            "Tick every new account before correcting",
        ));
    }
    let Some(State::Correction(state)) = snapshot.add_edit.take() else {
        return Err(missing_facts());
    };
    let changed: Vec<_> = state
        .before
        .keys()
        .chain(state.after.keys())
        .collect::<BTreeSet<_>>()
        .into_iter()
        .filter(|key| state.before.get(*key) != state.after.get(*key))
        .collect();
    if changed.is_empty() && (!is_receipt || !edit.review.is_empty()) {
        return Err(Refusal::new("no_change", "No changes yet"));
    }
    let description = text(&state.after, "description")?;
    let result = json!({
        "entry_id": edit.entry_id, "description": description,
        "sources": state.after["evidence"], "rule": state.rule_result, "changed": changed,
    });
    let mut audit = context.audit_row("correction");
    audit.extend([
        ("entry_id".into(), json!(edit.entry_id)),
        ("operation_id".into(), json!(context.operation_id)),
        ("request_hash".into(), json!(edit.request_hash)),
        ("before".into(), json!(&state.before)),
        ("after".into(), json!(&state.after)),
        ("changed_fields".into(), json!(changed)),
        ("reason".into(), json!(edit.reason)),
        ("actor".into(), json!(edit.actor)),
        ("result".into(), result.clone()),
        ("rule_changes".into(), state.rule_changes),
    ]);
    if let Some(receipt) = edit.receipt {
        audit.insert("receipt".into(), receipt);
    }
    audit.extend(edit.review);
    if !edit.new_accounts.is_empty() {
        audit.insert("proposal".into(), state.proposal);
        audit.insert(
            "account_consent".into(),
            json!({
                "proposal_hash": edit.proposal_hash,
                "accounts": edit.new_accounts,
                "method": "hand-ticks",
            }),
        );
    }

    let changes = changed
        .iter()
        .map(|key| {
            Ok(format!(
                "{key}: {} → {}",
                json_text(state.before.get(*key))?,
                json_text(state.after.get(*key))?
            ))
        })
        .collect::<Result<Vec<_>, Refusal>>()?;
    let evidence = state
        .copies
        .iter()
        .map(|copy| copy.target.as_str())
        .chain(state.moves.iter().map(|item| item.target.as_str()))
        .collect::<Vec<_>>();
    let rule = &state.rule_result;
    let rule_text = if rule.status == "none" {
        "none".into()
    } else {
        format!(
            "{}: {}; next due {}",
            rule.status,
            rule.description.as_deref().unwrap_or("None"),
            rule.next_due.as_deref().unwrap_or("None")
        )
    };
    let message = [
        format!("Edit {description} via dashboard"),
        String::new(),
        format!("Entry: {}", edit.entry_id),
        format!("Changed: {}", changes.join("; ")),
        format!("Reason: {}", json!(edit.reason)),
        format!("Rule: {rule_text}"),
        format!("Evidence: {}", or_none(evidence.join(", "))),
        format!("Draft: {}", context.operation_id),
        edit.trailer
            .filter(|trailer| !trailer.is_empty())
            .unwrap_or_else(|| "Added-by: user (correction)".into()),
    ];
    replace_expense(
        &mut snapshot.documents,
        &state.original_documents,
        state.before,
        state.after,
    )?;
    snapshot
        .documents
        .retain(|path, value| state.original_documents.get(path) != Some(value));
    let mut plan = base_plan(snapshot, context, result);
    plan.message = Some(message.join("\n"));
    plan.receipt.request_hash = Some(edit.request_hash);
    plan.receipt.result["audit_id"] = json!(audit["id"]);
    plan.audit.push(Value::Object(audit));
    plan.evidence = copies(state.copies)
        .chain(state.moves.into_iter().map(|item| EvidenceOperation::Move {
            source: item.source,
            target: item.target,
        }))
        .collect();
    Ok(plan)
}

fn expense_path(date: &str) -> Result<String, Refusal> {
    let year = date.get(..4).ok_or_else(missing_facts)?;
    Ok(format!("data/expenses/{year}.json"))
}

fn insert_entry(rows: &mut Vec<Value>, entry: Object, index: Option<usize>) -> Result<(), Refusal> {
    let day = text(&entry, "date")?;
    let index = index.unwrap_or_else(|| {
        rows.iter()
            .position(|row| row["date"].as_str().is_some_and(|date| date > day))
            .unwrap_or(rows.len())
    });
    rows.insert(index, Value::Object(entry));
    Ok(())
}

fn replace_expense(
    documents: &mut Object,
    original: &Object,
    before: Object,
    after: Object,
) -> Result<(), Refusal> {
    let id = text(&before, "id")?;
    let old_date = text(&before, "date")?;
    let new_date = text(&after, "date")?;
    let old_path = expense_path(old_date)?;
    let new_path = expense_path(new_date)?;
    let mut old_rows = list(original, &old_path)?.to_vec();
    let old_index = old_rows
        .iter()
        .position(|row| row["id"].as_str() == Some(id))
        .ok_or_else(missing_facts)?;
    old_rows.remove(old_index);
    if old_path == new_path {
        let index = (old_date == new_date).then_some(old_index);
        insert_entry(&mut old_rows, after, index)?;
        documents.insert(old_path, json!(old_rows));
    } else {
        let mut new_rows = original
            .get(&new_path)
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default();
        insert_entry(&mut new_rows, after, None)?;
        documents.insert(old_path, json!(old_rows));
        documents.insert(new_path, json!(new_rows));
    }
    Ok(())
}

fn base_plan(snapshot: Snapshot, context: Context, result: Value) -> Plan {
    Plan {
        versions: snapshot.versions,
        documents: snapshot.documents,
        text_files: BTreeMap::new(),
        audit: vec![],
        message: None,
        evidence: vec![],
        receipt: Receipt {
            operation_id: context.operation_id,
            request_hash: None,
            result,
        },
        actor: context.actor,
        time: context.time,
    }
}

fn copies(items: Vec<Copy>) -> impl Iterator<Item = EvidenceOperation> {
    items.into_iter().map(|item| EvidenceOperation::Copy {
        upload: item.upload,
        target: item.target,
    })
}

fn text<'a>(object: &'a Object, key: &str) -> Result<&'a str, Refusal> {
    object
        .get(key)
        .and_then(Value::as_str)
        .ok_or_else(missing_facts)
}

fn list<'a>(object: &'a Object, key: &str) -> Result<&'a [Value], Refusal> {
    object
        .get(key)
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .ok_or_else(missing_facts)
}

fn json_text(value: Option<&Value>) -> Result<String, Refusal> {
    serde_json::to_string(value.unwrap_or(&Value::Null)).map_err(|_| missing_facts())
}

fn or_none(value: String) -> String {
    if value.is_empty() {
        "none".into()
    } else {
        value
    }
}
