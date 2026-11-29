use std::path::{Path, PathBuf};

use agentexpense_core::Decode;
use agentexpense_core::commands::{self, plan};
use agentexpense_core::documents::Posting;
use agentexpense_store::sqlite::format3::{Compatibility, Format3, Result};
use agentexpense_store::write::{ApplyError, WriteStore};
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use serde_json::Value;

use crate::{encode_python, to_python, value_error};

struct Host {
    application: PathBuf,
    callbacks: Py<PyAny>,
}

impl Compatibility for Host {
    fn application(&self) -> &Path {
        &self.application
    }

    fn forecast(&self, rule: &Value) -> Result<Vec<(String, Vec<Posting>)>> {
        Python::with_gil(|py| {
            let raw = self
                .callbacks
                .bind(py)
                .call_method1("forecast", (to_python(py, rule)?,))?;
            let templates = raw.extract::<Vec<(String, Bound<'_, PyAny>)>>()?;
            templates
                .into_iter()
                .map(|(period, rows)| Ok((period, PostingList::decode(&rows)?)))
                .collect()
        })
    }

    fn audit_line(&self, row: &Value) -> Result<Vec<u8>> {
        Python::with_gil(|py| {
            Ok(self
                .callbacks
                .bind(py)
                .call_method1("audit_line", (to_python(py, row)?,))?
                .extract()?)
        })
    }

    fn sha256(&self, data: &[u8]) -> Result<String> {
        Python::with_gil(|py| {
            Ok(py
                .import("hashlib")?
                .call_method1("sha256", (PyBytes::new(py, data),))?
                .call_method0("hexdigest")?
                .extract()?)
        })
    }

    fn file_sha256(&self, path: &Path) -> Result<String> {
        Python::with_gil(|py| {
            Ok(self
                .callbacks
                .bind(py)
                .call_method1("file_sha256", (path,))?
                .extract()?)
        })
    }

    fn render(&self, projection: &Path) -> Result<Vec<u8>> {
        Python::with_gil(|py| {
            Ok(self
                .callbacks
                .bind(py)
                .call_method1("render", (projection,))?
                .extract()?)
        })
    }

    fn fault(&self, point: &str) -> Result<()> {
        Python::with_gil(|py| {
            if let Some(test) = self.callbacks.bind(py).getattr_opt("fault")? {
                test.call1((point,))?;
            }
            Ok(())
        })
    }
}

struct PostingList;
impl PostingList {
    fn decode(rows: &Bound<'_, PyAny>) -> PyResult<Vec<Posting>> {
        let body = serde_json::from_str(&encode_python(rows)?).map_err(value_error)?;
        Vec::<Posting>::decode(body).map_err(value_error)
    }
}

#[pyclass(unsendable, module = "agentexpense_core")]
pub(crate) struct SqliteCandidate(Format3<Host>);

#[pymethods]
impl SqliteCandidate {
    #[new]
    fn open(
        database: PathBuf,
        root: PathBuf,
        application: PathBuf,
        callbacks: Py<PyAny>,
    ) -> PyResult<Self> {
        Format3::open(
            &database,
            &root,
            Host {
                application,
                callbacks,
            },
        )
        .map(Self)
        .map_err(value_error)
    }

    fn snapshot<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_python(py, &self.0.snapshot().map_err(value_error)?)
    }

    fn apply<'py>(
        &mut self,
        command: &Bound<'py, PyAny>,
        snapshot: &Bound<'py, PyAny>,
        context: &Bound<'py, PyAny>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let py = command.py();
        let payload = encode_python(command)?;
        let mut identity: Value = serde_json::from_str(&payload).map_err(value_error)?;
        identity.sort_all_objects();
        let request = serde_json::to_vec(&identity).map_err(value_error)?;
        let hash = self.0.request_fingerprint(&request).map_err(value_error)?;
        self.0.set_request_hash(hash);
        let command: commands::Command = serde_json::from_str(&payload).map_err(value_error)?;
        let snapshot = serde_json::from_str(&encode_python(snapshot)?).map_err(value_error)?;
        let context = serde_json::from_str(&encode_python(context)?).map_err(value_error)?;
        let plan = plan(command, snapshot, context).map_err(|error| value_error(error.message))?;
        let result = self.0.apply(plan).map_err(|error| match error {
            ApplyError::Stale => crate::commands::WriteConflict::new_err(
                "The ledger changed before the write could be applied.",
            ),
            ApplyError::Backend(error) => value_error(error),
        })?;
        to_python(py, &result)
    }

    fn recover_evidence(&self) -> PyResult<()> {
        self.0.recover_evidence().map_err(value_error)
    }

    fn publish(&self, output: PathBuf) -> PyResult<PathBuf> {
        self.0.publish(&output).map_err(value_error)
    }
}
