//! Shared ledger logic.

mod canonical;

pub use canonical::{InvalidJson, canonical_text};

pub mod commands;
mod decoding;
pub mod documents;
pub mod ledger;
pub mod money;
pub mod projections;
pub mod save;
pub mod unicode;

pub use decoding::{Decode, Definitions, FieldError, parse_json};

pub fn validate_json_slice(bytes: &[u8]) -> Result<(), serde_json::Error> {
    serde_json::from_slice::<serde::de::IgnoredAny>(bytes).map(|_| ())
}
