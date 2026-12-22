"""The files a hand edit's checks and additions depend on."""

from pathlib import Path

from setup_writes import file_versions
from store import read_json, store_paths
from store_models import RESERVED_NAMES, built_in_extension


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
