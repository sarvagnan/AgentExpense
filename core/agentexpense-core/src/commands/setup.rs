//! W6 setup and maintenance commands.

use std::collections::{BTreeMap, BTreeSet};

use serde::Deserialize;
use serde_json::{Map, Value, json};

use super::add_edit::Move;
use super::{
    Context, EvidenceOperation, MANIFEST, Plan, Receipt, Refusal, Snapshot, missing_facts,
    settings_plan,
};
use crate::documents::scalars::whitespace;
use crate::money::{DEFAULT_PRECISION, Decimal};

const ACCOUNTS: &str = "data/accounts.json";
const EQUITY: &str = "Equity:Opening Balances";
const FORECAST: &str = "data/forecast.json";
const PRICES: &str = "data/prices/mutual-funds.prices";
const STATEMENTS: &str = "data/card-statements.json";
const EXTENSION_GROUP: &str = "(the extension)";

#[derive(Debug, Deserialize)]
#[serde(rename_all = "snake_case", tag = "action")]
pub enum Command {
    ChangeName {
        name: String,
    },
    About {
        name: String,
        currency: String,
    },
    Schedule {
        enabled: bool,
        day: String,
        enabled_on: Option<String>,
    },
    Currency {
        code: String,
        account: Option<String>,
    },
    Declare {
        account: String,
        metadata: Value,
        directive: Option<String>,
        mode: Declaration,
    },
    Opening {
        start: String,
        balances: Vec<OpeningBalance>,
    },
    NewLedger {
        name: String,
        currency: String,
        locale: Option<String>,
        format: u32,
        id: String,
        year: u32,
        version: String,
    },
    Extension {
        name: String,
        listed: Vec<String>,
        fields: Option<Vec<String>>,
        actor: String,
    },
    Prices {
        identity: String,
        configured: Option<String>,
        header: Vec<String>,
        previous: Vec<Price>,
        current: Vec<Price>,
        fetched: Vec<Price>,
        scheduled: bool,
    },
    MatchPayment {
        documents: Map<String, Value>,
        description: String,
        resolution: Option<MatchResolution>,
    },
    CommitSettings {
        description: String,
        documents: Map<String, Value>,
        result: Map<String, Value>,
        audit_note: Option<String>,
        /// Evidence that follows an entry to its new date.
        #[serde(default)]
        moves: Vec<Move>,
        /// The weekly review finding that these changes settle.
        #[serde(default)]
        resolution: Option<MatchResolution>,
    },
}

#[derive(Debug, Deserialize)]
pub struct MatchResolution {
    id: String,
    review_issue_id: String,
    time: String,
    note: String,
}

impl MatchResolution {
    fn row(self, context: &Context) -> Value {
        json!({
            "version": 1, "id": self.id, "time": self.time, "kind": "review-resolution",
            "actor": "user", "review_issue_id": self.review_issue_id,
            "operation_id": context.operation_id, "note": self.note,
        })
    }
}

#[derive(Debug, Deserialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum Declaration {
    Dashboard,
    FirstRun,
    Setup,
}

#[derive(Debug, Deserialize)]
pub struct OpeningBalance {
    id: String,
    account: String,
    currency: String,
    held: String,
    equity: String,
}

#[derive(Debug, Deserialize)]
pub struct Price {
    key: [String; 3],
    text: String,
    numeric: String,
}

#[derive(Debug, Default, Deserialize)]
pub struct ItemVersions {
    before: BTreeMap<String, Map<String, Value>>,
    after: BTreeMap<String, Map<String, Value>>,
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
    let (documents, result) = match command {
        Command::ChangeName { name } => return change_name(name, snapshot, context),
        Command::About { name, currency } => {
            let mut manifest = snapshot.manifest()?;
            let unchanged = manifest["name"] == name && manifest["defaultCurrency"] == currency;
            manifest.insert("name".into(), json!(name));
            manifest.insert("defaultCurrency".into(), json!(currency));
            let documents = if unchanged {
                Map::new()
            } else {
                manifest_document(manifest)
            };
            (documents, json!({ "name": name, "currency": currency }))
        }
        Command::Schedule {
            enabled,
            day,
            enabled_on,
        } => {
            let mut manifest = snapshot.manifest()?;
            let modules = manifest
                .entry("modules")
                .or_insert(json!({}))
                .as_object_mut()
                .ok_or_else(missing_facts)?;
            if let Some(enabled_on) = enabled_on {
                modules.insert("weeklyReviewEnabledOn".into(), json!(enabled_on));
            }
            if !enabled {
                modules.shift_remove("weeklyReviewEnabledOn");
            }
            modules.insert("weeklyReview".into(), json!(enabled));
            modules.insert("weeklyReviewDay".into(), json!(day));
            (
                manifest_document(manifest),
                json!({ "enabled": enabled, "day": day }),
            )
        }
        Command::Currency { code, account } => currency(&mut snapshot, &code, account.as_deref())?,
        Command::Declare {
            account,
            metadata,
            directive,
            mode,
        } => {
            let mut declaration = take(&mut snapshot, ACCOUNTS)?;
            declare(&mut declaration, &account, metadata, directive, &mode)?;
            (
                Map::from_iter([(ACCOUNTS.into(), declaration)]),
                json!(account),
            )
        }
        Command::Opening { start, balances } => opening(&mut snapshot, &start, balances)?,
        Command::NewLedger {
            name,
            currency,
            locale,
            format,
            id,
            year,
            version,
        } => {
            let mut manifest = snapshot.manifest()?;
            manifest.extend(Map::from_iter([
                ("format".into(), json!(format)),
                ("id".into(), json!(id)),
                ("name".into(), json!(name)),
                ("defaultCurrency".into(), json!(currency)),
                ("auditStart".into(), json!({"after": null})),
            ]));
            if let Some(locale) = locale {
                manifest.insert("locale".into(), json!(locale));
            }
            let mut accounts = take(&mut snapshot, ACCOUNTS)?;
            accounts
                .as_object_mut()
                .ok_or_else(missing_facts)?
                .insert("commodities".into(), json!([currency]));
            let mut documents = manifest_document(manifest.clone());
            documents.insert(ACCOUNTS.into(), accounts);
            documents.insert(format!("data/expenses/{year}.json"), json!([]));
            let mut plan = output(snapshot, context, documents, Value::Object(manifest));
            plan.message = Some(format!(
                "Create ledger from the AgentExpense template (app v{version})"
            ));
            return Ok(plan);
        }
        Command::Extension {
            name,
            listed,
            fields,
            actor,
        } => {
            let (documents, summary, message) =
                extension(&mut snapshot, &name, &listed, fields.as_deref(), &actor)?;
            let mut plan = output(snapshot, context, documents, summary);
            plan.message = Some(message);
            return Ok(plan);
        }
        Command::Prices {
            identity,
            configured,
            header,
            previous,
            current,
            fetched,
            scheduled,
        } => {
            let mut plan = output(snapshot, context, Map::new(), json!(false));
            if configured.as_deref() == Some(&identity)
                && let Some((text, latest)) =
                    merge_prices(&identity, header, previous, current, fetched)
            {
                plan.text_files.insert(PRICES.into(), text);
                plan.receipt.result = json!({ "latest": latest });
                if scheduled {
                    plan.message = Some(format!("Add fund prices through {latest}"));
                }
            }
            return Ok(plan);
        }
        Command::MatchPayment {
            documents,
            description,
            resolution,
        } => {
            // Build the audit from the pinned rows, never from a caller-supplied plan.
            if documents.keys().any(|p| p != FORECAST && !expense_path(p)) {
                return Err(missing_facts());
            }
            let (paths_changed, entries, rules) = settings_facts(&snapshot.documents, &documents)?;
            // A late payment for an earlier due date leaves the rule's own date alone.
            let repayment = entries.before.iter().all(|(id, old)| {
                entries
                    .after
                    .get(id)
                    .is_some_and(|new| old.get("rule") == new.get("rule"))
            });
            let count = |rows: &ItemVersions, allowed: &[&str]| -> Result<usize, Refusal> {
                if rows.before.keys().ne(rows.after.keys()) {
                    return Err(missing_facts());
                }
                let mut changed = 0;
                for (id, old) in &rows.before {
                    let new = &rows.after[id];
                    if old != new {
                        if old
                            .keys()
                            .chain(new.keys())
                            .any(|k| old.get(k) != new.get(k) && !allowed.contains(&k.as_str()))
                        {
                            return Err(missing_facts());
                        }
                        changed += 1;
                    }
                }
                Ok(changed)
            };
            let charges = count(
                &entries,
                if repayment {
                    &["reimbursement", "postings"]
                } else {
                    &["rule"]
                },
            )?;
            let schedules = count(&rules, &["date", "schedule", "postings"])?;
            if repayment {
                if !(2..=101).contains(&charges) || schedules != 0 {
                    return Err(missing_facts());
                }
            } else if charges != 1 || schedules > 2 || resolution.is_some() {
                return Err(missing_facts());
            }
            let result = json!({"audit_id":context.audit_id});
            let close = resolution.map(|item| item.row(&context));
            let note = (schedules == 2).then(|| "Combined recurring payment".into());
            let changes = (paths_changed, entries, rules);
            let mut plan = audited(snapshot, context, description, changes, note);
            plan.audit.extend(close);
            plan.documents = documents;
            plan.receipt.result = result;
            return Ok(plan);
        }
        Command::CommitSettings {
            description,
            documents,
            result,
            audit_note,
            moves,
            resolution,
        } => {
            let (mut paths_changed, entries, rules) =
                settings_facts(&snapshot.documents, &documents)?;
            paths_changed.extend(moves.iter().map(
                |item| json!({"path": item.target, "status": "renamed", "source": item.source}),
            ));
            let close = resolution.map(|item| item.row(&context));
            let message = format!("{description}\n\nDraft: {}", context.operation_id);
            let note = audit_note.unwrap_or_else(|| "Settings via dashboard".into());
            let changes = (paths_changed, entries, rules);
            let mut plan = audited(snapshot, context, message, changes, Some(note));
            plan.audit.extend(close);
            plan.documents = documents;
            plan.evidence = moves
                .into_iter()
                .map(|item| EvidenceOperation::Move {
                    source: item.source,
                    target: item.target,
                })
                .collect();
            plan.receipt.result = Value::Object(result);
            return Ok(plan);
        }
    };
    Ok(output(snapshot, context, documents, result))
}

/// A plan whose only audit line records the changed documents, entries and rules.
fn audited(
    snapshot: Snapshot,
    context: Context,
    message: String,
    (paths, entries, rules): (Vec<Value>, ItemVersions, ItemVersions),
    note: Option<String>,
) -> Plan {
    let mut audit = context.audit_row("change");
    audit.extend([
        ("actor".into(), json!(context.actor)),
        ("message".into(), json!(message)),
        // The store replaces these two with the change's number.
        ("change_id".into(), json!("")),
        ("commit".into(), Value::Null),
        (
            "entries".into(),
            item_changes(entries, ["added", "changed", "removed"]),
        ),
        (
            "rules".into(),
            item_changes(rules, ["made", "edited", "removed"]),
        ),
        ("paths".into(), json!(paths)),
    ]);
    if let Some(note) = note {
        audit.insert("note".into(), json!(note));
    }
    let mut plan = output(snapshot, context, Map::new(), Value::Null);
    plan.message = Some(message);
    plan.audit.push(Value::Object(audit));
    plan
}

fn settings_facts(
    before: &Map<String, Value>,
    after: &Map<String, Value>,
) -> Result<(Vec<Value>, ItemVersions, ItemVersions), Refusal> {
    let (mut entries, mut rules) = (ItemVersions::default(), ItemVersions::default());
    let mut paths = Vec::new();
    for path in after.keys().collect::<BTreeSet<_>>() {
        let (old, new) = (before.get(path), &after[path]);
        if old == Some(new) {
            continue;
        }
        let status = if old.is_some() { "modified" } else { "added" };
        paths.push(json!({ "path": path, "status": status }));
        let versions = if expense_path(path) {
            &mut entries
        } else if path == FORECAST {
            &mut rules
        } else {
            continue;
        };
        for (image, index) in [
            (old, &mut versions.before),
            (Some(new), &mut versions.after),
        ] {
            if let Some(image) = image {
                for row in image.as_array().ok_or_else(missing_facts)? {
                    let id = row["id"].as_str().ok_or_else(missing_facts)?;
                    index.insert(
                        id.into(),
                        row.as_object().ok_or_else(missing_facts)?.clone(),
                    );
                }
            }
        }
    }
    Ok((paths, entries, rules))
}

fn output(
    snapshot: Snapshot,
    context: Context,
    documents: Map<String, Value>,
    result: Value,
) -> Plan {
    let mut plan = Plan::new(snapshot.versions, &context, result);
    plan.documents = documents;
    plan
}

fn take(snapshot: &mut Snapshot, path: &str) -> Result<Value, Refusal> {
    snapshot
        .documents
        .shift_remove(path)
        .ok_or_else(missing_facts)
}

fn manifest_document(manifest: Map<String, Value>) -> Map<String, Value> {
    Map::from_iter([(MANIFEST.into(), Value::Object(manifest))])
}

fn change_name(name: String, mut snapshot: Snapshot, context: Context) -> Result<Plan, Refusal> {
    let name = name.trim_matches(|c| c != '\u{feff}' && whitespace(c));
    if name.is_empty() || name.contains(['\r', '\n']) {
        return Err(Refusal::new("invalid_name", "Enter a name on one line"));
    }
    let mut manifest = snapshot.manifest()?;
    let state = snapshot.setup.as_ref().ok_or_else(missing_facts)?;
    let paths = if state.canonical_manifest && manifest["name"] == name {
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
        result: json!({ "name": name }),
    };
    Ok(settings_plan(
        snapshot, manifest, audit, message, receipt, context,
    ))
}

fn declare(
    declaration: &mut Value,
    account: &str,
    metadata: Value,
    directive: Option<String>,
    mode: &Declaration,
) -> Result<(), Refusal> {
    let accounts = declaration["accounts"]
        .as_object_mut()
        .ok_or_else(missing_facts)?;
    if accounts.contains_key(account) {
        let message = match mode {
            Declaration::Dashboard => "An account with this name already exists".into(),
            Declaration::FirstRun => format!(
                "An account called {} already exists. Choose it, or use another name.",
                metadata["label"].as_str().ok_or_else(missing_facts)?
            ),
            Declaration::Setup => format!("{account} is already declared."),
        };
        return Err(Refusal::new("duplicate_account", message));
    }
    if *mode != Declaration::Dashboard
        && !metadata["kind"].is_null()
        && accounts.iter().any(|(existing, meta)| {
            !meta["kind"].is_null()
                && (is_parent(existing, account) || is_parent(account, existing))
        })
    {
        return Err(Refusal::new(
            "nested_account",
            format!("{account} would nest inside or around another balance-sheet account."),
        ));
    }
    accounts.insert(account.into(), metadata);
    if let Some(directive) = directive {
        declaration["commodities"]
            .as_array_mut()
            .ok_or_else(missing_facts)?
            .push(json!(directive));
    }
    Ok(())
}

fn is_parent(parent: &str, child: &str) -> bool {
    child
        .strip_prefix(parent)
        .is_some_and(|suffix| suffix.starts_with(':'))
}

fn expense_path(path: &str) -> bool {
    path.starts_with("data/expenses/")
}

fn sort(rows: &mut [Value], key: &str) {
    rows.sort_by(|a, b| a[key].as_str().cmp(&b[key].as_str()));
}

fn posting(account: &str, amount: &str, commodity: &str, assertion: Value) -> Value {
    json!({ "account": account, "amount": amount, "commodity": commodity, "cost": null,
            "assert": assertion, "notes": [] })
}

fn opening(
    snapshot: &mut Snapshot,
    start: &str,
    balances: Vec<OpeningBalance>,
) -> Result<(Map<String, Value>, Value), Refusal> {
    let mut manifest = snapshot.manifest()?;
    manifest.insert("startDate".into(), json!(start));
    let groups: Map<_, _> = manifest["extensions"]
        .as_object()
        .ok_or_else(missing_facts)?
        .keys()
        .map(|key| (key.clone(), Value::Null))
        .collect();
    let path = format!(
        "data/expenses/{}.json",
        start.get(..4).ok_or_else(missing_facts)?
    );
    let mut rows = snapshot.documents.shift_remove(&path).unwrap_or(json!([]));
    let entries = rows.as_array_mut().ok_or_else(missing_facts)?;
    for balance in balances {
        let OpeningBalance {
            id,
            account,
            currency,
            held,
            equity,
        } = balance;
        let assertion = json!({ "amount": held, "commodity": currency });
        entries.push(json!({
            "id": id, "date": start, "status": "confirmed", "description": "Opening balance",
            "evidence": [], "statement": null, "references": null, "classification": null,
            "original-amount": null, "reimbursement": null, "excluded-from-estimate": null,
            "extensions": groups, "rule": null, "possible-duplicate-of": [], "notes": [],
            "postings": [posting(&account, &held, &currency, assertion), posting(EQUITY, &equity, &currency, Value::Null)]
        }));
    }
    sort(entries, "date");
    let mut accounts = take(snapshot, ACCOUNTS)?;
    let declarations = accounts["accounts"]
        .as_object_mut()
        .ok_or_else(missing_facts)?;
    declarations.entry(EQUITY).or_insert(json!({}));
    let documents = Map::from_iter([
        (ACCOUNTS.into(), accounts),
        (path, rows),
        (MANIFEST.into(), Value::Object(manifest)),
    ]);
    Ok((documents, Value::Null))
}

fn currency(
    snapshot: &mut Snapshot,
    code: &str,
    account: Option<&str>,
) -> Result<(Map<String, Value>, Value), Refusal> {
    let mut manifest = snapshot.manifest()?;
    let Some(account) = account else {
        check_code(code)?;
        manifest.insert("defaultCurrency".into(), json!(code));
        return Ok((
            manifest_document(manifest),
            json!({ "currency": code, "account": null }),
        ));
    };
    let mut accounts = take(snapshot, ACCOUNTS)?;
    let metadata = &mut accounts["accounts"][account];
    let old = metadata["currency"]
        .as_str()
        .filter(|value| !value.is_empty())
        .ok_or_else(|| Refusal::new("unknown_account", "Choose a declared balance-sheet account"))?
        .to_owned();
    if metadata["kind"] == "points" {
        return Err(Refusal::new(
            "points_currency",
            "The programme code is fixed for a points account.",
        ));
    }
    check_code(code)?;
    let mut documents = Map::new();
    for (path, rows) in &mut snapshot.documents {
        if !expense_path(path) && path != FORECAST {
            continue;
        }
        let mut changed = false;
        for entry in rows.as_array_mut().ok_or_else(missing_facts)? {
            if !entry["postings"]
                .as_array()
                .ok_or_else(missing_facts)?
                .iter()
                .any(|p| p["account"] == account)
            {
                continue;
            }
            relabel(
                entry,
                account,
                &old,
                code,
                expense_path(path),
                manifest.get("startDate"),
            )?;
            changed = true;
        }
        if changed {
            documents.insert(path.clone(), std::mem::take(rows));
        }
    }
    let statements = snapshot.documents[STATEMENTS]
        .as_array()
        .ok_or_else(missing_facts)?;
    if statements
        .iter()
        .any(|statement| statement["account"] == account)
    {
        return Err(Refusal::new(
            "statement_currency",
            format!("{account}: currency is fixed by a filed statement"),
        ));
    }
    metadata["currency"] = json!(code);
    // The adapter supplies parsed hledger symbols, including formatted declarations.
    if !snapshot.documents["commodity_symbols"]
        .as_array()
        .ok_or_else(missing_facts)?
        .contains(&json!(code))
    {
        accounts["commodities"]
            .as_array_mut()
            .ok_or_else(missing_facts)?
            .push(json!(code));
    }
    documents.shift_insert(0, ACCOUNTS.into(), accounts);
    Ok((documents, json!({ "currency": code, "account": account })))
}

fn check_code(code: &str) -> Result<(), Refusal> {
    if code.len() != 3 || !code.bytes().all(|b| b.is_ascii_uppercase()) {
        return Err(Refusal::new(
            "invalid_currency",
            "Currency must be a three-letter uppercase code",
        ));
    }
    Ok(())
}

fn decimal(value: &Value) -> Result<Decimal, Refusal> {
    value
        .as_str()
        .and_then(Decimal::parse)
        .ok_or_else(missing_facts)
}

fn relabel(
    entry: &mut Value,
    account: &str,
    old: &str,
    code: &str,
    actual: bool,
    start: Option<&Value>,
) -> Result<(), Refusal> {
    let date = entry["date"].as_str().ok_or_else(missing_facts)?.to_owned();
    let id = entry["id"].as_str().ok_or_else(missing_facts)?.to_owned();
    let postings = entry["postings"].as_array_mut().ok_or_else(missing_facts)?;
    let opening = actual
        && (postings.iter().any(|p| p["account"] == EQUITY)
            || (start.and_then(Value::as_str) == Some(&date)
                && postings.iter().all(|p| {
                    !p["assert"].is_null()
                        && p["amount"]
                            .as_str()
                            .is_some_and(|amount| amount.trim_matches(['-', '0', '.']).is_empty())
                })));
    if !opening {
        return Err(Refusal::new(
            "transaction_currency",
            format!("{account}: currency is fixed by transaction {id} on {date}"),
        ));
    }
    let equity = postings
        .iter()
        .position(|p| p["account"] == EQUITY && p["commodity"] == old && p["cost"].is_null());
    let mut delta = Decimal::default();
    for p in postings.iter_mut().filter(|p| p["account"] == account) {
        if p["commodity"] == old {
            delta = delta
                .add(&decimal(&p["amount"])?)
                .rounded(DEFAULT_PRECISION);
            p["commodity"] = json!(code);
        } else if p["cost"]["commodity"] == old {
            let cost = decimal(&p["cost"]["amount"])?.rounded(DEFAULT_PRECISION);
            let quantity = decimal(&p["amount"])?;
            let value = if p["cost"]["per"] == "unit" {
                let absolute = if quantity.is_negative() {
                    quantity.clone().negate()
                } else {
                    quantity.clone()
                };
                cost.multiply(&absolute.rounded(DEFAULT_PRECISION))
                    .rounded(DEFAULT_PRECISION)
            } else {
                cost
            };
            let signed = if quantity.is_negative() {
                value.negate()
            } else {
                value
            };
            delta = delta
                .add(&signed.rounded(DEFAULT_PRECISION))
                .rounded(DEFAULT_PRECISION);
            p["cost"]["commodity"] = json!(code);
        }
        if p["assert"]["commodity"] == old {
            p["assert"]["commodity"] = json!(code);
        }
    }
    if !delta.is_zero() {
        let equity = equity.ok_or_else(|| {
            Refusal::new(
                "opening_currency",
                format!("{account}: opening balance has no matching equity currency {old}"),
            )
        })?;
        let remainder = decimal(&postings[equity]["amount"])?
            .add(&delta)
            .rounded(DEFAULT_PRECISION);
        if remainder.is_zero() && postings[equity]["assert"].is_null() {
            postings[equity]["commodity"] = json!(code);
        } else {
            postings[equity]["amount"] = json!(two_places(&remainder));
            postings.push(posting(
                EQUITY,
                &two_places(&delta.negate()),
                code,
                Value::Null,
            ));
        }
    }
    Ok(())
}

fn two_places(value: &Decimal) -> String {
    let text = value.fixed();
    let (whole, fraction) = text.split_once('.').unwrap_or((&text, ""));
    if fraction.len() <= 2 {
        return format!("{whole}.{fraction:0<2}");
    }
    // For values smaller than one cent there may be no significant digit to keep.
    let precision = value.integer_digits() + 2;
    let leading = fraction.bytes().take_while(|digit| *digit == b'0').count();
    if whole.trim_start_matches('-') == "0" && leading >= 2 {
        let cents = fraction.as_bytes()[2] > b'5'
            || fraction.as_bytes()[2] == b'5'
                && fraction.as_bytes()[3..].iter().any(|digit| *digit != b'0');
        return format!(
            "{}0.0{}",
            if text.starts_with('-') { "-" } else { "" },
            u8::from(cents)
        );
    }
    let precision = if whole.trim_start_matches('-') == "0" {
        precision - leading
    } else {
        precision
    };
    let rounded = value.clone().rounded(precision).fixed();
    let (whole, fraction) = rounded.split_once('.').unwrap_or((&rounded, ""));
    format!("{whole}.{:0<2}", &fraction[..fraction.len().min(2)])
}

fn extension(
    snapshot: &mut Snapshot,
    name: &str,
    listed: &[String],
    fields: Option<&[String]>,
    actor: &str,
) -> Result<(Map<String, Value>, Value, String), Refusal> {
    let mut documents = std::mem::take(&mut snapshot.documents);
    let (mut added, mut removed, mut held, mut changed) =
        (BTreeSet::new(), BTreeSet::new(), BTreeMap::new(), 0);
    for (path, rows) in &mut documents {
        if !expense_path(path) && path != "data/trash.json" {
            continue;
        }
        for row in rows.as_array_mut().ok_or_else(missing_facts)? {
            let entry = if path == "data/trash.json" {
                row.get_mut("entry").ok_or_else(missing_facts)?
            } else {
                row
            };
            let entry = entry.as_object_mut().ok_or_else(missing_facts)?;
            let groups = entry
                .get("extensions")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            let mut values = groups.clone();
            match (fields, groups.get(name)) {
                (Some(fields), Some(Value::Object(group))) => {
                    for (key, value) in group {
                        if !fields.contains(key) {
                            removed.insert(key.clone());
                            if !value.is_null() {
                                *held.entry(key.clone()).or_insert(0) += 1;
                            }
                        }
                    }
                    let mut group_values = Map::new();
                    for key in fields {
                        if !group.contains_key(key) {
                            added.insert(key.clone());
                        }
                        group_values
                            .insert(key.clone(), group.get(key).cloned().unwrap_or(Value::Null));
                    }
                    let group = if group_values.values().any(|value| !value.is_null()) {
                        Value::Object(group_values)
                    } else {
                        Value::Null
                    };
                    values.insert(name.into(), group);
                }
                (Some(_), group) if group.is_none_or(Value::is_null) => {
                    if group.is_none() {
                        added.insert(EXTENSION_GROUP.into());
                    }
                    values.insert(name.into(), Value::Null);
                }
                (None, Some(group)) => {
                    if !group.is_null()
                        && group
                            .as_object()
                            .ok_or_else(missing_facts)?
                            .values()
                            .any(|v| !v.is_null())
                    {
                        *held.entry(EXTENSION_GROUP.into()).or_insert(0) += 1;
                    }
                    values.shift_remove(name);
                    removed.insert(EXTENSION_GROUP.into());
                }
                (None, None) => {}
                _ => return Err(missing_facts()),
            }
            let mut ordered = Map::new();
            for key in listed {
                if let Some(value) = values.shift_remove(key) {
                    ordered.insert(key.clone(), value);
                }
            }
            ordered.extend(values);
            // Extension and field order are significant even when JSON values compare equal.
            let wire = |value| serde_json::to_vec(value).map_err(|_| missing_facts());
            changed += usize::from(wire(&ordered)? != wire(&groups)?);
            entry.insert("extensions".into(), json!(ordered));
        }
    }
    if !held.is_empty() {
        let what = held
            .iter()
            .map(|(key, count)| format!("{count} entries hold values in {key}"))
            .collect::<Vec<_>>()
            .join("; ");
        return Err(Refusal::new(
            "valued_extension_field",
            format!(
                "Not changed: {what}. Clear those values (Edit entry) or keep the field, then run this again."
            ),
        ));
    }
    let listing = |values: &BTreeSet<String>| {
        let fields = values
            .iter()
            .map(String::as_str)
            .filter(|&v| v != EXTENSION_GROUP)
            .collect::<Vec<_>>();
        if fields.is_empty() {
            "none".into()
        } else {
            fields.join(", ")
        }
    };
    let listed = fields.is_some();
    let message = format!(
        "Update extension {name} via make extension-update\n\nListed: {}\nFields added: {}\nFields removed: {}\nEntries changed: {changed}\nAdded-by: {actor} (extension update)",
        if listed {
            "yes"
        } else {
            "no (removed from ledger.json)"
        },
        listing(&added),
        listing(&removed),
    );
    Ok((
        documents,
        json!({ "listed": listed, "added": added, "removed": removed, "changed": changed }),
        message,
    ))
}

fn merge_prices(
    identity: &str,
    mut header: Vec<String>,
    previous: Vec<Price>,
    current: Vec<Price>,
    fetched: Vec<Price>,
) -> Option<(String, String)> {
    let by_key = |rows: Vec<Price>| {
        rows.into_iter()
            .map(|row| (row.key.clone(), row))
            .collect::<BTreeMap<_, _>>()
    };
    let previous = by_key(previous);
    let mut current = by_key(current);
    let mut fetched = by_key(fetched);
    fetched.retain(|key, _| {
        current.get(key).map(|row| &row.text) == previous.get(key).map(|row| &row.text)
    });
    if !fetched.iter().any(|(key, row)| {
        current
            .get(key)
            .is_none_or(|old| old.numeric != row.numeric)
    }) {
        return None;
    }
    current.extend(fetched);
    if header.is_empty() {
        header = vec![
            format!("; Price source: {identity}"),
            "; Written by scripts/prices/fetch_fund_navs.py.".into(),
        ];
    }
    let mut text = header.join("\n") + "\n\n";
    for ([day, commodity, currency], row) in &current {
        use std::fmt::Write;
        writeln!(text, "P {day} \"{commodity}\" {} {currency}", row.text)
            .expect("writing to a string");
    }
    let ([latest, ..], _) = current.last_key_value()?;
    Some((text, latest.clone()))
}

fn item_changes(versions: ItemVersions, [added, edited, removed]: [&str; 3]) -> Value {
    let ItemVersions { before, after } = versions;
    let ids = before.keys().chain(after.keys()).collect::<BTreeSet<_>>();
    Value::Array(
        ids.into_iter()
            .filter_map(|id| match (before.get(id), after.get(id)) {
                (None, Some(value)) => Some(json!({ "id": id, "action": added, "entry": value })),
                (Some(value), None) => Some(json!({ "id": id, "action": removed, "entry": value })),
                (Some(old), Some(new)) if old != new => {
                    let fields: Map<_, _> = old
                        .keys()
                        .chain(new.keys())
                        .collect::<BTreeSet<_>>()
                        .into_iter()
                        .filter(|key| old.get(*key) != new.get(*key))
                        .map(|key| {
                            (
                                key.clone(),
                                json!({ "before": old.get(key), "after": new.get(key) }),
                            )
                        })
                        .collect();
                    Some(json!({ "id": id, "action": edited, "changed_fields": fields }))
                }
                _ => None,
            })
            .collect(),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn commit_settings_keeps_documents_audit_and_result_in_one_plan() {
        let path = "data/expenses/2026.json";
        let before = json!({ "ledger.json": { "name": "Cedar" }, (path): [] });
        let document = json!([{ "id": "0123456789abcdef", "description": "Opening balance" }]);
        let snapshot =
            serde_json::from_value(json!({"versions": {"ledger": "v1"}, "documents": before}))
                .unwrap();
        let command = serde_json::from_value(json!({"action": "commit_settings", "description": "Open Cedar",
            "documents": {"ledger.json": { "name": "Cedar" }, (path): document}, "result": {"start": "2026-10-01"}})).unwrap();
        let context =
            serde_json::from_value(json!({"time": "2026-10-01T12:00:00Z", "actor": "user",
            "operation_id": "a".repeat(32), "audit_id": "b".repeat(32)}))
            .unwrap();
        let plan = plan(command, snapshot, context).unwrap();
        assert_eq!(plan.versions["ledger"], "v1");
        assert_eq!(plan.documents[path], document);
        assert_eq!(plan.receipt.result, json!({"start": "2026-10-01"}));
        assert_eq!(plan.audit.len(), 1);
        assert_eq!(
            plan.audit[0]["message"],
            format!("Open Cedar\n\nDraft: {}", "a".repeat(32))
        );
        assert_eq!(
            plan.audit[0]["paths"],
            json!([{"path": path, "status": "modified"}])
        );
        assert_eq!(
            plan.audit[0]["entries"],
            json!([{"id": "0123456789abcdef", "action": "added", "entry": document[0]}])
        );
    }

    #[test]
    fn commit_settings_moves_evidence_and_settles_a_finding_with_one_change_line() {
        let snapshot =
            serde_json::from_value(json!({"versions": {"ledger": "v1"}, "documents": {}})).unwrap();
        let (source, target) = ("Bills/2026-10-01/slip.pdf", "Bills/2026-09-30/slip.pdf");
        let command =
            serde_json::from_value(json!({"action": "commit_settings", "description": "Move",
            "documents": {}, "result": {}, "moves": [{"source": source, "target": target}],
            "resolution": {"id": "c".repeat(32), "review_issue_id": "d".repeat(32),
                "time": "2026-10-01T12:00:00Z", "note": "Settled."}}))
            .unwrap();
        let context =
            serde_json::from_value(json!({"time": "2026-10-01T12:00:00Z", "actor": "user",
            "operation_id": "a".repeat(32), "audit_id": "b".repeat(32)}))
            .unwrap();
        let plan = plan(command, snapshot, context).unwrap();
        assert_eq!(
            json!(plan.evidence),
            json!([{"action": "move", "source": source, "target": target}])
        );
        assert_eq!(
            plan.audit[0]["paths"],
            json!([{"path": target, "status": "renamed", "source": source}])
        );
        assert_eq!(plan.audit[1]["kind"], "review-resolution");
        assert_eq!(plan.audit[1]["operation_id"], json!("a".repeat(32)));
        assert_eq!(plan.audit.len(), 2);
    }

    #[test]
    fn currency_relabel_splits_only_the_selected_opening_account() {
        let mut entry = json!({
            "id": "0000000000000001",
            "date": "2026-10-01",
            "postings": [
                posting("Assets:Cash", "12.00", "USD", json!({"amount": "12.00", "commodity": "USD"})),
                posting("Assets:Bank:Cedar", "18.00", "USD", Value::Null),
                posting(EQUITY, "-30.00", "USD", Value::Null)
            ]
        });
        relabel(&mut entry, "Assets:Cash", "USD", "EUR", true, None).unwrap();
        assert_eq!(
            entry["postings"],
            json!([
                posting(
                    "Assets:Cash",
                    "12.00",
                    "EUR",
                    json!({"amount": "12.00", "commodity": "EUR"})
                ),
                posting("Assets:Bank:Cedar", "18.00", "USD", Value::Null),
                posting(EQUITY, "-18.00", "USD", Value::Null),
                posting(EQUITY, "-12.00", "EUR", Value::Null)
            ])
        );
    }

    #[test]
    fn equity_rounding_uses_decimal_ties_to_even() {
        for (amount, expected) in [
            ("0.00500", "0.00"),
            ("-0.00501", "-0.01"),
            ("0.095", "0.10"),
            ("9.985", "9.98"),
            ("9.995", "10.00"),
        ] {
            assert_eq!(two_places(&Decimal::parse(amount).unwrap()), expected);
        }
    }
}
