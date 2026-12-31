//! What the account names and their metadata mean on the pages (`account-metadata.mjs`).

use std::collections::{HashMap, HashSet};

use agentexpense_core::documents::{Account, Accounts};
use serde_json::Value;

use crate::json::{Json, Writer, key_order};

const ROOTS: [&str; 5] = ["Assets", "Liabilities", "Income", "Expenses", "Equity"];
const PAYMENT_KINDS: [&str; 6] = ["bank", "card", "cash", "wallet", "loan", "person"];

struct Metadata<'a> {
    name: &'a str,
    currency: Option<&'a str>,
    label: Option<&'a str>,
    category: Option<&'a str>,
    document: Value,
}

/// The declared accounts in the order the pages list them.
pub struct Book<'a> {
    accounts: Vec<Metadata<'a>>,
    index: HashMap<&'a str, usize>,
    points: HashSet<&'a str>,
}

impl<'a> Book<'a> {
    pub fn new(declared: &'a Accounts) -> Self {
        let mut accounts: Vec<_> = declared
            .accounts
            .iter()
            .map(|(name, account)| Metadata {
                name,
                currency: account.currency(),
                label: account.label().filter(|label| !label.is_empty()),
                category: match account {
                    Account::Expense(meta) => meta.category.as_deref(),
                    _ => None,
                },
                document: serde_json::to_value(account).expect("account metadata is JSON"),
            })
            .collect();
        key_order(&mut accounts, |account| account.name);
        Self {
            index: accounts
                .iter()
                .enumerate()
                .map(|(index, account)| (account.name, index))
                .collect(),
            points: accounts
                .iter()
                .filter(|account| account.document["kind"] == "points")
                .filter_map(|account| account.currency)
                .collect(),
            accounts,
        }
    }

    fn get(&self, account: &str) -> Option<&Metadata<'a>> {
        self.index.get(account).map(|&index| &self.accounts[index])
    }

    pub fn kind(&self, account: &str) -> Option<&str> {
        self.get(account)?.document["kind"].as_str()
    }

    /// Everything an account is called: its name, label and aliases.
    pub fn names<'b>(&'b self, account: &'b str) -> impl Iterator<Item = &'b str> {
        let document = self.get(account).map(|meta| &meta.document);
        let aliases = document.and_then(|document| document["aliases"].as_array());
        std::iter::once(account)
            .chain(document.and_then(|document| document["label"].as_str()))
            .chain(aliases.into_iter().flatten().filter_map(Value::as_str))
    }

    pub fn currency(&self, account: &str) -> Option<&'a str> {
        self.get(account)?.currency
    }

    pub fn is_points(&self, commodity: &str) -> bool {
        self.points.contains(commodity)
    }

    /// The declared label, without the name's last part as its stand-in.
    pub fn own_label(&self, account: &str) -> Option<&'a str> {
        self.get(account)?.label
    }

    pub fn label<'b>(&self, account: &'b str) -> &'b str
    where
        'a: 'b,
    {
        self.own_label(account)
            .or_else(|| account.rsplit(':').next().filter(|part| !part.is_empty()))
            .unwrap_or(account)
    }

    /// The name on a posting: the label of an account of a kind, else the whole path.
    pub fn short(&self, account: &str) -> String {
        if self.kind(account).is_some() {
            self.label(account).to_owned()
        } else {
            account.replace(':', " · ")
        }
    }

    /// The category of the nearest declared account at or above this one.
    pub fn category<'b>(&self, account: &'b str) -> &'b str
    where
        'a: 'b,
    {
        let mut parts = account.split(':');
        if parts.next() == Some("Expenses") {
            let mut path = account;
            loop {
                if let Some(category) = self.get(path).and_then(|meta| meta.category) {
                    return category;
                }
                match path.rfind(':') {
                    Some(end) => path = &path[..end],
                    None => break,
                }
            }
        }
        match parts.next().filter(|part| !part.is_empty()) {
            Some("Food") => "Food & dining",
            Some(part) => part,
            None => "Other",
        }
    }

    /// Each person once. In "Casey:Accounts Payable:Flat" the account is named after the
    /// person, and its last part says what for.
    pub fn people(&self) -> Vec<&str> {
        let mut people = Vec::new();
        for account in &self.accounts {
            if account.document["kind"] != "person" {
                continue;
            }
            let root = account.name.split(':').next().unwrap_or(account.name);
            let person = match account.label {
                None if !ROOTS.contains(&root) => root,
                _ => self.label(account.name),
            };
            if !people.contains(&person) {
                people.push(person);
            }
        }
        people
    }

    pub fn pays(&self, account: &str) -> bool {
        self.kind(account)
            .is_some_and(|kind| PAYMENT_KINDS.contains(&kind))
    }

    pub fn payments(&self) -> Payments<'_, 'a> {
        Payments(self)
    }
}

impl Json for Book<'_> {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            for account in &self.accounts {
                writer.field(account.name, &account.document);
            }
        });
    }
}

/// The accounts money is paid from or to, with their metadata.
pub struct Payments<'b, 'a>(&'b Book<'a>);

impl Json for Payments<'_, '_> {
    fn write(&self, writer: &mut Writer) {
        writer.object(|writer| {
            for account in &self.0.accounts {
                if self.0.pays(account.name) {
                    writer.field(account.name, &account.document);
                }
            }
        });
    }
}

/// Whether one part of the account's name is one of these words, in any case.
pub fn has_segment(account: &str, words: &[&str]) -> bool {
    account.split(':').any(|segment| {
        let segment = segment.to_lowercase();
        words.iter().any(|word| *word == segment)
    })
}
