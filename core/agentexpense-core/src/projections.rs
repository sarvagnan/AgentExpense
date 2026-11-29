//! Immutable lookup indexes over a validated ledger.

use std::collections::{HashMap, HashSet};

use indexmap::IndexMap;
use serde::{Serialize, Serializer, ser::SerializeMap};

use crate::documents::{
    Account, Alias, BalanceKind, Day, Entry, Posting, Rule, day_parts, month_len,
};
use crate::ledger::{ACCOUNTS, FORECAST, Ledger, SETTINGS, STATEMENTS, TRASH};
use crate::money::{CostPer, DEFAULT_PRECISION, Decimal};

type Position = (usize, usize);
type History<'a> = IndexMap<&'a str, Vec<PostingRow<'a>>>;

pub struct Snapshot {
    ledger: Ledger,
    entries: HashMap<String, Position>,
    accounts: IndexMap<String, AccountIndex>,
    rule_accounts: HashSet<String>,
    commodities: IndexMap<String, Decimal>,
}

#[derive(Default)]
struct AccountIndex {
    postings: Vec<PostingPosition>,
    by_commodity: IndexMap<String, Vec<usize>>,
}

struct PostingPosition {
    entry: Position,
    posting: usize,
    running: Decimal,
}

#[derive(Serialize)]
pub struct PostingRow<'a> {
    pub entry_id: &'a str,
    pub date: &'a Day,
    pub posting: &'a Posting,
    pub running_balance: String,
}

#[derive(Serialize)]
pub struct AccountSummary<'a> {
    account: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    kind: Option<Kind<'a>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    currency: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    label: Option<&'a str>,
    #[serde(skip_serializing_if = "<[Alias]>::is_empty")]
    aliases: &'a [Alias],
}

#[derive(Serialize)]
#[serde(untagged)]
enum Kind<'a> {
    Balance(&'a crate::documents::BalanceKind),
    Points(&'a crate::documents::PointsKind),
}

#[derive(Serialize)]
pub struct RuleSummary<'a> {
    #[serde(flatten)]
    rule: &'a Rule,
    next_due: &'a Day,
}

/// The recurring preview's monetary posting positions and next monthly date.
pub fn rule_preview<'a>(
    postings: &[Posting],
    date: &str,
    points: &HashSet<&str>,
    account: impl Fn(&str) -> Option<&'a Account>,
) -> Option<(Vec<usize>, u32, String)> {
    let money = postings
        .iter()
        .enumerate()
        .filter(|(_, posting)| !points.contains(&*posting.commodity))
        .map(|(index, _)| index)
        .collect::<Vec<_>>();
    if money.len() != postings.len() {
        let mut paid = 0;
        for posting in postings {
            match account(&posting.account) {
                Some(Account::Points(_)) if posting.cost.is_some() => return None,
                Some(Account::Balance(meta))
                    if matches!(
                        meta.kind,
                        BalanceKind::Bank
                            | BalanceKind::Card
                            | BalanceKind::Cash
                            | BalanceKind::Wallet
                    ) && posting.amount.value.is_negative() =>
                {
                    paid += 1
                }
                _ => (),
            }
        }
        if money.is_empty() || paid != 1 {
            return None;
        }
    }
    let (year, month, anchor) = day_parts(date)?;
    let next_year = year + u32::from(month == 12);
    if next_year > 9999 {
        return None;
    }
    let next_month = month % 12 + 1;
    let day = anchor.min(month_len(next_year, next_month));
    Some((
        money,
        anchor,
        format!("{next_year:04}-{next_month:02}-{day:02}"),
    ))
}

impl Snapshot {
    /// Build indexes over a ledger that has passed format 2 validation.
    pub fn new(ledger: Ledger) -> Self {
        let mut entries = HashMap::new();
        let mut accounts = IndexMap::<String, AccountIndex>::new();
        let mut commodities = IndexMap::<String, Decimal>::new();
        for (year, rows) in ledger.years.values().enumerate() {
            for (index, entry) in rows.iter().enumerate() {
                let position = (year, index);
                entries.insert(entry.id.to_string(), position);
                for (index, posting) in entry.postings.0.iter().enumerate() {
                    let account = find_or_add(&mut accounts, &posting.account);
                    let positions = find_or_add(&mut account.by_commodity, &posting.commodity);
                    let zero = Decimal::default();
                    let previous = positions
                        .last()
                        .map_or(&zero, |&index| &account.postings[index].running);
                    let running = previous
                        .add(&posting.amount.value)
                        .rounded(DEFAULT_PRECISION);
                    positions.push(account.postings.len());
                    account.postings.push(PostingPosition {
                        entry: position,
                        posting: index,
                        running,
                    });
                    let sum = find_or_add(&mut commodities, &posting.commodity);
                    *sum = sum.add(&posting.amount.value).rounded(DEFAULT_PRECISION);
                }
            }
        }
        let rule_accounts = ledger
            .forecast
            .0
            .iter()
            .flat_map(|r| &r.postings.0)
            .map(|p| p.account.to_string())
            .collect();
        Self {
            ledger,
            entries,
            accounts,
            rule_accounts,
            commodities,
        }
    }

    pub fn ledger(&self) -> &Ledger {
        &self.ledger
    }

    fn get(&self, (year, index): Position) -> &Entry {
        &self.ledger.years[year][index]
    }

    pub fn entry(&self, id: &str) -> Option<&Entry> {
        self.entries.get(id).map(|&position| self.get(position))
    }

    pub fn entry_location(&self, id: &str) -> Option<(&str, usize)> {
        self.entries
            .get(id)
            .map(|&(year, row)| self.location((year, row)))
    }

    fn location(&self, (year, row): Position) -> (&str, usize) {
        (
            self.ledger.years.get_index(year).expect("indexed year").0,
            row,
        )
    }

    pub fn contains_id(&self, id: &str) -> bool {
        self.entries.contains_key(id)
            || self.ledger.forecast.0.iter().any(|rule| &*rule.id == id)
            || self
                .ledger
                .statements
                .iter()
                .any(|row| &**row.boundaries().0 == id)
            || self
                .ledger
                .trash
                .as_ref()
                .is_some_and(|items| items.iter().any(|row| &*row.id == id))
    }

    /// Predict the result of asking to relabel a currency in the account editor.
    pub fn currency_reason(&self, account: &str, currency: &str) -> Option<String> {
        if matches!(self.account_metadata(account), Some(Account::Points(_))) {
            return Some("The programme code is fixed for a points account.".into());
        }
        if currency.len() != 3 || !currency.bytes().all(|c| c.is_ascii_uppercase()) {
            return Some("Currency must be a three-letter uppercase code".into());
        }
        let fixed_by = |id: &str, date: &str| {
            format!("{account}: currency is fixed by transaction {id} on {date}")
        };
        let is_equity = |p: &Posting| &*p.account == "Equity:Opening Balances";
        if let Some(history) = self.accounts.get(account) {
            let mut previous = None;
            for position in history.postings.iter().map(|row| row.entry) {
                if previous == Some(position) {
                    continue;
                }
                previous = Some(position);
                let entry = self.get(position);
                let postings = &entry.postings.0;
                let opening = postings.iter().any(is_equity)
                    || self.ledger.manifest.start_date.as_ref() == Some(&entry.date)
                        && postings
                            .iter()
                            .all(|p| p.assertion.is_some() && p.amount.value.is_zero());
                if !opening {
                    return Some(fixed_by(&entry.id, &entry.date));
                }
                if postings
                    .iter()
                    .any(|p| is_equity(p) && &*p.commodity == currency && p.cost.is_none())
                {
                    continue;
                }
                let mut delta = Decimal::default();
                for posting in postings.iter().filter(|p| &*p.account == account) {
                    if &*posting.commodity == currency {
                        delta = delta.add(&posting.amount.value).rounded(DEFAULT_PRECISION);
                    } else if let Some(cost) =
                        posting.cost.as_ref().filter(|c| &*c.commodity == currency)
                    {
                        let mut value = cost.amount.value.clone().rounded(DEFAULT_PRECISION);
                        if matches!(cost.per, CostPer::Unit) {
                            value = value
                                .multiply(&posting.amount.value.clone().rounded(DEFAULT_PRECISION))
                                .rounded(DEFAULT_PRECISION);
                        } else if posting.amount.value.is_negative() {
                            value = value.negate();
                        }
                        delta = delta.add(&value).rounded(DEFAULT_PRECISION);
                    }
                }
                if !delta.is_zero() {
                    return Some(format!(
                        "{account}: opening balance has no matching equity currency {currency}"
                    ));
                }
            }
        }
        if let Some(rule) = self
            .ledger
            .forecast
            .0
            .iter()
            .find(|rule| rule.postings.0.iter().any(|p| &*p.account == account))
        {
            return Some(fixed_by(&rule.id, &rule.date));
        }
        self.ledger
            .statements
            .iter()
            .any(|statement| {
                use crate::documents::Statement;
                match statement {
                    Statement::Card(row) => &*row.account == account,
                    Statement::Bank(row) => &*row.account == account,
                }
            })
            .then(|| format!("{account}: currency is fixed by a filed statement"))
    }

    pub fn rule_preview(&self, id: &str) -> Option<(Vec<usize>, u32, String)> {
        let entry = self.entry(id)?;
        let points = self
            .accounts()
            .values()
            .filter_map(|metadata| match metadata {
                Account::Points(meta) => Some(&*meta.currency),
                _ => None,
            })
            .collect::<HashSet<_>>();
        rule_preview(&entry.postings.0, &entry.date, &points, |name| {
            self.account_metadata(name)
        })
    }

    pub fn entries(&self) -> Vec<&Entry> {
        self.ledger.years.values().flatten().collect()
    }

    pub fn accounts(&self) -> &IndexMap<crate::documents::AccountName, Account> {
        &self.ledger.accounts.accounts
    }

    pub fn account_metadata(&self, account: &str) -> Option<&Account> {
        self.accounts().get(account)
    }

    /// Account suggestions with the same date and excluded-entry scope as Add lookups.
    pub fn list_accounts(
        &self,
        contains: &str,
        limit: i64,
        cutoff: &str,
        exclude: &[String],
    ) -> Vec<AccountSummary<'_>> {
        let contains = contains.to_lowercase();
        let excluded: HashSet<_> = exclude.iter().map(String::as_str).collect();
        let mut accounts = Vec::new();
        for (name, meta) in self.accounts() {
            let visible = self.rule_accounts.contains(&**name)
                || self.accounts.get(&**name).is_none_or(|history| {
                    history.postings.iter().any(|posting| {
                        let entry = self.get(posting.entry);
                        &*entry.date <= cutoff && !excluded.contains(&*entry.id)
                    })
                });
            if !visible {
                continue;
            }
            let mut search = String::from(&**name);
            search.push(' ');
            search.push_str(meta.label().unwrap_or_default());
            for alias in meta.aliases() {
                search.push(' ');
                search.push_str(alias);
            }
            if !search.to_lowercase().contains(&contains) {
                continue;
            }
            let kind = match meta {
                Account::Balance(meta) => Some(Kind::Balance(&meta.kind)),
                Account::Points(meta) => Some(Kind::Points(&meta.kind)),
                _ => None,
            };
            accounts.push(AccountSummary {
                account: name,
                kind,
                currency: meta.currency(),
                label: meta.label(),
                aliases: meta.aliases(),
            });
        }
        let limit = limit.min(400);
        let len = if limit < 0 {
            accounts.len().saturating_sub(limit.unsigned_abs() as usize)
        } else {
            limit as usize
        };
        accounts.truncate(len);
        accounts
    }

    pub fn posting_history(&self, account: &str) -> Vec<PostingRow<'_>> {
        let Some(index) = self.accounts.get(account) else {
            return Vec::new();
        };
        index.postings.iter().map(|p| self.posting_row(p)).collect()
    }

    pub fn histories(&self) -> History<'_> {
        self.accounts
            .keys()
            .map(|name| (name.as_str(), self.posting_history(name)))
            .collect()
    }

    fn posting_row(&self, position: &PostingPosition) -> PostingRow<'_> {
        let entry = self.get(position.entry);
        PostingRow {
            entry_id: &entry.id,
            date: &entry.date,
            posting: &entry.postings.0[position.posting],
            running_balance: position.running.fixed(),
        }
    }

    pub fn balances(&self) -> IndexMap<&str, IndexMap<&str, String>> {
        self.accounts
            .iter()
            .map(|(name, index)| {
                let balances = index
                    .by_commodity
                    .iter()
                    .filter_map(|(code, positions)| {
                        positions
                            .last()
                            .map(|&last| (code.as_str(), index.postings[last].running.fixed()))
                    })
                    .collect();
                (name.as_str(), balances)
            })
            .collect()
    }

    pub fn commodity_balances(&self) -> IndexMap<&str, String> {
        fixed(&self.commodities)
    }

    /// Get the final running balance for each commodity touched by this date.
    pub fn balances_on(&self, account: &str, day: &str) -> IndexMap<&str, String> {
        let Some(index) = self.accounts.get(account) else {
            return IndexMap::new();
        };
        index
            .by_commodity
            .iter()
            .filter_map(|(code, positions)| {
                let end =
                    positions.partition_point(|&i| &*self.get(index.postings[i].entry).date <= day);
                end.checked_sub(1).map(|last| {
                    (
                        code.as_str(),
                        index.postings[positions[last]].running.fixed(),
                    )
                })
            })
            .collect()
    }

    pub fn account_balance(&self, account: &str, commodity: &str) -> String {
        self.accounts
            .get(account)
            .and_then(|index| {
                let last = *index.by_commodity.get(commodity)?.last()?;
                Some(&index.postings[last].running)
            })
            .map_or_else(|| "0".into(), Decimal::fixed)
    }

    pub fn rule_list(&self) -> Vec<RuleSummary<'_>> {
        self.ledger
            .forecast
            .0
            .iter()
            .map(|rule| RuleSummary {
                rule,
                next_due: rule.next_due(),
            })
            .collect()
    }

    pub fn match_inputs(
        &self,
    ) -> (
        &[Rule],
        &IndexMap<crate::documents::AccountName, Account>,
        &crate::documents::Manifest,
    ) {
        (
            &self.ledger.forecast.0,
            self.accounts(),
            &self.ledger.manifest,
        )
    }

    pub fn documents(&self) -> impl Serialize + '_ {
        Documents(&self.ledger)
    }
}

fn find_or_add<'a, V: Default>(values: &'a mut IndexMap<String, V>, key: &str) -> &'a mut V {
    let index = match values.get_index_of(key) {
        Some(index) => index,
        None => values.insert_full(key.to_owned(), V::default()).0,
    };
    values.get_index_mut(index).expect("existing index").1
}

fn fixed(amounts: &IndexMap<String, Decimal>) -> IndexMap<&str, String> {
    amounts
        .iter()
        .map(|(code, amount)| (code.as_str(), amount.fixed()))
        .collect()
}

struct Documents<'a>(&'a Ledger);

impl Serialize for Documents<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        let ledger = self.0;
        let mut map = serializer.serialize_map(None)?;
        map.serialize_entry(ACCOUNTS, &ledger.accounts)?;
        for (path, rows) in &ledger.years {
            map.serialize_entry(path, rows)?;
        }
        map.serialize_entry(FORECAST, &ledger.forecast)?;
        map.serialize_entry(STATEMENTS, &ledger.statements)?;
        if let Some(settings) = &ledger.settings {
            map.serialize_entry(SETTINGS, settings)?;
        }
        if let Some(trash) = &ledger.trash {
            map.serialize_entry(TRASH, trash)?;
        }
        map.end()
    }
}
