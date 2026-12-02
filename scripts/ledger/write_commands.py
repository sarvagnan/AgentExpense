"""Project ledger dependency tokens and settings facts to the write planner."""

import json
from pathlib import Path

from setup_writes import file_versions
from store import read_json, store_paths
from store_models import RESERVED_NAMES, built_in_extension
from write_format2 import WriteInputs, log, plan_format2


def store_versions(root):
    manifest = root / "ledger.json"
    manifest_version = file_versions([manifest])
    extensions = read_json(manifest).get("extensions") or {}
    definitions = [root / "extensions" / f"{name}.json" for name in extensions]
    definitions.extend(
        built_in_extension(name) for name in extensions if name in RESERVED_NAMES
    )
    targets = [path.resolve() for path in definitions if path.is_symlink()]
    catalog = Path(__file__).resolve().parents[2] / "schema/currencies.json"
    return manifest_version | file_versions(
        [*store_paths(root), *definitions, *targets, catalog]
    )


def working_copy(root, run=None):
    if run is None:
        from commit import jj as run
    template = (
        'json({"working" => current_working_copy, "bookmarks" => local_bookmarks.map(|b| b.name()), '
        '"commit" => commit_id, "change_id" => change_id, "parents" => parents.map(|p| p.commit_id()), '
        '"empty" => empty}) ++ "\\n"'
    )
    rows = [
        json.loads(line)
        for line in run(
            root, "log", "-r", "(@ | @- | present(main))", "--no-graph", "-T", template
        ).splitlines()
    ]
    (working,) = (row for row in rows if row["working"])
    bookmarks = [row["commit"] for row in rows if "main" in row["bookmarks"]]
    return {**working, "main": bookmarks[0] if len(bookmarks) == 1 else None}


def versions(root, revision=None):
    revision = revision or working_copy(root)
    return {
        "working_copy": revision["commit"],
        "main": revision["main"] or "",
        **store_versions(root),
    }


def pin_ledger(root, revision=None):
    return WriteInputs(lambda: versions(root), expected=versions(root, revision))


def plan_settings(root, family, command, context, facts, *, inputs: WriteInputs):
    def snapshot():
        manifest = read_json(root / "ledger.json")
        return dict(
            versions=inputs.expected,
            documents={"ledger.json": manifest},
            **{family: facts(manifest)},
        )

    return plan_format2(family, command, snapshot, context, lambda _: inputs.read())
