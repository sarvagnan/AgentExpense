use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::Mutex;

use agentexpense_store::sqlite::{self, Read};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyDict};

use crate::{response, snapshot, value_error};

#[pyclass(frozen, module = "agentexpense_core")]
pub struct SqliteRead(Mutex<Option<Read>>);

#[pyclass(frozen, module = "agentexpense_core")]
pub struct RuleInput(sqlite::RulePreview);

#[pymethods]
impl RuleInput {
    fn body<'py>(
        &self,
        py: Python<'py>,
        id: &str,
        new_id: &str,
        today: &str,
    ) -> PyResult<Bound<'py, PyBytes>> {
        let input = &self.0;
        snapshot::rule_json(
            py,
            &input.entry,
            &input.positions,
            input.anchor,
            &input.due,
            id,
            new_id,
            today,
        )
    }
}

#[pyfunction]
#[pyo3(signature = (root, *, sealed = false, projections_only = false))]
pub fn sqlite_read(
    py: Python<'_>,
    root: PathBuf,
    sealed: bool,
    projections_only: bool,
) -> PyResult<Option<SqliteRead>> {
    let application: PathBuf = py.import("store")?.getattr("APPLICATION_ROOT")?.extract()?;
    py.allow_threads(|| Read::current(&root, &application, sealed, projections_only))
        .map_err(value_error)
        .map(|view| view.map(|v| SqliteRead(Mutex::new(Some(v)))))
}

#[pyfunction]
#[pyo3(signature = (root, *, inventory = true))]
pub fn sqlite_refresh(py: Python<'_>, root: PathBuf, inventory: bool) -> PyResult<()> {
    let application: PathBuf = py.import("store")?.getattr("APPLICATION_ROOT")?.extract()?;
    py.allow_threads(|| sqlite::refresh(&root, &application, inventory))
        .map_err(value_error)
}

impl SqliteRead {
    fn with_read<T>(&self, read: impl FnOnce(&Read) -> PyResult<T>) -> PyResult<T> {
        let guard = self.0.lock().map_err(value_error)?;
        read(
            guard
                .as_ref()
                .ok_or_else(|| value_error("SQLite read already closed"))?,
        )
    }
}

#[pymethods]
impl SqliteRead {
    fn close(&self) -> PyResult<()> {
        self.0.lock().map_err(value_error)?.take();
        Ok(())
    }

    fn version(&self, domains: Vec<String>) -> PyResult<(String, Vec<i64>)> {
        self.with_read(|v| v.version(&domains).map_err(value_error))
    }

    fn check(&self, py: Python<'_>) -> PyResult<()> {
        py.allow_threads(|| self.with_read(|v| v.check().map_err(value_error)))
    }

    fn counts(&self) -> PyResult<BTreeMap<&'static str, i64>> {
        self.with_read(|v| v.counts().map_err(value_error))
    }

    fn export<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let output = py.allow_threads(|| self.with_read(|v| v.export().map_err(value_error)))?;
        let result = PyDict::new(py);
        for (path, value) in output {
            result.set_item(path, PyBytes::new(py, &value))?;
        }
        Ok(result)
    }

    fn contains_id(&self, id: &str) -> PyResult<bool> {
        self.with_read(|v| v.contains_id(id).map_err(value_error))
    }

    fn account_details_json<'py>(
        &self,
        py: Python<'py>,
        account: &str,
    ) -> PyResult<Option<Bound<'py, PyBytes>>> {
        let details = self.with_read(|v| v.account_details(account).map_err(value_error))?;
        details
            .map(|d| snapshot::account_json(py, account, &d.metadata, d.reason, d.balance))
            .transpose()
    }

    fn rule_input(&self, id: &str) -> PyResult<Option<RuleInput>> {
        self.with_read(|v| {
            v.rule_preview(id)
                .map(|input| input.map(RuleInput))
                .map_err(value_error)
        })
    }

    fn review_data(&self, id: &str) -> PyResult<(Option<String>, String, String)> {
        let row = self.with_read(|v| v.review_entry(id).map_err(value_error))?;
        for value in row
            .entry
            .iter()
            .chain(row.accounts.values())
            .chain(row.statements.iter())
        {
            response::exact(value)?;
        }
        let entry = row
            .entry
            .as_ref()
            .map(serde_json::to_string)
            .transpose()
            .map_err(value_error)?;
        let statements = serde_json::to_string(&row.statements).map_err(value_error)?;
        let accounts = serde_json::to_string(&row.accounts).map_err(value_error)?;
        Ok((entry, statements, accounts))
    }
}
