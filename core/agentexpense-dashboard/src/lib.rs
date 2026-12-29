//! The files the dashboard's pages read, built from a ledger's documents.
//!
//! `app/data/*.json` hold readable documents; `public/data/*.json.gz` and `.br` hold
//! what the browser fetches.

mod accounts;
mod audit;
mod forecast;
mod fuel;
mod js;
mod json;
mod page;
mod patterns;
mod publish;
mod records;
mod rules;
mod store;
mod transactions;
mod wire;

use std::path::Path;
use std::thread;

use crate::forecast::expected;
use crate::fuel::fuel_log;
use crate::page::{Page, split};
use crate::patterns::Patterns;
use crate::store::{Source, Store};

pub use publish::Built;

pub type Error = Box<dyn std::error::Error + Send + Sync>;
pub type Result<T> = std::result::Result<T, Error>;

/// Builds every file of the ledger folder at `root` into `output`, as of the day `today`.
/// `generated` is the time of the build, as text.
pub fn build(
    root: &Path,
    output: &Path,
    application: &Path,
    today: &str,
    generated: &str,
) -> Result<Built> {
    let source = Source::read(root, application)?;
    let store = Store::new(&source)?;
    let fuel = fuel_log(root, &store)?;
    let rows = split(&store.transactions, &store)?;
    let planned = expected(&store, today)?;
    let (page, patterns) = thread::scope(|scope| {
        let patterns = scope.spawn(|| Patterns::new(&store));
        let page = Page::new(&store, &rows, &planned, today, generated)?;
        let patterns = patterns.join().expect("patterns panicked");
        Ok::<_, Error>((page, patterns))
    })?;
    let mut built = publish::publish(
        output,
        [
            Some(publish::File {
                name: "dashboard",
                document: Box::new(|| json::pretty(&page)),
                wire: Box::new(|| json::compact(&wire::Wire(&page))),
            }),
            Some(publish::File {
                name: "add-patterns",
                document: Box::new(|| json::pretty(&patterns)),
                wire: Box::new(|| json::compact(&patterns)),
            }),
            fuel.as_ref().map(|log| publish::File {
                name: "fuel-log",
                document: Box::new(|| log.text.clone()),
                wire: Box::new(|| json::compact(&log.value)),
            }),
        ],
    )?;
    built.transactions = page.records.len();
    Ok(built)
}
