//! The format 2 directory adapter. It owns file discovery and reading.

use std::collections::{BTreeMap, BTreeSet};
use std::fs;
use std::path::Path;

use agentexpense_core::documents::{ExtensionDefinition, Manifest};
use agentexpense_core::ledger::{
    ACCOUNTS, DocumentError, FORECAST, Ledger, MANIFEST, SETTINGS, STATEMENTS, TRASH,
};
use agentexpense_core::projections::Snapshot;
use agentexpense_core::{Decode, Definitions, FieldError, parse_json};
use indexmap::IndexMap;
use serde_json::Value;

mod evidence;
pub mod sqlite;
pub mod write;

pub use evidence::check_evidence;

/// Read and validate the selected directory. Callers coordinate with writers
/// before publishing the resulting immutable snapshot under a revision key.
pub fn load(root: &Path, application: &Path) -> Result<Snapshot, DocumentError> {
    load_inner(root, application, |_, _| {})
}

/// Keep original object order for Python read responses and cursor digests.
pub fn load_with_documents(
    root: &Path,
    application: &Path,
) -> Result<(Snapshot, serde_json::Map<String, Value>), DocumentError> {
    let mut documents = serde_json::Map::new();
    let snapshot = load_inner(root, application, |path, value| {
        documents.insert(path.to_owned(), value.clone());
    })?;
    Ok((snapshot, documents))
}

fn load_inner(
    root: &Path,
    application: &Path,
    mut keep: impl FnMut(&str, &Value),
) -> Result<Snapshot, DocumentError> {
    if !root.join(MANIFEST).exists() {
        return Err(DocumentError::new(
            MANIFEST,
            FieldError::new("This ledger uses format 0; run make upgrade-ledger.").at("format"),
        ));
    }
    let manifest: Manifest = typed(MANIFEST, read(root, MANIFEST)?, &Definitions::new())?;
    let extensions = load_extensions(root, application, &manifest)?;

    let accounts = read(root, ACCOUNTS)?;
    let mut years = IndexMap::new();
    for file in year_files(root)? {
        let path = format!("data/expenses/{file}");
        years.insert(path.clone(), read(root, &path)?);
    }
    let forecast = read(root, FORECAST)?;
    let statements = read(root, STATEMENTS)?;
    let settings = optional(root, SETTINGS)?;
    let trash = optional(root, TRASH)?;

    extension_names(&years, trash.as_ref(), &extensions)?;
    keep(ACCOUNTS, &accounts);
    for (path, value) in &years {
        keep(path, value);
    }
    keep(FORECAST, &forecast);
    keep(STATEMENTS, &statements);
    if let Some(value) = &settings {
        keep(SETTINGS, value);
    }
    if let Some(value) = &trash {
        keep(TRASH, value);
    }
    let accounts = typed(ACCOUNTS, accounts, &extensions)?;
    let years = years
        .into_iter()
        .map(|(path, value)| {
            let entries = typed(&path, value, &extensions)?;
            Ok((path, entries))
        })
        .collect::<Result<_, DocumentError>>()?;
    let ledger = Ledger {
        manifest,
        accounts,
        years,
        forecast: typed(FORECAST, forecast, &extensions)?,
        statements: typed(STATEMENTS, statements, &extensions)?,
        settings: settings
            .map(|v| typed(SETTINGS, v, &extensions))
            .transpose()?,
        trash: trash.map(|v| typed(TRASH, v, &extensions)).transpose()?,
        extensions,
    };
    let currency_path = "schema/currencies.json";
    let codes: Vec<String> = typed(
        currency_path,
        read(application, currency_path)?,
        &Definitions::new(),
    )?;
    ledger.validate(&codes)?;
    Ok(Snapshot::new(ledger))
}

fn year_files(root: &Path) -> Result<Vec<String>, DocumentError> {
    let folder = "data/expenses";
    let files = match fs::read_dir(root.join(folder)) {
        Ok(files) => files,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(error) => return Err(io_error(folder, error)),
    };
    let mut result = Vec::new();
    for file in files {
        let file = file.map_err(|e| io_error(folder, e))?;
        let name = file.file_name();
        if name.as_encoded_bytes().ends_with(b".json") {
            let name = name.into_string().map_err(|name| {
                DocumentError::new(
                    format!("{folder}/{}", name.to_string_lossy()),
                    FieldError::new("Not a calendar-year filename"),
                )
            })?;
            result.push(name);
        }
    }
    result.sort_unstable();
    Ok(result)
}

fn load_extensions(
    root: &Path,
    application: &Path,
    manifest: &Manifest,
) -> Result<Definitions, DocumentError> {
    let mut definitions = Definitions::new();
    let mut owners = IndexMap::<String, String>::new();
    for name in manifest.extensions.keys() {
        let path = format!("extensions/{name}.json");
        let own = root.join(&path);
        let source = if name == "fuel" {
            if own.exists() {
                return Err(DocumentError::new(
                    &path,
                    FieldError::new(format!(
                        "\"{name}\" is a built-in extension; choose another name"
                    )),
                ));
            }
            application.join(&path)
        } else {
            own
        };
        if !source.is_file() {
            return Err(DocumentError::new(
                MANIFEST,
                FieldError::new(format!(
                    "ledger.json lists the extension \"{name}\", but {path} is missing"
                ))
                .at(name)
                .at("extensions"),
            ));
        }
        let input = fs::read_to_string(source).map_err(|e| io_error(&path, e))?;
        // Definitions use Pydantic's JSON parser, which takes the last value for duplicate keys.
        let value = parse_json(&input, false).map_err(|e| DocumentError::new(&path, e))?;
        let definition: ExtensionDefinition = typed(&path, value, &definitions)?;
        if &*definition.name != name {
            return Err(DocumentError::new(
                path,
                FieldError::new("the name must match the file name").at("name"),
            ));
        }
        for field in definition.fields.values() {
            let tag = field.tag();
            if let Some(previous) = owners.get(tag) {
                return Err(DocumentError::new(&path, FieldError::new(format!("The journal tag \"{tag}\" of extension \"{name}\" clashes with extension \"{previous}\"")).at("fields")));
            }
            owners.insert(tag.to_owned(), name.clone());
        }
        definitions.insert(name.clone(), definition);
    }
    Ok(definitions)
}

/// Match the Python preflight for a changed extension list before decoding entries.
fn extension_names(
    years: &IndexMap<String, Value>,
    trash: Option<&Value>,
    definitions: &Definitions,
) -> Result<(), DocumentError> {
    let mut first = None;
    let mut bad_count = 0;
    let mut held = BTreeMap::new();
    let mut bad_names = BTreeSet::new();
    for (path, value) in years
        .iter()
        .map(|(path, value)| (path.as_str(), value))
        .chain(trash.into_iter().map(|value| (TRASH, value)))
    {
        let Some(rows) = value.as_array() else {
            continue;
        };
        for (index, row) in rows.iter().enumerate() {
            let entry = if path == TRASH {
                row.get("entry").unwrap_or(&Value::Null)
            } else {
                row
            };
            let Some(groups) = entry.get("extensions").and_then(Value::as_object) else {
                continue;
            };
            if groups.keys().eq(definitions.keys()) {
                continue;
            }
            bad_count += 1;
            let missing = definitions.keys().find(|key| !groups.contains_key(*key));
            let unexpected = groups.keys().find(|key| !definitions.contains_key(*key));
            let base = if path == TRASH {
                format!("{index}.entry.extensions")
            } else {
                format!("{index}.extensions")
            };
            for (name, group) in groups
                .iter()
                .filter(|(name, _)| !definitions.contains_key(*name))
            {
                bad_names.insert(name);
                if !group.is_null() {
                    let (count, _, _) = held
                        .entry(name)
                        .or_insert_with(|| (0, path, format!("{base}.{name}")));
                    *count += 1;
                }
            }
            bad_names.extend(
                definitions
                    .keys()
                    .filter(|name| !groups.contains_key(*name)),
            );
            first.get_or_insert_with(|| {
                let field = missing
                    .or(unexpected)
                    .map_or(base.clone(), |name| format!("{base}.{name}"));
                (path, field)
            });
        }
    }
    if let Some((name, (count, path, field))) = held.into_iter().next() {
        return Err(DocumentError::new(
            path,
            FieldError {
                field,
                reason: format!(
                    "{count} entries hold values of the extension \"{name}\", which ledger.json does not list. List it again, or clear those values first."
                ),
            },
        ));
    }
    if let Some((path, field)) = first {
        let name = bad_names.first().map_or("<name>", |name| name.as_str());
        return Err(DocumentError::new(
            path,
            FieldError {
                field,
                reason: format!(
                    "{bad_count} entries have extension groups that differ from ledger.json; run make extension-update NAME={name}"
                ),
            },
        ));
    }
    Ok(())
}

fn optional(root: &Path, path: &str) -> Result<Option<Value>, DocumentError> {
    root.join(path)
        .exists()
        .then(|| read(root, path))
        .transpose()
}

fn read(root: &Path, path: &str) -> Result<Value, DocumentError> {
    let input = fs::read_to_string(root.join(path)).map_err(|e| io_error(path, e))?;
    parse_json(&input, true).map_err(|e| DocumentError::new(path, e))
}

fn typed<T: Decode>(
    path: &str,
    value: Value,
    definitions: &Definitions,
) -> Result<T, DocumentError> {
    T::decode_with(value, definitions).map_err(|error| DocumentError::new(path, error))
}

fn io_error(path: &str, error: std::io::Error) -> DocumentError {
    DocumentError::new(path, FieldError::new(error.to_string()))
}

/// Decode the same candidate documents that the save checked in Python.
/// Neither the shadow nor a later reread of the candidate is an input here.
pub fn save_documents(
    root: &Path,
    application: &Path,
    raw: serde_json::Map<String, Value>,
    start_date: Option<String>,
    previous: Option<&agentexpense_core::save::Documents>,
) -> Result<agentexpense_core::save::Documents, DocumentError> {
    let manifest = typed(MANIFEST, read(root, MANIFEST)?, &Definitions::new())?;
    let extensions = load_extensions(root, application, &manifest)?;
    agentexpense_core::save::Documents::decode(raw, &extensions, start_date, previous)
        .map_err(|error| DocumentError::new("Save candidate", error))
}
