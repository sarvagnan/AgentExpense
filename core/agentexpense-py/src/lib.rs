//! Python bindings for the shared ledger logic.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyDict;

#[pyfunction]
#[pyo3(signature = (value, *, flat = true))]
fn canonical_text(value: &Bound<'_, PyAny>, flat: bool) -> PyResult<String> {
    let py = value.py();
    let options = PyDict::new(py);
    options.set_item("ensure_ascii", false)?;
    options.set_item("separators", (",", ":"))?;
    options.set_item("allow_nan", false)?;
    let encoded: String = py
        .import("json")?
        .getattr("dumps")?
        .call((value,), Some(&options))?
        .extract()?;
    ::agentexpense_core::canonical_text(&encoded, flat)
        .map_err(|error| PyValueError::new_err(error.to_string()))
}

#[pymodule]
fn agentexpense_core(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(canonical_text, module)?)
}
