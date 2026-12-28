//! Immutable entry lookup over a validated ledger.

use std::collections::HashMap;

use serde::{Serialize, Serializer, ser::SerializeMap};

use crate::documents::Entry;
use crate::ledger::{ACCOUNTS, FORECAST, Ledger, SETTINGS, STATEMENTS, TRASH};

type Position = (usize, usize);

pub struct Snapshot {
    ledger: Ledger,
    entries: HashMap<String, Position>,
}

impl Snapshot {
    /// Index the entries of a ledger that has passed format 2 validation.
    pub fn new(ledger: Ledger) -> Self {
        let mut entries = HashMap::new();
        for (year, rows) in ledger.years.values().enumerate() {
            for (index, entry) in rows.iter().enumerate() {
                entries.insert(entry.id.to_string(), (year, index));
            }
        }
        Self { ledger, entries }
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

    pub fn entries(&self) -> Vec<&Entry> {
        self.ledger.years.values().flatten().collect()
    }

    pub fn documents(&self) -> impl Serialize + '_ {
        Documents(&self.ledger)
    }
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
