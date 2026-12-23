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

pub use crate::sqlite::format3::Format3;
