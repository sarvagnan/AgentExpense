use std::path::{Component, Path};

use agentexpense_core::ledger::{ACCOUNTS, SETTINGS, STATEMENTS, TRASH};
use serde_json::Value;

pub enum EvidenceError<'a> {
    SharedTrash,
    TrashFile,
    InvalidPath { id: &'a str, source: &'a str },
}

impl EvidenceError<'_> {
    pub fn message(self, repr: impl FnOnce(&str) -> String) -> String {
        match self {
            Self::SharedTrash => "Missing or unsafe shared Trash evidence".into(),
            Self::TrashFile => "Missing or unsafe Trash file".into(),
            Self::InvalidPath { id, source } => {
                format!("{id}: missing or invalid evidence path {}", repr(source))
            }
        }
    }
}

fn safe_file(root: &Path, path: &str) -> bool {
    let target = root.join(path);
    target.is_file()
        && !target
            .ancestors()
            .take_while(|parent| parent.starts_with(root))
            .any(Path::is_symlink)
}

/// Check the evidence of one already model-validated document in store order.
pub fn check_evidence<'a>(
    root: &Path,
    path: &str,
    document: &'a Value,
) -> Result<Vec<String>, EvidenceError<'a>> {
    check_evidence_with(root, path, document, Path::is_file)
}

pub(crate) fn check_evidence_with<'a>(
    root: &Path,
    path: &str,
    document: &'a Value,
    mut is_file: impl FnMut(&Path) -> bool,
) -> Result<Vec<String>, EvidenceError<'a>> {
    if matches!(path, ACCOUNTS | SETTINGS) {
        return Ok(vec![]);
    }

    let array = |value: &'a Value| value.as_array().map_or(&[][..], Vec::as_slice);
    let text = |value: &'a Value| value.as_str().unwrap_or_default();
    let mut paths = Vec::new();
    for row in array(document) {
        if path == TRASH {
            for file in array(&row["kept"]) {
                let name = text(&file["path"]);
                if !safe_file(root, name) {
                    return Err(EvidenceError::SharedTrash);
                }
                paths.push(name.into());
            }
            if array(&row["files"])
                .iter()
                .any(|file| !safe_file(root, text(&file["stored"])))
            {
                return Err(EvidenceError::TrashFile);
            }
            continue;
        }

        let summary = (path == STATEMENTS).then(|| &row["source"]);
        let sources = summary
            .into_iter()
            .chain(array(&row["evidence"]))
            .chain(array(&row["bill"]["evidence"]));
        for source in sources
            .map(text)
            .filter(|source| source.starts_with("Bills/"))
        {
            let relative = Path::new(source);
            if relative
                .components()
                .any(|part| part == Component::ParentDir)
                || !is_file(&root.join(relative))
            {
                return Err(EvidenceError::InvalidPath {
                    id: text(&row["id"]),
                    source,
                });
            }
            paths.push(source.into());
        }
    }
    Ok(paths)
}
