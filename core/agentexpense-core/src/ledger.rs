//! Cross-document format 2 checks. These operate on an in-memory ledger.

use std::borrow::Borrow;
use std::collections::{HashMap, HashSet};

use indexmap::IndexMap;

use crate::FieldError;
use crate::documents::{
    Account, Accounts, BalanceKind, Entry, ExpenseYear, ExtensionDefinition, Forecast, Manifest,
    Posting, RecurringSettings, Rule, RuleAmount, Statements, Trash, declared_points,
    simple_payment,
};
use crate::money::DEFAULT_PRECISION;

pub const ACCOUNTS: &str = "data/accounts.json";
pub const FORECAST: &str = "data/forecast.json";
pub const STATEMENTS: &str = "data/card-statements.json";
pub const SETTINGS: &str = "data/recurring-settings.json";
pub const TRASH: &str = "data/trash.json";
pub const MANIFEST: &str = "ledger.json";

#[derive(Debug)]
pub struct DocumentError {
    pub document: String,
    pub error: FieldError,
}

impl DocumentError {
    pub fn new(document: impl Into<String>, error: FieldError) -> Self {
        Self {
            document: document.into(),
            error,
        }
    }
}

impl std::fmt::Display for DocumentError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}:{}", self.document, self.error)
    }
}

impl std::error::Error for DocumentError {}

#[derive(Debug)]
pub struct Ledger {
    pub manifest: Manifest,
    pub extensions: IndexMap<String, ExtensionDefinition>,
    pub accounts: Accounts,
    pub years: IndexMap<String, ExpenseYear>,
    pub forecast: Forecast,
    pub statements: Statements,
    pub settings: Option<RecurringSettings>,
    pub trash: Option<Trash>,
}

impl Ledger {
    pub fn validate(&self, currency_codes: &[String]) -> Result<(), DocumentError> {
        LedgerChecks {
            accounts: &self.accounts,
            years: &self.years,
            forecast: &self.forecast,
            statements: &self.statements,
            trash: self.trash.as_ref(),
        }
        .validate(currency_codes)
    }
}

pub(crate) struct LedgerChecks<'a, E> {
    pub accounts: &'a Accounts,
    pub years: &'a IndexMap<String, Vec<E>>,
    pub forecast: &'a Forecast,
    pub statements: &'a Statements,
    pub trash: Option<&'a Trash>,
}

impl<E: Borrow<Entry>> LedgerChecks<'_, E> {
    pub fn validate(&self, currency_codes: &[String]) -> Result<(), DocumentError> {
        let declared = self.accounts.commodities.0.iter().enumerate().map(|(index, directive)| {
            commodity_symbol(directive).ok_or_else(|| problem(ACCOUNTS, format!("commodities.{index}"),
                format!("Commodity directive {directive:?} must be one symbol (quoted when it holds anything but letters or currency signs), or an amount with \".\" as its decimal mark")))
        }).collect::<Result<HashSet<_>, _>>()?;
        let points = declared_points(self.accounts);
        for (name, meta) in &self.accounts.accounts {
            if let Some(currency) = meta.currency() {
                let field = || format!("accounts.{name}.currency");
                if !declared.contains(currency) {
                    return Err(problem(
                        ACCOUNTS,
                        field(),
                        format!("{name}: account currency is not a declared commodity"),
                    ));
                }
                if !matches!(meta, Account::Points(_)) && points.contains(currency) {
                    return Err(problem(
                        ACCOUNTS,
                        field(),
                        "A points code must be distinct from other account commodities",
                    ));
                }
            }
        }

        let codes = currency_codes.iter().map(String::as_str).collect();
        let mut checks = Checks {
            ledger: self,
            points: points.into_iter().collect(),
            codes,
            ids: HashMap::new(),
        };
        for (path, entries) in self.years {
            checks.year(path, entries)?;
        }
        checks.forecast()?;
        checks.statements()?;
        self.links_and_trash()
    }

    fn links_and_trash(&self) -> Result<(), DocumentError> {
        let actual: HashSet<&str> = self
            .years
            .values()
            .flatten()
            .map(|e| &*e.borrow().id)
            .collect();
        let rules: HashSet<&str> = self.forecast.0.iter().map(|r| &*r.id).collect();
        for (path, rows) in self.years {
            for (index, row) in rows.iter().map(Borrow::borrow).enumerate() {
                if row
                    .rule
                    .as_ref()
                    .is_some_and(|link| !rules.contains(&*link.id))
                {
                    return Err(problem(
                        path,
                        format!("{index}.rule.id"),
                        format!("{}: rule link must name an existing rule", row.id),
                    ));
                }
                for (link_index, link) in row.possible_duplicate_of.iter().enumerate() {
                    if !actual.contains(&*link.id) {
                        return Err(problem(
                            path,
                            format!("{index}.possible-duplicate-of.{link_index}.id"),
                            format!(
                                "{}: duplicate link must name an existing, greater actual entry ID",
                                row.id
                            ),
                        ));
                    }
                }
            }
        }
        let mut trashed = HashSet::<&str>::new();
        let mut operations = HashSet::new();
        let mut stored_paths = HashSet::new();
        if let Some(trash) = self.trash {
            for (index, item) in trash.iter().enumerate() {
                if !trashed.insert(&item.entry.id) || actual.contains(&*item.entry.id) {
                    return Err(problem(
                        TRASH,
                        format!("{index}.entry.id"),
                        "Trash entries must be unique and absent from the ledger",
                    ));
                }
                if !operations.insert(&item.id) {
                    return Err(problem(
                        TRASH,
                        format!("{index}.id"),
                        "Trash operation IDs must be unique",
                    ));
                }
                let sources: HashSet<&str> = item
                    .entry
                    .evidence
                    .iter()
                    .map(|source| &**source)
                    .filter(|s| s.starts_with("Bills/"))
                    .collect();
                let mapped: HashSet<&str> = item
                    .files
                    .iter()
                    .map(|file| &*file.original)
                    .chain(item.kept.iter().map(|file| &*file.path))
                    .collect();
                if mapped.len() != item.files.len() + item.kept.len() || mapped != sources {
                    return Err(problem(
                        TRASH,
                        format!("{index}.files"),
                        "Trash evidence must map every Bills source exactly once",
                    ));
                }
                for (file_index, file) in item.files.iter().enumerate() {
                    if !file
                        .stored
                        .starts_with(&format!("data/trash-files/{}/", item.id))
                        || file.original.split('/').any(|part| part == "..")
                        || !stored_paths.insert(&file.stored)
                    {
                        return Err(problem(
                            TRASH,
                            format!("{index}.files.{file_index}"),
                            "Trash files must stay inside their operation folder",
                        ));
                    }
                }
                for (file_index, file) in item.kept.iter().enumerate() {
                    if file.path.split('/').any(|part| part == "..") {
                        return Err(problem(
                            TRASH,
                            format!("{index}.kept.{file_index}.path"),
                            "Kept Trash evidence must stay inside Bills",
                        ));
                    }
                }
            }
        }
        for (index, rule) in self.forecast.0.iter().enumerate() {
            for (field, evidence) in [
                (
                    "origin",
                    rule.origin.as_ref().map(|origin| &origin.entry_ids.0),
                ),
                (
                    "removal",
                    rule.removal.as_ref().map(|removal| &removal.entry_ids.0),
                ),
            ] {
                if let Some(evidence) = evidence {
                    for (item, identity) in evidence.iter().enumerate() {
                        if !actual.contains(&**identity) && !trashed.contains(&**identity) {
                            return Err(problem(
                                FORECAST,
                                format!("{index}.{field}.entry-ids.{item}"),
                                format!(
                                    "{}: rule evidence must name existing actual entries",
                                    rule.id
                                ),
                            ));
                        }
                    }
                }
            }
        }
        Ok(())
    }
}

struct Checks<'a, E> {
    ledger: &'a LedgerChecks<'a, E>,
    points: HashSet<&'a str>,
    codes: HashSet<&'a str>,
    ids: HashMap<&'a str, &'a str>,
}

impl<'a, E: Borrow<Entry>> Checks<'a, E> {
    fn identity(&mut self, path: &'a str, index: usize, id: &'a str) -> Result<(), DocumentError> {
        if let Some(previous) = self.ids.insert(id, path) {
            return Err(problem(
                path,
                format!("{index}.id"),
                format!("Duplicate id {id}: {previous} and {path}"),
            ));
        }
        Ok(())
    }

    fn year(&mut self, path: &'a str, entries: &'a [E]) -> Result<(), DocumentError> {
        let name = path.rsplit('/').next().expect("document path");
        let year = name
            .strip_suffix(".json")
            .filter(|year| year.chars().count() == 4 && year.chars().all(decimal_digit))
            .ok_or_else(|| problem(path, "", format!("Not a calendar-year filename: {name}")))?;
        let mut previous = "";
        for (index, entry) in entries.iter().map(Borrow::borrow).enumerate() {
            self.identity(path, index, &entry.id)?;
            self.postings(path, index, &entry.id, &entry.postings.0)?;
            if !entry.date.starts_with(year) {
                return Err(problem(
                    path,
                    format!("{index}.date"),
                    format!(
                        "{}: date {} does not belong in {name}",
                        entry.id, entry.date
                    ),
                ));
            }
            if &*entry.date < previous {
                return Err(problem(
                    path,
                    format!("{index}.date"),
                    format!("{name}: dates out of order at {}", entry.id),
                ));
            }
            previous = &entry.date;
        }
        Ok(())
    }

    fn forecast(&mut self) -> Result<(), DocumentError> {
        for (index, rule) in self.ledger.forecast.0.iter().enumerate() {
            self.identity(FORECAST, index, &rule.id)?;
            self.postings(FORECAST, index, &rule.id, &rule.postings.0)?;
            forecast_rule(rule, self.ledger.accounts, index)?;
        }
        Ok(())
    }

    fn statements(&mut self) -> Result<(), DocumentError> {
        let mut previous = "";
        for (index, statement) in self.ledger.statements.iter().enumerate() {
            let (id, start, end) = statement.boundaries();
            self.identity(STATEMENTS, index, id)?;
            if start.as_bytes() > end.as_bytes() {
                return Err(problem(
                    STATEMENTS,
                    format!("{index}.start"),
                    format!("{id}: statement start is after end"),
                ));
            }
            if &**end < previous {
                return Err(problem(
                    STATEMENTS,
                    format!("{index}.end"),
                    format!("card-statements.json: statements out of end-date order at {id}"),
                ));
            }
            previous = end;
        }
        Ok(())
    }

    fn postings(
        &self,
        path: &str,
        row: usize,
        id: &str,
        postings: &[Posting],
    ) -> Result<(), DocumentError> {
        for (index, posting) in postings.iter().enumerate() {
            let meta = self.ledger.accounts.accounts.get(&posting.account);
            let cost = posting.cost.as_ref();
            let unit = &*posting.commodity;
            let quantity = &posting.amount.value;
            let assertion = posting.assertion.as_ref();
            let reject = |field: &str, reason: &str| {
                problem(
                    path,
                    format!("{row}.postings.{index}.{field}"),
                    format!("{id}: {reason}"),
                )
            };
            if cost.is_some_and(|cost| self.points.contains(&*cost.commodity)) {
                return Err(reject("cost.commodity", "points cannot be a cost currency"));
            }
            if self.points.contains(unit) {
                if path == FORECAST {
                    return Err(reject("commodity", "recurring rules cannot include points"));
                }
                if quantity.is_whole()
                    && assertion.is_some_and(|assertion| {
                        assertion.amount.value.integer_digits() > DEFAULT_PRECISION
                    })
                {
                    // Decimal % 1 raises DivisionImpossible when its quotient
                    // exceeds the default context precision.
                    return Err(reject(
                        "assert.amount",
                        "points balance exceeds the decimal remainder precision",
                    ));
                }
                if !quantity.is_whole()
                    || assertion.is_some_and(|assertion| !assertion.amount.value.is_whole())
                {
                    return Err(reject(
                        "amount",
                        "points postings and balances must use whole points",
                    ));
                }
                let points_account = matches!(meta, Some(Account::Points(_)));
                if !points_account
                    && !matches!(
                        &*posting.account,
                        "Income:Rewards" | "Expenses:Points Expired" | "Equity:Opening Balances"
                    )
                {
                    return Err(reject(
                        "account",
                        "points must use a points account or its rewards, expiry or opening counterpart",
                    ));
                }
                if cost.is_some_and(|cost| {
                    !points_account
                        || !quantity.is_negative()
                        || !self.codes.contains(&*cost.commodity)
                }) {
                    return Err(reject(
                        "cost",
                        "only outgoing points can have a cost in money",
                    ));
                }
            }
            let Some(currency) = meta.and_then(Account::currency) else {
                continue;
            };
            let investment = meta.and_then(Account::balance_kind) == Some(BalanceKind::Investment);
            let unit_holding = investment && !self.codes.contains(unit);
            if unit != currency && !unit_holding {
                return Err(reject(
                    "commodity",
                    &format!(
                        "{} must use its account currency {currency}, got {unit}",
                        posting.account
                    ),
                ));
            }
            if unit_holding
                && !quantity.is_zero()
                && !cost.is_some_and(|c| self.codes.contains(&*c.commodity))
            {
                return Err(reject("cost", "investment units need a cost in a currency"));
            }
            if let Some(assertion) = assertion {
                let asserted = &*assertion.commodity;
                if !(asserted == currency || investment && !self.codes.contains(asserted)) {
                    return Err(reject(
                        "assert.commodity",
                        &format!(
                            "assertion must use its account currency {currency} or investment units"
                        ),
                    ));
                }
            }
        }
        Ok(())
    }
}

fn forecast_rule(rule: &Rule, accounts: &Accounts, index: usize) -> Result<(), DocumentError> {
    if !rule.anchor_matches() {
        return Err(problem(
            FORECAST,
            format!("{index}.schedule.anchor-day"),
            format!("{}: schedule.from must agree with anchor-day", rule.id),
        ));
    }
    if rule.amount == RuleAmount::Varies && !simple_payment(rule, &accounts.accounts) {
        return Err(problem(
            FORECAST,
            format!("{index}.postings"),
            format!(
                "{}: only simple two-posting payments in one currency can vary",
                rule.id
            ),
        ));
    }
    // Bill.occurrence already equals the rule date, and the anchor check
    // guarantees period_for at that date returns the same occurrence.
    Ok(())
}

fn problem(path: &str, field: impl Into<String>, reason: impl Into<String>) -> DocumentError {
    DocumentError::new(
        path,
        FieldError {
            field: field.into(),
            reason: reason.into(),
        },
    )
}

pub fn commodity_symbol(directive: &str) -> Option<&str> {
    if directive.contains(['\r', '\n']) {
        return None;
    }
    let value =
        directive.trim_matches(|c: char| c.is_whitespace() || matches!(c, '\u{001c}'..='\u{001f}'));
    let symbol = |s: &str| {
        if let Some(inner) = s.strip_prefix('"').and_then(|s| s.strip_suffix('"')) {
            !inner.is_empty() && !inner.contains('"')
        } else {
            !s.is_empty() && (s.chars().all(letter) || s.chars().all(currency_sign))
        }
    };
    if symbol(value) {
        return Some(value.trim_matches('"'));
    }
    let style = |s: &str| {
        let s = s.strip_prefix('-').unwrap_or(s);
        s.split_once('.').is_some_and(|(whole, fraction)| {
            whole
                .split(',')
                .all(|part| !part.is_empty() && part.chars().all(decimal_digit))
                && fraction.chars().all(decimal_digit)
        })
    };
    for (index, _) in value.char_indices().skip(1) {
        let (left, right) = value.split_at(index);
        let (left, right) = (left.strip_suffix(' ').unwrap_or(left), right);
        if symbol(left) && style(right) {
            return Some(left.trim_matches('"'));
        }
        if style(left) && symbol(right) {
            return Some(right.trim_matches('"'));
        }
    }
    None
}

use crate::unicode::{currency_sign, decimal_digit, letter};
