use std::collections::{BTreeSet, HashMap, HashSet};

use agentexpense_core::Decode;
use agentexpense_core::documents::{Account, Posting};
use agentexpense_core::projections::{Snapshot, rule_preview};
use rusqlite::{Connection, OptionalExtension, params};
use serde_json::{Map, Value};

use super::{Read, Result};

pub(super) fn refresh(c: &Connection, snapshot: &Snapshot, domains: &BTreeSet<&str>) -> Result<()> {
    if ["accounts", "entries", "rules", "statements"]
        .iter()
        .any(|d| domains.contains(d))
    {
        c.execute("DELETE FROM account_details", [])?;
        let mut insert = c.prepare("INSERT INTO account_details VALUES (?1,?2,?3)")?;
        for (name, metadata) in snapshot.accounts() {
            if let Some(currency) = metadata.currency() {
                let reason = snapshot.currency_reason(name, currency);
                let balance = reason
                    .is_none()
                    .then(|| snapshot.account_balance(name, currency));
                insert.execute(params![&**name, reason, balance])?;
            }
        }
    }
    Ok(())
}

pub struct Details {
    pub metadata: Value,
    pub reason: Option<String>,
    pub balance: Option<String>,
}

pub struct RulePreview {
    pub entry: Value,
    pub positions: Vec<usize>,
    pub anchor: u32,
    pub due: String,
}

pub struct ReviewEntry {
    pub entry: Option<Value>,
    pub accounts: Map<String, Value>,
    pub statements: Vec<Value>,
}

impl Read {
    pub fn contains_id(&self, id: &str) -> Result<bool> {
        Ok(self.0.query_row(
            "SELECT EXISTS(SELECT 1 FROM object_ids WHERE id=?1)",
            [id],
            |r| r.get(0),
        )?)
    }

    pub fn account_details(&self, name: &str) -> Result<Option<Details>> {
        let row: Option<(String, Option<String>, Option<String>)> = self.0.query_row(
            "SELECT document, reason, balance FROM account_details d JOIN account_documents a USING(name)
             WHERE d.name=?1", [name], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?))).optional()?;
        row.map(|(text, reason, balance)| {
            Ok(Details {
                metadata: serde_json::from_str(&text)?,
                reason,
                balance,
            })
        })
        .transpose()
    }

    pub fn rule_preview(&self, id: &str) -> Result<Option<RulePreview>> {
        let c = &self.0;
        let raw: Option<String> = c
            .query_row(
                "SELECT document FROM entry_documents WHERE id=?1",
                [id],
                |r| r.get(0),
            )
            .optional()?;
        let Some(raw) = raw else { return Ok(None) };
        let entry: Value = serde_json::from_str(&raw)?;
        let postings = Vec::<Posting>::decode(entry["postings"].clone())?;
        let mut query = c.prepare("SELECT currency FROM accounts WHERE kind='points'")?;
        let points = query
            .query_map([], |r| r.get::<_, String>(0))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        let points = points.iter().map(String::as_str).collect::<HashSet<_>>();
        let mut accounts = HashMap::new();
        if postings.iter().any(|p| points.contains(&*p.commodity)) {
            let mut query = c.prepare(
                "SELECT name,document FROM account_documents WHERE name IN
                 (SELECT account FROM entry_postings WHERE entry_id=?1)",
            )?;
            let mut rows = query.query([id])?;
            while let Some(row) = rows.next()? {
                accounts.insert(
                    row.get::<_, String>(0)?,
                    Account::decode(serde_json::from_str(row.get_ref(1)?.as_str()?)?)?,
                );
            }
        }
        let date = entry["date"].as_str().ok_or("Entry lacks a date")?;
        Ok(
            rule_preview(&postings, date, &points, |name| accounts.get(name)).map(
                |(positions, anchor, due)| RulePreview {
                    entry,
                    positions,
                    anchor,
                    due,
                },
            ),
        )
    }

    pub fn review_entry(&self, id: &str) -> Result<ReviewEntry> {
        let c = &self.0;
        let raw: Option<String> = c
            .query_row(
                "SELECT document FROM entry_documents WHERE id=?1",
                [id],
                |r| r.get(0),
            )
            .optional()?;
        let entry = raw.map(|text| serde_json::from_str(&text)).transpose()?;
        let mut query = c.prepare(
            "SELECT p.account,a.document FROM entry_postings p JOIN account_documents a ON a.name=p.account
             WHERE p.entry_id=?1 ORDER BY p.position")?;
        let mut accounts = Map::new();
        let mut rows = query.query([id])?;
        while let Some(row) = rows.next()? {
            accounts.insert(
                row.get(0)?,
                serde_json::from_str(row.get_ref(1)?.as_str()?)?,
            );
        }
        let mut query = c.prepare(
            "SELECT document FROM statement_documents WHERE id IN (
                SELECT s.id FROM entry_postings p JOIN entries e ON e.id=p.entry_id
                JOIN statements s ON s.account=p.account AND s.end=e.statement_end WHERE p.entry_id=?1
                UNION SELECT statement_id FROM statement_memberships WHERE entry_id=?1
             ) ORDER BY position")?;
        let mut statements = Vec::new();
        let mut rows = query.query([id])?;
        while let Some(row) = rows.next()? {
            statements.push(serde_json::from_str(row.get_ref(0)?.as_str()?)?);
        }
        Ok(ReviewEntry {
            entry,
            accounts,
            statements,
        })
    }
}
