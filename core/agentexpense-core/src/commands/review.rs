//! W5 audit commands. Format 2 owns the checked append and its recovery journal.

mod actions;

use std::collections::{BTreeMap, HashSet};

use serde::Deserialize;
use serde_json::{Map, Value, json};

use super::{Context, EvidenceOperation, Plan, Refusal, Snapshot, missing_facts};

#[derive(Debug, Deserialize)]
pub struct Key {
    id: String,
    time: String,
}

impl Key {
    fn row(&self, kind: &str) -> Map<String, Value> {
        Map::from_iter([
            ("version".into(), json!(1)),
            ("id".into(), json!(self.id)),
            ("kind".into(), json!(kind)),
            ("time".into(), json!(self.time)),
        ])
    }
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "snake_case", tag = "action")]
pub enum Command {
    ApplyAction {
        action_request: actions::Action,
        request_hash: String,
        expected: Map<String, Value>,
    },
    Acknowledge {
        entry_id: Option<String>,
        expected: Option<Value>,
        request_hash: String,
        updated_at: String,
        statement_id: Option<Value>,
        serial: Option<Value>,
    },
    Keep {
        issue: String,
        note: String,
    },
    OwnerMessage {
        issue: String,
        reply_to: String,
        text: String,
        request_hash: String,
        draft: Option<String>,
        uploads: Vec<Upload>,
    },
    ReviewerReply {
        issue: String,
        reply_to: String,
        text: String,
        suggestion: Option<Value>,
    },
    Verdicts {
        reviewer: String,
        message: String,
        verdicts: Vec<VerdictInput>,
        batch: Option<Box<Batch>>,
    },
    Finish {
        marker: Finish,
        summary: Option<Summary>,
    },
    Record {
        changes: Vec<RecordedChange>,
    },
    Outcome {
        draft: String,
        outcome: Outcome,
        record: Map<String, Value>,
    },
    /// Format 3: a Review decision the Python service computed and checked (pending
    /// confirmations have no native planner). The store still verifies the documents.
    Decided {
        documents: Map<String, Value>,
        record: Map<String, Value>,
        message: String,
        result: Value,
    },
}

#[derive(Debug, Deserialize)]
pub struct Upload {
    name: String,
    size: u64,
    digest: String,
    source: String,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Outcome {
    Failed,
    NotExpense,
    Discarded,
}

#[derive(Debug, Deserialize)]
pub struct VerdictInput {
    item: Value,
    line_display: String,
    key: Key,
}

#[derive(Debug, Deserialize)]
pub struct Summary {
    key: Key,
    report: Value,
}

#[derive(Debug, Deserialize)]
pub struct Run {
    run_id: String,
    trigger: String,
    slot: Option<String>,
    started: String,
}

impl Run {
    fn marker(&self, mut row: Map<String, Value>) -> Map<String, Value> {
        row.extend([
            ("run_id".into(), json!(self.run_id)),
            ("trigger".into(), json!(self.trigger)),
            ("slot".into(), json!(self.slot)),
            ("started".into(), json!(self.started)),
        ]);
        row
    }
}

#[derive(Debug, Deserialize)]
pub struct Profile {
    adapter: String,
    model: String,
    effort: Option<String>,
}

impl Profile {
    fn fields(&self) -> Map<String, Value> {
        Map::from_iter([
            ("adapter".into(), json!(self.adapter)),
            ("model".into(), json!(self.model)),
            ("effort".into(), json!(self.effort)),
        ])
    }
}

#[derive(Debug, Deserialize)]
pub struct Counts {
    checked: u64,
    issues: u64,
    period: [Option<String>; 2],
}

#[derive(Debug, Deserialize)]
pub struct Finish {
    #[serde(flatten)]
    run: Run,
    #[serde(flatten)]
    profile: Profile,
    #[serde(flatten)]
    counts: Counts,
    ended: String,
    status: FinishStatus,
}

#[derive(Debug, Deserialize, serde::Serialize)]
#[serde(rename_all = "snake_case")]
enum FinishStatus {
    Completed,
    Empty,
    Partial,
}

#[derive(Debug, Deserialize)]
pub struct Batch {
    #[serde(flatten)]
    run: Run,
    #[serde(flatten)]
    profile: Profile,
    #[serde(flatten)]
    counts: Counts,
    batch: u64,
    ended: String,
    carry: Vec<Carry>,
    rule_sources: BTreeMap<String, Vec<String>>,
}

#[derive(Debug, Deserialize)]
struct Carry {
    key: Key,
    review_issue_id: String,
    decide: String,
    prior_turns: Vec<String>,
}

#[derive(Debug, Deserialize)]
pub struct RecordedChange {
    key: Key,
    position: usize,
    actor: super::Actor,
    message: String,
    change_id: String,
    commit: String,
    entries: Value,
    rules: Value,
    paths: Vec<Value>,
    note: Option<String>,
    /// Format 3: the review diff and evidence read from the recovery copy; the store keeps them.
    #[serde(default)]
    review_capture: Option<Value>,
}

#[derive(Debug, Default, Deserialize)]
#[serde(default)]
pub struct State {
    review_action: Option<actions::Facts>,
    acknowledgement: Option<Acknowledgement>,
    open: bool,
    sources: HashSet<String>,
    rules: HashSet<String>,
}

#[derive(Debug, Deserialize)]
struct Acknowledgement {
    document: String,
    original: Value,
    before_version: String,
    waiting: bool,
}

const CLOSED: &str = "This review issue is already closed or unavailable";

pub(super) fn plan(
    command: Command,
    mut snapshot: Snapshot,
    context: Context,
) -> Result<Plan, Refusal> {
    let state = snapshot.review.take().ok_or_else(missing_facts)?;
    let mut evidence = vec![];
    let mut documents = Map::new();
    let mut result = json!({"audit_id": context.audit_id});
    let mut request_hash = None;
    let (audit, message) = match command {
        Command::ApplyAction {
            action_request,
            request_hash,
            expected,
        } => {
            let facts = state.review_action.ok_or_else(missing_facts)?;
            return actions::plan(
                action_request,
                request_hash,
                expected,
                snapshot,
                facts,
                context,
            );
        }
        Command::Acknowledge {
            entry_id,
            expected,
            request_hash: request,
            updated_at,
            statement_id,
            serial,
        } => {
            let facts = state.acknowledgement.filter(|facts| {
                expected.as_ref().and_then(Value::as_str) == Some(facts.before_version.as_str())
            }).ok_or_else(|| Refusal::new("stale_entries",
                "These entries changed since you loaded Review. Reload and check them again."))?;
            let entry_id = entry_id.ok_or_else(missing_facts)?;
            let changes = vec![acknowledge(
                &mut snapshot,
                &mut documents,
                facts,
                &entry_id,
                &updated_at,
                statement_id.as_ref().map(|id| (id, serial.as_ref())),
                &context.audit_id,
            )?];
            let mut row = context.audit_row("review-action");
            row.extend([
                ("action".into(), json!("acknowledge")),
                ("request_id".into(), json!(context.operation_id)),
                ("request_hash".into(), json!(request)),
                ("changes".into(), json!(changes)),
            ]);
            request_hash = Some(request);
            result =
                json!({"audit_id": context.audit_id, "action": "acknowledge", "changes": changes});
            let message = format!(
                "Review: acknowledge\n\nReview: {}\nAudit: {}\nDecisions: 1",
                context.operation_id, context.audit_id
            );
            (vec![Value::Object(row)], message)
        }
        Command::Keep { issue, note } => {
            if !state.open {
                return Err(Refusal::new("closed_issue", CLOSED));
            }
            let mut row = context.audit_row("review-resolution");
            row.extend([
                ("operation_id".into(), json!(context.operation_id)),
                ("review_issue_id".into(), json!(issue)),
                ("actor".into(), json!(context.actor)),
            ]);
            if !note.is_empty() {
                row.insert("note".into(), json!(note));
            }
            (
                vec![Value::Object(row)],
                "Keep as is after weekly review".into(),
            )
        }
        Command::OwnerMessage {
            issue,
            reply_to,
            text,
            request_hash: request,
            draft,
            uploads,
        } => {
            if !state.open {
                return Err(Refusal::new("closed_issue", CLOSED));
            }
            if text.is_empty() && uploads.is_empty() {
                return Err(Refusal::new(
                    "empty_message",
                    "Supply an answer or an attachment",
                ));
            }
            let mut row = context.audit_row("review-message");
            row.extend([
                ("review_issue_id".into(), json!(issue)),
                ("operation_id".into(), json!(context.operation_id)),
                ("actor".into(), json!(context.actor)),
                ("reply_to".into(), json!(reply_to)),
                ("text".into(), json!(text)),
                ("request_hash".into(), json!(request)),
            ]);
            request_hash = Some(request);
            if let Some(draft) = draft {
                let mut files = vec![];
                for upload in uploads {
                    let target =
                        format!("Bills/Reviews/{issue}/{}/{}", context.audit_id, upload.name);
                    files.push(
                        json!({"path": target, "size": upload.size, "digest": upload.digest}),
                    );
                    evidence.push(EvidenceOperation::Copy {
                        upload: upload.source,
                        target,
                    });
                }
                row.extend([
                    ("draft_id".into(), json!(draft)),
                    ("message_evidence".into(), json!(files)),
                ]);
            }
            (
                vec![Value::Object(row)],
                "Record owner message for weekly review".into(),
            )
        }
        Command::ReviewerReply {
            issue,
            reply_to,
            text,
            suggestion,
        } => {
            let mut row = context.audit_row("review-message");
            row.extend([
                ("review_issue_id".into(), json!(issue)),
                ("actor".into(), json!(context.actor)),
                ("operation_id".into(), json!(context.operation_id)),
                ("reply_to".into(), json!(reply_to)),
                ("text".into(), json!(text)),
            ]);
            if let Some(suggestion) = suggestion {
                row.insert("suggestion".into(), suggestion);
            }
            (
                vec![Value::Object(row)],
                "Record weekly reviewer reply".into(),
            )
        }
        Command::Verdicts {
            reviewer,
            message,
            verdicts,
            batch,
        } => {
            let audit = plan_verdicts(&state, &reviewer, verdicts, batch.as_deref(), &context)?;
            result = json!({"audit_ids": audit.iter().map(|r| &r["id"]).collect::<Vec<_>>()});
            (audit, message)
        }
        Command::Finish { marker, summary } => {
            let mut row = marker.run.marker(context.audit_row("weekly-review-run"));
            row.extend(marker.profile.fields());
            row.extend([
                ("checked".into(), json!(marker.counts.checked)),
                ("issues".into(), json!(marker.counts.issues)),
                ("period".into(), json!(marker.counts.period)),
                ("ended".into(), json!(marker.ended)),
                ("status".into(), json!(marker.status)),
            ]);
            let mut audit = vec![];
            if let Some(summary) = summary {
                let mut summary_row = summary.key.row("weekly-review-summary");
                summary_row.extend([
                    ("run_id".into(), json!(marker.run.run_id)),
                    ("report".into(), summary.report),
                ]);
                audit.push(Value::Object(summary_row));
            }
            audit.push(Value::Object(row));
            (audit, "Finish weekly review".into())
        }
        Command::Record { mut changes } => {
            changes.sort_by_key(|change| change.position);
            let audit: Vec<_> = changes.into_iter().map(record_change).collect();
            result = json!({"audit_ids": audit.iter().map(|r| &r["id"]).collect::<Vec<_>>()});
            (audit, "Record earlier hand changes in the audit log".into())
        }
        Command::Decided {
            documents: decided,
            record,
            message,
            result: decided_result,
        } => {
            documents = decided;
            result = decided_result;
            (vec![Value::Object(record)], message)
        }
        Command::Outcome {
            draft,
            outcome,
            record,
        } => {
            let outcome = match outcome {
                Outcome::Failed => "failed",
                Outcome::NotExpense => "not_expense",
                Outcome::Discarded => "discarded",
            };
            // The pending record survives retries. Keep its exact fields for
            // validation and equality checks in the format 2 append service.
            let message = format!(
                "Record dashboard draft outcome: {outcome}\n\nAudit: {}\nDraft: {draft}\nAdded-by: dashboard audit recorder",
                context.audit_id
            );
            (vec![Value::Object(record)], message)
        }
    };
    let mut plan = Plan::new(snapshot.versions, &context, result);
    plan.documents = documents;
    plan.audit = audit;
    plan.message = Some(message);
    plan.evidence = evidence;
    plan.receipt.request_hash = request_hash;
    Ok(plan)
}

fn acknowledge(
    snapshot: &mut Snapshot,
    documents: &mut Map<String, Value>,
    facts: Acknowledgement,
    entry_id: &str,
    updated_at: &str,
    statement_row: Option<(&Value, Option<&Value>)>,
    audit_id: &str,
) -> Result<Value, Refusal> {
    let mut entries = snapshot
        .documents
        .shift_remove(&facts.document)
        .ok_or_else(missing_facts)?;
    let entry = entries
        .as_array_mut()
        .ok_or_else(missing_facts)?
        .iter_mut()
        .find(|entry| entry["id"] == entry_id)
        .ok_or_else(missing_facts)?;
    let mut change = json!({
        "entry_id": entry_id,
        "before_version": facts.before_version,
        "after_version": null,
    });
    if let Some((statement_id, serial)) = statement_row {
        const STATEMENTS: &str = "data/card-statements.json";
        let mut statements = snapshot
            .documents
            .shift_remove(STATEMENTS)
            .ok_or_else(missing_facts)?;
        let overlap = || {
            Refusal::new(
                "stale_overlap",
                "This overlapping row is no longer waiting for review",
            )
        };
        let statement = statements
            .as_array_mut()
            .ok_or_else(missing_facts)?
            .iter_mut()
            .find(|statement| &statement["id"] == statement_id)
            .ok_or_else(overlap)?;
        let source = statement["source"].clone();
        let members = statement["members"].as_array_mut().ok_or_else(overlap)?;
        let index = members
            .iter()
            .position(|row| serial == row.get("serial") && row["disposition"] == "overlap-pending")
            .filter(|index| {
                members[*index]["review-candidates"]
                    .as_array()
                    .is_some_and(|candidates| {
                        candidates.iter().any(|candidate| candidate == entry_id)
                    })
            })
            .ok_or_else(overlap)?;
        if members.iter().any(|row| row["entry-id"] == entry_id) {
            return Err(Refusal::new(
                "overlap_assigned",
                "That entry is already assigned to another row",
            ));
        }
        let row = &mut members[index];
        row["disposition"] = json!("already-in-ledger");
        row["entry-id"] = json!(entry_id);
        row["review-candidates"] = json!([]);
        let evidence = entry["evidence"].as_array_mut().ok_or_else(missing_facts)?;
        if !evidence.contains(&source) {
            evidence.push(source);
        }
        change["after_version"] = json!(actions::version(entry, audit_id));
        change["reason"] = json!("overlapping-statements");
        documents.insert(facts.document, entries);
        documents.insert(STATEMENTS.into(), statements);
    } else {
        if entry["status"] == "pending" {
            return Err(Refusal::new(
                "pending_entry",
                "Choose a category to resolve this pending entry",
            ));
        }
        if !facts.waiting {
            return Err(Refusal::new(
                "stale_doubt",
                "This doubt is no longer waiting for review",
            ));
        }
        change["after_version"] = json!(actions::version(entry, audit_id));
        let account = facts.original["currentAccount"]
            .as_str()
            .filter(|account| !account.is_empty())
            .map_or_else(
                || entry["postings"][0]["account"].clone(),
                |account| json!(account),
            );
        change["decision"] = json!({"status": "resolved", "account": account, "label": "", "notes": "", "updatedAt": updated_at});
        change["original"] = facts.original;
    }
    Ok(change)
}

fn record_change(change: RecordedChange) -> Value {
    let mut row = change.key.row("change");
    row.extend([
        ("actor".into(), json!(change.actor)),
        ("message".into(), json!(change.message)),
        ("change_id".into(), json!(change.change_id)),
        ("commit".into(), json!(change.commit)),
        ("entries".into(), change.entries),
        ("rules".into(), change.rules),
        ("paths".into(), json!(change.paths)),
    ]);
    if let Some(note) = change.note {
        row.insert("note".into(), json!(note));
    }
    if let Some(capture) = change.review_capture {
        row.insert("review_capture".into(), capture);
    }
    Value::Object(row)
}

fn plan_verdicts(
    state: &State,
    reviewer: &str,
    verdicts: Vec<VerdictInput>,
    batch: Option<&Batch>,
    context: &Context,
) -> Result<Vec<Value>, Refusal> {
    if verdicts.is_empty() && batch.is_none_or(|batch| batch.carry.is_empty()) {
        return Err(Refusal::new("no_verdicts", "No verdicts given"));
    }
    if blank(reviewer) {
        return Err(Refusal::new(
            "missing_reviewer",
            "The reviewer must be named",
        ));
    }
    let mut seen_lines = HashSet::new();
    let mut seen_rules = HashSet::new();
    let mut rows = vec![];
    for input in verdicts {
        let item = input.item.as_object().ok_or_else(verdict_shape)?;
        if item.len() == 3
            && ["rule", "verdict", "reason"]
                .iter()
                .all(|key| item.contains_key(*key))
        {
            let rule = item["rule"]
                .as_str()
                .filter(|id| state.rules.contains(*id))
                .ok_or_else(|| {
                    Refusal::new(
                        "missing_rule",
                        "A rule verdict must identify an existing rule",
                    )
                })?;
            if !seen_rules.insert(rule.to_owned()) {
                return Err(Refusal::new(
                    "duplicate_rule_verdict",
                    format!("A rule has a verdict more than once: {rule}"),
                ));
            }
            if !matches!(
                item["verdict"].as_str(),
                Some("confirm" | "propose-removal")
            ) {
                return Err(Refusal::new(
                    "invalid_rule_verdict",
                    "A rule verdict must be confirm or propose-removal",
                ));
            }
            if item["reason"].as_str().is_none_or(blank) {
                return Err(Refusal::new(
                    "missing_reason",
                    "A rule verdict needs a concrete reason",
                ));
            }
            let mut row = input.key.row("rule-review");
            row.extend([
                ("rule_id".into(), json!(rule)),
                ("rule_verdict".into(), item["verdict"].clone()),
                ("reason".into(), item["reason"].clone()),
                ("reviewer".into(), json!(reviewer)),
            ]);
            if let Some(batch) = batch {
                let sources = batch.rule_sources.get(rule).ok_or_else(missing_facts)?;
                row.insert("rule_sources".into(), json!(sources));
                link(&mut row, batch);
            }
            rows.push(Value::Object(row));
            continue;
        }

        let details: Map<_, _> = if batch.is_some() {
            [
                "decide",
                "evidence",
                "evidence_refs",
                "choices",
                "suggestion",
                "title",
                "points",
                "entry_id",
            ]
            .into_iter()
            .filter_map(|key| item.get(key).map(|value| (key.into(), value.clone())))
            .collect()
        } else {
            Map::new()
        };
        let covered =
            batch.is_some() && item.get("verdict").and_then(Value::as_str) == Some("covered");
        let note_field = if covered { "issue_line" } else { "note" };
        if item.len() != details.len() + 3
            || !["line", "verdict", note_field]
                .iter()
                .all(|key| item.contains_key(*key))
        {
            return Err(verdict_shape());
        }
        let line = item["line"].as_str().filter(|id| state.sources.contains(*id))
            .ok_or_else(|| Refusal::new("missing_line", format!(
                "--line must identify a draft or statement audit line, or a rule operation: {}", input.line_display
            )))?;
        if !seen_lines.insert(line.to_owned()) {
            return Err(Refusal::new(
                "duplicate_verdict",
                format!("A line has a verdict more than once: {line}"),
            ));
        }
        let note = if covered {
            "Covered by the linked review issue."
        } else {
            if !matches!(item["verdict"].as_str(), Some("ok" | "issue")) {
                return Err(Refusal::new(
                    "invalid_verdict",
                    "A verdict must be ok or issue",
                ));
            }
            item["note"]
                .as_str()
                .filter(|note| !blank(note))
                .ok_or_else(|| Refusal::new("missing_note", "Each verdict needs a note"))?
        };
        let mut row = input.key.row("review");
        row.extend([
            ("line_id".into(), json!(line)),
            ("verdict".into(), item["verdict"].clone()),
            ("note".into(), json!(note)),
            ("reviewer".into(), json!(reviewer)),
        ]);
        row.extend(details);
        if let Some(batch) = batch {
            link(&mut row, batch);
        }
        if covered {
            row.insert("issue_line".into(), item["issue_line"].clone());
        }
        rows.push(Value::Object(row));
    }

    if let Some(batch) = batch {
        let issues: BTreeMap<_, _> = rows
            .iter()
            .filter(|row| row["verdict"] == "issue")
            .filter_map(|row| Some((row["line_id"].as_str()?.to_owned(), row["id"].clone())))
            .collect();
        for row in rows.iter_mut().filter_map(Value::as_object_mut) {
            if let Some(target) = row.shift_remove("issue_line") {
                let id = target
                    .as_str()
                    .and_then(|target| issues.get(target))
                    .ok_or_else(|| {
                        Refusal::new(
                            "missing_linked_issue",
                            "A covered verdict needs a linked issue in the same batch",
                        )
                    })?;
                row.insert("review_issue_id".into(), id.clone());
            }
        }
        for carry in &batch.carry {
            let mut row = carry.key.row("review-carry-over");
            row.extend([
                ("run_id".into(), json!(batch.run.run_id)),
                ("review_issue_id".into(), json!(carry.review_issue_id)),
                ("decide".into(), json!(carry.decide)),
                ("prior_turns".into(), json!(carry.prior_turns)),
            ]);
            rows.push(Value::Object(row));
        }
        let mut marker = batch.run.marker(context.audit_row("weekly-review-run"));
        marker.extend([
            ("batch".into(), json!(batch.batch)),
            ("status".into(), json!("batch")),
            ("ended".into(), json!(batch.ended)),
        ]);
        marker.extend(batch.profile.fields());
        marker.extend([
            ("period".into(), json!(batch.counts.period)),
            ("checked".into(), json!(batch.counts.checked)),
            ("issues".into(), json!(batch.counts.issues)),
        ]);
        rows.push(Value::Object(marker));
    }
    Ok(rows)
}

fn link(row: &mut Map<String, Value>, batch: &Batch) {
    row.extend([
        ("run_id".into(), json!(batch.run.run_id)),
        ("batch".into(), json!(batch.batch)),
    ]);
}

fn blank(text: &str) -> bool {
    text.trim_matches(|c: char| c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c))
        .is_empty()
}

fn verdict_shape() -> Refusal {
    Refusal::new(
        "invalid_verdict_shape",
        "Each outcome verdict needs exactly line, verdict and note; a rule verdict needs rule, verdict and reason",
    )
}
