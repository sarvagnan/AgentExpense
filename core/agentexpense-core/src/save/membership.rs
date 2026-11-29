use std::collections::{BTreeMap, HashMap, HashSet};

use serde_json::{Value, json};

use super::Documents;
use crate::documents::{
    BalanceKind, BankStatement, CardStatement, Citation, Direction, Disposition, Entry, Statement,
    StatementMember, day_parts, month_len,
};
use crate::ledger::{ACCOUNTS, STATEMENTS};
use crate::money::{DEFAULT_PRECISION, Decimal};

pub enum MembershipError {
    Invalid(String),
    RowDate(String),
    Unsupported(&'static str),
}

impl From<&str> for MembershipError {
    fn from(message: &str) -> Self {
        Self::Invalid(message.into())
    }
}

impl From<String> for MembershipError {
    fn from(message: String) -> Self {
        Self::Invalid(message)
    }
}

type Result<T> = std::result::Result<T, MembershipError>;

fn account(statement: &Statement) -> &str {
    match statement {
        Statement::Card(s) => &s.account,
        Statement::Bank(s) => &s.account,
    }
}

fn end(statement: &Statement) -> &str {
    statement.boundaries().2
}

fn opening(entry: &Entry) -> bool {
    entry
        .postings
        .0
        .iter()
        .any(|p| p.account.starts_with("Equity:Opening Balances"))
}

fn add(left: &Decimal, right: &Decimal) -> Decimal {
    left.add(right).rounded(DEFAULT_PRECISION)
}

fn sum<'a>(amounts: impl Iterator<Item = &'a Decimal>) -> Decimal {
    amounts.fold(Decimal::default(), |total, amount| add(&total, amount))
}

fn signed(row: &StatementMember) -> Decimal {
    let amount = row.amount.value.clone().rounded(DEFAULT_PRECISION);
    if row.direction == Direction::Debit {
        amount.negate()
    } else {
        amount
    }
}

pub(super) fn check(candidate: &Documents, previous: Option<&Documents>) -> Result<Value> {
    let Some(previous) = previous.filter(|old| {
        old.start_date == candidate.start_date && old.raw[ACCOUNTS] == candidate.raw[ACCOUNTS]
    }) else {
        return full(candidate, None);
    };
    let kind = |name: &str| {
        candidate
            .accounts
            .accounts
            .get(name)
            .and_then(|account| account.balance_kind())
    };
    let changed = candidate
        .rows()
        .filter(|(entry, row)| previous.raw_row(&entry.id) != Some(*row))
        .chain(
            previous
                .rows()
                .filter(|(entry, row)| candidate.raw_row(&entry.id) != Some(*row)),
        );
    let mut affected = HashSet::new();
    for (entry, _) in changed {
        if entry
            .statement
            .as_ref()
            .is_some_and(|row| row.end.is_some())
            && !entry
                .postings
                .0
                .iter()
                .any(|p| kind(&p.account) == Some(BalanceKind::Card))
        {
            return full(candidate, None);
        }
        affected.extend(
            entry
                .postings
                .0
                .iter()
                .filter(|p| {
                    matches!(
                        kind(&p.account),
                        Some(BalanceKind::Bank | BalanceKind::Card)
                    )
                })
                .map(|p| &*p.account),
        );
    }
    fn state(docs: &Documents) -> &[Value] {
        docs.raw[STATEMENTS].as_array().expect("decoded statements")
    }
    let mut old: HashMap<_, _> = previous
        .statements
        .iter()
        .zip(state(previous))
        .map(|(s, row)| (&**s.boundaries().0, (s, row)))
        .collect();
    for (statement, row) in candidate.statements.iter().zip(state(candidate)) {
        let before = old.remove(&**statement.boundaries().0);
        if before.is_none_or(|(_, before)| before != row) {
            affected.insert(account(statement));
            if let Some((before, _)) = before {
                affected.insert(account(before));
            }
        }
    }
    affected.extend(old.values().map(|(statement, _)| account(statement)));
    let mut serials = HashSet::new();
    if candidate
        .rows()
        .filter_map(|(e, _)| e.statement.as_ref()?.serial.as_ref())
        .any(|serial| !serials.insert(serial))
    {
        return full(candidate, None);
    }
    if affected.is_empty() {
        return Ok(json!({"statements": [], "unbilled": []}));
    }
    // A transfer can pull in an entry from a statement outside the projection.
    full(candidate, Some(&affected)).or_else(|_| full(candidate, None))
}

fn full(candidate: &Documents, affected: Option<&HashSet<&str>>) -> Result<Value> {
    let entries: Vec<_> = candidate
        .entries()
        .into_iter()
        .filter(|e| {
            affected
                .is_none_or(|accounts| e.postings.0.iter().any(|p| accounts.contains(&*p.account)))
        })
        .collect();
    let statements: Vec<_> = candidate
        .statements
        .iter()
        .filter(|s| affected.is_none_or(|accounts| accounts.contains(account(s))))
        .collect();
    let declarations = &candidate.accounts.accounts;
    let mut filed = BTreeMap::<&str, Vec<&CardStatement>>::new();
    let mut by_key = HashMap::new();
    for statement in &statements {
        let Statement::Card(s) = statement else {
            continue;
        };
        let (account, end) = (&*s.account, &*s.end);
        let Some(meta) = declarations.get(account) else {
            return Err(format!("{end}: undeclared statement account {account}").into());
        };
        if meta.balance_kind() != Some(BalanceKind::Card) {
            return Err(format!("{end}: statement account must have kind card: {account}").into());
        }
        if by_key.insert((account, end), s).is_some() {
            return Err(format!("{end}: duplicate statement for {account}").into());
        }
        filed.entry(account).or_default().push(s);
    }
    let mut serials = HashMap::new();
    let mut members = HashMap::<_, Vec<_>>::new();
    for &entry in &entries {
        let Some(row) = &entry.statement else {
            continue;
        };
        if let Some(serial) = &row.serial
            && let Some(first) = serials.insert(serial, &entry.id)
        {
            return Err(format!("Duplicate serial {serial}: {first} and {}", entry.id).into());
        }
        let Some(end) = &row.end else { continue };
        let invalid = |message| MembershipError::Invalid(format!("{}: {message}", entry.id));
        let card_postings: Vec<_> = entry
            .postings
            .0
            .iter()
            .filter(|p| {
                declarations
                    .get(&p.account)
                    .and_then(|meta| meta.balance_kind())
                    == Some(BalanceKind::Card)
            })
            .collect();
        let Some(first) = card_postings.first() else {
            return Err(invalid("statement.end without a card posting"));
        };
        if card_postings.iter().any(|p| p.account != first.account) {
            return Err(invalid(
                "statement.end must identify exactly one card account",
            ));
        }
        if card_postings.len() != 1 {
            return Err(invalid(
                "statement member must have exactly one card posting",
            ));
        }
        let key = (&*first.account, &**end);
        let Some(statement) = by_key.get(&key) else {
            return Err(format!("{}: unknown statement.end {end} for {}", entry.id, key.0).into());
        };
        if row.serial.is_none() {
            return Err(invalid("statement member missing statement.serial"));
        }
        if row.page.is_none() {
            return Err(invalid("statement member missing statement.page"));
        }
        if !entry
            .evidence
            .iter()
            .any(|source| **source == *statement.source)
        {
            return Err(invalid("statement member missing its statement PDF source"));
        }
        members.entry(key).or_default().push(entry);
    }

    let mut results = Vec::new();
    for (account, mut filed) in filed {
        let currency = declarations[account].currency().expect("card currency");
        filed.sort_by_key(|s| &*s.end);
        let openings: Vec<_> = entries
            .iter()
            .filter(|e| {
                *e.date <= *filed[0].start
                    && opening(e)
                    && e.postings.0.iter().any(|p| *p.account == *account)
            })
            .collect();
        if openings.len() != 1 {
            return Err(format!(
                "{account}: expected one opening-equity entry, found {}",
                openings.len()
            )
            .into());
        }
        let postings = openings[0]
            .postings
            .0
            .iter()
            .filter(|p| *p.account == *account);
        if postings.clone().any(|p| *p.commodity != *currency) {
            return Err(format!("{account}: opening balance must be {currency}").into());
        }
        let mut previous = sum(postings.map(|p| &p.amount.value)).minus(DEFAULT_PRECISION);
        for s in filed {
            let end = &*s.end;
            let rows = members.get(&(account, end)).map_or(&[][..], Vec::as_slice);
            if !s.rows.matches_count(rows.len()) {
                return Err(format!(
                    "{end}: row count {} != {} for {account}",
                    rows.len(),
                    s.rows
                )
                .into());
            }
            let postings = rows
                .iter()
                .flat_map(|e| &e.postings.0)
                .filter(|p| *p.account == *account);
            if postings.clone().any(|p| *p.commodity != *currency) {
                return Err(format!("{end}: statement card postings must be {currency}").into());
            }
            let amounts = postings.map(|p| &p.amount.value);
            let purchases =
                sum(amounts.clone().filter(|a| a.is_negative())).minus(DEFAULT_PRECISION);
            let credits = sum(amounts.filter(|a| a.is_positive()));
            for (label, actual, stated) in [
                ("purchases", &purchases, &s.purchases),
                ("credits", &credits, &s.credits),
            ] {
                if !actual.equals(&stated.value) {
                    return Err(format!("{end}: {label} {actual} != {}", stated.text).into());
                }
            }
            if !s.previous_balance.value.equals(&previous) {
                return Err(format!(
                    "{end}: broken statement chain: previous-balance {} != {previous}",
                    s.previous_balance.text
                )
                .into());
            }
            let zero = Decimal::default();
            let due = add(
                &add(
                    &add(&previous, &purchases),
                    s.cash_advances.as_ref().map_or(&zero, |a| &a.value),
                ),
                &credits.clone().negate(),
            );
            if !due.equals(&s.total_due.value) {
                return Err(
                    format!("{end}: summary total-due {} != {due}", s.total_due.text).into(),
                );
            }
            previous = s.total_due.value.clone();
            results.push(json!({"account": account, "start": s.start, "end": end, "rows": rows.len(),
                "purchases": purchases.to_string(), "credits": credits.to_string(), "totalDue": previous.to_string(), "result": "PASS"}));
        }
    }

    let mut latest = BTreeMap::new();
    let mut explicit = HashSet::new();
    for &statement in &statements {
        if let Statement::Bank(s) = statement {
            explicit.extend(
                s.members
                    .0
                    .iter()
                    .filter_map(|m| Some((&*s.account, &**m.entry_id.as_ref()?))),
            );
            if s.source_balance_style.is_none() {
                continue;
            }
        }
        let end = end(statement);
        let day = latest.entry(account(statement)).or_insert(end);
        *day = (*day).max(end);
    }
    let mut unbilled = Vec::new();
    for (account, latest) in latest {
        for entry in &entries {
            if entry.statement.as_ref().is_some_and(|s| s.end.is_some())
                || explicit.contains(&(account, &*entry.id))
                || &*entry.date > latest
                || opening(entry)
                || entry
                    .postings
                    .0
                    .iter()
                    .all(|p| p.amount.value.is_zero() && p.assertion.is_some())
            {
                continue;
            }
            let mut card = entry
                .postings
                .0
                .iter()
                .filter(|p| *p.account == *account)
                .peekable();
            if card.peek().is_some() {
                let currency = declarations
                    .get(account)
                    .and_then(|a| a.currency())
                    .ok_or(MembershipError::Unsupported("unbilled account currency"))?;
                unbilled.push(json!({"id": entry.id, "account": account, "date": entry.date,
                    "description": entry.description, "currency": currency, "amount": sum(card.map(|p| &p.amount.value)).to_string()}));
            }
        }
    }
    results.extend(bank(candidate, &entries, &statements)?);
    Ok(json!({"statements": results, "unbilled": unbilled}))
}

fn ordinal(day: &str) -> u32 {
    let (year, month, day) = day_parts(day).expect("validated date");
    let before = year - 1;
    before * 365 + before / 4 - before / 100
        + before / 400
        + (1..month).map(|month| month_len(year, month)).sum::<u32>()
        + day
}

fn row_date(row: &StatementMember, summary: &BankStatement, debt: bool) -> Result<()> {
    let cite = || match &row.citation {
        Citation::Page(p) => format!("page {}, line {}", p.page, p.line),
        Citation::Sheet(s) => format!("{}, row {}", s.sheet, s.row),
    };
    let day = &row.date;
    if **day > *summary.end {
        return Err(MembershipError::RowDate(format!(
            "Row date {day} is after the statement period ends: {}",
            cite()
        )));
    }
    let earliest = ordinal(&summary.start);
    if debt && earliest <= 31 {
        return Err(MembershipError::Unsupported(
            "statement period underflows calendar",
        ));
    }
    if ordinal(day) < earliest - if debt { 31 } else { 0 } {
        let detail = if debt {
            " by more than 31 days (check the year)"
        } else {
            ""
        };
        return Err(MembershipError::RowDate(format!(
            "Row date {day} is before the statement period starts{detail}: {}",
            cite()
        )));
    }
    Ok(())
}

fn overlap(one: &StatementMember, two: &StatementMember) -> bool {
    one.date == two.date
        && one.direction == two.direction
        && one.description == two.description
        && one.amount.value.equals(&two.amount.value)
        && one
            .reference
            .as_ref()
            .filter(|s| !s.is_empty())
            .zip(two.reference.as_ref().filter(|s| !s.is_empty()))
            .is_none_or(|(one, two)| one == two)
        && one
            .balance
            .as_ref()
            .zip(two.balance.as_ref())
            .is_none_or(|(a, b)| a.value.equals(&b.value))
}

fn bank(
    candidate: &Documents,
    entries: &[&Entry],
    statements: &[&Statement],
) -> Result<Vec<Value>> {
    let keys: HashSet<_> = statements.iter().map(|s| (account(s), end(s))).collect();
    if keys.len() != statements.len() {
        return Err("Duplicate statement for the same account and period end".into());
    }
    let actual: HashMap<_, _> = entries.iter().map(|&e| (&*e.id, e)).collect();
    let mut results = Vec::new();
    let mut previous = HashMap::new();
    let mut seen = HashMap::<&str, Vec<&StatementMember>>::new();
    for &statement in statements {
        let Statement::Bank(s) = statement else {
            let Statement::Card(s) = statement else {
                unreachable!()
            };
            previous.insert(
                &*s.account,
                (&*s.end, s.total_due.value.minus(DEFAULT_PRECISION)),
            );
            continue;
        };
        let (account, start, end) = (&*s.account, &*s.start, &*s.end);
        let meta = candidate
            .accounts
            .accounts
            .get(account)
            .filter(|a| {
                matches!(
                    a.balance_kind(),
                    Some(BalanceKind::Bank | BalanceKind::Card)
                )
            })
            .ok_or("Balance-style statement needs a declared bank or card account")?;
        let currency = meta.currency().expect("bank/card currency");
        let debt = s.source_balance_style.is_some();
        if debt && meta.balance_kind() != Some(BalanceKind::Card) {
            return Err("Debt-style statement needs a card account".into());
        }
        let members = &s.members.0;
        if !s.rows.matches_count(members.len()) {
            return Err("Statement membership row count differs".into());
        }
        let (mut used, mut serials, mut last) = (HashSet::new(), HashSet::new(), start);
        let prior = previous.get(account);
        let earlier = seen.entry(account).or_default();
        let start_date = candidate.start_date.as_deref();
        for row in members {
            row_date(row, s, debt)?;
            if !debt && &*row.date < last {
                return Err(
                    "Statement membership is outside its period or out of date order".into(),
                );
            }
            last = &row.date;
            if !serials.insert(&row.serial) {
                return Err("Duplicate statement row serial".into());
            }
            if row.disposition == Disposition::PreStart {
                if start_date.is_none_or(|day| &*row.date >= day) || row.entry_id.is_some() {
                    return Err(
                        "Pre-start membership must precede startDate and have no entry".into(),
                    );
                }
                continue;
            }
            if start_date.is_some_and(|day| &*row.date < day) {
                return Err("Pre-start rows cannot be applied".into());
            }
            let identical = |id| {
                earlier
                    .iter()
                    .any(|m| m.entry_id.as_ref() == Some(id) && overlap(row, m))
            };
            if row.disposition == Disposition::OverlapPending {
                if debt {
                    return Err("Billed card rows cannot be overlapping membership".into());
                }
                if row.review_candidates.0.is_empty() || prior.is_none() {
                    return Err("Unresolved overlap must identify previous members".into());
                }
                if row
                    .review_candidates
                    .0
                    .iter()
                    .any(|id| !actual.contains_key(&**id) || !identical(id))
                {
                    return Err(
                        "Overlap review candidate is not an identical earlier statement row".into(),
                    );
                }
                continue;
            }
            let id = row
                .entry_id
                .as_ref()
                .filter(|id| used.insert(*id))
                .ok_or("Missing or repeated statement member entry")?;
            let entry = actual
                .get(&**id)
                .ok_or("Missing or repeated statement member entry")?;
            if debt
                && (entry.statement.as_ref().is_some_and(|s| s.end.is_some())
                    || earlier.iter().any(|m| m.entry_id.as_ref() == Some(id)))
            {
                return Err("Billed card entry is already a member of another statement".into());
            }
            let mut amounts = entry.postings.0.iter().filter(|p| *p.account == *account);
            let first = amounts.next();
            if amounts.next().is_some() {
                return Err(format!("{id}: reconciliation needs exactly one card posting").into());
            }
            if first.is_none_or(|p| !p.amount.value.equals(&signed(row))) {
                return Err("Statement member amount/direction differs".into());
            }
            if !entry.evidence.iter().any(|source| **source == *s.source) {
                return Err("Statement member is missing its source".into());
            }
            if row.disposition == Disposition::AlreadyInLedger && !identical(id) {
                return Err("Already-in-ledger row must match earlier membership".into());
            }
        }
        let total = |direction| {
            sum(members
                .iter()
                .filter(move |r| r.direction == direction)
                .map(|r| &r.amount.value))
        };
        let (debits, credits) = (total(Direction::Debit), total(Direction::Credit));
        if !debits.equals(&s.debits.value) || !credits.equals(&s.credits.value) {
            return Err("Statement debit/credit totals differ from membership".into());
        }
        let (open, closing) = (&s.opening_balance.value, &s.closing_balance.value);
        let mut balance = open.clone();
        for row in members {
            balance = add(&balance, &signed(row));
            if row
                .balance
                .as_ref()
                .is_some_and(|expected| !balance.equals(&expected.value))
            {
                return Err(format!("Statement running balance differs at {}", row.serial).into());
            }
        }
        if !balance.equals(closing) {
            return Err("Statement opening − debits + credits differs from closing balance".into());
        }
        let overlapping = |filter: &dyn Fn(&StatementMember) -> bool| {
            members
                .iter()
                .filter(|&r| filter(r))
                .fold(Decimal::default(), |total, row| add(&total, &signed(row)))
        };
        if let Some((prior_end, prior_close)) = prior {
            let amount = overlapping(&|row| !debt && &*row.date <= *prior_end);
            if !add(open, &amount).equals(prior_close) {
                return Err("Broken statement closing-balance continuity".into());
            }
        } else {
            let effective = start.max(start_date.unwrap_or(start));
            let anchor = sum(entries
                .iter()
                .filter(|e| {
                    (&*e.date <= effective && opening(e)) || (!debt && &*e.date < effective)
                })
                .flat_map(|e| &e.postings.0)
                .filter(|p| *p.account == *account)
                .map(|p| &p.amount.value));
            let amount = overlapping(&|row| start_date.is_some_and(|day| &*row.date < day));
            if !add(open, &amount).equals(&anchor) {
                return Err("Statement does not continue from ledger opening balance".into());
            }
        }
        let assertion = s.assertion_id.as_ref().and_then(|id| actual.get(&**id));
        if !debt
            && !assertion.is_some_and(|entry| {
                let [p] = &entry.postings.0[..] else {
                    return false;
                };
                entry.date == s.end
                    && p.account == s.account
                    && p.amount.text == "0.00"
                    && *p.commodity == *currency
                    && p.cost.is_none()
                    && p.notes.is_empty()
                    && p.assertion.as_ref().is_some_and(|a| {
                        a.amount.text == s.closing_balance.text && *a.commodity == *currency
                    })
                    && entry.evidence.iter().any(|source| **source == *s.source)
            })
        {
            return Err("Statement closing balance assertion is missing or differs".into());
        }
        previous.insert(account, (end, closing.clone()));
        earlier.extend(members);
        results.push(json!({"account": account, "start": start, "end": end, "rows": members.len(),
            "debits": debits.to_string(), "credits": credits.to_string(), "closingBalance": closing.to_string(), "result": "PASS"}));
    }
    Ok(results)
}
