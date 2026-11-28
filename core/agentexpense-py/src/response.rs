use std::io::{self, Write};

use pyo3::prelude::*;
use pyo3::types::PyBytes;
use serde::Serialize;
use serde_json::{Value, ser::Formatter};

use crate::value_error;

pub fn bytes<'py>(py: Python<'py>, value: &impl Serialize) -> PyResult<Bound<'py, PyBytes>> {
    let body = serde_json::to_vec(value).map_err(value_error)?;
    Ok(PyBytes::new(py, &body))
}

/// Preserve the Python tool transport's separators and ASCII escape sequences.
struct ToolJson {
    ascii: bool,
}

impl Formatter for ToolJson {
    fn begin_array_value<W: Write + ?Sized>(&mut self, out: &mut W, first: bool) -> io::Result<()> {
        if first { Ok(()) } else { out.write_all(b", ") }
    }

    fn begin_object_key<W: Write + ?Sized>(&mut self, out: &mut W, first: bool) -> io::Result<()> {
        self.begin_array_value(out, first)
    }

    fn begin_object_value<W: Write + ?Sized>(&mut self, out: &mut W) -> io::Result<()> {
        out.write_all(b": ")
    }

    fn write_string_fragment<W: Write + ?Sized>(
        &mut self,
        out: &mut W,
        text: &str,
    ) -> io::Result<()> {
        if !self.ascii || text.bytes().all(|b| b < 0x7f) {
            return out.write_all(text.as_bytes());
        }
        for unit in text.encode_utf16() {
            if unit < 0x7f {
                out.write_all(&[unit as u8])?;
            } else {
                write!(out, "\\u{unit:04x}")?;
            }
        }
        Ok(())
    }
}

pub fn tool_json(value: &impl Serialize, ascii: bool) -> PyResult<Vec<u8>> {
    let mut out = Vec::new();
    value
        .serialize(&mut serde_json::Serializer::with_formatter(
            &mut out,
            ToolJson { ascii },
        ))
        .map_err(value_error)?;
    Ok(out)
}

pub fn mcp<'py>(py: Python<'py>, id_json: &str, text: &str) -> PyResult<Bound<'py, PyBytes>> {
    let mut out = b"{\"jsonrpc\": \"2.0\", \"id\": ".to_vec();
    // The request ID already has the Python transport's JSON spelling.
    out.extend_from_slice(id_json.as_bytes());
    out.extend_from_slice(b", \"result\": {\"content\": [{\"type\": \"text\", \"text\": ");
    out.extend_from_slice(&tool_json(&text, true)?);
    out.extend_from_slice(b"}], \"isError\": false}}\n");
    Ok(PyBytes::new(py, &out))
}

pub fn exact(value: &Value) -> PyResult<()> {
    match value {
        Value::Number(number)
            if number.as_str().contains(['.', 'e', 'E']) || number.as_str() == "-0" =>
        {
            Err(value_error("Response needs Python's number formatting"))
        }
        Value::Array(values) => values.iter().try_for_each(exact),
        Value::Object(values) => values.values().try_for_each(exact),
        _ => Ok(()),
    }
}
