use std::path::PathBuf;

use agentexpense_core::ledger::{ACCOUNTS, STATEMENTS};
use agentexpense_core::money::{self, BalanceLine, CostPer, Decimal};
use agentexpense_core::projections;
use pyo3::exceptions::{PyFileNotFoundError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use serde::Deserialize;
use serde_json::{Map, Value, json};

use crate::{encode_python, response, to_python, value_error};

pyo3::create_exception!(agentexpense_core, SnapshotChanged, PyValueError);

#[pyclass(frozen, module = "agentexpense_core")]
pub struct Snapshot {
    inner: projections::Snapshot,
    wire: Map<String, Value>,
    signature: Py<PyAny>,
}

#[pyfunction]
pub fn load_snapshot(py: Python<'_>, root: PathBuf) -> PyResult<Snapshot> {
    // LedgerModels is part of the Python cache key. Reuse the actual key
    // constructor so model identity, paths and nanosecond stats agree.
    let store = py.import("store")?;
    let application: PathBuf = store.getattr("APPLICATION_ROOT")?.extract()?;
    let signature = store.getattr("store_signature")?;
    let before = signature.call1((&root,));
    let loaded = py
        .detach(|| agentexpense_store::load_with_documents(&root, &application))
        .map_err(value_error);
    let before = match before {
        Ok(stamp) => stamp,
        // Preserve the native diagnostic when the store was already invalid.
        Err(error) => return Err(loaded.err().unwrap_or(error)),
    };
    let after = signature.call1((root,)).map_err(|error| {
        if error.is_instance_of::<PyFileNotFoundError>(py)
            || error.is_instance_of::<PyValueError>(py)
        {
            SnapshotChanged::new_err("The ledger changed while loading the snapshot")
        } else {
            error
        }
    })?;
    if !before.eq(&after)? {
        return Err(SnapshotChanged::new_err(
            "The ledger changed while loading the snapshot",
        ));
    }
    let (inner, wire) = loaded?;
    Ok(Snapshot {
        inner,
        wire,
        signature: after.unbind(),
    })
}

#[pymethods]
impl Snapshot {
    #[getter]
    fn signature(&self, py: Python<'_>) -> Py<PyAny> {
        self.signature.clone_ref(py)
    }

    fn documents<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_python(py, &self.inner.documents())
    }

    fn manifest<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_python(py, &self.inner.ledger().manifest)
    }

    fn extension_definitions<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_python(py, &self.inner.ledger().extensions)
    }

    fn entries<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_python(py, &self.inner.entries())
    }

    fn entry<'py>(&self, py: Python<'py>, id: &str) -> PyResult<Bound<'py, PyAny>> {
        to_python(py, &self.inner.entry(id))
    }

    fn entry_text(&self, id: &str) -> PyResult<Option<String>> {
        self.raw_entry(id)
            .map(|entry| {
                response::exact(entry)?;
                serde_json::to_string(entry).map_err(value_error)
            })
            .transpose()
    }

    fn review_entry_text(&self, id: &str, changes: &str, evidence: &str) -> PyResult<String> {
        let item = self.inner.entry(id);
        let mut accounts = Map::new();
        if let Some(entry) = item {
            for posting in &entry.postings.0 {
                let account = &*posting.account;
                accounts.insert(
                    account.to_owned(),
                    self.wire[ACCOUNTS]["accounts"][account].clone(),
                );
            }
        }
        let statements: Vec<_> = self.wire[STATEMENTS]
            .as_array()
            .expect("validated statements")
            .iter()
            .filter(|statement| {
                let card = item.is_some_and(|entry| {
                    entry
                        .statement
                        .as_ref()
                        .and_then(|row| row.end.as_ref())
                        .is_some_and(|end| {
                            statement["end"] == **end
                                && entry
                                    .postings
                                    .0
                                    .iter()
                                    .any(|posting| statement["account"] == *posting.account)
                        })
                });
                card || statement["members"]
                    .as_array()
                    .is_some_and(|members| members.iter().any(|member| member["entry-id"] == id))
            })
            .collect();
        for value in accounts.values().chain(statements.iter().copied()) {
            response::exact(value)?;
        }
        // Python supplies already-encoded audit and evidence overlays. Retain
        // their spelling as well as the original order of the stored entry.
        let item = self.entry_text(id)?.unwrap_or_else(|| "null".into());
        let statements = serde_json::to_string(&statements).map_err(value_error)?;
        let accounts = serde_json::to_string(&accounts).map_err(value_error)?;
        Ok(format!(
            r#"{{"entry":{item},"changes":{changes},"statements":{statements},"evidence":{evidence},"accounts":{accounts}}}"#
        ))
    }

    #[pyo3(signature = (id_json, data, next))]
    fn review_reply<'py>(
        &self,
        py: Python<'py>,
        id_json: &str,
        data: Option<&str>,
        next: Option<&str>,
    ) -> PyResult<Bound<'py, PyBytes>> {
        review_reply(py, id_json, data, next)
    }
}

impl Snapshot {
    fn raw_entry(&self, id: &str) -> Option<&Value> {
        self.inner
            .entry_location(id)
            .map(|(path, row)| &self.wire[path][row])
    }
}

#[pyfunction]
#[pyo3(signature = (id_json, data, next))]
pub(crate) fn review_reply<'py>(
    py: Python<'py>,
    id_json: &str,
    data: Option<&str>,
    next: Option<&str>,
) -> PyResult<Bound<'py, PyBytes>> {
    let page = match data {
        Some(data) => json!({"status": "available", "data": data, "next": next}),
        None => json!({"status": "invalid_cursor"}),
    };
    let text = String::from_utf8(response::tool_json(&page, false)?).map_err(value_error)?;
    response::mcp(py, id_json, &text)
}

#[derive(Deserialize)]
struct AmountInput {
    amount: String,
    commodity: String,
}

#[derive(Deserialize)]
struct CostInput {
    #[serde(flatten)]
    amount: AmountInput,
    per: String,
}

#[derive(Deserialize)]
struct PostingInput {
    #[serde(flatten)]
    amount: AmountInput,
    cost: Option<CostInput>,
}

struct BalanceInput {
    commodity: String,
    amount: Decimal,
    cost: Option<(Decimal, String, CostPer)>,
}

impl BalanceInput {
    fn read(value: &Bound<'_, PyAny>) -> PyResult<Vec<Self>> {
        let parse = |amount: &str| {
            Decimal::parse(amount)
                .ok_or_else(|| PyValueError::new_err("Expected stored decimal text"))
        };
        let inputs: Vec<PostingInput> =
            serde_json::from_str(&encode_python(value)?).map_err(value_error)?;
        inputs
            .into_iter()
            .map(|input| {
                let cost = input
                    .cost
                    .map(|cost| {
                        let per = if cost.per == "total" {
                            CostPer::Total
                        } else {
                            CostPer::Unit
                        };
                        Ok::<_, PyErr>((parse(&cost.amount.amount)?, cost.amount.commodity, per))
                    })
                    .transpose()?;
                Ok(Self {
                    commodity: input.amount.commodity,
                    amount: parse(&input.amount.amount)?,
                    cost,
                })
            })
            .collect()
    }

    fn line(&self) -> BalanceLine<'_> {
        BalanceLine {
            amount: &self.amount,
            commodity: &self.commodity,
            cost: self
                .cost
                .as_ref()
                .map(|(price, commodity, per)| (price, commodity.as_str(), *per)),
        }
    }
}

#[pyfunction]
pub fn balance<'py>(postings: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    let inputs = BalanceInput::read(postings)?;
    let totals = money::balance(inputs.iter().map(BalanceInput::line));
    let result = pyo3::types::PyDict::new(postings.py());
    for (commodity, amount) in totals {
        result.set_item(commodity, amount.to_string())?;
    }
    Ok(result.into_any())
}

#[pyfunction]
pub fn unbalanced(postings: &Bound<'_, PyAny>) -> PyResult<Option<String>> {
    let inputs = BalanceInput::read(postings)?;
    Ok(money::unbalanced(inputs.iter().map(BalanceInput::line)))
}
