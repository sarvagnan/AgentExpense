//! One binding for all write families. Each family can add input projections here.

mod add_edit;
mod retention;
mod review;
mod rules;
mod setup;
mod statements;

use ::agentexpense_core::commands::{self, Plan, Versions};
use agentexpense_store::write::{ApplyError, Format2, WriteStore};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use crate::{encode_python, to_python, value_error};

pyo3::create_exception!(agentexpense_core, WriteConflict, PyValueError);

#[pyclass]
pub(crate) struct WritePlan(Option<Plan>);

#[pymethods]
impl WritePlan {
    fn apply_format2<'py>(
        &mut self,
        read_versions: &Bound<'py, PyAny>,
        persist: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let plan = self
            .0
            .take()
            .ok_or_else(|| value_error("Write plan already consumed"))?;
        let adapter = Format2 {
            read_versions: |expected: &Versions| {
                read_versions
                    .call1((to_python(read_versions.py(), expected)?,))?
                    .extract()
            },
            persist: |plan| persist.call1((to_python(persist.py(), &plan)?,)),
        };
        adapter.apply(plan).map_err(|error| match error {
            ApplyError::Stale => {
                WriteConflict::new_err("The ledger changed before the write could be applied.")
            }
            ApplyError::Backend(error) => error,
        })
    }
}

#[pyfunction]
fn plan_write<'py>(
    py: Python<'py>,
    command: &Bound<'py, PyAny>,
    snapshot: &Bound<'py, PyAny>,
    context: &Bound<'py, PyAny>,
) -> PyResult<(Option<WritePlan>, Option<Bound<'py, PyAny>>)> {
    fn decode<T: serde::de::DeserializeOwned>(input: &Bound<'_, PyAny>) -> PyResult<T> {
        serde_json::from_str(&encode_python(input)?).map_err(value_error)
    }

    match commands::plan(decode(command)?, decode(snapshot)?, decode(context)?) {
        Ok(plan) => Ok((Some(WritePlan(Some(plan))), None)),
        Err(refusal) => Ok((None, Some(to_python(py, &refusal)?))),
    }
}

pub(crate) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<WritePlan>()?;
    module.add("WriteConflict", module.py().get_type::<WriteConflict>())?;
    rules::register(module)?;
    module.add_function(wrap_pyfunction!(plan_write, module)?)
}
