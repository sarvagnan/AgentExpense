use std::collections::{HashMap, HashSet};
use std::sync::Arc;

use serde::Serialize;
use serde_json::{Value, json};

use super::Documents;
use crate::documents::{Entry, Posting, day_parts, month_len};
use crate::ledger::{ACCOUNTS, FORECAST, commodity_symbol};
use crate::money::{BALANCE_PRECISION, Decimal, unbalanced};
use crate::unicode::{currency_sign, decimal_digit, decimal_value, letter};

const PRICE_PATH: &str = "data/prices/mutual-funds.prices";

#[derive(Debug, Serialize)]
pub struct StrictError {
    kind: &'static str,
    message: String,
    refusal: Option<Value>,
    problems: Vec<String>,
}

impl StrictError {
    fn new(kind: &'static str, message: String) -> Self {
        Self {
            kind,
            message,
            refusal: None,
            problems: vec![],
        }
    }

    fn alongside(mut self, other: Option<Self>) -> Self {
        if let Some(other) = other {
            self.message.push_str("; also: ");
            self.message.push_str(&other.message);
            self.problems.push(other.message);
        }
        self
    }
}

fn space(ch: char) -> bool {
    ch.is_whitespace() || matches!(ch, '\u{1c}'..='\u{1f}')
}

fn account_problem(name: &str) -> Option<String> {
    if let Some(ch) = name
        .chars()
        .find(|&ch| ch != ' ' && (space(ch) || ch.is_control()))
    {
        return Some(format!(
            "a whitespace character other than a plain space (U+{:04X})",
            ch as u32
        ));
    }
    if name.starts_with(' ') || name.ends_with(' ') {
        return Some("a space at either end".into());
    }
    if name.contains("  ") {
        return Some("two spaces in a row, which end an account name in the journal".into());
    }
    let leading = match name.as_bytes().first()? {
        b'(' => "a virtual posting",
        b'[' => "a balanced virtual posting",
        b'*' => "a cleared status mark",
        b'!' => "a pending status mark",
        b';' => "a comment",
        _ => return None,
    };
    Some(format!(
        "a leading \"{}\", which hledger reads as {leading}",
        &name[..1]
    ))
}

fn posting_date(note: &str) -> bool {
    note.match_indices("date").any(|(start, _)| {
        (start == 0 || note[..start].chars().next_back().is_some_and(space))
            && (note[start + 4..].starts_with(':') || note[start + 4..].starts_with("2:"))
    }) || note.match_indices('[').any(|(start, _)| {
        let tail = &note[start + 1..];
        let end = tail
            .bytes()
            .take_while(|byte| byte.is_ascii_digit() || b"/.=-".contains(byte))
            .count();
        tail.as_bytes().get(end) == Some(&b']')
            && tail[..end].bytes().any(|byte| byte.is_ascii_digit())
            && tail[..end].contains(['/', '.', '-'])
    })
}

fn posting_problem(
    posting: &Posting,
    documents: &Documents,
    declared: &HashSet<&str>,
    repr: &impl Fn(&str) -> String,
) -> Option<(&'static str, String)> {
    if let Some(note) = posting.notes.iter().find(|note| posting_date(note)) {
        return Some((
            "parseable",
            format!("a posting note must not set a posting date: {}", repr(note)),
        ));
    }
    if !documents.accounts.accounts.contains_key(&posting.account) {
        return Some((
            "accounts",
            format!("undeclared account {}", posting.account),
        ));
    }
    let commodities = [
        Some(&posting.commodity),
        posting.cost.as_ref().map(|cost| &cost.commodity),
        posting
            .assertion
            .as_ref()
            .map(|assertion| &assertion.commodity),
    ];
    commodities
        .into_iter()
        .flatten()
        .find(|code| !declared.contains(&***code))
        .map(|code| ("commodities", format!("undeclared commodity {code}")))
}

pub(super) fn lines(text: &str) -> impl Iterator<Item = &str> {
    text.split_terminator([
        '\n', '\r', '\u{b}', '\u{c}', '\u{1c}', '\u{1d}', '\u{1e}', '\u{85}', '\u{2028}',
        '\u{2029}',
    ])
}

fn price_token<'a>(text: &mut &'a str) -> Option<(&'a str, &'a str)> {
    *text = text.trim_start_matches(space);
    if text.is_empty() {
        return None;
    }
    if let Some(end) = text.strip_prefix('"').and_then(|tail| tail.find('"')) {
        let value = &text[1..end + 1];
        *text = &text[end + 2..];
        return Some((value, ""));
    }
    let end = text.find(space).unwrap_or(text.len());
    let value = &text[..end];
    *text = &text[end..];
    Some(("", value))
}

fn price_date(day: &str) -> bool {
    let date_part = |part: &str, min: usize, max: usize| {
        let count = part.chars().count();
        (min..=max).contains(&count).then_some(())?;
        part.chars()
            .try_fold(0, |value, ch| Some(value * 10 + decimal_value(ch)?))
    };
    let Some(separator) = day.chars().find(|ch| "-/.".contains(*ch)) else {
        return false;
    };
    let mut parts = day.split(separator);
    let date = (|| {
        Some((
            date_part(parts.next()?, 4, 4)?,
            date_part(parts.next()?, 1, 2)?,
            date_part(parts.next()?, 1, 2)?,
        ))
    })();
    date.is_some_and(|(year, month, day)| {
        year != 0
            && (1..=12).contains(&month)
            && (1..=month_len(year, month)).contains(&day)
            && parts.next().is_none()
    })
}

fn number(text: &str) -> bool {
    let digits = |s: &str| !s.is_empty() && s.chars().all(decimal_digit);
    let text = text.strip_prefix('-').unwrap_or(text);
    text.split_once('.').map_or_else(
        || digits(text),
        |(whole, fraction)| digits(whole) && digits(fraction),
    )
}

fn price_problem(mut line: &str, declared: &HashSet<&str>) -> Option<(&'static str, String)> {
    let mut tokens = std::iter::from_fn(|| price_token(&mut line));
    let (Some(("", "P")), Some(day), Some(commodity), Some(first), Some(second), None) = (
        tokens.next(),
        tokens.next(),
        tokens.next(),
        tokens.next(),
        tokens.next(),
        tokens.next(),
    ) else {
        return Some(("parseable", "unrecognized price directive".into()));
    };
    if !price_date(day.1) {
        return Some((
            "parseable",
            "a price date is a year, month and day, such as 2026-09-28".into(),
        ));
    }
    let unit = if number(first.1) {
        second
    } else if number(second.1) {
        first
    } else {
        return Some((
            "parseable",
            "a price is a decimal number and its commodity".into(),
        ));
    };
    for (_, bare) in [commodity, unit] {
        if !bare.is_empty() && !bare.chars().all(letter) && !bare.chars().all(currency_sign) {
            return Some((
                "parseable",
                format!("quote the commodity {bare}: only letters or currency signs go unquoted"),
            ));
        }
    }
    [commodity, unit]
        .into_iter()
        .map(|(quoted, bare)| if quoted.is_empty() { bare } else { quoted })
        .find(|symbol| !declared.contains(symbol))
        .filter(|symbol| !symbol.is_empty())
        .map(|symbol| ("commodities", format!("undeclared commodity {symbol}")))
}

fn period_allowed(period: &str) -> bool {
    let Some((cadence, dates)) = period.split_once(" from ") else {
        return false;
    };
    let (start, end) = dates
        .split_once(" to ")
        .map_or((dates, None), |(start, end)| (start, Some(end)));
    if day_parts(start).is_none() || end.is_some_and(|end| end <= start || day_parts(end).is_none())
    {
        return false;
    }
    if matches!(
        cadence,
        "monthly"
            | "yearly"
            | "daily"
            | "every 29th day of month"
            | "every 30th day of month"
            | "every 31th day of month"
    ) {
        return true;
    }
    cadence
        .strip_prefix("every ")
        .and_then(|rest| rest.split_once(' '))
        .is_some_and(|(count, unit)| {
            matches!(unit, "months" | "years")
                && count.starts_with(['1', '2', '3', '4', '5', '6', '7', '8', '9'])
                && count.bytes().all(|byte| byte.is_ascii_digit())
        })
}

fn journal<E>(
    candidate: &Documents,
    previous: Option<&Documents>,
    account_order: &[String],
    prices: Option<&str>,
    forecast: &mut impl FnMut(usize) -> Result<Vec<(String, Vec<Posting>)>, E>,
    repr: &impl Fn(&str) -> String,
) -> Result<Option<StrictError>, E> {
    let mut declared = HashSet::new();
    for directive in &candidate.accounts.commodities.0 {
        let Some(symbol) = commodity_symbol(directive) else {
            return Ok(Some(StrictError::new(
                "parseable",
                format!(
                    "Commodity directive {} must be one symbol (quoted when it holds anything but letters or currency signs), or an amount with \".\" as its decimal mark, such as 1,000.00 INR",
                    repr(directive)
                ),
            )));
        };
        declared.insert(symbol);
    }
    let previous = previous.filter(|old| old.raw[ACCOUNTS] == candidate.raw[ACCOUNTS]);
    if previous.is_none() {
        for name in account_order {
            if let Some(problem) = account_problem(name) {
                return Ok(Some(StrictError::new(
                    "parseable",
                    format!("Account name {} has {problem}", repr(name)),
                )));
            }
        }
    }
    let mut last_day = "";
    let mut years: Vec<_> = candidate.years.keys().collect();
    years.sort_unstable();
    for entry in years.into_iter().flat_map(|year| &candidate.years[year]) {
        if &*entry.date < last_day {
            return Ok(Some(StrictError::new(
                "ordereddates",
                format!(
                    "{}: dates out of order ({} after {last_day})",
                    entry.id, entry.date
                ),
            )));
        }
        last_day = &entry.date;
        if previous.is_some_and(|old| {
            candidate
                .raw_row(&entry.id)
                .is_some_and(|row| old.has_row(&entry.id, row))
        }) {
            continue;
        }
        for posting in &entry.postings.0 {
            if let Some((kind, problem)) = posting_problem(posting, candidate, &declared, repr) {
                return Ok(Some(StrictError::new(
                    kind,
                    format!("{}: {problem}", entry.id),
                )));
            }
        }
    }
    if previous.is_none_or(|old| old.raw[FORECAST] != candidate.raw[FORECAST]) {
        for (index, rule) in candidate.rules.0.iter().enumerate() {
            let error = |kind, text| {
                Some(StrictError::new(
                    kind,
                    format!(
                        "Forecast rule {} ({}) fails strict validation: {text}",
                        rule.id, rule.description
                    ),
                ))
            };
            for (period, postings) in forecast(index)? {
                if !period_allowed(&period) {
                    return Ok(error(
                        "forecast",
                        format!("unsupported period \"{period}\""),
                    ));
                }
                if let Some(problem) = unbalanced(postings.iter().map(Posting::balance_line)) {
                    return Ok(error("balanced", problem));
                }
                if let Some((kind, problem)) = postings
                    .iter()
                    .find_map(|p| posting_problem(p, candidate, &declared, repr))
                {
                    return Ok(error(kind, problem));
                }
            }
        }
    }
    if let Some(prices) = prices {
        for (index, line) in lines(prices).enumerate() {
            let line = line.trim_start_matches(space);
            if !line.is_empty()
                && !line.starts_with([';', '#', '*'])
                && let Some((kind, problem)) = price_problem(line, &declared)
            {
                return Ok(Some(StrictError::new(
                    kind,
                    format!("{PRICE_PATH}:{}: {problem}", index + 1),
                )));
            }
        }
    }
    Ok(None)
}

#[derive(PartialEq, Eq)]
struct Row {
    id: String,
    date: String,
    posting: usize,
    amount: String,
    assertion: Option<String>,
}

type Key = (String, String);

#[derive(Default)]
pub struct HistoryIndex {
    histories: HashMap<Key, (Vec<Row>, Arc<Vec<Decimal>>)>,
}

fn history_index(entries: &[&Entry], previous: Option<&HistoryIndex>) -> Option<HistoryIndex> {
    let mut histories: HashMap<Key, Vec<Row>> = HashMap::new();
    for entry in entries {
        for (number, posting) in entry.postings.0.iter().enumerate() {
            let assertion = posting.assertion.as_ref();
            let row = |amount: &str, expected: Option<&str>| Row {
                id: entry.id.to_string(),
                date: entry.date.to_string(),
                posting: number,
                amount: amount.to_owned(),
                assertion: expected.map(str::to_owned),
            };
            histories
                .entry((posting.account.to_string(), posting.commodity.to_string()))
                .or_default()
                .push(row(
                    &posting.amount.text,
                    assertion
                        .filter(|a| a.commodity == posting.commodity)
                        .map(|a| a.amount.text.as_str()),
                ));
            if let Some(a) = assertion.filter(|a| a.commodity != posting.commodity) {
                histories
                    .entry((posting.account.to_string(), a.commodity.to_string()))
                    .or_default()
                    .push(row("0", Some(&a.amount.text)));
            }
        }
    }
    let mut current = HistoryIndex::default();
    for (key, rows) in histories {
        let old = previous.and_then(|index| index.histories.get(&key));
        if let Some((old_rows, balances)) = old.filter(|(before, _)| *before == rows) {
            debug_assert_eq!(old_rows.len(), balances.len());
            current.histories.insert(key, (rows, Arc::clone(balances)));
            continue;
        }
        let mut totals = old.map_or_else(Vec::new, |(before, totals)| {
            let count = rows
                .iter()
                .zip(before)
                .take_while(|(now, old)| now == old)
                .count();
            totals[..count].to_vec()
        });
        let mut total = totals.last().cloned().unwrap_or_default();
        for row in &rows[totals.len()..] {
            total = total
                .add(&Decimal::parse(&row.amount)?)
                .rounded(BALANCE_PRECISION);
            if let Some(expected) = &row.assertion
                && !total.equals(&Decimal::parse(expected)?)
            {
                return None;
            }
            totals.push(total.clone());
        }
        current.histories.insert(key, (rows, Arc::new(totals)));
    }
    Some(current)
}

fn assertion_error(candidate: &Documents, entries: &[&Entry]) -> Option<StrictError> {
    use crate::documents::Statement::Bank;

    let mut balances: HashMap<(&str, &str), Decimal> = HashMap::new();
    for entry in entries {
        for posting in &entry.postings.0 {
            let account = &*posting.account;
            let balance = balances.entry((account, &posting.commodity)).or_default();
            *balance = balance
                .add(&posting.amount.value)
                .rounded(BALANCE_PRECISION);
            let Some(assertion) = &posting.assertion else {
                continue;
            };
            let commodity = &*assertion.commodity;
            let actual = balances.entry((account, commodity)).or_default();
            let expected = &assertion.amount.value;
            if actual.equals(expected) {
                continue;
            }
            let label = candidate
                .accounts
                .accounts
                .get(account)
                .and_then(|a| a.label())
                .unwrap_or_else(|| account.rsplit(':').next().unwrap_or(account));
            let mut source = json!({"kind": "balance", "label": label, "date": entry.date});
            if let Some(path) = candidate
                .statements
                .iter()
                .find_map(|statement| match statement {
                    Bank(row)
                        if row.assertion_id.as_ref() == Some(&entry.id)
                            && row.account == posting.account =>
                    {
                        Some(&row.source)
                    }
                    _ => None,
                })
            {
                source["kind"] = json!("statement");
                source["path"] = json!(path);
            }
            let difference = actual
                .add(&expected.clone().negate())
                .rounded(BALANCE_PRECISION)
                .fixed();
            let (asserted, calculated) = (expected.fixed(), actual.fixed());
            let mut error = StrictError::new(
                "assertions",
                format!(
                    "Balance assertion failed in {account} on {} ({}): asserted {asserted} {commodity}, calculated {calculated} {commodity}",
                    entry.date, entry.id
                ),
            );
            error.refusal = Some(json!({
                "kind": "confirmed_balance", "account": account, "account_label": label, "date": entry.date,
                "entry_id": entry.id, "source": source, "commodity": commodity, "asserted": asserted,
                "calculated": calculated, "difference": difference, "possible_duplicates": [], "detail": "",
            }));
            return Some(error);
        }
    }
    None
}

pub(super) fn check<E>(
    candidate: &Documents,
    previous: Option<(&Documents, &HistoryIndex)>,
    account_order: &[String],
    prices: Option<&str>,
    mut forecast: impl FnMut(usize) -> Result<Vec<(String, Vec<Posting>)>, E>,
    repr: impl Fn(&str) -> String,
) -> Result<Result<HistoryIndex, StrictError>, E> {
    let entries = candidate.entries();
    let other = journal(
        candidate,
        previous.map(|(docs, _)| docs),
        account_order,
        prices,
        &mut forecast,
        &repr,
    )?;
    if other.is_none()
        && let Some(index) = history_index(&entries, previous.map(|(_, history)| history))
    {
        return Ok(Ok(index));
    }
    let other = if previous.is_some() {
        journal(candidate, None, account_order, prices, &mut forecast, &repr)?
    } else {
        other
    };

    let refusal = if let Some(error) = assertion_error(candidate, &entries) {
        error.alongside(other)
    } else {
        other.unwrap_or_else(|| {
            StrictError::new(
                "disagreement",
                "Incremental and full ledger checks disagree; save refused".into(),
            )
        })
    };
    Ok(Err(refusal))
}
