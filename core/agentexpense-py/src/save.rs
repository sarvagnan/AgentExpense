use std::path::PathBuf;

use agentexpense_core::documents::Posting;
use agentexpense_core::save::{Documents, HistoryIndex, MembershipError};
use agentexpense_core::{Decode, parse_json};
use pyo3::prelude::*;
use serde_json::{Value, json};

use crate::{encode_python, to_python, value_error};

#[pyclass(frozen, module = "agentexpense_core")]
pub struct SaveDocuments(Documents);

#[pyclass(frozen, module = "agentexpense_core")]
pub struct SaveHistory(HistoryIndex);

#[pyfunction]
#[pyo3(signature = (root, application, documents, start_date, previous=None))]
pub fn save_documents(
    root: PathBuf,
    application: PathBuf,
    documents: &Bound<'_, PyAny>,
    start_date: Option<String>,
    previous: Option<&SaveDocuments>,
) -> PyResult<SaveDocuments> {
    let encoded = encode_python(documents)?;
    documents.py().allow_threads(|| {
        let Value::Object(raw) = parse_json(&encoded, false).map_err(value_error)? else {
            return Err(value_error("Expected candidate documents"));
        };
        agentexpense_store::save_documents(
            &root,
            &application,
            raw,
            start_date,
            previous.map(|d| &d.0),
        )
        .map(SaveDocuments)
        .map_err(value_error)
    })
}

fn repr(py: Python<'_>, text: &str) -> String {
    // CPython owns the display spelling of quoted text in refusal messages.
    pyo3::types::PyString::new(py, text)
        .repr()
        .expect("str repr")
        .to_string_lossy()
        .into_owned()
}

#[pymethods]
impl SaveDocuments {
    fn evidence(
        &self,
        py: Python<'_>,
        root: PathBuf,
        path: &str,
    ) -> PyResult<(Vec<String>, Option<String>)> {
        let document = self
            .0
            .document(path)
            .ok_or_else(|| value_error("Missing candidate evidence document"))?;
        let result = py.allow_threads(|| agentexpense_store::check_evidence(&root, path, document));
        match result {
            Ok(paths) => Ok((paths, None)),
            Err(error) => Ok((vec![], Some(error.message(|text| repr(py, text))))),
        }
    }

    #[pyo3(signature = (baseline))]
    fn membership<'py>(
        &self,
        py: Python<'py>,
        baseline: Option<&Self>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let result = py.allow_threads(|| self.0.check_membership(baseline.map(|b| &b.0)));
        match result {
            Ok(value) => to_python(py, &json!({"result": value})),
            Err(MembershipError::Invalid(error)) => to_python(py, &json!({"error": error})),
            Err(MembershipError::RowDate(error)) => to_python(py, &json!({"date_error": error})),
            Err(MembershipError::Unsupported(error)) => Err(value_error(error)),
        }
    }

    fn price_coverage(
        &self,
        py: Python<'_>,
        lines: &str,
        configured: bool,
    ) -> PyResult<Option<String>> {
        let mut split: Option<Bound<'_, PyAny>> = None;
        let result = self.0.check_price_coverage(
            lines,
            configured,
            |line| {
                if !line.bytes().any(|b| matches!(b, b'\'' | b'"' | b'\\')) {
                    return Ok(line
                        .split([' ', '\t', '\r', '\n'])
                        .filter(|part| !part.is_empty())
                        .map(str::to_owned)
                        .collect());
                }
                let shlex = match &split {
                    Some(func) => func,
                    None => split.insert(py.import("shlex")?.getattr("split")?),
                };
                shlex.call1((line,))?.extract::<Vec<String>>()
            },
            |text| repr(py, text),
        )?;
        Ok(result.err())
    }

    #[pyo3(signature = (baseline, account_order, prices, forecast))]
    fn strict<'py>(
        &self,
        py: Python<'py>,
        baseline: Option<(PyRef<'_, Self>, PyRef<'_, SaveHistory>)>,
        account_order: Vec<String>,
        prices: Option<&str>,
        forecast: &Bound<'_, PyAny>,
    ) -> PyResult<(Option<SaveHistory>, Bound<'py, PyAny>)> {
        let templates = |index| -> PyResult<Vec<(String, Vec<Posting>)>> {
            let result = forecast.call1((index,))?;
            let mut templates = Vec::new();
            for template in result.try_iter()? {
                let (period, postings) = template?.extract::<(String, Bound<'_, PyAny>)>()?;
                let payload = encode_python(&postings)?;
                let postings =
                    Vec::<Posting>::decode(parse_json(&payload, false).map_err(value_error)?)
                        .map_err(value_error)?;
                templates.push((period, postings));
            }
            Ok(templates)
        };
        let result = self.0.check_strict(
            baseline.as_ref().map(|(b, h)| (&b.0, &h.0)),
            &account_order,
            prices,
            templates,
            |text| repr(py, text),
        )?;
        match result {
            Ok(history) => Ok((Some(SaveHistory(history)), py.None().into_bound(py))),
            Err(error) => Ok((None, to_python(py, &error)?)),
        }
    }
}
