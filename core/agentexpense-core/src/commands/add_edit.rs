//! Reserved for the typed commands and planners in this write family.

use serde::Deserialize;

use super::{Context, Plan, Refusal, Snapshot};

#[derive(Debug, Deserialize)]
pub enum Command {}

#[derive(Debug, Deserialize)]
pub struct State {}

pub(super) fn plan(command: Command, _: Snapshot, _: Context) -> Result<Plan, Refusal> {
    match command {}
}
