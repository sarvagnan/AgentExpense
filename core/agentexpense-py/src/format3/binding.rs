use std::path::{Path, PathBuf};

use agentexpense_core::Decode;
use agentexpense_core::commands::{self, Plan, plan};
use agentexpense_core::documents::Posting;
use agentexpense_store::sqlite::format3::{
    Compatibility, EvidenceBusy as Busy, Format3, Result, Selection, committed_read, create,
    identity, setup_status, sha256_bytes, sha256_file,
};
use agentexpense_store::write::{ApplyError, WriteStore};
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use serde_json::Value;
use serde_json::value::RawValue;

use crate::{encode_python, to_python, value_error};

pyo3::create_exception!(
    agentexpense_core,
    EvidenceBusy,
    pyo3::exceptions::PyValueError
);

struct Host {
    application: PathBuf,
    callbacks: Py<PyAny>,
    custom_file_sha256: bool,
}

fn has_custom_file_sha256(callbacks: &Bound<'_, PyAny>) -> bool {
    let Ok(Some(attr)) = callbacks.getattr_opt("file_sha256") else {
        return false;
    };
    let is_default = (|| -> PyResult<bool> {
        let module: String = attr.getattr("__module__")?.extract()?;
        let qualname: String = attr.getattr("__qualname__")?.extract()?;
        if module != "format3_store" || qualname != "Compatibility.file_sha256" {
            return Ok(false);
        }
        Ok(attr.getattr_opt("__wrapped__")?.is_none() && attr.getattr_opt("__code__")?.is_some())
    })();
    !is_default.unwrap_or(false)
}

#[pyfunction]
pub(crate) fn format3_identity(database: PathBuf) -> PyResult<(String, String, i64)> {
    identity(&database).map_err(value_error)
}

#[pyfunction]
pub(crate) fn format3_setup_status(
    py: Python<'_>,
    database: PathBuf,
    uuid: &str,
    incarnation: &str,
) -> PyResult<(bool, Vec<String>)> {
    py.detach(|| setup_status(&database, uuid, incarnation))
        .map_err(value_error)
}

/// Create the database of a new, empty ledger. The caller validates it through `SqliteCandidate`.
#[pyfunction]
pub(crate) fn format3_create(
    database: PathBuf,
    documents: &Bound<'_, PyAny>,
    incarnation: &str,
    time: &str,
    message: &str,
) -> PyResult<()> {
    let documents = serde_json::from_str(&encode_python(documents)?).map_err(value_error)?;
    create(&database, &documents, incarnation, time, message).map_err(value_error)
}

#[pyfunction]
#[pyo3(signature = (database, paths, audit, entry_origins, cutover=false))]
pub(crate) fn format3_committed_read(
    py: Python<'_>,
    database: PathBuf,
    paths: Option<Vec<String>>,
    audit: bool,
    entry_origins: bool,
    cutover: bool,
) -> PyResult<Bound<'_, PyAny>> {
    let inputs = py
        .detach(|| {
            committed_read(
                &database,
                Selection::Documents(paths.as_deref()),
                audit,
                entry_origins,
                cutover,
            )
        })
        .map_err(value_error)?;
    to_python(py, &inputs)
}

#[pyfunction]
pub(crate) fn format3_committed_entry<'py>(
    py: Python<'py>,
    database: PathBuf,
    entry_id: &str,
) -> PyResult<Bound<'py, PyAny>> {
    let (_, documents, ..) = py
        .detach(|| committed_read(&database, Selection::Entry(entry_id), false, false, false))
        .map_err(value_error)?;
    let rows: Vec<&RawValue> = match documents.values().next() {
        Some(rows) => serde_json::from_str(rows.get()).map_err(value_error)?,
        None => Vec::new(),
    };
    to_python(py, &rows.first())
}

impl Compatibility for Host {
    fn application(&self) -> &Path {
        &self.application
    }

    fn forecast(&self, rule: &Value) -> Result<Vec<(String, Vec<Posting>)>> {
        Python::attach(|py| {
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
        Python::attach(|py| {
            Ok(self
                .callbacks
                .bind(py)
                .call_method1("audit_line", (to_python(py, row)?,))?
                .extract()?)
        })
    }

    fn sha256(&self, data: &[u8]) -> Result<String> {
        Ok(sha256_bytes(data))
    }

    fn file_sha256(&self, path: &Path) -> Result<String> {
        if !self.custom_file_sha256 {
            return sha256_file(path);
        }
        Python::attach(|py| {
            Ok(self
                .callbacks
                .bind(py)
                .call_method1("file_sha256", (path,))?
                .extract()?)
        })
    }

    fn render(&self, projection: &Path) -> Result<Vec<u8>> {
        Python::attach(|py| {
            Ok(self
                .callbacks
                .bind(py)
                .call_method1("render", (projection,))?
                .extract()?)
        })
    }

    fn fault(&self, point: &str) -> Result<()> {
        Python::attach(|py| {
            if let Some(test) = self.callbacks.bind(py).getattr_opt("fault")? {
                test.call1((point,))?;
            }
            Ok(())
        })
    }

    fn write_progress(&self, stage: &str) {
        Python::attach(|py| {
            let callbacks = self.callbacks.bind(py);
            let _ = callbacks.call_method1("write_progress", (stage,));
        });
    }
}

fn store_error(error: agentexpense_store::sqlite::format3::Error) -> PyErr {
    if error.downcast_ref::<Busy>().is_some() {
        EvidenceBusy::new_err(error.to_string())
    } else {
        value_error(error)
    }
}

fn apply_error(error: ApplyError<agentexpense_store::sqlite::format3::Error>) -> PyErr {
    match error {
        ApplyError::Stale => crate::commands::WriteConflict::new_err(
            "The ledger changed before the write could be applied.",
        ),
        ApplyError::Backend(error) => store_error(error),
    }
}

struct PostingList;
impl PostingList {
    fn decode(rows: &Bound<'_, PyAny>) -> PyResult<Vec<Posting>> {
        let body: Value = serde_json::from_str(&encode_python(rows)?).map_err(value_error)?;
        Vec::<Posting>::decode(&body).map_err(value_error)
    }
}

#[pyclass(unsendable, module = "agentexpense_core")]
pub(crate) struct SqliteCandidate(Format3<Host>);

impl SqliteCandidate {
    /// Apply with the GIL released: an export holding the evidence guard needs
    /// the GIL for its digest callbacks while this write waits for the guard.
    pub(crate) fn write<'py>(
        &mut self,
        py: Python<'py>,
        plan: Plan,
    ) -> PyResult<Bound<'py, PyAny>> {
        let store = &mut self.0;
        let result = py.detach(|| store.apply(plan)).map_err(apply_error)?;
        to_python(py, &result)
    }

    /// A format 3 save: `(receipt result with commit_id, made by this call)`; commit_id is its own change.
    pub(crate) fn write_receipt<'py>(
        &mut self,
        py: Python<'py>,
        plan: Plan,
        data_version: Option<i64>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let store = &mut self.0;
        let (mut result, revision, fresh) = py
            .detach(move || store.write(plan, data_version))
            .map_err(apply_error)?;
        if let Some(fields) = result.as_object_mut() {
            fields.insert("commit_id".into(), Value::String(revision));
        }
        Ok((to_python(py, &result)?, fresh)
            .into_pyobject(py)?
            .into_any())
    }
}

#[pymethods]
impl SqliteCandidate {
    #[new]
    fn open(
        py: Python<'_>,
        database: PathBuf,
        root: PathBuf,
        application: PathBuf,
        callbacks: Py<PyAny>,
    ) -> PyResult<Self> {
        let custom_file_sha256 = has_custom_file_sha256(callbacks.bind(py));
        Format3::open(
            &database,
            &root,
            Host {
                application,
                callbacks,
                custom_file_sha256,
            },
        )
        .map(Self)
        .map_err(value_error)
    }

    #[pyo3(signature = (paths=None, *, include_data_version=false))]
    fn snapshot<'py>(
        &self,
        py: Python<'py>,
        paths: Option<Vec<String>>,
        include_data_version: bool,
    ) -> PyResult<Bound<'py, PyAny>> {
        let (versions, documents, data_version) = self
            .0
            .snapshot(Selection::Documents(paths.as_deref()))
            .map_err(value_error)?;
        if include_data_version {
            to_python(py, &(versions, documents, data_version))
        } else {
            to_python(py, &(versions, documents))
        }
    }

    fn correction_snapshot<'py>(
        &self,
        py: Python<'py>,
        entry_id: &str,
    ) -> PyResult<Bound<'py, PyAny>> {
        let inputs = self
            .0
            .snapshot(Selection::CorrectionForm(entry_id))
            .map_err(value_error)?;
        to_python(py, &inputs)
    }

    fn extension_definitions(&self) -> PyResult<std::collections::BTreeMap<String, String>> {
        self.0.extension_definitions().map_err(value_error)
    }

    #[pyo3(signature = (command, snapshot, context, *, before_apply=None))]
    fn apply<'py>(
        &mut self,
        command: &Bound<'py, PyAny>,
        snapshot: &Bound<'py, PyAny>,
        context: &Bound<'py, PyAny>,
        before_apply: Option<&Bound<'py, PyAny>>,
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
        if let Some(check) = before_apply {
            check.call0()?;
        }
        self.write(py, plan)
    }

    /// Fixtures only (`scripts/fixtures/sqlite_ledger.py`): apply an already
    /// planned write through the same checked writer as `apply`. The server and
    /// its routes never call this; a raw plan carries its own request fingerprint.
    fn replay_plan<'py>(&mut self, py: Python<'py>, plan: &str) -> PyResult<Bound<'py, PyAny>> {
        let plan: Plan = serde_json::from_str(plan).map_err(value_error)?;
        if plan
            .receipt
            .request_hash
            .as_deref()
            .is_none_or(str::is_empty)
        {
            return Err(value_error("A raw plan needs its own request fingerprint"));
        }
        self.write(py, plan)
    }

    fn recover_evidence(&mut self, py: Python<'_>) -> PyResult<()> {
        let store = &mut self.0;
        py.detach(move || store.recover_evidence())
            .map_err(store_error)
    }

    fn validate(&mut self, py: Python<'_>) -> PyResult<()> {
        let store = &mut self.0;
        py.detach(move || store.validate()).map_err(store_error)
    }

    /// Kind, request hash, audit body, result, change number and that change's incarnation.
    fn receipts<'py>(&self, py: Python<'py>, operation: &str) -> PyResult<Bound<'py, PyAny>> {
        to_python(py, &self.0.receipts(operation).map_err(value_error)?)
    }

    #[pyo3(signature = (output, *, include_evidence = true))]
    fn publish(
        &mut self,
        py: Python<'_>,
        output: PathBuf,
        include_evidence: bool,
    ) -> PyResult<PathBuf> {
        let store = &mut self.0;
        py.detach(move || store.publish_projection(&output, include_evidence))
            .map_err(store_error)
    }

    fn dashboard_inputs(&mut self, py: Python<'_>, output: PathBuf) -> PyResult<String> {
        let store = &mut self.0;
        py.detach(move || store.dashboard_inputs(&output))
            .map_err(store_error)
    }

    fn backup(&mut self, py: Python<'_>, output: PathBuf) -> PyResult<PathBuf> {
        let store = &mut self.0;
        py.detach(move || store.backup(&output))
            .map_err(store_error)
    }

    fn drain_writer(&mut self, py: Python<'_>) -> PyResult<()> {
        let store = &mut self.0;
        py.detach(move || store.drain_writer()).map_err(value_error)
    }

    fn review_revision<'py>(&self, py: Python<'py>, audit_id: &str) -> PyResult<Bound<'py, PyAny>> {
        to_python(py, &self.0.review_revision(audit_id).map_err(value_error)?)
    }

    fn review_diff(&self, audit_id: &str, position: i64) -> PyResult<Option<String>> {
        self.0.review_diff(audit_id, position).map_err(value_error)
    }

    fn review_source<'py>(
        &self,
        py: Python<'py>,
        revision: &str,
        path: &str,
    ) -> PyResult<Option<Bound<'py, PyBytes>>> {
        Ok(self
            .0
            .review_source(revision, path)
            .map_err(value_error)?
            .map(|bytes| PyBytes::new(py, &bytes)))
    }

    fn legacy_revisions(&self) -> PyResult<Vec<String>> {
        self.0.legacy_revisions().map_err(value_error)
    }

    /// Legacy commits still waiting for attribution: (commit, change ID, message).
    fn unattributed(&self) -> PyResult<Vec<(String, Option<String>, String)>> {
        self.0.unattributed().map_err(value_error)
    }

    /// One numbered change and its items, or None.
    fn change<'py>(&self, py: Python<'py>, number: i64) -> PyResult<Bound<'py, PyAny>> {
        to_python(py, &self.0.change(number).map_err(value_error)?)
    }
}
