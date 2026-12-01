//! Python bindings for the shared ledger logic.

mod commands;
#[path = "format3/binding.rs"]
mod format3;
mod response;
mod save;
mod snapshot;
mod sqlite;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyDict;
use serde::Serialize;

fn encode_python(value: &Bound<'_, PyAny>) -> PyResult<String> {
    let py = value.py();
    let options = PyDict::new(py);
    options.set_item("ensure_ascii", false)?;
    options.set_item("separators", (",", ":"))?;
    options.set_item("allow_nan", false)?;
    py.import("json")?
        .getattr("dumps")?
        .call((value,), Some(&options))?
        .extract()
}

pub(crate) fn to_python<'py>(
    py: Python<'py>,
    value: &impl Serialize,
) -> PyResult<Bound<'py, PyAny>> {
    let json = serde_json::to_string(value).map_err(value_error)?;
    py.import("json")?.call_method1("loads", (json,))
}

pub(crate) fn value_error(error: impl std::fmt::Display) -> PyErr {
    PyValueError::new_err(error.to_string())
}

#[pyfunction]
#[pyo3(signature = (value, *, flat = true))]
fn canonical_text(value: &Bound<'_, PyAny>, flat: bool) -> PyResult<String> {
    ::agentexpense_core::canonical_text(&encode_python(value)?, flat).map_err(value_error)
}

#[pymodule]
fn agentexpense_core(module: &Bound<'_, PyModule>) -> PyResult<()> {
    commands::register(module)?;
    module.add_function(wrap_pyfunction!(canonical_text, module)?)?;
    module.add_function(wrap_pyfunction!(snapshot::load_snapshot, module)?)?;
    module.add_function(wrap_pyfunction!(snapshot::balance, module)?)?;
    module.add_function(wrap_pyfunction!(snapshot::unbalanced, module)?)?;
    module.add(
        "SnapshotChanged",
        module.py().get_type::<snapshot::SnapshotChanged>(),
    )?;
    module.add_function(wrap_pyfunction!(sqlite::sqlite_read, module)?)?;
    module.add_function(wrap_pyfunction!(sqlite::sqlite_refresh, module)?)?;
    module.add_function(wrap_pyfunction!(snapshot::review_reply, module)?)?;
    module.add_function(wrap_pyfunction!(save::save_documents, module)?)?;
    module.add_class::<save::SaveDocuments>()?;
    module.add_class::<save::SaveHistory>()?;
    module.add_class::<snapshot::Snapshot>()?;
    module.add_class::<sqlite::SqliteRead>()?;
    include!("format3/register.rs")?;
    module.add_class::<sqlite::RuleInput>()
}
