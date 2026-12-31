//! The audit log: how each entry was added, and what was decided about recurring rules.

use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::Path;

use serde_json::{Map, Value};

use crate::Result;
use crate::json::{Json, Writer};
use crate::rules::payment_facts;
use crate::store::Store;

pub fn read(root: &Path) -> Result<Vec<Value>> {
    let folder = root.join("data/additions");
    let mut files = match fs::read_dir(&folder) {
        Ok(files) => files
            .map(|file| file.map(|file| file.file_name().to_string_lossy().into_owned()))
            .collect::<std::io::Result<Vec<_>>>()?,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(error) => return Err(error.into()),
    };
    files.sort();
    if let Some(file) = files.iter().find(|file| !year_file(file)) {
        return Err(format!("Invalid audit file: {file}").into());
    }
    let mut records = Vec::new();
    let mut ids = HashSet::new();
    for file in &files {
        let text = fs::read_to_string(folder.join(file))?;
        for line in text.split('\n').filter(|line| !line.is_empty()) {
            let record: Value =
                serde_json::from_str(line).map_err(|error| format!("{file}: {error}"))?;
            let id = text_of(&record, "id");
            if record["version"].as_f64() != Some(1.0)
                || id.len() != 32
                || !id.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
                || !ids.insert(id.to_owned())
            {
                return Err("Invalid or duplicate audit record".into());
            }
            records.push(record);
        }
    }
    Ok(records)
}

fn year_file(name: &str) -> bool {
    name.strip_suffix(".jsonl")
        .is_some_and(|year| year.len() == 4 && year.bytes().all(|b| b.is_ascii_digit()))
}

/// A text member of a record, or nothing.
pub fn text_of<'r>(record: &'r Value, key: &str) -> &'r str {
    record[key].as_str().unwrap_or_default()
}

fn list<'r>(record: &'r Value, key: &str) -> &'r [Value] {
    record[key].as_array().map_or(&[], Vec::as_slice)
}

/// The published evidence of how an entry was added, without its runs and tool payloads.
pub struct Provenance<'r>(&'r Map<String, Value>);

/// The latest addition of each entry.
pub fn provenance(records: &[Value]) -> HashMap<&str, Provenance<'_>> {
    records
        .iter()
        .filter(|record| {
            record["kind"] == "draft"
                && record["outcome"] == "added"
                && !text_of(record, "entry_id").is_empty()
        })
        .filter_map(|record| Some((text_of(record, "entry_id"), Provenance(record.as_object()?))))
        .collect()
}

fn member(writer: &mut Writer, key: &str, value: Option<&Value>) {
    if let Some(value) = value {
        writer.field(key, value);
    }
}

fn truthy(value: &Value) -> bool {
    !value.is_null() && value != ""
}

impl Json for Provenance<'_> {
    fn write(&self, writer: &mut Writer) {
        let record = self.0;
        let items = |key: &str| {
            record
                .get(key)
                .and_then(Value::as_array)
                .into_iter()
                .flatten()
        };
        writer.object(|writer| {
            member(writer, "auditId", record.get("id"));
            member(writer, "text", record.get("text"));
            member(writer, "time", record.get("time"));
            let client = record.get("client_time").filter(|time| truthy(time));
            member(writer, "savedAt", client.or(record.get("saved_at")));
            writer.key("questions");
            writer.array(|writer| {
                for question in items("questions") {
                    writer.item(Question(question));
                }
            });
            member(writer, "doubts", record.get("doubts"));
            let mut models: Vec<String> = Vec::new();
            for run in items("runs") {
                let part = |key| match run.get(key) {
                    None => "undefined".to_owned(),
                    Some(Value::String(text)) => text.clone(),
                    Some(value) => value.to_string(),
                };
                let model = format!("{} · {}", part("model"), part("effort"));
                if !models.contains(&model) {
                    models.push(model);
                }
            }
            writer.field("models", models);
        });
    }
}

struct Question<'r>(&'r Value);

impl Json for Question<'_> {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            member(writer, "question", self.0.get("question"));
            member(writer, "answer", self.0.get("answer"));
        });
    }
}

/// What the audit log says about each recurring rule.
#[derive(Default)]
pub struct Decisions<'r> {
    /// Entries whose recording as a rule's payment was undone.
    pub ignored: HashSet<&'r str>,
    /// The rule folded into another, with its occurrence, by the entry that paid for both.
    pub combined: HashMap<&'r str, Combined<'r>>,
    pub reviews: HashMap<&'r str, &'r Value>,
    pub states: HashMap<&'r str, &'r str>,
    /// What each payment was when the owner said it isn't a rule's, by rule and entry
    /// (`match_decisions` in `payment_matches.py`).
    dismissed: HashMap<(&'r str, &'r str), &'r Value>,
}

pub struct Combined<'r> {
    pub primary: &'r str,
    pub rule: &'r str,
    pub occurrence: &'r str,
}

impl<'r> Decisions<'r> {
    pub fn new(records: &'r [Value]) -> Self {
        let mut decisions = Self::default();
        let undone: HashSet<_> = records
            .iter()
            .filter(|record| record["kind"] == "rule" && record["rule_action"] == "undone")
            .map(|record| text_of(record, "undoes"))
            .collect();
        for record in records {
            if undone.contains(text_of(record, "id")) {
                decisions.ignored.insert(text_of(record, "entry_id"));
            }
            match text_of(record, "kind") {
                "change" => decisions.combine(record),
                "retention" => decisions.separate(&record["result"]),
                "correction" => {
                    let link = (&record["after"]["rule"], text_of(record, "entry_id"));
                    decisions.dismissed.remove(&(text_of(link.0, "id"), link.1));
                }
                "rule-review" => {
                    let rule = text_of(record, "rule_id");
                    decisions.reviews.insert(rule, record);
                    decisions
                        .states
                        .insert(rule, text_of(record, "rule_verdict"));
                }
                "rule" => decisions.act(record),
                _ => {}
            }
        }
        decisions
    }

    fn act(&mut self, record: &'r Value) {
        let state = match text_of(record, "rule_action") {
            "undone" => {
                self.ignored.insert(text_of(record, "reversal_id"));
                return;
            }
            "match-dismissed" => {
                let pair = (text_of(record, "rule_id"), text_of(record, "entry_id"));
                self.dismissed.insert(pair, &record["payment_facts"]);
                return;
            }
            "match-undone" => {
                let pair = (text_of(record, "rule_id"), text_of(record, "entry_id"));
                self.dismissed.remove(&pair);
                return;
            }
            "kept" => "owner-kept",
            "removed" => "owner-removed",
            _ => return,
        };
        let changed = list(record, "rule_changes")
            .iter()
            .map(|change| text_of(change, "id"));
        for rule in std::iter::once(text_of(record, "rule_id")).chain(changed) {
            self.reviews.remove(rule);
            self.states.insert(rule, state);
        }
    }

    /// Restore can leave out the second link: another payment covers that date.
    fn separate(&mut self, result: &'r Value) {
        let entry = text_of(result, "entry_id");
        for left in list(result, "covered_dates") {
            if self.combined.get(entry).is_some_and(|pair| {
                pair.rule == text_of(left, "id") && pair.occurrence == text_of(left, "occurrence")
            }) {
                self.combined.remove(entry);
            }
        }
    }

    fn combine(&mut self, record: &'r Value) {
        for edit in list(record, "entries") {
            let Some(field) = edit["changed_fields"].get("rule").filter(|f| truthy(f)) else {
                continue;
            };
            let entry = text_of(edit, "id");
            self.combined.remove(entry);
            let link = &field["after"];
            self.dismissed.remove(&(text_of(link, "id"), entry));
            if record["note"] != "Combined recurring payment" || link.is_null() {
                continue;
            }
            for rule in list(record, "rules") {
                let before = &rule["changed_fields"]["date"]["before"];
                if rule["id"] != link["id"] && *before == link["occurrence"] {
                    let combined = Combined {
                        primary: text_of(link, "id"),
                        rule: text_of(rule, "id"),
                        occurrence: text_of(link, "occurrence"),
                    };
                    self.dismissed.remove(&(combined.rule, entry));
                    self.combined.insert(entry, combined);
                }
            }
        }
    }

    /// The payments that don't count for a rule: the owner said so, and what they pay for,
    /// their amount and their description haven't changed since.
    pub fn dismissed(&self, store: &'r Store<'_>) -> HashSet<(&'r str, &'r str)> {
        let entries: HashSet<_> = self.dismissed.keys().map(|(_, entry)| *entry).collect();
        let facts: HashMap<_, _> = store
            .transactions
            .iter()
            .filter(|transaction| entries.contains(&*transaction.id))
            .map(|transaction| (&*transaction.id, payment_facts(transaction, &store.book)))
            .collect();
        self.dismissed
            .iter()
            .filter(|((_, entry), before)| facts.get(entry).is_some_and(|now| now == **before))
            .map(|(pair, _)| *pair)
            .collect()
    }
}
