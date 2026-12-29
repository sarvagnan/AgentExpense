use std::path::PathBuf;

use pyo3::prelude::*;

use crate::value_error;

/// Build the dashboard's data files and return the transaction count and compressed sizes.
#[pyfunction]
pub fn build_dashboard_data(
    py: Python<'_>,
    root: PathBuf,
    output: PathBuf,
    application: PathBuf,
    today: &str,
    generated: &str,
) -> PyResult<(usize, usize, usize)> {
    let built = py
        .detach(|| agentexpense_dashboard::build(&root, &output, &application, today, generated))
        .map_err(value_error)?;
    Ok((built.transactions, built.gzip, built.brotli))
}
