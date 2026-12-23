//! `add-patterns.json`: what earlier entries suggest while adding one, and the rules.

use std::collections::{BTreeSet, HashMap};

use indexmap::IndexMap;
use serde_json::Value;

use crate::accounts::{Book, has_segment};
use crate::audit::Decisions;
use crate::js::{Locale, sorted};
use crate::json::{Json, Writer, key_order, number};
use crate::rules::{Payment, Recurring, Varying, main_postings, payer};
use crate::store::Store;
use crate::transactions::{Posting, Transaction};

/// Words for a category or a kind of payment, which name no merchant.
const GENERIC_NAMES: [&str; 28] = [
    "fuel",
    "fuels",
    "petrol",
    "diesel",
    "bunk",
    "taxi",
    "cab",
    "auto",
    "ride",
    "transport",
    "subscriptions",
    "subscription",
    "renewal",
    "dining",
    "restaurants",
    "eating out",
    "dinner",
    "lunch",
    "breakfast",
    "snacks",
    "coffee",
    "food",
    "groceries",
    "rent",
    "home",
    "housing",
    "utilities",
    "bills",
];

/// The segments that make an entry of a pattern, in order of precedence.
const PATTERNS: [(&str, &str, &[&str]); 5] = [
    ("rewards", "Income", &["reward", "rewards", "cashback"]),
    ("fuel", "Expenses", &["fuel"]),
    ("ride", "Expenses", &["taxi", "cab", "auto", "ride"]),
    ("sub", "Expenses", &["subscriptions"]),
    (
        "dining",
        "Expenses",
        &["dining", "restaurants", "eating out"],
    ),
];

pub struct Patterns<'a> {
    store: &'a Store<'a>,
    patterns: IndexMap<&'static str, Pattern<'a>>,
    merchants: Vec<(String, Merchant<'a>)>,
    rules: Vec<RuleRow<'a>>,
}

/// What an entry is by the accounts it moves money between.
fn pattern_of(postings: &[Posting<'_>], book: &Book<'_>) -> Option<&'static str> {
    let money = || postings.iter().filter(|posting| !posting.points);
    let moves = |sign: f64, kinds: &[&str]| {
        money().any(|posting| {
            posting.amount * sign > 0.0
                && book
                    .kind(&posting.account)
                    .is_some_and(|kind| kinds.contains(&kind))
        })
    };
    if moves(-1.0, &["bank"]) && moves(1.0, &["card"]) {
        return Some("cardbill");
    }
    if moves(-1.0, &["person"]) && moves(1.0, &["bank", "cash"]) {
        return Some("payback");
    }
    let named = |root: &str, words: &[&str]| {
        money().any(|posting| {
            posting.account.split(':').next() == Some(root) && has_segment(&posting.account, words)
        })
    };
    PATTERNS
        .iter()
        .find(|(_, root, words)| named(root, words))
        .map(|(name, ..)| *name)
}

struct Pattern<'a> {
    count: usize,
    last: Vec<Recent<'a>>,
    pays: Counter<'a>,
    expenses: Counter<'a>,
    names: Counter<'a>,
}

struct Recent<'a> {
    transaction: &'a Transaction<'a>,
    paid: Option<(&'a str, f64)>,
    litres: Option<&'a str>,
}

/// How often each name occurs, in order of first use.
#[derive(Default)]
struct Counter<'a>(IndexMap<&'a str, usize>);

impl<'a> Counter<'a> {
    fn add(&mut self, name: &'a str) {
        *self.0.entry(name).or_default() += 1;
    }

    fn ranked(&self, locale: &Locale) -> Vec<(&'a str, usize)> {
        let mut names: Vec<_> = self.0.iter().map(|(name, count)| (*name, *count)).collect();
        names.sort_by(|a, b| b.1.cmp(&a.1).then_with(|| locale.compare(a.0, b.0)));
        names
    }
}

impl<'a> Patterns<'a> {
    pub fn new(store: &'a Store<'a>) -> Self {
        let kinds: Vec<_> = store
            .transactions
            .iter()
            .map(|transaction| pattern_of(&transaction.postings, &store.book))
            .collect();
        let mut patterns: IndexMap<_, Pattern<'_>> = IndexMap::new();
        for (transaction, kind) in store.transactions.iter().zip(&kinds) {
            if let Some(kind) = kind.filter(|kind| *kind != "fuel" || store.source.has_fuel()) {
                patterns
                    .entry(kind)
                    .or_insert_with(|| Pattern {
                        count: 0,
                        last: Vec::new(),
                        pays: Counter::default(),
                        expenses: Counter::default(),
                        names: Counter::default(),
                    })
                    .add(transaction, store);
            }
        }
        Self {
            store,
            patterns,
            merchants: merchants(store, &kinds),
            rules: rules(store),
        }
    }

    /// The full document, or the browser's with each rule's latest payments only.
    pub fn write(&self, writer: &mut Writer, slim: bool) {
        let book = &self.store.book;
        writer.object(|writer| {
            writer.key("patterns");
            writer.object(|writer| {
                for (name, pattern) in &self.patterns {
                    writer.key(name);
                    pattern.write(writer, self.store);
                }
            });
            writer.field("people", book.people());
            writer.field("accounts", book.names());
            writer.field("payments", book.payments());
            writer.key("merchants");
            writer.object(|writer| {
                for (key, merchant) in &self.merchants {
                    writer.key(key);
                    merchant.write(writer, book);
                }
            });
            writer.key("rules");
            writer.array(|writer| {
                for rule in &self.rules {
                    writer.element();
                    rule.write(writer, slim);
                }
            });
        });
    }
}

/// `add-patterns.json` in full or for the browser.
pub struct Form<'p, 'a> {
    pub patterns: &'p Patterns<'a>,
    pub slim: bool,
}

impl Json for Form<'_, '_> {
    fn write(&self, writer: &mut Writer) {
        self.patterns.write(writer, self.slim);
    }
}

fn spent_on<'a>(postings: &'a [Posting<'a>]) -> Option<&'a str> {
    postings
        .iter()
        .find(|posting| !posting.points && posting.expense() && posting.amount > 0.0)
        .map(|posting| &*posting.account)
}

impl<'a> Pattern<'a> {
    fn add(&mut self, transaction: &'a Transaction<'a>, store: &'a Store<'a>) {
        let book = &store.book;
        let payments = || {
            transaction
                .postings
                .iter()
                .filter(|posting| book.pays(&posting.account))
        };
        let own = |posting: &&Posting<'_>| book.kind(&posting.account) != Some("person");
        let pay = payments()
            .find(|posting| own(posting) && posting.amount < 0.0)
            .or_else(|| payments().find(own))
            .or_else(|| payments().next());
        self.count += 1;
        if let Some(pay) = pay {
            self.pays.add(&pay.account);
        }
        if let Some(account) = spent_on(&transaction.postings) {
            self.expenses.add(account);
        }
        self.names.add(&transaction.description);
        self.last.push(Recent {
            transaction,
            paid: pay.map(|pay| {
                let currency = book.currency(&pay.account).unwrap_or(pay.currency);
                (currency, pay.amount.abs())
            }),
            litres: transaction.extensions["fuel"]["litres"].as_str(),
        });
    }

    fn write(&self, writer: &mut Writer, store: &Store<'_>) {
        let locale = store.locale();
        let top = |counter: &Counter<'a>| counter.ranked(locale).first().copied();
        let mut last: Vec<_> = self.last.iter().collect();
        last.sort_by(|a, b| b.transaction.date.cmp(&a.transaction.date));
        last.truncate(3);
        let pay = top(&self.pays);
        let expense = top(&self.expenses).map(|(account, _)| account);
        writer.object(|writer| {
            writer.field("count", self.count);
            writer.field("last", last);
            writer.field("usualPay", pay.map(|(account, _)| account));
            writer.field("usualShare", pay.map_or(0, |(_, count)| count));
            writer.field("usualExpense", expense);
            writer.field(
                "usualCategory",
                expense.map(|account| store.book.category(account)),
            );
            let names = self.names.ranked(locale).into_iter().take(10);
            writer.field("known", names.map(|(name, _)| name).collect::<Vec<_>>());
        });
    }
}

impl Json for Recent<'_> {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            writer.field("date", &self.transaction.date);
            writer.field("description", &self.transaction.description);
            writer.field("currency", self.paid.map(|(currency, _)| currency));
            let amount = self.paid.map(|(_, amount)| number(amount));
            writer.field("amount", amount.unwrap_or_default());
            if let Some(litres) = self.litres {
                writer.field("litres", litres);
            }
        });
    }
}

/// The latest payment to a name.
struct Merchant<'a> {
    name: &'a str,
    source: &'static str,
    date: &'a str,
    expense: &'a str,
    pay: &'a Posting<'a>,
    pattern: Option<&'static str>,
}

impl Merchant<'_> {
    fn write(&self, writer: &mut Writer, book: &Book<'_>) {
        writer.object(|writer| {
            writer.field("name", self.name);
            writer.field("source", self.source);
            writer.field("date", self.date);
            writer.field("expense", self.expense);
            writer.field("category", book.category(self.expense));
            writer.field("pay", &self.pay.account);
            writer.field("amount", number(self.pay.amount.abs()));
            writer.field("currency", self.pay.currency);
            writer.field("pattern", self.pattern);
        });
    }
}

/// Entries name merchants before rules do, however new the rule, and the latest entry wins.
fn merchants<'a>(
    store: &'a Store<'a>,
    kinds: &[Option<&'static str>],
) -> Vec<(String, Merchant<'a>)> {
    let book = &store.book;
    let mut merchants = IndexMap::new();
    let mut add = |source, description: &'a str, date, postings: &'a [Posting<'a>], pattern| {
        let paying = |posting: &&Posting<'_>| {
            posting.amount < 0.0
                && book.pays(&posting.account)
                && book.kind(&posting.account) != Some("person")
        };
        let (Some(expense), Some(pay)) = (spent_on(postings), postings.iter().find(paying)) else {
            return;
        };
        let first = [" — ", " – ", " · "]
            .iter()
            .filter_map(|dash| description.find(dash))
            .min()
            .map_or(description, |end| &description[..end]);
        let last = expense.rsplit(':').next().unwrap_or_default();
        for name in [description, first, last] {
            let key = name.to_lowercase();
            if !name.is_empty() && !GENERIC_NAMES.contains(&key.as_str()) {
                merchants.entry(key).or_insert(Merchant {
                    name,
                    source,
                    date,
                    expense,
                    pay,
                    pattern,
                });
            }
        }
    };
    for (transaction, kind) in store.transactions.iter().zip(kinds).rev() {
        add(
            "history",
            &transaction.description,
            &*transaction.date,
            &transaction.postings,
            *kind,
        );
    }
    for rule in store.rules.iter().filter(|rule| rule.active()) {
        let pattern = pattern_of(&rule.postings, book);
        add(
            "forecast",
            &rule.description,
            &*rule.rule.date,
            &rule.postings,
            pattern,
        );
    }
    let mut merchants: Vec<_> = merchants.into_iter().collect();
    key_order(&mut merchants, |(key, _)| key);
    merchants
}

struct RuleRow<'a> {
    recurring: &'a Recurring<'a>,
    paid: Vec<Paid<'a>>,
    varying: Option<Varying<'a>>,
    review: Option<&'a Value>,
    state: &'a str,
}

/// A payment that counts for a rule, with the rule and occurrence it is linked to.
#[derive(Clone, Copy)]
struct Paid<'a> {
    transaction: &'a Transaction<'a>,
    link: Option<(&'a str, &'a str)>,
}

impl<'a> Paid<'a> {
    fn new(transaction: &'a Transaction<'a>) -> Self {
        let link = transaction.entry.and_then(|entry| entry.rule.as_ref());
        Self {
            transaction,
            link: link.map(|link| (&*link.id, &*link.occurrence)),
        }
    }
}

struct Link<'a>(&'a str, &'a str);

impl Json for Link<'_> {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            writer.field("id", self.0);
            writer.field("occurrence", self.1);
        });
    }
}

impl Json for Paid<'_> {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            writer.field("id", &self.transaction.id);
            writer.field("date", &self.transaction.date);
            if let Some((id, occurrence)) = self.link {
                writer.field("rule", Link(id, occurrence));
            }
        });
    }
}

/// The accounts a payment is for, in order, or nothing when it is for none.
fn paid_for(postings: &[Posting<'_>], book: &Book<'_>) -> Option<String> {
    let names = main_postings(postings, book).map(|(_, posting)| &*posting.account);
    let names = sorted(names);
    (!names.is_empty()).then(|| names.join(","))
}

/// Payments by the rule they are linked to and by the accounts they go between.
#[derive(Default)]
struct Payments<'a> {
    linked: HashMap<&'a str, Vec<(usize, Paid<'a>)>>,
    accounts: HashMap<String, Vec<(usize, &'a str, Paid<'a>)>>,
}

fn rules<'a>(store: &'a Store<'a>) -> Vec<RuleRow<'a>> {
    let book = &store.book;
    let decisions = Decisions::new(&store.source.audit);
    let counts = |transaction: &Transaction<'_>| !decisions.ignored.contains(&*transaction.id);
    let mut payments = Payments::default();
    for (index, transaction) in store.transactions.iter().enumerate() {
        if !counts(transaction) {
            continue;
        }
        let paid = Paid::new(transaction);
        if let Some((rule, occurrence)) = paid.link {
            payments.linked.entry(rule).or_default().push((index, paid));
            if let Some(pair) = decisions.combined.get(&*transaction.id)
                && pair.primary == rule
                && pair.occurrence == occurrence
            {
                let link = Some((pair.rule, pair.occurrence));
                let paid = Paid { link, ..paid };
                payments
                    .linked
                    .entry(pair.rule)
                    .or_default()
                    .push((index, paid));
            }
        }
        if let Some(payer) = payer(&transaction.postings, book)
            && let Some(accounts) = paid_for(&transaction.postings, book)
        {
            payments
                .accounts
                .entry(accounts)
                .or_default()
                .push((index, &payer.account, paid));
        }
    }
    let history = store.history();
    store
        .rules
        .iter()
        .map(|recurring| {
            let id = &*recurring.rule.id;
            let varying = recurring.varies().then(|| {
                let mut paid: Vec<Payment<'a>> = history.payments(recurring, book);
                paid.retain(|payment| counts(payment.transaction));
                Varying(paid)
            });
            let paid = match &varying {
                Some(varying) => varying
                    .0
                    .iter()
                    .map(|payment| Paid::new(payment.transaction))
                    .collect(),
                None => payments.of(recurring, book),
            };
            RuleRow {
                recurring,
                paid,
                varying,
                review: decisions.reviews.get(id).copied(),
                state: decisions
                    .states
                    .get(id)
                    .copied()
                    .filter(|state| !state.is_empty())
                    .unwrap_or("waiting"),
            }
        })
        .collect()
}

impl<'a> Payments<'a> {
    /// The payments linked to a rule, and those between its accounts, in ledger order.
    fn of(&self, recurring: &Recurring<'_>, book: &Book<'_>) -> Vec<Paid<'a>> {
        let mut paid = self
            .linked
            .get(&*recurring.rule.id)
            .cloned()
            .unwrap_or_default();
        let payer = payer(&recurring.postings, book);
        let same = paid_for(&recurring.postings, book)
            .and_then(|accounts| self.accounts.get(&accounts))
            .into_iter()
            .flatten()
            .filter(|(_, account, _)| payer.is_none_or(|payer| payer.account == *account));
        paid.extend(same.map(|(index, _, paid)| (*index, *paid)));
        // A linked payment comes first here, so its link is the one kept.
        paid.sort_by_key(|(index, _)| *index);
        paid.dedup_by_key(|(index, _)| *index);
        paid.into_iter().map(|(_, paid)| paid).collect()
    }
}

impl RuleRow<'_> {
    fn write(&self, writer: &mut Writer, slim: bool) {
        let rule = self.recurring.rule;
        let stored = serde_json::to_value(rule).expect("a rule is JSON");
        let mut last: Option<&Paid<'_>> = None;
        for paid in &self.paid {
            if last.is_none_or(|last| paid.transaction.date > last.transaction.date) {
                last = Some(paid);
            }
        }
        writer.object(|writer| {
            for (key, value) in stored.as_object().expect("a rule object") {
                writer.field(key, value);
            }
            writer.field("next_due", &**rule.next_due());
            writer.key("last_payment");
            match last {
                Some(paid) if !slim => paid.transaction.document(paid.link).write(writer),
                last => last.write(writer),
            }
            writer.field("review", self.review);
            writer.field("review_state", self.state);
            let trimmed = slim && self.paid.len() > 3;
            if trimmed {
                let mut paid: Vec<_> = self.paid.iter().collect();
                paid.sort_by(|a, b| a.transaction.date.cmp(&b.transaction.date));
                writer.field("payments", &paid[paid.len() - 3..]);
            } else {
                writer.field("payments", &self.paid);
            }
            if let Some(varying) = &self.varying {
                writer.field("varying", varying);
            }
            if trimmed {
                let periods: BTreeSet<_> = self
                    .paid
                    .iter()
                    .map(|paid| match paid.link {
                        Some((id, occurrence)) if id == &*rule.id => occurrence.to_owned(),
                        _ => self.recurring.period(&paid.transaction.date),
                    })
                    .collect();
                writer.field("paid_periods", periods.into_iter().collect::<Vec<_>>());
            }
        });
    }
}
