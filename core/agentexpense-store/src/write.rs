//! The persistence boundary for pure write plans.

use agentexpense_core::commands::{Plan, Versions};

#[derive(Debug)]
pub enum ApplyError<E> {
    Stale,
    Backend(E),
}

pub trait WriteStore {
    type Error;
    type Receipt;

    /// Read the named dependencies while holding the same writer boundary as apply.
    fn versions(&self, expected: &Versions) -> Result<Versions, Self::Error>;

    /// Recheck dependencies and atomically persist the documents, evidence intents,
    /// audit rows and receipt, or abort through the backend's recovery protocol.
    fn apply(self, plan: Plan) -> Result<Self::Receipt, ApplyError<Self::Error>>;
}

/// Format 2 owns no Rust filesystem transaction. The caller holds the ledger
/// lock while the adapter checks versions and invokes the checked Python writer.
pub struct Format2<V, P> {
    pub read_versions: V,
    pub persist: P,
}

impl<V, P, E, R> WriteStore for Format2<V, P>
where
    V: Fn(&Versions) -> Result<Versions, E>,
    P: FnOnce(Plan) -> Result<R, E>,
{
    type Error = E;
    type Receipt = R;

    fn versions(&self, expected: &Versions) -> Result<Versions, E> {
        (self.read_versions)(expected)
    }

    fn apply(self, plan: Plan) -> Result<R, ApplyError<E>> {
        if self.versions(&plan.versions).map_err(ApplyError::Backend)? != plan.versions {
            return Err(ApplyError::Stale);
        }
        (self.persist)(plan).map_err(ApplyError::Backend)
    }
}

/// Format 3 adapter stub for the SQLite track. Implement WriteStore over its
/// writer transaction once evidence intents and durable receipts are available.
pub struct Format3;
