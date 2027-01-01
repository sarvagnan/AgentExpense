//! `dashboard.json` for the browser: only what `unpackDashboard` cannot work out again.

use indexmap::IndexSet;

use crate::json::{Json, Writer};
use crate::page::Page;
use crate::records::{Record, evidence_kind};
use crate::transactions::Posting;

const VERSION: usize = 2;

pub struct Wire<'p, 'a>(pub &'p Page<'a>);

impl Json for Wire<'_, '_> {
    fn write(&self, writer: &mut Writer) {
        let page = self.0;
        let source = page.store.source;
        let currency = source.default_currency();
        let mut accounts = IndexSet::new();
        for posting in page
            .records
            .iter()
            .flat_map(|record| &record.transaction.postings)
        {
            accounts.insert(&*posting.account);
        }
        writer.object(|writer| {
            writer.field("v", VERSION);
            writer.key("meta");
            page.write_meta(writer, false);
            page.write_forecasts(writer);
            page.write_facts(writer);
            writer.field("a", accounts.iter().copied().collect::<Vec<_>>());
            writer.key("transactions");
            writer.array(|writer| {
                for record in &page.records {
                    writer.element();
                    writer.array(|writer| {
                        let transaction = record.transaction;
                        writer.item(&transaction.id);
                        writer.item(&transaction.date);
                        writer.item(&transaction.description);
                        writer.element();
                        write_postings(writer, &transaction.postings, currency, &accounts);
                        write_extras(writer, page, record);
                    });
                }
            });
        });
    }
}

fn write_postings(
    writer: &mut Writer,
    postings: &[Posting<'_>],
    currency: &str,
    accounts: &IndexSet<&str>,
) {
    let place = |posting: &Posting<'_>| {
        accounts
            .get_index_of(&*posting.account)
            .expect("every account is listed")
    };
    let plain = |posting: &Posting<'_>| {
        posting.currency == currency && !posting.points && posting.cost.is_none()
    };
    writer.array(|writer| {
        if let [from, to] = postings
            && plain(from)
            && plain(to)
            && to.amount == -from.amount
        {
            writer.item(place(from));
            writer.item(place(to));
            writer.item(from.amount);
            return;
        }
        for posting in postings {
            writer.element();
            writer.array(|writer| {
                writer.item(place(posting));
                writer.item(posting.amount);
                let extras = posting.points || posting.cost.is_some();
                if extras || posting.currency != currency {
                    writer.item(posting.currency);
                }
                if extras {
                    writer.element();
                    writer.object(|writer| posting.write_extras(writer));
                }
            });
        }
    });
}

/// The members that differ from what the browser assumes, if any do.
fn write_extras(writer: &mut Writer, page: &Page<'_>, record: &Record<'_>) {
    let transaction = record.transaction;
    let sources = transaction.sources;
    let kind = record.source_kind();
    let kind = (kind != evidence_kind(sources.first().map(|source| &**source))).then_some(kind);
    let (group, label) = record.group().unwrap_or_default();
    let provenance = page.provenance_of(record);
    let filled = transaction
        .extensions
        .as_object()
        .is_some_and(|groups| groups.values().any(|group| !group.is_null()));
    let texts = [
        ("r", transaction.reference()),
        ("c", transaction.classification().into_owned()),
        ("o", record.original_amount()),
        ("rg", group.to_owned()),
        ("rl", label.to_owned()),
    ];
    let lists = [("n", transaction.notes()), ("rf", transaction.references())];
    if transaction.store_id.is_none()
        && !transaction.pending()
        && sources.is_empty()
        && kind.is_none()
        && texts.iter().all(|(_, text)| text.is_empty())
        && lists.iter().all(|(_, list)| list.is_empty())
        && provenance.is_none()
        && !filled
    {
        return;
    }
    writer.element();
    writer.object(|writer| {
        if let Some(id) = transaction.store_id {
            writer.field("si", id);
        }
        if transaction.pending() {
            writer.field("p", 1_usize);
        }
        match sources {
            [] => {}
            [source] => writer.field("s", source),
            sources => writer.field("s", sources),
        }
        if let Some(kind) = kind {
            writer.field("k", kind);
        }
        for (key, text) in texts.iter().filter(|(_, text)| !text.is_empty()) {
            writer.field(key, text);
        }
        for (key, list) in lists.iter().filter(|(_, list)| !list.is_empty()) {
            writer.field(key, list);
        }
        if let Some(provenance) = provenance {
            writer.field("pr", provenance);
        }
        if filled {
            writer.field("e", &transaction.extensions);
        }
    });
}
