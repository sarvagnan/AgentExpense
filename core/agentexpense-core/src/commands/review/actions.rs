//! Human decisions on pending entries and possible duplicate pairs.

use std::collections::{BTreeMap, HashSet};

use indexmap::IndexMap;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};

use super::{Context, Plan, Receipt, Refusal, Snapshot, missing_facts};

const ACCOUNTS: &str = "data/accounts.json";
const RULES: &str = "data/forecast.json";
const STATEMENTS: &str = "data/card-statements.json";

#[derive(Debug, Deserialize)]
#[serde(rename_all = "snake_case", tag = "kind")]
pub enum Action {
    Resolve {
        entry_id: Option<String>,
        decision: Value,
    },
    Followup {
        entry_id: Option<String>,
        decision: Value,
    },
    Import {
        preview_token: Value,
        decisions: Vec<ImportDecision>,
    },
    Separate(Pair),
    Merge(Pair),
}

#[derive(Debug, Deserialize)]
pub struct Pair {
    entry_id: Option<String>,
    other_id: Option<String>,
}

#[derive(Debug, Deserialize, Serialize)]
pub struct ImportDecision {
    entry_id: String,
    version: String,
    decision: Decision,
}

#[derive(Debug, Deserialize, Serialize)]
struct Decision {
    status: String,
    account: String,
    label: String,
    notes: String,
    #[serde(rename = "updatedAt")]
    updated_at: String,
}

#[derive(Debug, Deserialize)]
pub(super) struct Facts {
    entries: BTreeMap<String, EntryFacts>,
    currency: String,
    #[serde(default)]
    imported: BTreeMap<String, usize>,
    #[serde(default)]
    additions: BTreeMap<String, (String, usize)>,
}

#[derive(Debug, Deserialize)]
struct EntryFacts {
    original: Value,
    waiting: bool,
}

/// This is the Review wire digest, whose compact UTF-8 representation has
/// sorted object keys and no final newline. Scalars arrive with Python's
/// spellings from the binding, including extension numbers.
fn digest(mut value: Value) -> String {
    value.sort_all_objects();
    format!("{:x}", Sha256::digest(value.to_string()))
}

pub(super) fn version(entry: &Value, record: &str) -> String {
    digest(json!([entry, record]))
}

pub(super) fn plan(
    action: Action,
    request_hash: String,
    mut expected: Map<String, Value>,
    mut snapshot: Snapshot,
    facts: Facts,
    context: Context,
) -> Result<Plan, Refusal> {
    let mut docs = Documents::new(&mut snapshot.documents)?;
    let mut rule_changes = Vec::new();
    let resolve = matches!(&action, Action::Resolve { .. });
    let (action, changes) = match action {
        Action::Resolve { entry_id, decision } | Action::Followup { entry_id, decision } => {
            let entry_id = entry_id.as_deref().ok_or_else(stale)?;
            let original = require(&facts, &expected, entry_id)?;
            let action = if resolve { "resolve" } else { "followup" };
            let decision =
                Decision::checked(decision, if resolve { "resolved" } else { "followup" })?;
            let change = docs.decide(
                entry_id,
                &decision,
                original,
                &facts.currency,
                false,
                &context,
            )?;
            (action, vec![change])
        }
        Action::Import {
            preview_token,
            decisions,
        } => {
            if preview_token != digest(json!(decisions)) {
                return Err(Refusal::new(
                    "stale_import",
                    "The import preview changed. Preview this file again.",
                ));
            }
            if decisions.is_empty() {
                return Err(Refusal::new("empty_import", "No valid decisions to apply"));
            }
            let mut changes = Vec::with_capacity(decisions.len());
            for item in decisions {
                expected.insert(item.entry_id.clone(), json!(item.version));
                let original = require(&facts, &expected, &item.entry_id)?;
                changes.push(docs.decide(
                    &item.entry_id,
                    &item.decision,
                    original,
                    &facts.currency,
                    true,
                    &context,
                )?);
            }
            ("import", changes)
        }
        Action::Separate(pair) => {
            let change = docs.pair(pair, None, &facts, &expected, &context)?;
            ("separate", vec![change])
        }
        Action::Merge(pair) => {
            let change = docs.pair(pair, Some(&mut rule_changes), &facts, &expected, &context)?;
            ("merge", vec![change])
        }
    };
    let mut row = context.audit_row("review-action");
    row.extend([
        ("action".into(), json!(action)),
        ("request_id".into(), json!(context.operation_id)),
        ("request_hash".into(), json!(request_hash)),
        ("changes".into(), json!(changes)),
    ]);
    if !rule_changes.is_empty() {
        row.insert("rule_changes".into(), json!(rule_changes));
    }
    let message = format!(
        "Review: {action}\n\nReview: {}\nAudit: {}\nDecisions: {}",
        context.operation_id,
        context.audit_id,
        changes.len()
    );
    Ok(Plan {
        versions: snapshot.versions,
        documents: docs.replacements(),
        text_files: BTreeMap::new(),
        audit: vec![Value::Object(row)],
        message: Some(message),
        // A merge keeps the surviving entry's date. Its evidence is cited in
        // place, including the removed entry's receipts.
        evidence: vec![],
        receipt: Receipt {
            operation_id: context.operation_id,
            request_hash: Some(request_hash),
            result: json!({"audit_id": context.audit_id, "action": action, "changes": changes}),
        },
        actor: context.actor,
        time: context.time,
    })
}

fn stale() -> Refusal {
    Refusal::new(
        "stale_entries",
        "These entries changed since you loaded Review. Reload and check them again.",
    )
}

fn require<'a>(
    facts: &'a Facts,
    expected: &Map<String, Value>,
    id: &str,
) -> Result<&'a EntryFacts, Refusal> {
    facts
        .entries
        .get(id)
        .filter(|facts| facts.original.get("version") == expected.get(id))
        .ok_or_else(stale)
}

fn strip(value: &str) -> &str {
    value.trim_matches(|ch: char| ch.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&ch))
}

fn invisible(ch: char) -> bool {
    // Python 3.15's Unicode 17 Cc and Cf categories.
    ch.is_control()
        || matches!(ch as u32,
        0xad | 0x600..=0x605 | 0x61c | 0x6dd | 0x70f | 0x890..=0x891 | 0x8e2 |
        0x180e | 0x200b..=0x200f | 0x202a..=0x202e | 0x2060..=0x2064 |
        0x2066..=0x206f | 0xfeff | 0xfff9..=0xfffb | 0x110bd | 0x110cd |
        0x13430..=0x1343f | 0x1bca0..=0x1bca3 | 0x1d173..=0x1d17a |
        0xe0001 | 0xe0020..=0xe007f)
}

impl Decision {
    fn checked(mut value: Value, status: &str) -> Result<Self, Refusal> {
        let invalid = || {
            Refusal::new(
                "invalid_decision",
                "A decision needs status, account, label, notes and updatedAt",
            )
        };
        value
            .as_object_mut()
            .ok_or_else(invalid)?
            .insert("status".into(), json!(status));
        let mut decision: Self = serde_json::from_value(value).map_err(|_| invalid())?;
        let fields = [
            &mut decision.account,
            &mut decision.label,
            &mut decision.notes,
            &mut decision.updated_at,
        ];
        for field in fields {
            *field = strip(field).to_owned();
        }
        for (name, value) in [("account", &decision.account), ("label", &decision.label)] {
            if value.chars().any(invisible) {
                return Err(Refusal::new(
                    "invalid_text",
                    format!("{name}: invisible or control character"),
                ));
            }
        }
        if decision.status == "resolved" && decision.account.is_empty() {
            return Err(Refusal::new(
                "missing_account",
                "Choose an account to resolve this entry",
            ));
        }
        let fields = [
            &decision.status,
            &decision.account,
            &decision.label,
            &decision.notes,
            &decision.updated_at,
        ];
        if fields.iter().any(|value| value.chars().count() > 100_000) {
            return Err(Refusal::new("long_decision", "Decision is too long"));
        }
        Ok(decision)
    }
}

fn review_posting(posting: &Value) -> bool {
    let account = posting["account"].as_str().unwrap_or_default();
    matches!(account.split(':').next(), Some("Expenses" | "Income"))
}

fn account_metadata(account: &str, currency: &str) -> Result<Value, Refusal> {
    const PREFIXES: &[(&str, &str)] = &[
        ("Assets:Bank:", "bank"),
        ("Liabilities:Credit Cards:", "card"),
        ("Assets:Cash", "cash"),
        ("Assets:Wallets:", "wallet"),
        ("Liabilities:Loans:", "loan"),
        ("Assets:Investments:", "investment"),
        ("Assets:Points:", "points"),
        ("Assets:Reimbursements:", "person"),
        ("Liabilities:Payable:", "person"),
    ];
    match account.split(':').next() {
        Some("Income" | "Equity") => return Ok(json!({})),
        Some("Expenses") => return Ok(json!({"category": null})),
        _ => {}
    }
    let kind = if account
        .split(':')
        .any(|name| matches!(name, "Accounts Payable" | "Accounts Receivable"))
    {
        Some("person")
    } else {
        PREFIXES.iter().find_map(|(prefix, kind)| {
            let rest = account.strip_prefix(prefix)?;
            (prefix.ends_with(':') || rest.is_empty() || rest.starts_with(':')).then_some(*kind)
        })
    };
    let kind = kind.ok_or_else(|| {
        Refusal::new(
            "unknown_account_kind",
            "Create this account with its kind and currency before choosing it",
        )
    })?;
    Ok(json!({"kind": kind, "currency": currency, "label": null, "aliases": [], "statement": null}))
}

fn resolve(
    entry: &mut Value,
    accounts: &mut Value,
    decision: &Decision,
    currency: &str,
) -> Result<bool, Refusal> {
    let declarations = accounts.as_object_mut().ok_or_else(missing_facts)?;
    let postings = entry["postings"].as_array_mut().ok_or_else(missing_facts)?;
    let points: HashSet<_> = declarations
        .values()
        .filter(|metadata| metadata["kind"] == "points")
        .filter_map(|metadata| metadata["currency"].as_str())
        .collect();
    let mut category: Vec<_> = postings
        .iter_mut()
        .filter(|row| review_posting(row))
        .collect();
    if category.iter().any(|row| {
        !row["commodity"]
            .as_str()
            .is_some_and(|code| points.contains(code))
    }) {
        category.retain(|row| {
            !row["commodity"]
                .as_str()
                .is_some_and(|code| points.contains(code))
        });
    }
    let old =
        category
            .first()
            .ok_or_else(|| Refusal::new("no_review_posting", "This entry has no review posting"))?
            ["account"]
            .clone();
    let account = &decision.account;
    if account
        .split(':')
        .any(|section| section.is_empty() || strip(section) != section)
    {
        return Err(Refusal::new(
            "invalid_account",
            "Choose a valid ledger account",
        ));
    }
    let new_account = !declarations.contains_key(account);
    if new_account {
        declarations.insert(account.clone(), account_metadata(account, currency)?);
    }
    for row in category {
        if row["account"] == old {
            row["account"] = json!(account);
        }
    }
    entry["status"] = json!("confirmed");
    if !decision.label.is_empty() {
        entry["description"] = json!(decision.label);
    }
    if !decision.notes.is_empty() {
        let notes = decision.notes.replace("\r\n", "\n");
        entry["notes"]
            .as_array_mut()
            .ok_or_else(missing_facts)?
            .extend(
                notes
                    .split_terminator([
                        '\n', '\r', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\u{85}', '\u{2028}',
                        '\u{2029}',
                    ])
                    .map(|line| json!(line)),
            );
    }
    Ok(new_account)
}

struct Documents<'a> {
    values: &'a mut Map<String, Value>,
    positions: IndexMap<String, (String, usize)>,
    changed: HashSet<String>,
}

impl<'a> Documents<'a> {
    fn new(values: &'a mut Map<String, Value>) -> Result<Self, Refusal> {
        let mut positions = IndexMap::new();
        for (path, rows) in values
            .iter()
            .filter(|(path, _)| path.starts_with("data/expenses/"))
        {
            for (position, entry) in rows
                .as_array()
                .ok_or_else(missing_facts)?
                .iter()
                .enumerate()
            {
                let id = entry["id"].as_str().ok_or_else(missing_facts)?;
                positions.insert(id.to_owned(), (path.clone(), position));
            }
        }
        Ok(Self {
            values,
            positions,
            changed: HashSet::new(),
        })
    }

    fn replacements(self) -> Map<String, Value> {
        std::mem::take(self.values)
            .into_iter()
            .filter(|(path, _)| self.changed.contains(path))
            .collect()
    }

    fn entry(&self, id: &str) -> Result<&Value, Refusal> {
        let (path, index) = self.positions.get(id).ok_or_else(missing_facts)?;
        Ok(&self.values[path][*index])
    }

    fn entry_mut(&mut self, id: &str) -> Result<&mut Value, Refusal> {
        let (path, index) = self.positions.get(id).ok_or_else(missing_facts)?;
        self.changed.insert(path.clone());
        Ok(&mut self.values.get_mut(path).ok_or_else(missing_facts)?[*index])
    }

    fn decide(
        &mut self,
        id: &str,
        decision: &Decision,
        facts: &EntryFacts,
        currency: &str,
        imported: bool,
        context: &Context,
    ) -> Result<Value, Refusal> {
        let entry = self.entry(id)?;
        let unchanged_transfer = imported
            && entry["status"] == "confirmed"
            && entry["postings"]
                .as_array()
                .ok_or_else(missing_facts)?
                .iter()
                .all(|row| !review_posting(row))
            && decision.status == "resolved"
            && entry["postings"][0]["account"] == decision.account
            && decision.label.is_empty()
            && decision.notes.is_empty();
        if !unchanged_transfer {
            if entry["status"] != "pending" && !facts.waiting {
                return Err(Refusal::new(
                    "not_waiting",
                    "This entry is no longer waiting for review",
                ));
            }
            if decision.status == "resolved" {
                let mut accounts = self
                    .values
                    .shift_remove(ACCOUNTS)
                    .ok_or_else(missing_facts)?;
                let new_account = resolve(
                    self.entry_mut(id)?,
                    &mut accounts["accounts"],
                    decision,
                    currency,
                )?;
                if new_account {
                    self.changed.insert(ACCOUNTS.into());
                }
                self.values.insert(ACCOUNTS.into(), accounts);
            }
        }
        let entry = self.entry(id)?;
        let mut original = facts.original.clone();
        if decision.status == "resolved" && !unchanged_transfer {
            // The format 2 Python summary shares these two arrays with the
            // mutable entry. Keep their post-decision values in the audit.
            original["notes"] = entry["notes"].clone();
            original["postings"] = entry["postings"].clone();
        }
        Ok(json!({
            "entry_id": id,
            "before_version": facts.original["version"],
            "after_version": version(entry, &context.audit_id),
            "decision": decision,
            "original": original,
        }))
    }

    fn pair(
        &mut self,
        pair: Pair,
        rule_changes: Option<&mut Vec<Value>>,
        facts: &Facts,
        expected: &Map<String, Value>,
        context: &Context,
    ) -> Result<Value, Refusal> {
        let one = pair.entry_id.as_deref().ok_or_else(stale)?;
        let first = require(facts, expected, one)?;
        let two = pair.other_id.as_deref().ok_or_else(stale)?;
        let second = require(facts, expected, two)?;
        if one == two {
            return Err(Refusal::new("same_entry", "Choose two different entries"));
        }
        let (owner, target) = ordered_pair(one, two);
        let links = array_mut(self.entry_mut(owner)?, "possible-duplicate-of")?;
        let reason = links
            .iter()
            .find(|link| link["id"] == target)
            .ok_or_else(|| {
                Refusal::new(
                    "settled_duplicate",
                    "This duplicate was already settled. Reload Review.",
                )
            })?["reason"]
            .clone();
        links.retain(|link| link["id"] != target);

        let mut change = json!({
            "entry_id": one,
            "other_id": two,
            "before_version": digest(json!([first.original["version"], second.original["version"]])),
            "after_version": null,
            "reason": reason,
        });
        let removed = if let Some(rule_changes) = rule_changes {
            let (kept, removed) = self.merge_order(one, two, facts)?;
            let gone = self.entry(removed)?.clone();
            self.merge(kept, removed, &gone, rule_changes)?;
            change["kept_id"] = json!(kept);
            change["removed_id"] = json!(removed);
            change["sources"] = gone["evidence"].clone();
            change["notes"] = gone["notes"].clone();
            Some(removed)
        } else {
            None
        };
        let post_version = |id| {
            if Some(id) == removed {
                Ok(None)
            } else {
                self.entry(id)
                    .map(|entry| Some(version(entry, &context.audit_id)))
            }
        };
        change["after_version"] = json!(digest(json!([post_version(one)?, post_version(two)?])));
        if let Some(removed) = removed {
            let (path, index) = self
                .positions
                .shift_remove(removed)
                .ok_or_else(missing_facts)?;
            self.values[&path]
                .as_array_mut()
                .ok_or_else(missing_facts)?
                .remove(index);
            self.changed.insert(path);
        }
        Ok(change)
    }

    fn merge_order<'b>(
        &self,
        one: &'b str,
        two: &'b str,
        facts: &Facts,
    ) -> Result<(&'b str, &'b str), Refusal> {
        let statements = self
            .values
            .get(STATEMENTS)
            .and_then(Value::as_array)
            .ok_or_else(missing_facts)?;
        let member = |id| -> Result<_, Refusal> {
            Ok(!self.entry(id)?["statement"]["end"].is_null()
                || statements.iter().any(|statement| {
                    statement["members"]
                        .as_array()
                        .is_some_and(|rows| rows.iter().any(|row| row["entry-id"] == id))
                }))
        };
        match (member(one)?, member(two)?) {
            (true, true) => Err(Refusal::new(
                "filed_statements",
                "Both entries belong to filed statements. Reconcile their membership before merging.",
            )),
            (true, false) => Ok((one, two)),
            (false, true) => Ok((two, one)),
            (false, false) => {
                let added = |id| {
                    facts
                        .additions
                        .get(id)
                        .map_or(("", None), |(time, index)| (time.as_str(), Some(*index)))
                };
                let first = match (facts.imported.get(one), facts.imported.get(two)) {
                    (Some(a), Some(b)) => (a, one) < (b, two),
                    (Some(_), None) => true,
                    (None, Some(_)) => false,
                    (None, None) => (added(one), one) < (added(two), two),
                };
                Ok(if first { (one, two) } else { (two, one) })
            }
        }
    }

    fn merge(
        &mut self,
        kept: &str,
        removed: &str,
        gone: &Value,
        rule_changes: &mut Vec<Value>,
    ) -> Result<(), Refusal> {
        let survivor = self.entry_mut(kept)?;
        if !gone["rule"].is_null() {
            if survivor["rule"].is_null() {
                survivor["rule"] = gone["rule"].clone();
            } else if survivor["rule"] != gone["rule"] {
                return Err(Refusal::new(
                    "conflicting_rules",
                    "These entries link different rule occurrences. Reconcile their rules before merging.",
                ));
            }
        }
        for field in ["evidence", "notes"] {
            let values = array_mut(survivor, field)?;
            values.extend(
                gone[field]
                    .as_array()
                    .ok_or_else(missing_facts)?
                    .iter()
                    .cloned(),
            );
            unique_strings(values);
        }
        let rules = self
            .values
            .get_mut(RULES)
            .and_then(Value::as_array_mut)
            .ok_or_else(missing_facts)?;
        for rule in rules {
            let before = rule.clone();
            for field in ["origin", "removal"] {
                if let Some(ids) = rule[field]
                    .get_mut("entry-ids")
                    .and_then(Value::as_array_mut)
                {
                    for id in ids.iter_mut().filter(|id| **id == removed) {
                        *id = json!(kept);
                    }
                    unique_strings(ids);
                }
            }
            if *rule != before {
                rule_changes.push(json!({"id": rule["id"], "before": before, "after": rule}));
            }
        }
        rule_changes.sort_by(|a, b| a["id"].as_str().cmp(&b["id"].as_str()));
        if !rule_changes.is_empty() {
            self.changed.insert(RULES.into());
        }
        self.retarget(kept, removed)
    }

    fn retarget(&mut self, kept: &str, removed: &str) -> Result<(), Refusal> {
        let mut rows: Vec<_> = self
            .positions
            .keys()
            .map(|id| self.entry(id))
            .collect::<Result<_, _>>()?;
        rows.sort_by(|a, b| a["date"].as_str().cmp(&b["date"].as_str()));
        let mut links = BTreeMap::<String, BTreeMap<String, Value>>::new();
        let retarget = |id| if id == removed { kept } else { id };
        for row in rows {
            let from = retarget(row["id"].as_str().ok_or_else(missing_facts)?);
            for link in row["possible-duplicate-of"]
                .as_array()
                .ok_or_else(missing_facts)?
            {
                let to = retarget(link["id"].as_str().ok_or_else(missing_facts)?);
                if from != to {
                    let (owner, target) = ordered_pair(from, to);
                    links.entry(owner.into()).or_default().insert(
                        target.into(),
                        json!({"id": target, "reason": link["reason"]}),
                    );
                }
            }
        }
        for (id, (path, index)) in &self.positions {
            if id != removed {
                let edges: Vec<_> = links.remove(id).unwrap_or_default().into_values().collect();
                let current = &mut self.values[path][*index]["possible-duplicate-of"];
                if current.as_array() != Some(&edges) {
                    *current = Value::Array(edges);
                    self.changed.insert(path.clone());
                }
            }
        }
        Ok(())
    }
}

fn array_mut<'a>(object: &'a mut Value, field: &str) -> Result<&'a mut Vec<Value>, Refusal> {
    object[field].as_array_mut().ok_or_else(missing_facts)
}

fn ordered_pair<'a>(one: &'a str, two: &'a str) -> (&'a str, &'a str) {
    if one < two { (one, two) } else { (two, one) }
}

fn unique_strings(values: &mut Vec<Value>) {
    let mut seen = HashSet::new();
    values.retain(|value| seen.insert(value.as_str().map(str::to_owned)));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn digest_matches_python_utf8_and_numeric_spelling() {
        let entry = serde_json::from_str(
            r#"{"z":[1e-07,1e+20,-0.0,999999999999999999999999],"é":{"\u0085":"é\u2028新","\u0001":"\t\r\n"}}"#,
        )
        .unwrap();
        assert_eq!(
            version(&entry, "entry-audit"),
            "50b59679e0e7d6eff7f98db1d2b22f42560bbb4e647b313d45b5c27a71311d3d"
        );
    }
}
