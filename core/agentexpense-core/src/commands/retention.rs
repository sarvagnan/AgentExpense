//! W4 retention commands.

use std::collections::{BTreeMap, HashSet};
use std::path::Path;

use indexmap::IndexMap;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};

use super::{
    Context, EvidenceOperation, Plan, Receipt, Refusal, Snapshot, missing_facts, settings_plan,
};

const RULES: &str = "data/forecast.json";
const TRASH: &str = "data/trash.json";

#[derive(Debug, Deserialize)]
#[serde(rename_all = "snake_case", tag = "action")]
pub enum Command {
    Delete {
        entry_id: Value,
        version: Value,
        #[serde(flatten)]
        request: Request,
    },
    Restore {
        item_id: Value,
        #[serde(flatten)]
        request: Request,
    },
    Remove {
        items: Value,
        #[serde(flatten)]
        request: Request,
    },
    QueueDiscard {
        item_id: Value,
        #[serde(flatten)]
        request: Request,
    },
    QueueRestore {
        item_id: Value,
        #[serde(flatten)]
        request: Request,
    },
    SetTimeLimits {
        limits: Limits,
        confirmation_token: Option<Value>,
        reason: String,
        request_hash: String,
    },
}

#[derive(Debug, Deserialize)]
pub struct Request {
    reason: String,
    request_hash: String,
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

/// The caller supplies history, expiry and coverage facts from the existing
/// checked preview. Confirmation is decided against those facts in the planner.
#[derive(Debug, Deserialize)]
#[serde(untagged)]
pub enum State {
    Settings(Preview),
    Write(Facts),
}

#[derive(Debug, Deserialize)]
pub struct Preview {
    pub before: Value,
    pub after: Limits,
    pub remove_now: Vec<Value>,
    pub move_to_trash: Vec<Value>,
    pub deletable_again: Vec<Value>,
    pub confirmation_token: Option<String>,
}

/// Filesystem and history facts are read under the ledger's writer lock.
#[derive(Debug, Deserialize)]
#[serde(rename_all = "snake_case", tag = "kind")]
pub enum Facts {
    Delete(DeleteFacts),
    Restore(RestoreFacts),
    Remove {
        selection_valid: bool,
        listing: Vec<ListedItem>,
        trash_files: FileChecks,
        bill_files: Vec<BillFile>,
    },
    Queue {
        item: Option<QueueItem>,
        statements_available: bool,
        discard_until: String,
    },
}

#[derive(Debug, Deserialize)]
pub struct DeleteFacts {
    current_version: Option<String>,
    added_at: Option<String>,
    expired: bool,
    coverage: Option<String>,
    files: FileChecks,
    paired_rule: Option<Value>,
    paid_bill: Option<Value>,
    /// Where the rule returns when the owner chose this payment's due date.
    #[serde(default)]
    due: Option<String>,
    estimate: Option<Estimate>,
    receipt_readings: Vec<Reading>,
}

#[derive(Debug, Deserialize)]
pub struct RestoreFacts {
    coverage: Option<String>,
    files: FileChecks,
    paired_rule: Option<Value>,
    paid_bill: Option<Value>,
    estimate: Option<Estimate>,
}

type FileChecks = BTreeMap<String, Option<String>>;
type Documents = Map<String, Value>;

#[derive(Debug, Deserialize)]
pub struct Estimate {
    postings: Vec<String>,
}

#[derive(Debug, Deserialize)]
pub struct Reading {
    id: String,
    receipt_reading: Map<String, Value>,
}

#[derive(Debug, Deserialize)]
pub struct BillFile {
    path: String,
    error: Option<String>,
}

#[derive(Debug, Deserialize, Serialize)]
pub struct ListedItem {
    id: String,
    kind: ItemKind,
    #[serde(flatten)]
    details: Map<String, Value>,
}

#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ItemKind {
    Entry,
    Queue,
    Statement,
}

#[derive(Debug, Deserialize)]
pub struct QueueItem {
    kind: ItemKind,
    record: Value,
}

/// An intent to publish only after the verified audit commit is durable.
#[derive(Debug, Serialize)]
pub struct RuntimeOperation {
    id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    kind: Option<ItemKind>,
    #[serde(flatten)]
    change: RuntimeChange,
}

#[derive(Debug, Serialize)]
#[serde(untagged)]
enum RuntimeChange {
    Update {
        values: Map<String, Value>,
        #[serde(skip_serializing_if = "Vec::is_empty")]
        remove_keys: Vec<&'static str>,
    },
    Remove {
        remove: bool,
    },
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "kebab-case")]
struct TrashItem {
    id: String,
    entry: Value,
    removed_at: String,
    added_at: Option<String>,
    reason: String,
    index: usize,
    files: Vec<TrashFile>,
    kept: Vec<KeptFile>,
    rule_changes: Vec<RuleChange>,
    duplicate_links: Map<String, Value>,
}

#[derive(Deserialize, Serialize)]
struct TrashFile {
    original: String,
    stored: String,
}

#[derive(Deserialize, Serialize)]
struct KeptFile {
    path: String,
    citations: usize,
}

#[derive(Deserialize, Serialize)]
struct RuleChange {
    id: String,
    before: Value,
    after: Value,
}

struct Outcome {
    action: &'static str,
    title: String,
    selected: Vec<String>,
    details: Value,
    result: Value,
    trailer: Vec<String>,
    evidence: Vec<EvidenceOperation>,
    runtime: Vec<RuntimeOperation>,
}

impl Outcome {
    fn new(
        action: &'static str,
        title: String,
        selected: Vec<String>,
        details: Value,
        result: Value,
    ) -> Self {
        Self {
            action,
            title,
            selected,
            details,
            result,
            trailer: vec![],
            evidence: vec![],
            runtime: vec![],
        }
    }
}

pub(super) fn plan(
    command: Command,
    snapshot: Snapshot,
    context: Context,
) -> Result<Plan, Refusal> {
    match command {
        Command::SetTimeLimits {
            limits,
            confirmation_token,
            reason,
            request_hash,
        } => plan_settings(
            limits,
            confirmation_token,
            reason,
            request_hash,
            snapshot,
            context,
        ),
        command => plan_write(command, snapshot, context),
    }
}

fn plan_settings(
    limits: Limits,
    confirmation_token: Option<Value>,
    reason: String,
    request_hash: String,
    mut snapshot: Snapshot,
    context: Context,
) -> Result<Plan, Refusal> {
    if !limits.valid() {
        return Err(Refusal::new(
            "invalid_limits",
            "Choose one of the offered time limits",
        ));
    }
    let Some(State::Settings(state)) = snapshot.retention.take() else {
        return Err(missing_facts());
    };
    if state.after != limits {
        return Err(missing_facts());
    }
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

fn plan_write(command: Command, mut snapshot: Snapshot, context: Context) -> Result<Plan, Refusal> {
    let Some(State::Write(facts)) = snapshot.retention.take() else {
        return Err(missing_facts());
    };
    let mut documents = snapshot.documents.clone();
    let (mut outcome, request) = match (command, facts) {
        (
            Command::Delete {
                entry_id,
                version,
                request,
            },
            Facts::Delete(facts),
        ) => (
            delete(
                &mut documents,
                &entry_id,
                &version,
                facts,
                &request,
                &context,
            )?,
            request,
        ),
        (Command::Restore { item_id, request }, Facts::Restore(facts)) => {
            (restore(&mut documents, &item_id, facts)?, request)
        }
        (
            Command::Remove { items, request },
            Facts::Remove {
                selection_valid,
                listing,
                trash_files,
                bill_files,
            },
        ) => (
            remove(
                &mut documents,
                items,
                selection_valid,
                listing,
                &trash_files,
                bill_files,
            )?,
            request,
        ),
        (
            Command::QueueDiscard { item_id, request },
            Facts::Queue {
                item,
                statements_available,
                discard_until,
            },
        ) => (
            queue(
                &item_id,
                item,
                statements_available,
                Some(discard_until),
                &request,
                &context,
            )?,
            request,
        ),
        (
            Command::QueueRestore { item_id, request },
            Facts::Queue {
                item,
                statements_available,
                ..
            },
        ) => (
            queue(
                &item_id,
                item,
                statements_available,
                None,
                &request,
                &context,
            )?,
            request,
        ),
        _ => return Err(missing_facts()),
    };

    let saved = context.saved_local.as_deref().ok_or_else(missing_facts)?;
    let selected = outcome.selected.join(", ");
    let entry = outcome.result["entry_id"].as_str().unwrap_or(&selected);
    let mut message = vec![
        outcome.title,
        String::new(),
        format!("Saved: {saved}"),
        format!("Entry: {}", or_none(entry)),
        format!("Reason: {}", json!(request.reason)),
    ];
    message.extend(outcome.trailer);
    message.extend([
        format!("Draft: {}", context.operation_id),
        "Added-by: user (retention)".into(),
    ]);
    outcome
        .details
        .as_object_mut()
        .ok_or_else(missing_facts)?
        .entry("reason")
        .or_insert_with(|| json!(request.reason));
    let mut audit = context.audit_row("retention");
    audit.extend([
        ("retention_action".into(), json!(outcome.action)),
        ("operation_id".into(), json!(context.operation_id)),
        ("request_hash".into(), json!(request.request_hash)),
        ("selected".into(), json!(outcome.selected)),
        ("details".into(), outcome.details),
        ("result".into(), outcome.result.clone()),
        ("client_time".into(), json!(context.client_time)),
        ("client_zone".into(), json!(context.client_zone)),
    ]);
    documents.retain(|path, value| snapshot.documents.get(path) != Some(value));
    let mut plan = Plan::new(snapshot.versions, &context, outcome.result);
    plan.documents = documents;
    plan.audit.push(Value::Object(audit));
    plan.message = Some(message.join("\n"));
    plan.evidence = outcome.evidence;
    plan.runtime = outcome.runtime;
    plan.receipt.request_hash = Some(request.request_hash);
    Ok(plan)
}

fn or_none(value: &str) -> &str {
    if value.is_empty() { "none" } else { value }
}

fn text(value: &Value) -> Result<&str, Refusal> {
    value.as_str().ok_or_else(missing_facts)
}

fn list(value: &Value) -> Result<&[Value], Refusal> {
    value
        .as_array()
        .map(Vec::as_slice)
        .ok_or_else(missing_facts)
}

fn list_mut(value: &mut Value) -> Result<&mut Vec<Value>, Refusal> {
    value.as_array_mut().ok_or_else(missing_facts)
}

fn expense_year(path: &str) -> bool {
    path.starts_with("data/expenses/") && path.ends_with(".json")
}

fn year_path(entry: &Value) -> Result<String, Refusal> {
    let year = text(&entry["date"])?.get(..4).ok_or_else(missing_facts)?;
    Ok(format!("data/expenses/{year}.json"))
}

fn entries(documents: &Documents) -> impl Iterator<Item = &Value> {
    documents
        .iter()
        .filter(|(path, _)| expense_year(path))
        .filter_map(|(_, rows)| rows.as_array())
        .flatten()
}

fn entries_mut(documents: &mut Documents) -> impl Iterator<Item = &mut Value> {
    documents
        .iter_mut()
        .filter(|(path, _)| expense_year(path))
        .filter_map(|(_, rows)| rows.as_array_mut())
        .flatten()
}

fn rules(documents: &Documents) -> Result<&[Value], Refusal> {
    list(documents.get(RULES).ok_or_else(missing_facts)?)
}

fn rule_mut<'a>(
    documents: &'a mut Documents,
    link: &Value,
) -> Result<Option<&'a mut Value>, Refusal> {
    Ok(
        list_mut(documents.get_mut(RULES).ok_or_else(missing_facts)?)?
            .iter_mut()
            .find(|rule| !link.is_null() && rule["id"] == link["id"]),
    )
}

fn check_file(checks: &FileChecks, path: &str) -> Result<(), Refusal> {
    match checks.get(path).ok_or_else(missing_facts)? {
        Some(message) => Err(Refusal::new("unsafe_evidence", message)),
        None => Ok(()),
    }
}

fn bill_paths(entry: &Value) -> Result<Vec<&str>, Refusal> {
    Ok(list(&entry["evidence"])?
        .iter()
        .map(text)
        .collect::<Result<Vec<_>, _>>()?
        .into_iter()
        .filter(|source| source.starts_with("Bills/"))
        .collect())
}

fn delete(
    documents: &mut Documents,
    entry_id: &Value,
    version: &Value,
    facts: DeleteFacts,
    request: &Request,
    context: &Context,
) -> Result<Outcome, Refusal> {
    let entry = entries(documents)
        .find(|entry| entry["id"] == *entry_id)
        .filter(|_| {
            facts
                .current_version
                .as_deref()
                .is_some_and(|hash| version.as_str() == Some(hash))
        })
        .cloned()
        .ok_or_else(|| {
            Refusal::new(
                "stale_entry",
                "This entry changed since the form opened. Reopen it and check the saved entry.",
            )
        })?;
    let sources = bill_paths(&entry)?;
    for source in &sources {
        check_file(&facts.files, source)?;
    }
    if let Some(reason) = facts.coverage {
        return Err(Refusal::new("statement_coverage", reason));
    }
    if facts.added_at.is_none() {
        return Err(Refusal::new(
            "unknown_addition",
            "The addition time is unknown. Entries from the first ledger commit cannot be deleted.",
        ));
    }
    if facts.expired {
        return Err(Refusal::new(
            "delete_window_closed",
            "The Delete window has passed.",
        ));
    }

    let rows = list_mut(
        documents
            .get_mut(&year_path(&entry)?)
            .ok_or_else(missing_facts)?,
    )?;
    let index = rows
        .iter()
        .position(|row| row["id"] == *entry_id)
        .ok_or_else(missing_facts)?;
    rows.remove(index);
    let link = &entry["rule"];
    let mut rule_changes = vec![];
    let mut rule_date = "none".to_owned();
    for (link, bill, estimate) in std::iter::once((link, facts.paid_bill, facts.estimate))
        .chain(facts.paired_rule.as_ref().map(|other| (other, None, None)))
    {
        let other_payment = entries(documents).any(|row| row["rule"] == *link);
        let Some(rule) = rule_mut(documents, link)? else {
            continue;
        };
        let before = rule.clone();
        if !other_payment {
            let next = match &facts.due {
                Some(due) if link == &entry["rule"] => due.clone(),
                _ => text(&rule["date"])?
                    .min(text(&link["occurrence"])?)
                    .to_owned(),
            };
            set_rule_date(rule, &next);
            let next = occurrence(rule, 0)?;
            set_rule_date(rule, &next);
            if let Some(bill) = bill {
                if !rule["bill"].is_null() && rule["bill"] != bill {
                    return Err(Refusal::new(
                        "newer_bill",
                        "A newer bill is saved; remove it before deleting this payment",
                    ));
                }
                let due = text(&bill["occurrence"])?;
                set_rule_date(rule, due);
                if occurrence(rule, 0)? != due {
                    let (_, _, day) = date_parts(due)?;
                    rule["schedule"]["anchor-day"] = json!(day);
                }
                rule["bill"] = bill;
            }
        }
        apply_estimate(rule, estimate)?;
        if link == &entry["rule"] {
            rule_date = text(&rule["date"])?.to_owned();
        }
        if before != *rule {
            rule_changes.push(RuleChange {
                id: text(&rule["id"])?.into(),
                before,
                after: rule.clone(),
            });
        }
    }

    let operation = &context.operation_id;
    let mut files = Vec::new();
    let mut kept = Vec::new();
    for source in sources {
        let citations = citations(documents, source)?;
        if citations > 0 {
            kept.push(KeptFile {
                path: source.into(),
                citations,
            });
        } else {
            let filename = Path::new(source)
                .file_name()
                .and_then(|name| name.to_str())
                .ok_or_else(missing_facts)?;
            files.push(TrashFile {
                original: source.into(),
                stored: format!("data/trash-files/{operation}/{}-{filename}", files.len()),
            });
        }
    }
    let mut duplicate_links = Map::new();
    for other in entries_mut(documents) {
        let identity = text(&other["id"])?.to_owned();
        let links = list_mut(&mut other["possible-duplicate-of"])?;
        if links.iter().any(|link| link["id"] == *entry_id) {
            duplicate_links.insert(identity, json!(links));
            links.retain(|link| link["id"] != *entry_id);
        }
    }
    let description = text(&entry["description"])?.to_owned();
    let item = TrashItem {
        id: operation.clone(),
        entry,
        removed_at: context.time.clone(),
        added_at: facts.added_at,
        reason: request.reason.clone(),
        index,
        files,
        kept,
        rule_changes,
        duplicate_links,
    };
    let details = json!(item);
    list_mut(documents.entry(TRASH).or_insert_with(|| json!([])))?.push(details.clone());
    let mut outcome = Outcome::new(
        "deleted",
        format!("Delete {description} via dashboard"),
        vec![text(entry_id)?.into()],
        details,
        json!({"item_id": operation, "entry_id": entry_id, "description": description}),
    );
    let moved = item
        .files
        .iter()
        .map(|file| file.original.as_str())
        .collect::<Vec<_>>()
        .join(", ");
    let kept = item
        .kept
        .iter()
        .map(|file| file.path.as_str())
        .collect::<Vec<_>>()
        .join(", ");
    outcome.trailer = vec![
        format!("Rule: {rule_date}"),
        format!("Files to Trash: {}", or_none(&moved)),
        format!("Files kept: {}", or_none(&kept)),
    ];
    outcome
        .evidence
        .extend(item.files.into_iter().map(|file| EvidenceOperation::Move {
            source: file.original,
            target: file.stored,
        }));
    outcome
        .runtime
        .extend(facts.receipt_readings.into_iter().map(|mut reading| {
            reading
                .receipt_reading
                .insert("state".into(), json!("cancelled"));
            reading
                .receipt_reading
                .insert("message".into(), json!("Entry moved to Trash."));
            RuntimeOperation {
                id: reading.id,
                kind: None,
                change: RuntimeChange::Update {
                    values: Map::from_iter([(
                        "receipt_reading".into(),
                        json!(reading.receipt_reading),
                    )]),
                    remove_keys: vec![],
                },
            }
        }));
    Ok(outcome)
}

fn citations(documents: &Documents, source: &str) -> Result<usize, Refusal> {
    let live = entries(documents)
        .filter(|row| has_source(&row["evidence"], source))
        .count();
    let bills = rules(documents)?
        .iter()
        .map(|rule| {
            usize::from(has_source(&rule["evidence"], source))
                + usize::from(has_source(&rule["bill"]["evidence"], source))
        })
        .sum::<usize>();
    let trashed = documents
        .get(TRASH)
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter(|item| has_source(&item["entry"]["evidence"], source))
        .count();
    Ok(live + bills + trashed)
}

fn has_source(value: &Value, source: &str) -> bool {
    value
        .as_array()
        .is_some_and(|sources| sources.iter().any(|value| value == source))
}

fn restore(
    documents: &mut Documents,
    item_id: &Value,
    facts: RestoreFacts,
) -> Result<Outcome, Refusal> {
    let (index, value) = documents
        .get(TRASH)
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .enumerate()
        .find(|(_, item)| item["id"] == *item_id)
        .ok_or_else(|| Refusal::new("missing_trash", "This entry is no longer in Trash"))?;
    let item: TrashItem = serde_json::from_value(value.clone()).map_err(|_| missing_facts())?;
    let entry = &item.entry;
    let identity = text(&entry["id"])?;
    let description = text(&entry["description"])?;
    let link = &entry["rule"];
    if let Some(reason) = facts.coverage {
        let rule_date = rules(documents)?
            .iter()
            .find(|rule| rule["id"] == link["id"])
            .and_then(|rule| rule["date"].as_str())
            .unwrap_or("none");
        let mut outcome = Outcome::new(
            "restore-refused",
            format!("Refuse restore {description} via dashboard"),
            vec![item.id.clone()],
            json!({"reason": reason, "entry": entry}),
            json!({"refused": true, "reason": reason, "item_id": item.id}),
        );
        outcome.trailer = vec![format!("Rule: {rule_date}"), "Files restored: none".into()];
        return Ok(outcome);
    }
    if entries(documents).any(|row| row["id"] == identity) {
        return Err(Refusal::new("entry_exists", "This entry already exists"));
    }

    let mut evidence = Vec::new();
    for file in &item.files {
        check_file(&facts.files, &file.stored)?;
        check_file(&facts.files, &file.original)?;
        evidence.push(EvidenceOperation::Move {
            source: file.stored.clone(),
            target: file.original.clone(),
        });
    }
    for file in &item.kept {
        check_file(&facts.files, &file.path)?;
    }

    // A rule can be deleted while its payment is in Trash. The entry keeps a link to a rule
    // that still exists: its own, or the second one of a combined payment.
    let (mut links, mut unlinked) = (vec![], vec![]);
    for link in std::iter::once(link).chain(&facts.paired_rule) {
        if link.is_null() {
        } else if rules(documents)?
            .iter()
            .any(|rule| rule["id"] == link["id"])
        {
            links.push(link.clone());
        } else {
            unlinked.push(text(&link["id"])?);
        }
    }
    let mut restored_entry = entry.clone();
    if !links.contains(link) {
        restored_entry["rule"] = links.first().cloned().unwrap_or_default();
    }
    let rows = list_mut(
        documents
            .entry(year_path(entry)?)
            .or_insert_with(|| json!([])),
    )?;
    let date = &entry["date"];
    let first = rows
        .iter()
        .take_while(|row| row["date"].as_str() < date.as_str())
        .count();
    let last = first
        + rows[first..]
            .iter()
            .take_while(|row| row["date"] == *date)
            .count();
    rows.insert(item.index.clamp(first, last), restored_entry.clone());

    let live = entries(documents)
        .map(|row| text(&row["id"]).map(str::to_owned))
        .collect::<Result<HashSet<_>, _>>()?;
    for other in entries_mut(documents) {
        if let Some(links) = item.duplicate_links.get(text(&other["id"])?) {
            let merged = list(&other["possible-duplicate-of"])?
                .iter()
                .chain(list(links)?)
                .filter_map(|link| {
                    let id = link["id"].as_str()?;
                    live.contains(id).then_some((id, link))
                })
                .collect::<BTreeMap<_, _>>();
            other["possible-duplicate-of"] = json!(merged.values().collect::<Vec<_>>());
        }
    }

    let mut rule_changes = vec![];
    let mut rule_dates: Vec<String> = unlinked
        .iter()
        .map(|id| format!("unlinked missing rule {id}"))
        .collect();
    let (mut paid_bill, mut estimate) = (facts.paid_bill, facts.estimate);
    for link in &links {
        let (bill, estimate) = if link == &entry["rule"] {
            (paid_bill.take(), estimate.take())
        } else {
            (None, None)
        };
        let through = entries(documents)
            .filter(|row| row["rule"]["id"] == link["id"])
            .filter_map(|row| row["rule"]["occurrence"].as_str())
            .chain(link["occurrence"].as_str())
            .max()
            .ok_or_else(missing_facts)?
            .to_owned();
        let rule = rule_mut(documents, link)?.ok_or_else(missing_facts)?;
        let before = rule.clone();
        if bill.as_ref() == Some(&rule["bill"]) {
            rule["bill"] = Value::Null;
        }
        let restore_schedule = item
            .rule_changes
            .iter()
            .find(|change| change.id == rule["id"])
            .filter(|change| {
                !change.before.is_null()
                    && !change.after.is_null()
                    && rule["bill"].is_null()
                    && rule["schedule"] == change.after["schedule"]
            });
        if let Some(change) = restore_schedule {
            rule["date"] = change.before["date"].clone();
            rule["schedule"] = change.before["schedule"].clone();
        } else if text(&rule["date"])? <= through.as_str() {
            advance(rule, &through)?;
        }
        apply_estimate(rule, estimate)?;
        if link == &restored_entry["rule"] {
            rule_dates.insert(0, text(&rule["date"])?.into());
        }
        if before != *rule {
            rule_changes.push(RuleChange {
                id: text(&rule["id"])?.into(),
                before,
                after: rule.clone(),
            });
        }
    }

    list_mut(documents.get_mut(TRASH).ok_or_else(missing_facts)?)?.remove(index);
    let restored = item
        .files
        .iter()
        .map(|file| file.original.as_str())
        .collect::<Vec<_>>();
    let mut outcome = Outcome::new(
        "restored",
        format!("Restore {description} via dashboard"),
        vec![item.id.clone()],
        json!({"entry": restored_entry, "files_restored": restored, "rule_changes": rule_changes}),
        json!({"entry_id": identity, "description": description, "item_id": item.id}),
    );
    if !unlinked.is_empty() {
        outcome.result["unlinked_rules"] = json!(unlinked);
    }
    outcome.trailer = vec![
        format!("Rule: {}", or_none(&rule_dates.join("; "))),
        format!("Files restored: {}", or_none(&restored.join(", "))),
    ];
    outcome.evidence = evidence;
    Ok(outcome)
}

fn set_rule_date(rule: &mut Value, date: &str) {
    rule["date"] = json!(date);
    rule["schedule"]["from"] = json!(date);
}

fn date_parts(date: &str) -> Result<(u32, u32, u32), Refusal> {
    crate::documents::day_parts(date).ok_or_else(missing_facts)
}

fn occurrence(rule: &Value, month_offset: u64) -> Result<String, Refusal> {
    let (year, month, day) = date_parts(text(&rule["schedule"]["from"])?)?;
    let month = u64::from(year * 12 + month - 1)
        .checked_add(month_offset)
        .ok_or_else(missing_facts)?;
    let year = month / 12;
    if year > 9999 {
        return Err(Refusal::new(
            "rule_date",
            format!("year {year} is out of range"),
        ));
    }
    let month = (month % 12 + 1) as u32;
    let anchor = rule["schedule"]["anchor-day"]
        .as_u64()
        .unwrap_or(u64::from(day));
    let day = anchor.min(crate::documents::month_len(year as u32, month).into());
    Ok(format!("{year:04}-{month:02}-{day:02}"))
}

fn advance(rule: &mut Value, through: &str) -> Result<(), Refusal> {
    let schedule = &rule["schedule"];
    let (year, month, day) = date_parts(text(&schedule["from"])?)?;
    let (through_year, through_month, _) = date_parts(through)?;
    let interval = schedule["interval"].as_u64().ok_or_else(missing_facts)?;
    let step = interval
        .checked_mul(if schedule["every"] == "year" { 12 } else { 1 })
        .filter(|step| *step > 0)
        .ok_or_else(missing_facts)?;
    let difference =
        u64::from((through_year * 12 + through_month).saturating_sub(year * 12 + month));
    let offset = difference - difference % step;
    let mut next = occurrence(rule, offset)?;
    if next.as_str() <= through {
        next = occurrence(rule, offset.checked_add(step).ok_or_else(missing_facts)?)?;
    }
    if rule["schedule"]["anchor-day"].is_null() {
        rule["schedule"]["anchor-day"] = json!(day);
    }
    set_rule_date(rule, &next);
    Ok(())
}

fn apply_estimate(rule: &mut Value, estimate: Option<Estimate>) -> Result<(), Refusal> {
    if let Some(estimate) = estimate {
        if rule["amount"] != "varies" {
            return Err(missing_facts());
        }
        let postings = list_mut(&mut rule["postings"])?;
        if postings.len() != estimate.postings.len() {
            return Err(missing_facts());
        }
        for (posting, amount) in postings.iter_mut().zip(estimate.postings) {
            posting["amount"] = json!(amount);
        }
    }
    Ok(())
}

fn remove(
    documents: &mut Documents,
    items: Value,
    selection_valid: bool,
    listing: Vec<ListedItem>,
    trash_files: &FileChecks,
    bill_files: Vec<BillFile>,
) -> Result<Outcome, Refusal> {
    let invalid = || Refusal::new("invalid_selection", "Choose unique Trash items");
    let items = items
        .as_array()
        .filter(|items| selection_valid && !items.is_empty())
        .ok_or_else(invalid)?;
    let listed = listing
        .iter()
        .map(|item| (item.id.as_str(), item))
        .collect::<BTreeMap<_, _>>();
    let selected = items
        .iter()
        .map(|id| {
            id.as_str()
                .and_then(|id| listed.get(id).copied())
                .ok_or_else(|| {
                    Refusal::new("missing_selection", "A selected item is no longer in Trash")
                })
        })
        .collect::<Result<Vec<_>, _>>()?;

    let mut outcome = Outcome::new(
        "removed-for-good",
        format!("Remove {} entries for good via dashboard", selected.len()),
        selected.iter().map(|item| item.id.clone()).collect(),
        json!({"items": selected}),
        json!({"removed": items}),
    );
    let selected_ids = selected
        .iter()
        .map(|item| item.id.as_str())
        .collect::<HashSet<_>>();
    let mut entry_ids = HashSet::new();
    if let Some(items) = documents.get_mut(TRASH) {
        let trash = list_mut(items)?;
        for item in trash.iter().filter(|item| {
            item["id"]
                .as_str()
                .is_some_and(|id| selected_ids.contains(id))
        }) {
            entry_ids.insert(text(&item["entry"]["id"])?.to_owned());
            for file in list(&item["files"])? {
                let path = text(&file["stored"])?;
                check_file(trash_files, path)?;
                outcome
                    .evidence
                    .push(EvidenceOperation::Remove { path: path.into() });
            }
        }
        trash.retain(|item| {
            !item["id"]
                .as_str()
                .is_some_and(|id| selected_ids.contains(id))
        });
    }
    if !entry_ids.is_empty() {
        for rule in list_mut(documents.get_mut(RULES).ok_or_else(missing_facts)?)? {
            for field in ["origin", "removal"] {
                if !rule[field].is_null() {
                    list_mut(&mut rule[field]["entry-ids"])?
                        .retain(|id| !id.as_str().is_some_and(|id| entry_ids.contains(id)));
                }
            }
        }
    }
    for file in bill_files {
        if !documents.values().any(|value| cites(value, &file.path)) {
            if let Some(error) = file.error {
                return Err(Refusal::new("unsafe_evidence", error));
            }
            outcome
                .evidence
                .push(EvidenceOperation::Remove { path: file.path });
        }
    }
    outcome.runtime.extend(
        selected
            .into_iter()
            .filter(|item| item.kind != ItemKind::Entry)
            .map(|item| RuntimeOperation {
                id: item.id.clone(),
                kind: Some(item.kind),
                change: RuntimeChange::Remove { remove: true },
            }),
    );
    Ok(outcome)
}

fn cites(value: &Value, path: &str) -> bool {
    match value {
        Value::String(value) => value == path,
        Value::Array(values) => values.iter().any(|value| cites(value, path)),
        Value::Object(values) => values.values().any(|value| cites(value, path)),
        _ => false,
    }
}

fn queue(
    item_id: &Value,
    item: Option<QueueItem>,
    statements_available: bool,
    discard_until: Option<String>,
    request: &Request,
    context: &Context,
) -> Result<Outcome, Refusal> {
    let Some(QueueItem { kind, record }) = item else {
        let message = if statements_available {
            "This Queue item is no longer available"
        } else {
            "Unknown Queue item"
        };
        return Err(Refusal::new("missing_queue_item", message));
    };
    let identity = &record["id"];
    if identity != item_id {
        return Err(missing_facts());
    }
    let state = text(&record["state"])?;
    if matches!(state, "applied" | "already_filed")
        || state == "added" && !truthy(&record["statement_file"])
        || truthy(&record["intake_complete"])
    {
        return Err(Refusal::new(
            "completed_queue_item",
            "Added entries leave the Queue; use the entry inspector",
        ));
    }
    let restore = discard_until.is_none();
    let is_queue = kind == ItemKind::Queue;
    match kind {
        ItemKind::Statement if truthy(&record["apply_started"]) || state == "applying" => {
            return Err(Refusal::new(
                "apply_started",
                "The checked apply has started; wait for it to finish",
            ));
        }
        ItemKind::Queue if !restore && truthy(&record["correction_save"]) => {
            return Err(Refusal::new(
                "save_started",
                "Save is in progress; check its result before discarding this item",
            ));
        }
        ItemKind::Queue if state == "working" || truthy(&record["claim"]) => {
            return Err(Refusal::new(
                "active_queue_item",
                "Release the form or wait for the reading to finish",
            ));
        }
        ItemKind::Entry => return Err(missing_facts()),
        _ => {}
    }
    if restore != truthy(&record["trashed_at"]) {
        return Err(Refusal::new(
            "queue_location_changed",
            "The item is not in the expected location",
        ));
    }

    let correction = is_queue && truthy(&record["correction"]);
    // A correction asked for in words keeps its messages and the agent's last answer.
    let words = is_queue && truthy(&record["words"]);
    let answered = matches!(
        record["words"]["state"].as_str(),
        Some("changes" | "question" | "cannot")
    );
    let mut values = Map::new();
    let mut remove_keys = vec![];
    if let Some(deadline) = discard_until {
        let reason = if request.reason.is_empty() {
            "Discarded"
        } else {
            &request.reason
        };
        values.extend([
            ("trashed_at".into(), json!(context.time)),
            ("discarded_until".into(), json!(deadline)),
            ("trash_reason".into(), json!(reason)),
        ]);
    } else {
        values.extend([
            (
                "state".into(),
                json!(if words && !answered {
                    "failed"
                } else if correction || words {
                    "question"
                } else {
                    "editing"
                }),
            ),
            ("updated_at".into(), json!(context.time)),
        ]);
        for key in ["trashed_at", "discarded_until", "trash_reason", "claim"] {
            values.insert(key.into(), Value::Null);
        }
        if words && !answered {
            let mut stopped = record["words"].clone();
            stopped["state"] = json!("failed");
            values.insert("words".into(), stopped);
        }
        let clear: &[_] = if correction || words {
            &["error", "waiting"]
        } else {
            &[
                "proposal",
                "usual_payment",
                "bill_request",
                "hand_form",
                "correction",
                "refusal",
                "waiting",
                "error",
                "result",
            ]
        };
        for key in clear {
            values.insert((*key).into(), Value::Null);
        }
        if is_queue
            && let Some(fix_state @ ("queued" | "working" | "failed")) =
                record["ledger_fix"]["state"].as_str()
        {
            values.insert("state".into(), json!("failed"));
            if fix_state != "failed" {
                let mut fix = record["ledger_fix"].clone();
                fix["state"] = json!("failed");
                fix["message"] = json!(
                    "This proposal was stopped. Retry to ask the agent again, or discard it."
                );
                values.insert("ledger_fix".into(), fix);
            }
        }
    }
    if kind == ItemKind::Statement {
        let generation = record
            .get("generation")
            .map_or(Some(0), Value::as_u64)
            .and_then(|generation| generation.checked_add(1))
            .ok_or_else(missing_facts)?;
        values.extend([
            ("state".into(), json!(if restore { "saved" } else { state })),
            ("cancelled".into(), json!(true)),
            ("generation".into(), json!(generation)),
        ]);
    }
    if is_queue {
        remove_keys.push("correction_save");
        if restore {
            if correction {
                remove_keys.extend(["claim", "hand_checks", "account_consent"]);
            } else {
                remove_keys.extend([
                    "usual_payment",
                    "usual_rule_hash",
                    "usual_request",
                    "bill_request",
                    "finished_by",
                    "account_consent",
                    "intake_result",
                    "hand_reason",
                    "correction",
                    "refusal",
                ]);
            }
        }
        for key in &remove_keys {
            values.remove(*key);
        }
    }
    let file_names = if is_queue {
        list(&record["files"])?
            .iter()
            .map(|file| text(&file["original_name"]))
            .collect::<Result<Vec<_>, _>>()?
    } else {
        vec![text(&record["original_name"])?]
    };
    let mut outcome = Outcome::new(
        if restore {
            "queue-restored"
        } else {
            "queue-trashed"
        },
        format!(
            "{} Queue item via dashboard",
            if restore { "Restore" } else { "Discard" }
        ),
        vec![text(identity)?.to_owned()],
        json!({"text": record.get("text").cloned().unwrap_or_else(|| json!("")), "files": file_names, "reason": request.reason}),
        json!({"item_id": identity}),
    );
    outcome.runtime.push(RuntimeOperation {
        id: text(identity)?.into(),
        kind: Some(kind),
        change: RuntimeChange::Update {
            values,
            remove_keys,
        },
    });
    Ok(outcome)
}

fn truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(value) => *value,
        Value::Number(value) => value.as_f64() != Some(0.0),
        Value::String(value) => !value.is_empty(),
        Value::Array(value) => !value.is_empty(),
        Value::Object(value) => !value.is_empty(),
    }
}
