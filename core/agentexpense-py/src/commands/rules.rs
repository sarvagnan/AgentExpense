//! Project rule effects computed before the checked transaction.

use ::agentexpense_core::commands::rules::payments::{self, Addition, Correction, Ledger, Release};
use pyo3::prelude::*;
use serde::Deserialize;
use serde_json::{Value, json};

use crate::{encode_python, to_python, value_error};

#[derive(Deserialize)]
#[serde(rename_all = "snake_case")]
enum Effect {
    Addition(Box<Addition>),
    Correction(Correction),
    Release(Release),
    Detect(Value),
    AmountCheck { rule: Value, amount: Value },
}

type EffectResult<'py> = (Option<Bound<'py, PyAny>>, Option<Bound<'py, PyAny>>);

#[pyfunction]
fn rule_effect<'py>(
    py: Python<'py>,
    effect: &Bound<'py, PyAny>,
    input: &Bound<'py, PyAny>,
    next_id: &Bound<'py, PyAny>,
) -> PyResult<EffectResult<'py>> {
    let effect = serde_json::from_str(&encode_python(effect)?).map_err(value_error)?;
    let mut ledger: Ledger = serde_json::from_str(&encode_python(input)?).map_err(value_error)?;
    let mut allocate = || {
        next_id.call0().and_then(|id| id.extract()).map_err(|e| {
            ::agentexpense_core::commands::Refusal {
                code: "missing_facts",
                message: e.to_string(),
                details: None,
            }
        })
    };
    let outcome = match effect {
        Effect::Addition(input) => payments::addition(&mut ledger, *input, &mut allocate),
        Effect::Correction(input) => payments::correction(&mut ledger, input),
        Effect::Release(input) => payments::release(&ledger, input),
        Effect::Detect(day) => ledger
            .detect(&day, &mut allocate)
            .map(|(rules, suggestions)| json!({"rules": rules, "suggestions": suggestions})),
        Effect::AmountCheck { rule, amount } => Ok(ledger.amount_check(&rule, &amount)),
    };
    match outcome {
        Ok(result) => Ok((
            Some(to_python(
                py,
                &json!({"result": result, "rules": ledger.rules}),
            )?),
            None,
        )),
        Err(refusal) => Ok((None, Some(to_python(py, &refusal)?))),
    }
}

pub(super) fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(rule_effect, module)?)
}
