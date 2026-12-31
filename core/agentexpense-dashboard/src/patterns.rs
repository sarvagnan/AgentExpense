//! `add-patterns.json`: what earlier entries suggest while adding one, and the rules.

use std::collections::{BTreeSet, HashMap, HashSet};

use indexmap::IndexMap;
use serde_json::Value;

use crate::accounts::{Book, has_segment};
use crate::audit::{Decisions, text_of};
use crate::js::{fixed2, sorted};
use crate::json::{Json, Writer, number};
use crate::rules::{Recurring, Varying, main_postings, payer};
use crate::store::Store;
use crate::transactions::{Posting, Transaction};

/// Older entries than these suggest nothing, so that the file stays small.
const REMEMBERED: usize = 5000;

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
    past: Vec<Past<'a>>,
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
            let mut parts = posting.account.split(':');
            // "Income:Cedar Card Rewards" are rewards too, but "Expenses:Auto Parts" is no ride.
            parts.next() == Some(root)
                && (has_segment(&posting.account, words)
                    || root == "Income"
                        && parts
                            .flat_map(str::split_whitespace)
                            .any(|word| words.contains(&word.to_lowercase().as_str())))
        })
    };
    PATTERNS
        .iter()
        .find(|(_, root, words)| named(root, words))
        .map(|(name, ..)| *name)
}

impl<'a> Patterns<'a> {
    pub fn new(store: &'a Store<'a>) -> Self {
        Self {
            store,
            past: past(store),
            rules: rules(store),
        }
    }
}

impl Json for Patterns<'_> {
    fn write(&self, writer: &mut Writer) {
        let book = &self.store.book;
        writer.object(|writer| {
            writer.field("patterns", serde_json::json!({}));
            writer.field("people", book.people());
            writer.field("payments", book.payments());
            writer.key("history");
            writer.array(|writer| {
                for past in &self.past {
                    writer.element();
                    past.write(writer);
                }
            });
            writer.key("rules");
            writer.array(|writer| {
                for rule in &self.rules {
                    writer.element();
                    rule.write(writer);
                }
            });
        });
    }
}

/// An earlier entry or an active rule, as Add compares it with the typed words.
struct Past<'a> {
    name: &'a str,
    typed: Option<&'a str>,
    /// What the money was for, or where it came from.
    account: String,
    /// The account that paid, or that received the money.
    pay: &'a str,
    amount: f64,
    currency: &'a str,
    pattern: Option<&'static str>,
    /// A rule with a fixed amount, which needs no second payment to be the usual one.
    rule: bool,
}

impl Json for Past<'_> {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            writer.field("name", self.name);
            if let Some(typed) = self.typed {
                writer.field("typed", typed);
            }
            writer.field("account", &self.account);
            writer.field("pay", self.pay);
            writer.field("amount", number(self.amount));
            writer.field("currency", self.currency);
            writer.field("pattern", self.pattern);
            if self.rule {
                writer.field("rule", true);
            }
        });
    }
}

fn largest<'p, 'a>(
    postings: &'p [Posting<'a>],
    counts: impl Fn(&Posting<'a>) -> bool,
) -> Option<&'p Posting<'a>> {
    postings
        .iter()
        .filter(|posting| !posting.points && posting.amount != 0.0 && counts(posting))
        // The first of several equal ones, as the entry lists them.
        .reduce(|most, next| {
            if next.amount.abs() > most.amount.abs() {
                next
            } else {
                most
            }
        })
}

/// The deepest account that holds more than half of the money: a grocery order's shop, not one item.
fn shared_account(spent: &[&Posting<'_>]) -> Option<String> {
    let half = spent.iter().map(|posting| posting.amount).sum::<f64>() / 2.0;
    let deepest = spent
        .iter()
        .map(|posting| posting.account.split(':').count())
        .max()?;
    (2..=deepest).rev().find_map(|depth| {
        let mut sums: IndexMap<String, f64> = IndexMap::new();
        for posting in spent {
            let path: Vec<_> = posting.account.split(':').take(depth).collect();
            *sums.entry(path.join(":")).or_default() += posting.amount;
        }
        sums.into_iter()
            .find(|(_, sum)| *sum > half)
            .map(|(account, _)| account)
    })
}

fn past_of<'a>(name: &'a str, postings: &'a [Posting<'a>], book: &Book<'_>) -> Option<Past<'a>> {
    let person = |posting: &Posting<'_>| book.kind(&posting.account) == Some("person");
    let funds = |posting: &Posting<'_>| book.pays(&posting.account) && !person(posting);
    let received = largest(postings, |posting| funds(posting) && posting.amount > 0.0);
    let paid = largest(postings, |posting| funds(posting) && posting.amount < 0.0);
    let pay = paid.or(received)?;
    // Opening balances and corrections are no payment.
    if postings
        .iter()
        .any(|posting| posting.account.starts_with("Equity:"))
    {
        return None;
    }
    let spent: Vec<_> = postings
        .iter()
        .filter(|posting| !posting.points && posting.expense() && posting.amount > 0.0)
        .collect();
    let bought = largest(postings, |posting| {
        posting.amount > 0.0
            && posting.account.starts_with("Assets:")
            && !book.pays(&posting.account)
    });
    let income = largest(postings, Posting::income);
    // A salary's deduction and an investment's fee are not what the entry was for.
    let beside = |posting: &Posting<'_>| {
        let total: f64 = spent.iter().map(|spent| spent.amount).sum();
        total < posting.amount.abs() / 2.0
    };
    let mainly = match paid {
        Some(pay) => bought.filter(|_| beside(pay)),
        None => income,
    };
    let account = if let Some(posting) = mainly {
        posting.account.to_string()
    } else if spent.is_empty() {
        largest(postings, person)
            .or(income)
            .or(bought)
            .or(received.filter(|_| paid.is_some()))?
            .account
            .to_string()
    } else {
        shared_account(&spent).unwrap_or_else(|| spent[0].account.to_string())
    };
    // The price of a subscription in dollars stays the same while its rupee charge moves.
    let priced = spent
        .first()
        .map(|first| first.currency)
        .filter(|currency| {
            *currency != pay.currency && spent.iter().all(|posting| posting.currency == *currency)
        });
    let (amount, currency) = match priced {
        Some(currency) => (
            fixed2(spent.iter().map(|posting| posting.amount).sum()),
            currency,
        ),
        None => (pay.amount.abs(), pay.currency),
    };
    Some(Past {
        name,
        typed: None,
        account,
        pay: &pay.account,
        amount,
        currency,
        pattern: pattern_of(postings, book),
        rule: false,
    })
}

/// The newest entries first, and then the active rules: an entry says more than a plan.
fn past<'a>(store: &'a Store<'a>) -> Vec<Past<'a>> {
    let book = &store.book;
    let typed: HashMap<_, _> = store
        .source
        .audit
        .iter()
        .filter(|record| record["kind"] == "draft" && record["outcome"] == "added")
        .map(|record| (text_of(record, "entry_id"), text_of(record, "text")))
        .filter(|(id, text)| !id.is_empty() && !text.trim().is_empty())
        .collect();
    let mut entries: Vec<_> = store.transactions.iter().collect();
    entries.sort_by(|a, b| a.date.cmp(&b.date));
    let entries = entries.into_iter().rev().filter_map(|transaction| {
        let past = past_of(&transaction.description, &transaction.postings, book)?;
        Some(Past {
            typed: typed.get(&*transaction.id).copied(),
            ..past
        })
    });
    let rules = store
        .rules
        .iter()
        .filter(|rule| rule.active())
        .filter_map(|rule| {
            let past = past_of(&rule.description, &rule.postings, book)?;
            Some(Past {
                rule: !rule.varies(),
                ..past
            })
        });
    entries.take(REMEMBERED).chain(rules).collect()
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

impl Json for Paid<'_> {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            writer.field("id", &self.transaction.id);
            writer.field("date", &self.transaction.date);
            if let Some((id, occurrence)) = self.link {
                writer.key("rule");
                writer.object(|writer| {
                    writer.field("id", id);
                    writer.field("occurrence", occurrence);
                });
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
    let dismissed = decisions.dismissed(store);
    let history = store.history(&decisions.ignored, dismissed.clone());
    store
        .rules
        .iter()
        .map(|recurring| {
            let id = &*recurring.rule.id;
            let varying = recurring
                .varies()
                .then(|| Varying(history.payments(recurring, book)));
            let paid = match &varying {
                Some(varying) => varying
                    .0
                    .iter()
                    .map(|payment| Paid::new(payment.transaction))
                    .collect(),
                None => payments.of(recurring, book, &dismissed),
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
    fn of(
        &self,
        recurring: &Recurring<'_>,
        book: &Book<'_>,
        dismissed: &HashSet<(&str, &str)>,
    ) -> Vec<Paid<'a>> {
        let rule = &*recurring.rule.id;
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
            .filter(|(_, account, paid)| {
                payer.is_none_or(|payer| payer.account == *account)
                    && !dismissed.contains(&(rule, &*paid.transaction.id))
            });
        paid.extend(same.map(|(index, _, paid)| (*index, *paid)));
        // A linked payment comes first here, so its link is the one kept.
        paid.sort_by_key(|(index, _)| *index);
        paid.dedup_by_key(|(index, _)| *index);
        paid.into_iter().map(|(_, paid)| paid).collect()
    }
}

impl RuleRow<'_> {
    fn write(&self, writer: &mut Writer) {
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
            writer.field("last_payment", last);
            writer.field("review", self.review);
            writer.field("review_state", self.state);
            let trimmed = self.paid.len() > 3;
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
