//! Plan checked reconciliation and staged statement preparation.

use std::collections::{BTreeMap, BTreeSet};

use serde::Deserialize;
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};

use super::rules::payments::{self, Addition, Ledger};
use super::{Context, EvidenceOperation, Plan, Refusal, Snapshot, missing_facts};
use crate::Decode;
use crate::documents::Statement;
use crate::money::{DEFAULT_PRECISION, Decimal};

const ACCOUNTS: &str = "data/accounts.json";
const RULES: &str = "data/forecast.json";
const STATEMENTS: &str = "data/card-statements.json";
const OPENING: &str = "Equity:Opening Balances";
const UNCATEGORIZED: &str = "Expenses:Uncategorized";

#[derive(Debug, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Command {
    Apply,
    Export {
        output: String,
        statements: Vec<Value>,
    },
    Organize {
        output: String,
        data: Value,
        files: Vec<BatchFile>,
    },
}

#[derive(Debug, Deserialize)]
pub struct BatchFile {
    basename: String,
    source: String,
    fallback: String,
    target: String,
    same_file: bool,
    fallback_same: bool,
    source_exists: bool,
    fallback_exists: bool,
    target_exists: bool,
}

#[derive(Debug, Deserialize)]
pub struct State {
    statement: Value,
    checklist: Vec<Item>,
    #[serde(default)]
    allow_confirmation: bool,
    counts: Value,
    decisions: Value,
    extraction: String,
    runs: Value,
    account: String,
    currency: String,
    label: String,
    original_name: String,
    upload: String,
    source: String,
    reconciliation: String,
    opening_day: String,
    entry_template: Value,
    known_commodities: BTreeSet<String>,
    currencies: BTreeSet<String>,
    learn_mapping: bool,
    ignored: BTreeSet<String>,
    payment_words: Map<String, Value>,
    points: BTreeSet<String>,
}

#[derive(Debug, Deserialize)]
struct Item {
    row: Row,
    rule: String,
    entry_id: Option<String>,
    decision: Option<Decision>,
    postings: Option<Vec<Value>>,
    needs_user: bool,
    #[serde(default)]
    candidates: Vec<Candidate>,
    duplicate_reason: Option<String>,
    conversion: Option<Conversion>,
    confirmation_refusal: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct Row {
    date: String,
    serial: String,
    description: String,
    amount: String,
    direction: String,
    page: Option<Value>,
    citation: Option<Value>,
    reference: Option<String>,
    balance: Option<String>,
    foreign_amount: Option<String>,
    foreign_currency: Option<String>,
}

#[derive(Debug, Deserialize)]
struct Decision {
    action: String,
    account: Option<String>,
    entry_id: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct Candidate {
    entry_id: String,
    day_distance: i64,
}

/// The reader's checked allocation of the billed total over the foreign postings.
#[derive(Debug, Deserialize)]
struct Conversion {
    shares: Option<Vec<String>>,
    prior_amount: Option<String>,
    currency: Option<String>,
    error: Option<String>,
}

fn string(value: &Value) -> &str {
    value.as_str().unwrap_or_default()
}

fn rows(value: &Value) -> &[Value] {
    value.as_array().map_or(&[], Vec::as_slice)
}

fn array(value: &mut Value) -> Result<&mut Vec<Value>, Refusal> {
    value.as_array_mut().ok_or_else(missing_facts)
}

fn decimal(text: &str) -> Result<Decimal, Refusal> {
    Decimal::parse(text).ok_or_else(missing_facts)
}

fn money(value: &Decimal) -> String {
    let mut fixed = value.fixed();
    if !fixed.contains('.') {
        fixed.push_str(".00");
    }
    fixed
}

fn cents(value: &Decimal) -> Result<String, Refusal> {
    // Applying a card registers two-place amounts. The built-in reader already
    // supplies two places, while custom readers may supply more.
    let text = value.fixed();
    let (whole, fraction) = text.split_once('.').unwrap_or((&text, ""));
    let mut places = fraction.bytes().chain(std::iter::repeat(b'0'));
    let first = places.next().unwrap();
    let second = places.next().unwrap();
    let guard = places.next().unwrap();
    let truncated = format!("{whole}.{}{}", char::from(first), char::from(second));
    if guard > b'5'
        || guard == b'5'
            && (!(second - b'0').is_multiple_of(2) || fraction.bytes().skip(3).any(|d| d != b'0'))
    {
        let step = if text.starts_with('-') {
            "-0.01"
        } else {
            "0.01"
        };
        Ok(decimal(&truncated)?.add(&decimal(step)?).fixed())
    } else {
        Ok(truncated)
    }
}

fn year(day: &str) -> Result<String, Refusal> {
    Ok(format!(
        "data/expenses/{}.json",
        day.get(..4).ok_or_else(missing_facts)?
    ))
}

fn expense(path: &str) -> bool {
    path.starts_with("data/expenses/")
}

fn posting(account: &str, amount: &str, currency: &str) -> Value {
    json!({"account": account, "amount": amount, "commodity": currency,
           "cost": null, "assert": null, "notes": []})
}

impl Row {
    fn signed(&self) -> Result<Decimal, Refusal> {
        let amount = decimal(&self.amount)?.rounded(DEFAULT_PRECISION);
        Ok(if self.direction == "Debit" {
            amount.negate()
        } else {
            amount
        })
    }

    fn member(&self) -> Value {
        json!({"date": self.date, "serial": self.serial, "description": self.description,
               "amount": self.amount, "direction": self.direction, "citation": self.citation,
               "reference": self.reference, "balance": self.balance, "entry-id": null,
               "disposition": null, "review-candidates": []})
    }

    fn original(&self) -> Option<(&str, &str)> {
        self.foreign_amount
            .as_deref()
            .filter(|s| !s.is_empty())
            .zip(self.foreign_currency.as_deref())
    }
}

impl Item {
    fn confirmation(&self, allowed: bool, entry: &mut Value, currency: &str) -> Option<Value> {
        if !allowed || entry["status"] != "pending" {
            return None;
        }
        let row = &self.row;
        let mut detail = json!({"id": entry["id"], "description": entry["description"],
            "date": entry["date"], "amount": row.amount, "currency": currency});
        if let Some(reason) = &self.confirmation_refusal {
            detail["reason"] = json!(reason);
        } else {
            entry["status"] = json!("confirmed");
        }
        Some(detail)
    }

    fn action(&self) -> &str {
        self.decision.as_ref().map_or("", |d| &d.action)
    }

    fn identity(&self) -> Option<&str> {
        match self.action() {
            "match" => self.decision.as_ref().and_then(|d| d.entry_id.as_deref()),
            "" | "conversion" => self.entry_id.as_deref(),
            _ => None,
        }
    }

    fn convert(&self, bank: bool) -> bool {
        self.rule == "foreign_currency"
            && (self.action() == "conversion" || !bank && self.action().is_empty())
    }

    fn reason(&self, bank: bool) -> &str {
        if bank && let Some(reason) = self.duplicate_reason.as_deref().filter(|s| !s.is_empty()) {
            return reason;
        }
        if self.candidates.len() > 1 {
            "several-candidates"
        } else if self.candidates[0].day_distance > 3 {
            "amount-date-gap"
        } else {
            "dissimilar-name"
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pending_confirmation_respects_version_gate_and_prepared_refusal() {
        let mut item: Item = serde_json::from_value(json!({
            "row": {"date": "2026-01-02", "serial": "EX-1", "description": "Groceries",
                    "direction": "Debit", "amount": "20.00"},
            "rule": "exact", "needs_user": false
        }))
        .unwrap();
        let mut entry = json!({"id": "123", "description": "Groceries", "status": "pending",
                              "date": "2026-01-01"});
        assert!(item.confirmation(false, &mut entry, "INR").is_none());
        for reason in [
            "Waiting for a receipt.",
            "This entry was matched on an earlier statement.",
        ] {
            item.confirmation_refusal = Some(reason.to_owned());
            let summary = item.confirmation(true, &mut entry, "INR").unwrap();
            assert_eq!(summary["reason"], reason);
            assert_eq!(entry["status"], "pending");
        }
        item.confirmation_refusal = None;
        let summary = item.confirmation(true, &mut entry, "INR").unwrap();
        assert_eq!(summary["id"], "123");
        assert_eq!(summary["date"], "2026-01-01");
        assert_eq!(entry["status"], "confirmed");
    }
}

impl State {
    fn bank(&self) -> bool {
        self.statement["kind"] == "bank"
    }

    fn debt(&self) -> bool {
        self.statement["sourceBalanceStyle"] == "debt"
            || self.statement["source-balance-style"] == "debt"
    }

    fn end(&self) -> &str {
        string(&self.statement["periodEnd"])
    }

    fn entry(&self, id: &str, day: &str, description: &str, postings: Vec<Value>) -> Value {
        let mut entry = self.entry_template.clone();
        entry["id"] = json!(id);
        entry["date"] = json!(day);
        entry["description"] = json!(description);
        entry["postings"] = json!(postings);
        entry["evidence"] = json!([self.source]);
        entry
    }

    fn new_entry(&self, item: &Item, id: &str) -> Result<Value, Refusal> {
        let bank = self.bank();
        let row = &item.row;
        let postings = if let Some(choice) = &item.decision {
            if bank && !matches!(choice.action.as_str(), "account" | "pending") {
                return Err(Refusal::new(
                    "statement_account",
                    "New row has no approved account",
                ));
            }
            let signed = row.signed()?;
            let (paid, opposite) = if bank {
                (signed.clone(), signed.minus(DEFAULT_PRECISION))
            } else {
                let opposite = signed.negate();
                (opposite.minus(DEFAULT_PRECISION), opposite)
            };
            let format = if bank {
                |value: &Decimal| Ok(money(value)) as Result<String, Refusal>
            } else {
                cents
            };
            let account = choice.account.as_deref().ok_or_else(missing_facts)?;
            let mut line = posting(account, &format(&opposite)?, &self.currency);
            if let Some((amount, code)) = row.original() {
                let mut original = decimal(amount)?.rounded(DEFAULT_PRECISION);
                if bank && opposite.is_negative() || !bank && row.direction != "Debit" {
                    original = original.negate();
                }
                line["amount"] = json!(format(&original)?);
                line["commodity"] = json!(code);
                line["cost"] =
                    json!({"amount": row.amount, "commodity": self.currency, "per": "total"});
            }
            vec![
                line,
                posting(&self.account, &format(&paid)?, &self.currency),
            ]
        } else {
            item.postings
                .clone()
                .filter(|p| !p.is_empty())
                .ok_or_else(|| {
                    if bank {
                        Refusal::new("statement_account", "New row has no approved account")
                    } else {
                        Refusal::new("statement_postings", "New row has no approved postings")
                    }
                })?
        };
        let mut entry = self.entry(id, &row.date, &row.description, postings);
        if item.action() == "pending" {
            entry["status"] = json!("pending");
        }
        if let Some((amount, code)) = row.original() {
            let amount = if bank {
                amount.to_owned()
            } else {
                cents(&decimal(amount)?)?
            };
            entry["original-amount"] = json!({"amount": amount, "commodity": code});
        }
        if bank {
            if let Some(reference) = row.reference.as_deref().filter(|s| !s.is_empty()) {
                entry["references"] = json!({"reference": reference, "order-id": []});
            }
            let cited = row
                .citation
                .as_ref()
                .and_then(|c| c.get("row"))
                .filter(|r| !r.is_null() && r.as_i64() != Some(0));
            if cited.is_some()
                || row
                    .page
                    .as_ref()
                    .is_some_and(|p| !p.is_null() && p.as_i64() != Some(0))
            {
                entry["statement"] = json!({"end": null, "serial": null, "page": null,
                    "source-page": if cited.is_none() { row.page.as_ref() } else { None }, "source-row": cited});
            }
        }
        Ok(entry)
    }

    fn opening(&self, id: &str) -> Result<Value, Refusal> {
        let mut balance = if self.bank() {
            decimal(string(&self.statement["openingBalance"]))?
        } else {
            decimal(string(&self.statement["previousBalance"]))?.minus(DEFAULT_PRECISION)
        };
        if self.bank() {
            let before = rows(&self.statement["rows"])
                .iter()
                .filter(|row| string(&row["date"]) < self.opening_day.as_str());
            let mut covered = Decimal::default();
            for row in before {
                let row: Row = serde_json::from_value(row.clone()).map_err(|_| missing_facts())?;
                covered = covered.add(&row.signed()?).rounded(DEFAULT_PRECISION);
            }
            balance = balance.add(&covered).rounded(DEFAULT_PRECISION);
        }
        let opening = money(&balance);
        let opposite = money(&balance.minus(DEFAULT_PRECISION));
        let mut account = posting(&self.account, &opening, &self.currency);
        account["assert"] = json!({"amount": opening, "commodity": self.currency});
        Ok(self.entry(
            id,
            &self.opening_day,
            "Statement starting balance",
            vec![account, posting(OPENING, &opposite, &self.currency)],
        ))
    }

    fn closing(&self, id: &str) -> Value {
        let mut closing = posting(&self.account, "0.00", &self.currency);
        closing["assert"] =
            json!({"amount": self.statement["closingBalance"], "commodity": self.currency});
        self.entry(id, self.end(), "Statement closing balance", vec![closing])
    }

    fn summary(
        &self,
        id: &str,
        assertion: Option<&str>,
        members: Vec<Value>,
    ) -> Result<Value, Refusal> {
        let common = json!({"id": id, "account": self.account, "start": self.statement["periodStart"],
                            "end": self.end(), "source": self.source});
        let mut summary = common.as_object().unwrap().clone();
        if self.bank() {
            let balance = json!({"kind": "bank", "reader": self.statement["reader"], "rows": members.len(),
                "members": members, "opening-balance": self.statement["openingBalance"],
                "closing-balance": self.statement["closingBalance"], "debits": self.statement["debits"],
                "credits": self.statement["credits"], "assertion-id": assertion,
                "source-balance-style": if self.debt() { Some("debt") } else { None }});
            summary.extend(balance.as_object().unwrap().clone());
        } else {
            let advances = &self.statement["cashAdvances"];
            let card = json!({"kind": "card", "previous-balance": self.statement["previousBalance"],
                "purchases": self.statement["purchasesCharges"], "credits": self.statement["paymentsCredits"],
                "cash-advances": if advances.is_null() || decimal(string(advances))?.is_zero() { &Value::Null } else { advances },
                "total-due": self.statement["totalDue"], "rows": rows(&self.statement["rows"]).len()});
            summary.extend(card.as_object().unwrap().clone());
        }
        let summary = Statement::decode(Value::Object(summary))
            .map_err(|error| Refusal::new("statement_summary", error.to_string()))?;
        serde_json::to_value(summary).map_err(|_| missing_facts())
    }

    fn reconciliation(&self) -> Value {
        let mut reconciliation = if self.bank() {
            self.statement.as_object().unwrap().clone()
        } else {
            [
                "account",
                "accountLabel",
                "currency",
                "card_last4",
                "periodStart",
                "periodEnd",
                "previousBalance",
                "purchasesCharges",
                "paymentsCredits",
                "totalDue",
                "rows",
            ]
            .into_iter()
            .map(|key| (key.to_owned(), self.statement[key].clone()))
            .collect()
        };
        reconciliation.insert("source".to_owned(), json!(self.source));
        Value::Object(reconciliation)
    }

    fn update_entry(&self, item: &Item, entry: &mut Value) -> Result<(), Refusal> {
        let row = &item.row;
        if item.convert(self.bank()) {
            let conversion = item.conversion.as_ref().ok_or_else(missing_facts)?;
            if let Some(error) = &conversion.error {
                return Err(Refusal::new("statement_conversion", error));
            }
            let shares = conversion.shares.as_ref().ok_or_else(missing_facts)?;
            let mut shares = shares.iter();
            let currency = conversion.currency.as_deref().ok_or_else(missing_facts)?;
            for posting in array(&mut entry["postings"])? {
                if posting["commodity"].as_str() == row.foreign_currency.as_deref() {
                    let share = shares.next().ok_or_else(missing_facts)?;
                    posting["cost"] =
                        json!({"amount": share, "commodity": currency, "per": "total"});
                }
                if posting["account"] == self.account {
                    posting["amount"] = json!(if row.direction == "Debit" {
                        format!("-{}", row.amount)
                    } else {
                        row.amount.clone()
                    });
                }
            }
            let original = row.original().ok_or_else(missing_facts)?;
            let old = conversion
                .prior_amount
                .as_deref()
                .ok_or_else(missing_facts)?;
            array(&mut entry["notes"])?.push(json!(format!(
                "statement charge: {} {currency} for {} {}; replaces {old} {currency} prior card posting",
                row.amount, original.0, original.1
            )));
        }
        if self.bank() {
            let mut postings = rows(&entry["postings"])
                .iter()
                .filter(|p| p["account"] == self.account);
            let posting = postings.next();
            if postings.next().is_some() {
                return Err(Refusal::new(
                    "statement_posting",
                    format!(
                        "{}: reconciliation needs exactly one card posting",
                        entry["id"].as_str().unwrap_or_default()
                    ),
                ));
            }
            if posting.is_none_or(|p| {
                !decimal(string(&p["amount"]))
                    .is_ok_and(|a| row.signed().is_ok_and(|b| a.equals(&b)))
            }) {
                return Err(Refusal::new(
                    "statement_amount",
                    "Matched account amount changed since review",
                ));
            }
        } else {
            if entry["date"] != row.date {
                let previous = string(&entry["date"]);
                let note = format!(
                    "statement printed date: {}; replaces recorded date {previous}",
                    row.date
                );
                array(&mut entry["notes"])?.push(json!(note));
                entry["date"] = json!(row.date);
            }
            let old = &entry["statement"];
            entry["statement"] = json!({"end": self.end(), "serial": row.serial, "page": row.page,
                "source-page": old["source-page"], "source-row": old["source-row"]});
            array(&mut entry["notes"])?.extend([
                json!(format!("statement merchant: {}", row.description)),
                json!(format!(
                    "statement charge: {} {} ({})",
                    row.amount, self.currency, row.direction
                )),
            ]);
        }
        let evidence = array(&mut entry["evidence"])?;
        if !evidence.iter().any(|path| path == &self.source) {
            evidence.push(json!(self.source));
        }
        Ok(())
    }
}

fn link_pair(
    actual: &mut [Value],
    index: &BTreeMap<String, usize>,
    one: &str,
    two: &str,
    reason: &str,
) -> Result<(), Refusal> {
    let valid = [
        "amount-date-gap",
        "dissimilar-name",
        "several-candidates",
        "overlapping-statements",
        "imported-after-start",
    ];
    if one == two
        || !index.contains_key(one)
        || !index.contains_key(two)
        || !valid.contains(&reason)
    {
        return Err(Refusal::new(
            "statement_duplicate",
            "Invalid possible duplicate pair",
        ));
    }
    let (owner, target) = (one.min(two), one.max(two));
    let links = array(&mut actual[index[owner]]["possible-duplicate-of"])?;
    links.retain(|link| link["id"] != target);
    links.push(json!({"id": target, "reason": reason}));
    links.sort_by(|a, b| string(&a["id"]).cmp(string(&b["id"])));
    Ok(())
}

fn account_declarations(
    state: &State,
    declarations: &mut Value,
    actual: &[Value],
    new: &[String],
) -> Result<(), Refusal> {
    let entries = actual
        .iter()
        .filter(|e| state.bank() || new.iter().any(|id| e["id"] == *id));
    let postings = entries
        .flat_map(|e| rows(&e["postings"]))
        .collect::<Vec<_>>();
    if postings.iter().any(|p| p["account"] == UNCATEGORIZED) {
        declarations["accounts"]
            .as_object_mut()
            .ok_or_else(missing_facts)?
            .entry(UNCATEGORIZED)
            .or_insert_with(|| json!({"category": null}));
    }
    let mut codes = state.known_commodities.clone();
    let directives = array(&mut declarations["commodities"])?;
    if state.bank() {
        for code in postings
            .iter()
            .map(|p| string(&p["commodity"]))
            .collect::<BTreeSet<_>>()
        {
            if !codes.contains(code) {
                let directive = if crate::ledger::commodity_symbol(code) == Some(code) {
                    code.to_owned()
                } else {
                    json!(code).to_string()
                };
                directives.push(json!(directive));
            }
        }
    } else {
        for code in postings
            .iter()
            .flat_map(|p| [string(&p["commodity"]), string(&p["cost"]["commodity"])])
        {
            if state.currencies.contains(code) && codes.insert(code.to_owned()) {
                directives.push(json!(code));
            }
        }
    }
    Ok(())
}

fn digest(mut value: Value) -> String {
    value.sort_all_objects();
    format!("{:x}", Sha256::digest(value.to_string()))
}

fn statement_payments(
    state: &State,
    context: &Context,
    declarations: &Value,
    actual: &mut [Value],
    rules: &mut Value,
    added: &[String],
) -> Result<(Vec<Value>, Vec<Value>), Refusal> {
    if added.is_empty() || rows(rules).is_empty() {
        return Ok((vec![], vec![]));
    }
    let mut ledger: Ledger = serde_json::from_value(json!({
        "actual": actual.iter().filter(|e| !state.ignored.contains(string(&e["id"]))).collect::<Vec<_>>(),
        "rules": rules, "accounts": declarations["accounts"], "points": state.points, "words": state.payment_words
    })).map_err(|_| missing_facts())?;
    let before = ledger.rules.clone();
    let mut pending: BTreeSet<_> = added
        .iter()
        .filter(|id| !state.ignored.contains(*id))
        .cloned()
        .collect();
    let mut bills = vec![];
    for entry in actual {
        let id = string(&entry["id"]).to_owned();
        if !pending.remove(&id) {
            continue;
        }
        let outcome = payments::addition(
            &mut ledger,
            Addition {
                entry: entry.clone(),
                today: string(&entry["date"]).to_owned(),
                text: String::new(),
                cadence: ("month".into(), 1),
                typed_words: vec![],
                billed_cadence: false,
                declined: vec![],
                usual: None,
                rule_hash_matches: false,
                update_rule: false,
                statement: true,
                pending: pending.clone(),
            },
            &mut || Err(missing_facts()),
        )?;
        *entry = outcome["entry"].clone();
        if let Some(old) = ledger.actual.iter_mut().find(|old| old["id"] == id) {
            old["rule"] = entry["rule"].clone();
        }
        let result = &outcome["result"];
        if let Some(bill) = result.get("paid_bill") {
            let audit_id = context
                .new_ids
                .get("bill_audit")
                .and_then(|ids| ids.get(bills.len()))
                .ok_or_else(missing_facts)?;
            let mut row = context.audit_row("rule");
            row["id"] = json!(audit_id);
            let request =
                digest(json!({"statement": context.operation_id, "entry": id, "bill": bill}));
            let fields = json!({"rule_action": "bill-paid", "rule_id": result["rule"]["id"],
                "request_id": context.operation_id, "request_hash": request, "rule_changes": result["rule_changes"],
                "bill": bill, "text": "", "entry_id": id,
                "files": [{"original_name": state.original_name, "filed_path": state.source}], "doubts": []});
            row.extend(fields.as_object().expect("bill fields").clone());
            bills.push(Value::Object(row));
        }
    }
    let mut changes: Vec<_> = before
        .iter()
        .zip(&ledger.rules)
        .filter(|(old, new)| old != new)
        .map(|(old, new)| json!({"id": old["id"], "before": old, "after": new}))
        .collect();
    changes.sort_by(|a, b| string(&a["id"]).cmp(string(&b["id"])));
    *rules = json!(ledger.rules);
    Ok((bills, changes))
}

fn apply(mut snapshot: Snapshot, context: Context) -> Result<Plan, Refusal> {
    let state = snapshot.statements.take().ok_or_else(missing_facts)?;
    let bank = state.bank();
    if state
        .checklist
        .iter()
        .any(|i| i.needs_user && i.decision.is_none())
    {
        return Err(Refusal::new(
            "statement_undecided",
            "There are undecided statement rows",
        ));
    }
    if bank && state.checklist.iter().all(|i| i.rule == "pre_start") {
        return Err(Refusal::new(
            "statement_pre_start",
            "This statement is entirely covered by opening balances. No entries should be applied.",
        ));
    }
    let mut documents = snapshot.documents;
    let mut actual: Vec<_> = documents
        .iter()
        .filter(|(path, _)| expense(path))
        .flat_map(|(_, entries)| rows(entries).iter().cloned())
        .collect();
    actual.sort_by_key(|row| string(&row["date"]).to_owned());
    let mut index: BTreeMap<_, _> = actual
        .iter()
        .enumerate()
        .map(|(i, e)| (string(&e["id"]).to_owned(), i))
        .collect();
    let mut ids = context
        .new_ids
        .get("entry")
        .into_iter()
        .flatten()
        .map(String::as_str);
    let mut allocate = || ids.next().ok_or_else(missing_facts);
    let mut statements = documents.remove(STATEMENTS).ok_or_else(missing_facts)?;
    let mut declarations = documents.remove(ACCOUNTS).ok_or_else(missing_facts)?;
    let opening = if !actual.iter().any(|e| {
        rows(&e["postings"])
            .iter()
            .any(|p| p["account"] == state.account)
    }) && !rows(&statements)
        .iter()
        .any(|s| s["account"] == state.account)
    {
        let id = allocate()?;
        declarations["accounts"]
            .as_object_mut()
            .ok_or_else(missing_facts)?
            .entry(OPENING)
            .or_insert_with(|| json!({}));
        actual.push(state.opening(id)?);
        index.insert(id.to_owned(), actual.len() - 1);
        Some(id)
    } else {
        None
    };
    // The card path allocates the statement ID before inserting new entries.
    let card_id = if bank { None } else { Some(allocate()?) };
    let mut members = vec![];
    let mut matched = vec![];
    let mut confirmed = vec![];
    let mut pending_matches = vec![];
    let mut added = vec![];
    let mut uncertain = vec![];
    let mut used = BTreeSet::new();
    let mut converted = 0;
    let mut skipped = 0;
    for item in &state.checklist {
        let mut member = item.row.member();
        if bank && item.rule == "pre_start" {
            member["disposition"] = json!("pre-start");
            skipped += 1;
        } else if bank && item.rule == "overlap" && item.action() == "pending" {
            if item.candidates.is_empty() {
                return Err(Refusal::new(
                    "statement_overlap",
                    "An overlapping row needs an existing member",
                ));
            }
            member["disposition"] = json!("overlap-pending");
            member["review-candidates"] = json!(
                item.candidates
                    .iter()
                    .map(|c| &c.entry_id)
                    .collect::<Vec<_>>()
            );
            skipped += 1;
        } else if let Some(id) = item.identity().filter(|id| !id.is_empty()) {
            if !used.insert(id) {
                return Err(Refusal::new(
                    "statement_assigned",
                    "An entry was assigned more than once",
                ));
            }
            let position = *index.get(id).ok_or_else(missing_facts)?;
            let entry = &mut actual[position];
            state.update_entry(item, entry)?;
            if let Some(detail) =
                item.confirmation(state.allow_confirmation, entry, &state.currency)
            {
                if item.confirmation_refusal.is_some() {
                    pending_matches.push(detail);
                } else {
                    confirmed.push(detail);
                }
            }
            matched.push(id.to_owned());
            converted += usize::from(item.convert(bank));
            let existing = bank && matches!(item.rule.as_str(), "already_in_ledger" | "overlap");
            skipped += usize::from(existing);
            member["disposition"] = json!(if existing {
                "already-in-ledger"
            } else {
                "recorded"
            });
            member["entry-id"] = json!(id);
        } else {
            let id = allocate()?;
            let mut entry = state.new_entry(item, id)?;
            if !bank {
                state.update_entry(item, &mut entry)?;
            }
            actual.push(entry);
            index.insert(id.to_owned(), actual.len() - 1);
            added.push(id.to_owned());
            member["disposition"] = json!("recorded");
            member["entry-id"] = json!(id);
            if item.action() == "pending" && !item.candidates.is_empty() {
                uncertain.push((id, item));
            }
        }
        if bank {
            members.push(member);
        }
    }
    if bank {
        let metadata = &mut declarations["accounts"][&state.account];
        let config = &state.statement["readerConfig"];
        if (metadata["statement"].is_null() || state.learn_mapping) && config.is_object() {
            metadata["statement"] = json!({"reader": config["reader"], "identifier": config["identifier"], "options": config["options"]});
        }
    }
    account_declarations(&state, &mut declarations, &actual, &added)?;
    for (id, item) in uncertain {
        for candidate in &item.candidates {
            link_pair(
                &mut actual,
                &index,
                id,
                &candidate.entry_id,
                item.reason(bank),
            )?;
        }
    }
    let assertion = if bank {
        let id = allocate()?;
        if state.debt() {
            None
        } else {
            actual.push(state.closing(id));
            Some(id)
        }
    } else {
        None
    };
    let summary_id = match card_id {
        Some(id) => id,
        None => allocate()?,
    };
    array(&mut statements)?.push(state.summary(summary_id, assertion, members)?);
    if bank {
        array(&mut statements)?.sort_by(|a, b| string(&a["end"]).cmp(string(&b["end"])));
    }
    actual.sort_by_key(|row| string(&row["date"]).to_owned());
    let rules = documents.get_mut(RULES).ok_or_else(missing_facts)?;
    let (mut audit, changes) =
        statement_payments(&state, &context, &declarations, &mut actual, rules, &added)?;
    for (path, content) in &mut documents {
        if expense(path) {
            *content = json!([]);
        }
    }
    for entry in actual {
        let path = year(string(&entry["date"]))?;
        array(documents.entry(path).or_insert_with(|| json!([])))?.push(entry);
    }
    documents.insert(ACCOUNTS.to_owned(), declarations);
    documents.insert(STATEMENTS.to_owned(), statements);
    documents.insert(state.reconciliation.clone(), state.reconciliation());
    let entry_ids = matched
        .iter()
        .chain(&added)
        .map(String::as_str)
        .chain(assertion)
        .chain(opening)
        .collect::<Vec<_>>();
    let mut statement = state.statement.clone();
    statement["source"] = json!(state.source);
    let mut record = context.audit_row("statement");
    record.extend(Map::from_iter([
        ("statement".into(), statement),
        ("counts".into(), state.counts.clone()),
        ("decisions".into(), state.decisions.clone()),
        ("entry_ids".into(), json!(entry_ids)),
        ("extraction".into(), json!(state.extraction)),
        ("runs".into(), state.runs.clone()),
    ]));
    if !changes.is_empty() {
        record.insert("rule_changes".into(), json!(changes));
    }
    let confirmed_ids: Vec<_> = confirmed.iter().map(|entry| string(&entry["id"])).collect();
    if !confirmed_ids.is_empty() {
        record.insert("confirmed_entry_ids".into(), json!(confirmed_ids));
    }
    let confirmed_line = if confirmed_ids.is_empty() {
        "none".to_owned()
    } else {
        confirmed_ids.join(", ")
    };
    audit.push(Value::Object(record));
    let mut result = json!({"entry_ids": entry_ids, "changed": matched.len(), "added": added.len(),
                            "converted": converted, "source": state.source, "end": state.end(), "audit_id": context.audit_id});
    if !confirmed.is_empty() {
        result["confirmed"] = json!(confirmed);
    }
    if !pending_matches.is_empty() {
        result["pending_matches"] = json!(pending_matches);
    }
    let counts = if bank {
        result["skipped"] = json!(skipped);
        format!(
            "Matched {} entries; added {}; skipped {skipped}.",
            matched.len(),
            added.len()
        )
    } else {
        format!(
            "Matched {} entries; converted {converted}; added {}.",
            matched.len(),
            added.len()
        )
    };
    let attribution = if bank {
        string(&state.statement["reader"])
    } else {
        &state.extraction
    };
    let message = format!(
        "Reconcile {} statement ending {}\n\n{counts}\nConfirmed: {confirmed_line}\nSource: {}\nStatement: {}\nAdded-by: dashboard statements ({attribution})",
        state.label,
        state.end(),
        state.source,
        context.operation_id,
    );
    let mut plan = Plan::new(snapshot.versions, &context, result);
    plan.receipt.request_hash = Some(digest(json!({
        "statement": state.statement, "decisions": state.decisions, "account": state.account,
        "source": state.source, "upload": state.upload, "reconciliation": state.reconciliation
    })));
    plan.documents = documents;
    plan.audit = audit;
    plan.message = Some(message);
    plan.evidence.push(EvidenceOperation::Copy {
        upload: state.upload,
        target: state.source,
    });
    Ok(plan)
}

fn staged(
    snapshot: Snapshot,
    context: Context,
    output: String,
    data: Value,
    evidence: Vec<EvidenceOperation>,
    result: Value,
) -> Plan {
    let mut plan = Plan::new(snapshot.versions, &context, result);
    plan.documents.insert(output, data);
    plan.evidence = evidence;
    plan
}

fn export(
    snapshot: Snapshot,
    context: Context,
    output: String,
    input: Vec<Value>,
) -> Result<Plan, Refusal> {
    let mut statements = vec![];
    let mut transactions = vec![];
    for value in input {
        let source = &value["source"];
        let mut fields = value["statement"]
            .as_object()
            .ok_or_else(missing_facts)?
            .clone();
        let input_rows = fields.shift_remove("rows").ok_or_else(missing_facts)?;
        fields.insert("sourceFile".into(), source.clone());
        fields.insert("transactionCount".into(), json!(rows(&input_rows).len()));
        for row in rows(&input_rows) {
            transactions.push(json!({
                "date": row["date"], "serialNumber": row["serial"], "description": row["description"],
                "amount": row["amount"], "currency": fields.get("currency"), "direction": row["direction"],
                "pageNumber": row["page"], "internationalAmount": row["foreignAmount"],
                "internationalCurrency": row["foreignCurrency"], "statementEnd": fields.get("periodEnd"),
                "sourceFile": source,
            }));
        }
        statements.push(Value::Object(fields));
    }
    let result = json!({"statementCount": statements.len(), "transactionCount": transactions.len(), "errorCount": 0});
    let data = json!({"statements": statements, "transactions": transactions, "errors": []});
    Ok(staged(snapshot, context, output, data, vec![], result))
}

fn organize(
    snapshot: Snapshot,
    context: Context,
    output: String,
    mut data: Value,
    files: Vec<BatchFile>,
) -> Result<Plan, Refusal> {
    let mut destinations = BTreeMap::new();
    let mut exists = BTreeMap::new();
    let mut evidence = vec![];
    let mut moved = vec![];
    let statements = array(&mut data["statements"])?;
    if statements.len() != files.len() {
        return Err(missing_facts());
    }
    for (statement, file) in statements.iter_mut().zip(files) {
        let BatchFile {
            basename,
            source,
            fallback,
            target,
            same_file,
            fallback_same,
            source_exists,
            fallback_exists,
            target_exists,
        } = file;
        if destinations
            .insert(basename.clone(), target.clone())
            .is_some_and(|old| old != target)
        {
            return Err(Refusal::new(
                "statement_batch_duplicate",
                format!("Duplicate statement filename maps to multiple dates: {basename}"),
            ));
        }
        let (source, same_file, source_exists) =
            if exists.get(&source).copied().unwrap_or(source_exists) {
                (source, same_file, true)
            } else {
                (fallback, fallback_same, fallback_exists)
            };
        if !same_file {
            if !exists.get(&source).copied().unwrap_or(source_exists) {
                return Err(Refusal::new("statement_batch_missing", source));
            }
            if exists.get(&target).copied().unwrap_or(target_exists) {
                return Err(Refusal::new("statement_batch_exists", target));
            }
            exists.insert(source.clone(), false);
            exists.insert(target.clone(), true);
            moved.push(json!({"from": source, "to": target}));
            evidence.push(EvidenceOperation::Move {
                source,
                target: target.clone(),
            });
        }
        statement["sourceFile"] = json!(target);
    }
    for row in array(&mut data["transactions"])? {
        let source = row["sourceFile"].as_str().ok_or_else(missing_facts)?;
        let basename = source
            .trim_end_matches('/')
            .rsplit('/')
            .next()
            .unwrap_or_default();
        let target = destinations.get(basename).ok_or_else(|| {
            Refusal::new(
                "statement_batch_unknown",
                format!("Transaction references an unknown statement PDF: {source}"),
            )
        })?;
        row["sourceFile"] = json!(target);
    }
    let result = json!({"moved": moved, "statement_count": destinations.len()});
    Ok(staged(snapshot, context, output, data, evidence, result))
}

pub(super) fn plan(
    command: Command,
    snapshot: Snapshot,
    context: Context,
) -> Result<Plan, Refusal> {
    match command {
        Command::Apply => apply(snapshot, context),
        Command::Export { output, statements } => export(snapshot, context, output, statements),
        Command::Organize {
            output,
            data,
            files,
        } => organize(snapshot, context, output, data, files),
    }
}
