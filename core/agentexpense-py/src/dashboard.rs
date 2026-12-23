use std::path::PathBuf;

use pyo3::prelude::*;

use crate::value_error;

/// Build the dashboard's data files from a ledger folder: counts of its transactions and
/// pending entries, then the bytes of its gzip and Brotli files.
#[pyfunction]
pub fn build_dashboard_data(
    py: Python<'_>,
    root: PathBuf,
    output: PathBuf,
    application: PathBuf,
    today: &str,
    generated: &str,
) -> PyResult<(usize, usize, usize, usize)> {
    let built = py
        .detach(|| agentexpense_dashboard::build(&root, &output, &application, today, generated))
        .map_err(value_error)?;
    Ok((built.transactions, built.pending, built.gzip, built.brotli))
}
