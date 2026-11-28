use std::path::PathBuf;

use agentexpense_core::money::{self, BalanceLine, CostPer, Decimal};
use agentexpense_core::projections;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyTuple;
use serde::Deserialize;

use crate::{encode_python, to_python, value_error};

#[pyclass(frozen, module = "agentexpense_core")]
pub struct Snapshot {
    inner: projections::Snapshot,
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
    let inner = py
        .allow_threads(|| agentexpense_store::load(&root, &application))
        .map_err(value_error)?;
    let before = before?;
    let after = signature.call1((root,))?;
    if !before.eq(&after)? {
        return Err(PyValueError::new_err(
            "The ledger changed while loading the snapshot",
        ));
    }
    Ok(Snapshot {
        inner,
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

    fn account_metadata<'py>(&self, py: Python<'py>, account: &str) -> PyResult<Bound<'py, PyAny>> {
        to_python(py, &self.inner.account_metadata(account))
    }

    #[pyo3(signature = (contains="", limit=150, *, cutoff="9999-12-31", exclude=None))]
    fn list_accounts<'py>(
        &self,
        py: Python<'py>,
        contains: &str,
        limit: i64,
        cutoff: &str,
        exclude: Option<Vec<String>>,
    ) -> PyResult<Bound<'py, PyAny>> {
        to_python(
            py,
            &self
                .inner
                .list_accounts(contains, limit, cutoff, &exclude.unwrap_or_default()),
        )
    }

    fn posting_history<'py>(&self, py: Python<'py>, account: &str) -> PyResult<Bound<'py, PyAny>> {
        to_python(py, &self.inner.posting_history(account))
    }

    fn histories<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_python(py, &self.inner.histories())
    }

    fn balances<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_python(py, &self.inner.balances())
    }

    fn commodity_balances<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_python(py, &self.inner.commodity_balances())
    }

    fn balances_on<'py>(
        &self,
        py: Python<'py>,
        account: &str,
        day: &str,
    ) -> PyResult<Bound<'py, PyAny>> {
        to_python(py, &self.inner.balances_on(account, day))
    }

    fn account_balance(&self, account: &str, commodity: &str) -> String {
        self.inner.account_balance(account, commodity)
    }

    fn rule_list<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        to_python(py, &self.inner.rule_list())
    }

    fn match_inputs<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyTuple>> {
        let (rules, accounts, manifest) = self.inner.match_inputs();
        PyTuple::new(
            py,
            [
                to_python(py, &rules)?,
                to_python(py, &accounts)?,
                to_python(py, manifest)?,
            ],
        )
    }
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
