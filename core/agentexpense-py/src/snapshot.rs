use std::path::PathBuf;

use agentexpense_core::ledger::{ACCOUNTS, STATEMENTS};
use agentexpense_core::money::{self, BalanceLine, CostPer, Decimal};
use agentexpense_core::projections;
use pyo3::exceptions::{PyFileNotFoundError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyTuple};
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
        .allow_threads(|| agentexpense_store::load_with_documents(&root, &application))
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

    fn contains_id(&self, id: &str) -> bool {
        self.inner.contains_id(id)
    }

    fn account_metadata<'py>(&self, py: Python<'py>, account: &str) -> PyResult<Bound<'py, PyAny>> {
        to_python(py, &self.inner.account_metadata(account))
    }

    fn account_details_json<'py>(
        &self,
        py: Python<'py>,
        account: &str,
    ) -> PyResult<Option<Bound<'py, PyBytes>>> {
        let Some(metadata) = self.wire[ACCOUNTS]["accounts"].get(account) else {
            return Ok(None);
        };
        let Some(currency) = metadata["currency"].as_str() else {
            return Ok(None);
        };
        let reason = self.inner.currency_reason(account, currency);
        let balance = reason
            .is_none()
            .then(|| self.inner.account_balance(account, currency));
        account_json(py, account, metadata, reason, balance).map(Some)
    }

    fn rule_from_entry_json<'py>(
        &self,
        py: Python<'py>,
        id: &str,
        new_id: &str,
        today: &str,
    ) -> PyResult<Option<Bound<'py, PyBytes>>> {
        let Some((money, anchor, due)) = self.inner.rule_preview(id) else {
            return Ok(None);
        };
        let raw = self.raw_entry(id).expect("indexed entry");
        rule_json(py, raw, &money, anchor, &due, id, new_id, today).map(Some)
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

impl Snapshot {
    fn raw_entry(&self, id: &str) -> Option<&Value> {
        self.inner
            .entry_location(id)
            .map(|(path, row)| &self.wire[path][row])
    }
}

pub(crate) fn account_json<'py>(
    py: Python<'py>,
    account: &str,
    metadata: &Value,
    reason: Option<String>,
    balance: Option<String>,
) -> PyResult<Bound<'py, PyBytes>> {
    response::exact(metadata)?;
    let mut body = Map::new();
    body.insert("account".into(), json!(account));
    body.extend(metadata.as_object().expect("validated metadata").clone());
    body.insert("currencyEditable".into(), json!(reason.is_none()));
    body.insert("reason".into(), json!(reason));
    body.insert("openingBalance".into(), json!(balance));
    response::bytes(py, &body)
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn rule_json<'py>(
    py: Python<'py>,
    raw: &Value,
    money: &[usize],
    anchor: u32,
    due: &str,
    id: &str,
    new_id: &str,
    today: &str,
) -> PyResult<Bound<'py, PyBytes>> {
    let postings: Vec<_> = money
        .iter()
        .map(|&position| {
            let mut posting = raw["postings"][position].clone();
            posting["assert"] = Value::Null;
            posting
        })
        .collect();
    response::bytes(
        py,
        &json!({
            "rule": {
                "id": new_id, "date": due, "status": raw["status"], "description": raw["description"],
                "schedule": {"every": "month", "from": due, "interval": 1, "anchor-day": anchor},
                "amount": "fixed", "lifecycle": "active",
                "origin": {"kind": "owner", "words": null, "entry-ids": [id], "came-back": false},
                "created": today, "removal": null, "bill": null, "evidence": [],
                "references": null, "classification": null, "original-amount": null, "reimbursement": null,
                "excluded-from-estimate": null, "notes": raw["notes"], "postings": postings,
            },
            "entry_id": id
        }),
    )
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
