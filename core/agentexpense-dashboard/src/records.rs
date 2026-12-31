//! One dashboard row: an entry, or its share in one currency, with its amount and meaning.

use std::collections::HashSet;

use crate::Result;
use crate::accounts::has_segment;
use crate::audit::Provenance;
use crate::js::{round_money, space};
use crate::json::{Json, Writer};
use crate::store::{Store, plain_number};
use crate::transactions::{Transaction, funding_currency, value_in};

pub struct Record<'t> {
    pub transaction: &'t Transaction<'t>,
    pub currency: &'t str,
    pub kind: &'static str,
    pub display: &'static str,
    pub amount: f64,
    /// Spending in the row's currency, negative for a refund.
    pub spent: f64,
    /// The spending of each expense posting, before rounding.
    pub allocations: Vec<(&'t str, f64)>,
    /// Money put into investments, before rounding.
    pub invested: f64,
    pub category: &'t str,
    pub ledger_account: &'t str,
    payment_account: &'t str,
    pub payment_label: String,
    reimbursement_party: &'t str,
    pub reimbursement: f64,
    fuel: Option<Fuel>,
}

impl<'t> Record<'t> {
    pub fn new(transaction: &'t Transaction<'t>, store: &'t Store<'t>) -> Result<Self> {
        let book = &store.book;
        let postings = &transaction.postings;
        let payment = transaction.payment(book, store.locale());
        let currency = payment.map_or(store.source.default_currency(), |posting| {
            funding_currency(posting, book)
        });
        let precision = store.source.money_precision(currency);
        let kind_of = |account: &str| book.kind(account);

        let mut expense = None;
        let mut income = None;
        let mut investment = None;
        let mut person = None;
        let (mut earned, mut invested, mut reimbursement) = (0.0, 0.0, 0.0);
        let mut opening = false;
        for posting in postings {
            let account = &*posting.account;
            if !posting.points && posting.expense() {
                expense = expense.or(Some(account));
            } else if !posting.points && posting.income() {
                income = income.or(Some(account));
                earned -= value_in(posting, currency)?;
            }
            match kind_of(account) {
                Some("investment") => {
                    investment = investment.or(Some(account));
                    invested += value_in(posting, currency)?;
                }
                Some("person") if posting.currency == currency => {
                    person = person.or(Some(account));
                    reimbursement += posting.amount;
                }
                _ => {}
            }
            opening |= account.starts_with("Equity:");
        }
        let allocations = transaction.charged(currency)?;
        let spent = allocations
            .iter()
            .fold(0.0, |sum, (_, amount)| sum + amount);

        // Holdings opened against equity were bought before the ledger began: a balance
        // adjustment, not an investment.
        let kind = if transaction.only_points() {
            "Points"
        } else if expense.is_some() {
            if spent < 0.0 { "Refund" } else { "Expense" }
        } else if income.is_some() {
            "Income"
        } else if investment.is_some() && !opening {
            "Investment"
        } else if reimbursement > 0.0 {
            "Reimbursable purchase"
        } else if reimbursement < 0.0 {
            "Reimbursement"
        } else {
            "Transfer"
        };
        let paid = |kinds: &[&str]| {
            postings.iter().any(|posting| {
                posting.amount < 0.0
                    && kind_of(&posting.account).is_some_and(|kind| kinds.contains(&kind))
            })
        };
        let received = |kind: &str| {
            postings
                .iter()
                .any(|posting| posting.amount > 0.0 && kind_of(&posting.account) == Some(kind))
        };
        let display = match kind {
            "Points" if opening => "Opening points",
            "Points" if payment.is_some_and(|posting| posting.amount < 0.0) => "Points expired",
            "Points" => "Points earned",
            "Transfer" if opening => "Balance adjustment",
            "Transfer" if paid(&["bank"]) && received("card") => "Card payment",
            "Transfer" if paid(&["bank"]) && received("person") => "Bill payment",
            "Transfer" if paid(&["bank", "card"]) && received("wallet") => "Balance top-up",
            _ => kind,
        };
        let amount = match kind {
            "Points" => payment.map_or(0.0, |posting| posting.amount),
            "Transfer" => transferred(transaction, currency)?,
            _ if expense.is_some() => spent,
            _ => [earned, invested, reimbursement]
                .into_iter()
                .find(|amount| *amount != 0.0)
                .unwrap_or(0.0),
        };
        let category = if kind == "Points" {
            "Points"
        } else if let Some(account) = expense {
            book.category(account)
        } else if income.is_some() {
            "Income"
        } else if investment.is_some() {
            "Investments"
        } else if person.is_some() {
            "People"
        } else {
            "Transfers"
        };
        Ok(Self {
            transaction,
            currency,
            kind,
            display,
            amount: round_money(amount.abs(), precision),
            spent: round_money(spent, precision),
            allocations,
            invested,
            category,
            ledger_account: expense
                .or(income)
                .or(investment)
                .or(postings.first().map(|posting| &*posting.account))
                .unwrap_or_default(),
            payment_account: payment.map_or("", |posting| &posting.account),
            payment_label: payment.map_or_else(
                || "Multiple postings".into(),
                |posting| book.short(&posting.account),
            ),
            reimbursement_party: person.map_or("", |account| book.label(account)),
            reimbursement: round_money(reimbursement, precision),
            fuel: store
                .source
                .has_fuel()
                .then(|| Fuel::new(transaction))
                .flatten(),
        })
    }

    pub fn month(&self) -> &str {
        &self.transaction.date[..7]
    }

    /// Whether the row counts as spending. A refund does, as negative spending.
    pub fn spends(&self) -> bool {
        matches!(self.kind, "Expense" | "Refund")
    }

    /// The spending on accounts that recurring rules also use.
    pub fn recurring(&self, accounts: &HashSet<&str>) -> f64 {
        self.allocations
            .iter()
            .filter(|(account, _)| accounts.contains(account))
            .fold(0.0, |sum, (_, amount)| sum + amount)
    }

    pub fn group(&self) -> Option<(&'t str, &'t str)> {
        let group = self.transaction.entry?.reimbursement.as_ref()?;
        Some((&group.group, group.label.as_deref().unwrap_or_default()))
    }

    pub fn source_kind(&self) -> &'static str {
        match self.transaction.statement() {
            Some(row) if row.end.is_some() => "Statement",
            Some(row) if row.source_row.is_some() => "Bank import",
            _ => evidence_kind(self.transaction.sources.first().map(|source| &**source)),
        }
    }

    pub fn original_amount(&self) -> String {
        self.transaction
            .entry
            .and_then(|entry| entry.original_amount.as_ref())
            .map_or_else(String::new, |money| {
                format!("{} {}", money.amount.text, &*money.commodity)
            })
    }
}

/// What the first evidence of an entry says about where it came from.
pub fn evidence_kind(source: Option<&str>) -> &'static str {
    let Some(source) = source else {
        return "Derived";
    };
    let lower = source.to_ascii_lowercase();
    if source.starts_with("Bills/") && lower.ends_with(".md")
        || lower.contains("user-provided")
        || lower.contains("user-confirmed")
    {
        "User confirmed"
    } else if source.starts_with("Bills/") {
        "Receipt"
    } else {
        "Derived"
    }
}

/// A transfer's headline is what arrived, or what left when nothing arrived in the currency.
fn transferred(transaction: &Transaction<'_>, currency: &str) -> Result<f64> {
    let (mut received, mut sent) = (0.0, 0.0);
    for posting in &transaction.postings {
        let costs = posting.cost.is_some_and(|(code, _)| code == currency);
        if posting.amount > 0.0 && (posting.currency == currency || costs) {
            received += value_in(posting, currency)?;
        } else if posting.amount < 0.0 && posting.currency == currency {
            sent -= posting.amount;
        }
    }
    Ok(if received == 0.0 { sent } else { received })
}

/// Readings from the pump. Only the entry's own words confirm the fuel log's match.
struct Fuel {
    litres: f64,
    trip: Option<f64>,
    confirmed: bool,
}

impl Fuel {
    fn new(transaction: &Transaction<'_>) -> Option<Self> {
        let reading = |key: &str| {
            let text = transaction.extensions["fuel"][key].as_str()?;
            plain_number(text).then(|| text.parse().expect("digits"))
        };
        let litres = reading("litres")?;
        let words = transaction.classification();
        let matched = words
            .split_once("user-confirmed")
            .is_some_and(|(_, rest)| rest.contains("match from fuel log"));
        let logged = transaction.source() == "user-provided fuel log"
            && words.contains("user-confirmed fuel expense");
        Some(Self {
            litres,
            trip: reading("trip-km"),
            confirmed: (matched || logged)
                && transaction
                    .postings
                    .iter()
                    .any(|posting| has_segment(&posting.account, &["fuel"])),
        })
    }
}

impl Json for Fuel {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            writer.field("litres", self.litres);
            writer.field("tripKm", self.trip);
            writer.field("confirmed", self.confirmed);
        });
    }
}

/// A record in its place in `dashboard.json`.
pub struct Row<'r> {
    pub record: &'r Record<'r>,
    pub sequence: usize,
    pub provenance: Option<&'r Provenance<'r>>,
    pub store: &'r Store<'r>,
}

impl Json for Row<'_> {
    fn write(&self, writer: &mut Writer) {
        let record = self.record;
        let transaction = record.transaction;
        let (group, label) = record.group().unwrap_or_default();
        writer.object(|writer| {
            writer.field("id", &transaction.id);
            if let Some(id) = transaction.store_id {
                writer.field("storeId", id);
            }
            writer.field("provenance", self.provenance);
            writer.field("sequence", self.sequence);
            writer.field("currency", record.currency);
            writer.field("date", &transaction.date);
            writer.field("originalDate", &transaction.date);
            writer.field("month", record.month());
            writer.field(
                "status",
                if transaction.pending() {
                    "Pending"
                } else {
                    "Cleared"
                },
            );
            writer.field("description", &transaction.description);
            writer.field("kind", record.kind);
            writer.field("displayType", record.display);
            writer.field("amount", record.amount);
            writer.field("signedExpense", record.spent);
            writer.field("category", record.category);
            writer.field("ledgerAccount", record.ledger_account);
            writer.field("paymentAccount", record.payment_account);
            writer.field("paymentLabel", &record.payment_label);
            writer.field("reimbursementGroup", group);
            writer.field("reimbursementLabel", label);
            writer.field("reimbursementParty", record.reimbursement_party);
            writer.field("reimbursementAmount", record.reimbursement);
            writer.field("sources", transaction.sources);
            writer.field("source", transaction.source());
            writer.field("sourceKind", record.source_kind());
            writer.field("sourceReference", transaction.reference());
            writer.field("classification", transaction.classification());
            writer.field("originalAmount", record.original_amount());
            writer.field("notes", transaction.notes());
            writer.field("references", transaction.references());
            writer.field("fuelLog", record.fuel.as_ref());
            writer.key("postings");
            writer.array(|writer| {
                for posting in &transaction.postings {
                    writer.element();
                    writer.object(|writer| {
                        posting.write_fields(writer);
                        writer.field("label", self.store.book.short(&posting.account));
                    });
                }
            });
            writer.field("extensions", &transaction.extensions);
        });
    }
}

/// The reason an entry is left out of the estimate, up to its first comma.
pub fn exclusion<'t>(record: &Record<'t>) -> Option<&'t str> {
    let reason = &record
        .transaction
        .entry?
        .excluded_from_estimate
        .as_ref()?
        .reason;
    let short = reason
        .split(',')
        .next()
        .unwrap_or_default()
        .trim_matches(space);
    Some(if short.is_empty() { "excluded" } else { short })
}
