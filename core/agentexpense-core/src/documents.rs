//! Closed format 2 documents and their document-local validators.

mod extensions;
mod manifest;
pub(crate) mod scalars;

pub use extensions::{ExtensionDefinition, ExtensionGroups};
pub use manifest::Manifest;
pub use scalars::*;
pub(crate) use scalars::{day_parts, month_len};

use indexmap::{IndexMap, IndexSet};
use serde::Serialize;
use serde_json::Value;

use crate::decoding::{NonEmpty, Unique, choice, record, require};
use crate::money::{BalanceLine, CostPer, DEFAULT_PRECISION, unbalanced};
use crate::{Decode, Definitions, FieldError};

choice!(Status { Confirmed => "confirmed", Pending => "pending" });
choice!(DuplicateReason {
    AmountDateGap => "amount-date-gap",
    DissimilarName => "dissimilar-name",
    SeveralCandidates => "several-candidates",
    OverlappingStatements => "overlapping-statements",
    ImportedAfterStart => "imported-after-start",
});
choice!(Frequency { Month => "month", Year => "year" });
choice!(RuleAmount { Fixed => "fixed", Varies => "varies" });
choice!(Lifecycle { Active => "active", Paused => "paused", Ended => "ended", Removed => "removed" });
choice!(OriginKind {
    Owner => "owner",
    SubscriptionWords => "subscription-words",
    MonthlyHistory => "monthly-history",
    HistoryPass => "history-pass",
});
choice!(BalanceKind {
    Bank => "bank", Card => "card", Cash => "cash", Wallet => "wallet",
    Loan => "loan", Investment => "investment", Person => "person",
});
choice!(PointsKind { Points => "points" });
choice!(CardKind { Card => "card" });
choice!(BankKind { Bank => "bank" });
choice!(BalanceStyle { Debt => "debt" });
choice!(Direction { Debit => "Debit", Credit => "Credit" });
choice!(Disposition {
    Recorded => "recorded", AlreadyInLedger => "already-in-ledger",
    PreStart => "pre-start", OverlapPending => "overlap-pending",
});

impl Decode for CostPer {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        match value.as_str() {
            Some("total") => Ok(Self::Total),
            Some("unit") => Ok(Self::Unit),
            _ => Err(FieldError::new("Expected total or unit")),
        }
    }
}

impl Decode for () {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        require(value.is_null(), "Input should be null")
    }
}

record!(Cost { amount: PositiveNumber => "amount", commodity: Commodity => "commodity", per: CostPer => "per" });
record!(Assertion { amount: Amount => "amount", commodity: Commodity => "commodity" });

record!(Posting {
    account: AccountName => "account",
    amount: Amount => "amount",
    commodity: Commodity => "commodity",
    cost: Option<Cost> => "cost",
    assertion: Option<Assertion> => "assert",
    notes: Vec<Note> => "notes",
} check Posting::check);

impl Posting {
    fn check(&self) -> Result<(), FieldError> {
        if let Some(cost) = &self.cost {
            require(
                cost.commodity != self.commodity,
                "a cost must be in a different commodity from its posting",
            )?;
            require(
                !matches!(cost.per, CostPer::Total) || !self.amount.value.is_zero(),
                "a total cost needs a non-zero amount",
            )?;
        }
        Ok(())
    }

    pub fn balance_line(&self) -> BalanceLine<'_> {
        BalanceLine {
            amount: &self.amount.value,
            commodity: &self.commodity,
            cost: self
                .cost
                .as_ref()
                .map(|cost| (&cost.amount.value, &*cost.commodity, cost.per)),
        }
    }
}

fn balanced(postings: &[Posting]) -> Result<(), FieldError> {
    match unbalanced(postings.iter().map(Posting::balance_line)) {
        Some(problem) => Err(FieldError::new(problem)),
        None => Ok(()),
    }
}

const EMPTY_GROUP: &str = "a group with no values must be null";

record!(StatementRow {
    end: Option<Day> => "end",
    serial: Option<Line> => "serial",
    page: Option<Positive> => "page",
    source_page: Option<Positive> => "source-page",
    source_row: Option<Positive> => "source-row",
} check |row: &StatementRow| require(
    row.end.is_some() || row.serial.is_some() || row.page.is_some() || row.source_page.is_some() || row.source_row.is_some(),
    EMPTY_GROUP,
));

record!(References {
    reference: Option<Line> => "reference",
    order_id: Unique<Line> => "order-id",
} check |r: &References| require(r.reference.is_some() || !r.order_id.0.is_empty(), EMPTY_GROUP));

record!(Money { amount: Number => "amount", commodity: Code => "commodity" });
record!(Reimbursement { group: Line => "group", label: Option<Line> => "label" });
record!(EstimateExclusion { reason: Line => "reason" });
record!(RuleLink { id: Id => "id", occurrence: Day => "occurrence" });
record!(DuplicateLink { id: Id => "id", reason: DuplicateReason => "reason" });

record!(Entry {
    id: Id => "id",
    date: Day => "date",
    status: Status => "status",
    description: Line => "description",
    evidence: Vec<Line> => "evidence",
    statement: Option<StatementRow> => "statement",
    references: Option<References> => "references",
    classification: Option<Line> => "classification",
    original_amount: Option<Money> => "original-amount",
    reimbursement: Option<Reimbursement> => "reimbursement",
    excluded_from_estimate: Option<EstimateExclusion> => "excluded-from-estimate",
    extensions: ExtensionGroups => "extensions",
    rule: Option<RuleLink> => "rule",
    possible_duplicate_of: Vec<DuplicateLink> => "possible-duplicate-of",
    notes: Vec<Note> => "notes",
    postings: NonEmpty<Posting> => "postings",
} check Entry::check);

impl Entry {
    fn check(&self) -> Result<(), FieldError> {
        balanced(&self.postings.0)?;
        if let Some(row) = &self.statement {
            require(
                row.end.is_none() || (row.serial.is_some() && row.page.is_some()),
                "a card statement row needs its serial and page",
            )?;
        }
        let mut previous = &self.id;
        for link in &self.possible_duplicate_of {
            require(
                *link.id > **previous,
                "possible-duplicate-of needs unique, sorted IDs greater than the entry ID",
            )?;
            previous = &link.id;
        }
        Ok(())
    }
}

record!(Schedule {
    every: Frequency => "every",
    from: Day => "from",
    interval: Positive => "interval",
    anchor_day: Option<AnchorDay> => "anchor-day",
});

record!(Origin {
    kind: OriginKind => "kind",
    words: Option<String> => "words",
    entry_ids: Unique<Id> => "entry-ids",
    came_back: bool => "came-back",
});

record!(Removal { date: Day => "date", entry_ids: Unique<Id> => "entry-ids" });
record!(Bill {
    amount: Unsigned => "amount",
    received: Day => "received",
    pay_by: Option<Day> => "pay-by",
    occurrence: Day => "occurrence",
    evidence: Unique<Line> => "evidence",
});

record!(Rule {
    id: Id => "id",
    date: Day => "date",
    status: Status => "status",
    description: Line => "description",
    schedule: Schedule => "schedule",
    amount: RuleAmount => "amount",
    lifecycle: Lifecycle => "lifecycle",
    origin: Option<Origin> => "origin",
    created: Option<Day> => "created",
    removal: Option<Removal> => "removal",
    bill: Option<Bill> => "bill",
    evidence: Vec<Line> => "evidence",
    references: Option<References> => "references",
    classification: Option<Line> => "classification",
    original_amount: Option<Money> => "original-amount",
    reimbursement: Option<Reimbursement> => "reimbursement",
    excluded_from_estimate: Option<EstimateExclusion> => "excluded-from-estimate",
    notes: Vec<Note> => "notes",
    postings: NonEmpty<Posting> => "postings",
} check Rule::check);

impl Rule {
    fn check(&self) -> Result<(), FieldError> {
        let postings = &self.postings.0;
        balanced(postings)?;
        require(
            self.date == self.schedule.from,
            "a rule date must equal schedule.from",
        )?;
        require(
            self.lifecycle != Lifecycle::Removed || self.removal.is_some(),
            "a removed rule needs removal",
        )?;
        require(
            postings.iter().all(|posting| posting.assertion.is_none()),
            "rule postings have no assert",
        )?;
        if self.amount == RuleAmount::Varies {
            require(
                postings.len() == 2
                    && postings[0].commodity == postings[1].commodity
                    && postings.iter().all(|p| p.cost.is_none()),
                "only simple two-posting payments in one currency can vary",
            )?;
        }
        if let Some(bill) = &self.bill {
            require(
                self.amount == RuleAmount::Varies
                    && bill.amount.value.is_positive()
                    && bill.occurrence == self.date,
                "a bill needs a varying rule, a positive amount and the current occurrence",
            )?;
        }
        Ok(())
    }

    pub fn next_due(&self) -> &Day {
        self.bill
            .as_ref()
            .and_then(|bill| bill.pay_by.as_ref())
            .unwrap_or(&self.date)
    }

    pub fn anchor_matches(&self) -> bool {
        let (year, month, day) = scalars::day_parts(&self.date).expect("validated day");
        self.schedule
            .anchor_day
            .as_ref()
            .is_none_or(|anchor| anchor.0.min(scalars::month_len(year, month)) == day)
    }
}

pub type ExpenseYear = Vec<Entry>;

#[derive(Debug, Serialize)]
#[serde(transparent)]
pub struct Forecast(pub Vec<Rule>);

impl Decode for Forecast {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        let rules = Vec::<Rule>::decode(value)?;
        for rule in &rules {
            for note in &rule.notes {
                if schedule_note(note) {
                    return Err(FieldError::new(format!(
                        "Rule {} ({}): use the next date and schedule for the next occurrence. Reword or remove note {}.",
                        rule.id,
                        rule.description,
                        serde_json::to_string(note).expect("serialize a string")
                    )));
                }
            }
        }
        Ok(Self(rules))
    }
}

fn schedule_note(note: &str) -> bool {
    let word = |c: char| crate::unicode::letter(c) || c.is_numeric() || c == '_';
    let lower: String = note
        .chars()
        .flat_map(|c| match c {
            'ſ' => 's'.to_lowercase(),
            'İ' | 'ı' => 'i'.to_lowercase(),
            _ => c.to_lowercase(),
        })
        .collect();
    [
        "next payment",
        "next renewal",
        "next contribution",
        "next due",
        "next forecast payment",
        "next forecast renewal",
        "next forecast contribution",
        "next forecast due",
        "forecast starts",
    ]
    .into_iter()
    .any(|phrase| {
        lower.match_indices(phrase).any(|(i, part)| {
            lower[..i].chars().next_back().is_none_or(|c| !word(c))
                && lower[i + part.len()..]
                    .chars()
                    .next()
                    .is_none_or(|c| !word(c))
        })
    })
}

record!(StatementReader {
    reader: Line => "reader",
    identifier: Option<Line> => "identifier",
    options: Option<IndexMap<String, Value>> => "options",
});

record!(BalanceSheetAccount {
    kind: BalanceKind => "kind",
    currency: Code => "currency",
    label: Option<Line> => "label",
    aliases: Unique<Alias> => "aliases",
    statement: Option<StatementReader> => "statement",
});

record!(PointsAccount {
    kind: PointsKind => "kind",
    currency: PointsCode => "currency",
    label: Option<Line> => "label",
    aliases: Unique<Alias> => "aliases",
    statement: () => "statement",
});

record!(ExpenseAccount { category: Option<Category> => "category" });
#[derive(Debug, Serialize)]
pub struct PlainAccount {}

impl Decode for PlainAccount {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        crate::decoding::closed(crate::decoding::fields(value)?)?;
        Ok(Self {})
    }
}

#[derive(Debug, Serialize)]
#[serde(untagged)]
pub enum Account {
    Balance(BalanceSheetAccount),
    Points(PointsAccount),
    Expense(ExpenseAccount),
    Plain(PlainAccount),
}

impl Decode for Account {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        // These closed shapes have no common valid value. Prefer the indicated
        // shape, and report the first Pydantic union branch on invalid data.
        if let Some(fields) = value.as_object() {
            if fields.is_empty() {
                return PlainAccount::decode(value).map(Self::Plain);
            }
            if fields.len() == 1
                && fields.contains_key("category")
                && let Ok(expense) = ExpenseAccount::decode(value)
            {
                return Ok(Self::Expense(expense));
            }
            if fields.get("kind").and_then(Value::as_str) == Some("points") {
                return PointsAccount::decode(value).map(Self::Points);
            }
        }
        BalanceSheetAccount::decode(value)
            .map(Self::Balance)
            .map_err(|e| e.at("BalanceSheetAccount"))
    }
}

impl Account {
    pub fn currency(&self) -> Option<&str> {
        match self {
            Self::Balance(meta) => Some(&meta.currency),
            Self::Points(meta) => Some(&meta.currency),
            _ => None,
        }
    }

    pub fn balance_kind(&self) -> Option<BalanceKind> {
        match self {
            Self::Balance(meta) => Some(meta.kind),
            _ => None,
        }
    }

    pub fn label(&self) -> Option<&str> {
        match self {
            Self::Balance(meta) => meta.label.as_deref(),
            Self::Points(meta) => meta.label.as_deref(),
            _ => None,
        }
    }

    pub fn aliases(&self) -> &[Alias] {
        match self {
            Self::Balance(meta) => &meta.aliases.0,
            Self::Points(meta) => &meta.aliases.0,
            _ => &[],
        }
    }
}

record!(Accounts {
    commodities: Unique<NonemptyText> => "commodities",
    accounts: IndexMap<AccountName, Account> => "accounts",
} check |declarations: &Accounts| {
    for (name, metadata) in &declarations.accounts {
        let root = name.split(':').next().unwrap_or_default();
        let (matches, expected) = match root {
            "Income" | "Equity" => (matches!(metadata, Account::Plain(_)), "PlainAccount"),
            "Expenses" => (matches!(metadata, Account::Expense(_)), "ExpenseAccount"),
            _ => (matches!(metadata, Account::Balance(_) | Account::Points(_)), "BalanceSheetAccount"),
        };
        require(matches, format!("{name}: {root} accounts need {expected} metadata"))?;
    }
    Ok(())
});

record!(CardStatement {
    kind: CardKind => "kind",
    id: Id => "id",
    account: AccountName => "account",
    start: Day => "start",
    end: Day => "end",
    source: PdfPath => "source",
    previous_balance: Cents => "previous-balance",
    purchases: Cents => "purchases",
    cash_advances: Option<Cents> => "cash-advances",
    credits: Cents => "credits",
    total_due: Cents => "total-due",
    rows: Positive => "rows",
});

record!(PageCitation { page: Positive => "page", line: Positive => "line" });
record!(SheetCitation { sheet: NonemptyText => "sheet", row: Positive => "row" });

#[derive(Debug, Serialize)]
#[serde(untagged)]
pub enum Citation {
    Page(PageCitation),
    Sheet(SheetCitation),
}

impl Decode for Citation {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        match PageCitation::decode(value) {
            Ok(page) => Ok(Self::Page(page)),
            Err(first) => SheetCitation::decode(value)
                .map(Self::Sheet)
                .map_err(|_| first.at("PageCitation")),
        }
    }
}

record!(StatementMember {
    date: Day => "date",
    serial: NonemptyText => "serial",
    description: NonemptyText => "description",
    amount: Unsigned => "amount",
    direction: Direction => "direction",
    citation: Citation => "citation",
    reference: Option<String> => "reference",
    balance: Option<Amount> => "balance",
    entry_id: Option<Id> => "entry-id",
    disposition: Disposition => "disposition",
    review_candidates: Unique<Id> => "review-candidates",
});

record!(BankStatement {
    kind: BankKind => "kind",
    id: Id => "id",
    account: AccountName => "account",
    start: Day => "start",
    end: Day => "end",
    source: StatementPath => "source",
    source_balance_style: Option<BalanceStyle> => "source-balance-style",
    opening_balance: Amount => "opening-balance",
    closing_balance: Amount => "closing-balance",
    debits: Unsigned => "debits",
    credits: Unsigned => "credits",
    rows: Positive => "rows",
    members: NonEmpty<StatementMember> => "members",
    assertion_id: Option<Id> => "assertion-id",
    reader: Line => "reader",
} check |s: &BankStatement| require(s.source_balance_style.is_some() || s.assertion_id.is_some(),
    "a balance-style statement needs assertion-id"));

#[derive(Debug, Serialize)]
#[serde(untagged)]
pub enum Statement {
    Card(CardStatement),
    Bank(BankStatement),
}

impl Decode for Statement {
    fn decode_with(value: &Value, _: &Definitions) -> Result<Self, FieldError> {
        if !value.is_object() {
            return Err(FieldError::new("Input should be a valid dictionary"));
        }
        match value.get("kind").and_then(Value::as_str) {
            Some("card") => CardStatement::decode(value)
                .map(Self::Card)
                .map_err(|e| e.at("card")),
            Some("bank") => BankStatement::decode(value)
                .map(Self::Bank)
                .map_err(|e| e.at("bank")),
            _ => Err(FieldError::new("Expected statement kind card or bank")),
        }
    }
}

impl Statement {
    pub fn boundaries(&self) -> (&Id, &Day, &Day) {
        match self {
            Self::Card(statement) => (&statement.id, &statement.start, &statement.end),
            Self::Bank(statement) => (&statement.id, &statement.start, &statement.end),
        }
    }
}

pub type Statements = Vec<Statement>;

record!(RecurringSettings { never_automatic: Unique<AccountName> => "never-automatic" });
record!(TrashFile { original: BillPath => "original", stored: TrashPath => "stored" });
record!(KeptFile { path: BillPath => "path", citations: Positive => "citations" });
record!(RuleChange { id: Id => "id", before: Option<Rule> => "before", after: Option<Rule> => "after" });

record!(TrashItem {
    id: OperationId => "id",
    entry: Entry => "entry",
    removed_at: Moment => "removed-at",
    added_at: Option<Moment> => "added-at",
    reason: String => "reason",
    index: Whole => "index",
    files: Vec<TrashFile> => "files",
    kept: Vec<KeptFile> => "kept",
    rule_changes: Vec<RuleChange> => "rule-changes",
    duplicate_links: IndexMap<Id, Vec<DuplicateLink>> => "duplicate-links",
});

pub type Trash = Vec<TrashItem>;

/// The parts of the rule matcher used by the store's varying-amount invariant.
pub fn simple_payment(rule: &Rule, accounts: &IndexMap<AccountName, Account>) -> bool {
    let [a, b] = rule.postings.0.as_slice() else {
        return false;
    };
    let kind = |p: &Posting| accounts.get(&p.account).and_then(Account::balance_kind);
    let main = |p: &Posting| {
        let (root, tail) = p.account.split_once(':').unwrap_or((&p.account, ""));
        p.amount.value.is_positive()
            && (kind(p) == Some(BalanceKind::Investment) || root == "Expenses" && !ancillary(tail))
    };
    let payer = |p: &Posting| {
        p.amount.value.is_negative()
            && matches!(
                kind(p),
                Some(
                    BalanceKind::Bank | BalanceKind::Card | BalanceKind::Cash | BalanceKind::Wallet
                )
            )
    };
    let (main, payer) = if main(a) && payer(b) {
        (a, b)
    } else if main(b) && payer(a) {
        (b, a)
    } else {
        return false;
    };
    main.amount
        .value
        .add(&payer.amount.value.clone().rounded(DEFAULT_PRECISION))
        .is_zero()
}

pub fn ancillary(tail: &str) -> bool {
    use crate::unicode::{decimal_digit, letter};
    fold_case(tail)
        .split(|c: char| !(letter(c) || c.is_numeric()) || decimal_digit(c))
        .any(|word| {
            matches!(
                word,
                "fee" | "fees" | "tax" | "taxes" | "discount" | "discounts" | "rounding"
            )
        })
}

/// A text without its case, so that STRASSE matches Straße as with Python's `casefold`.
pub fn fold_case(text: &str) -> String {
    text.chars()
        .flat_map(char::to_uppercase)
        .flat_map(char::to_lowercase)
        .collect()
}

pub fn declared_points(accounts: &Accounts) -> IndexSet<&str> {
    accounts
        .accounts
        .values()
        .filter_map(|meta| match meta {
            Account::Points(meta) => Some(&*meta.currency),
            _ => None,
        })
        .collect()
}
