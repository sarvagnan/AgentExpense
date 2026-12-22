"""Ledger format gate and validated settings shared by Python entry points."""

from copy import deepcopy
import json
from functools import lru_cache
from pathlib import Path
import re
from datetime import date
from project_paths import APPLICATION_ROOT, ledger_root

CURRENT_FORMAT = 2
SQLITE_DATABASE = "ledger.sqlite3"
SQLITE_APPLICATION_ID = 0x41455833
SQLITE_SCHEMA_VERSION = 3
# Schema 2 stores are refused, not migrated (docs/STORE.md); the message names the rebuild.
OLD_SCHEMA = (
    "This format 3 ledger uses SQLite schema 2 and this release needs schema 3. Activate a fresh "
    'disposable copy of its format 2 source again: make upgrade-ledger ARGS="--to 3 --disposable"'
)
ACTIVATION = ".format3"
REVIEW_OBJECTS = ACTIVATION + "/review-evidence"


class ManifestReadError(ValueError):
    """The live format guard could not read or decode ledger.json."""


def incomplete_format_change(pending):
    try:
        switching_back = pending.is_file() and pending.read_text().startswith(
            "switch-back-"
        )
    except (OSError, UnicodeDecodeError):
        switching_back = False
    if switching_back:
        return 'SQLite switch-back is incomplete. Resume with make upgrade-ledger ARGS="--to 2 --from-recovery".'
    return "SQLite activation or restore is incomplete. Resume or roll it back before opening the ledger."


def sqlite_identity(
    root, *, maintenance=False, standalone=False, transient_manifest=False
):
    """Discover an activated ledger without letting legacy readers open its files."""
    from contextlib import closing
    import sqlite3

    root = Path(root)
    private = root / ACTIVATION
    pending = private / "pending"
    if private.is_symlink() or pending.is_symlink():
        raise ValueError("Invalid SQLite maintenance directory.")
    if pending.exists() and not maintenance:
        raise ValueError(incomplete_format_change(pending))
    marker = read_manifest(root, check_format=False, transient=transient_manifest)
    database = root / SQLITE_DATABASE
    if marker["format"] != 3:
        if any(
            path.exists() or path.is_symlink()
            for path in (
                database,
                root / (SQLITE_DATABASE + "-wal"),
                root / (SQLITE_DATABASE + "-shm"),
            )
        ):
            raise ValueError("The ledger format marker and SQLite database disagree.")
        return None
    try:
        if (
            set(marker) != {"format", "id"}
            or not database.is_file()
            or database.is_symlink()
        ):
            raise ValueError("Invalid format 3 marker or database")
        validate_manifest(marker["id"], {"type": "string", "format": "uuid"})
        if standalone:
            # The release launcher uses stdlib Python in a separate process.
            with closing(
                sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
            ) as db:
                header = tuple(
                    db.execute(f"PRAGMA {key}").fetchone()[0]
                    for key in ("application_id", "user_version", "journal_mode")
                )
                if header[:2] == (SQLITE_APPLICATION_ID, 2):
                    raise ValueError(OLD_SCHEMA)
                if header != (SQLITE_APPLICATION_ID, SQLITE_SCHEMA_VERSION, "wal"):
                    raise ValueError("Invalid SQLite header")
                state = db.execute(
                    "SELECT uuid,incarnation,change_number FROM ledger_state "
                    "WHERE singleton=1 AND format=3 AND schema_version=?",
                    (SQLITE_SCHEMA_VERSION,),
                ).fetchone()
        else:
            # SQLite libraries track POSIX locks per process. Use the Rust
            # adapter's library for every live connection in the server.
            from agentexpense_core import format3_identity

            state = format3_identity(database)
        if not state or state[0] != marker["id"]:
            raise ValueError("SQLite header and ledger marker disagree")
        validate_manifest(state[1], {"type": "string", "format": "uuid"})
        return state
    except ImportError as exc:
        raise ValueError("Format 3 needs the native store. Run make core.") from exc
    except (OSError, ValueError, sqlite3.Error) as exc:
        if "SQLite schema 2" in str(exc):
            raise ValueError(OLD_SCHEMA) from exc
        raise ValueError(
            "The ledger format marker and SQLite database disagree."
        ) from exc


# Format 3 freezes the root copies of the store files at activation. Standard library only:
# the isolated lookup server imports these too.
class FrozenFile(ValueError):
    """A read of a format 2 file that format 3 keeps in SQLite (frozen at activation)."""


_markers = {}


def require_sqlite(root):
    """Refuse a ledger that is still JSON files: only the upgrade tool changes those."""
    if not sqlite_identity(root):
        raise ValueError(
            "This ledger still uses the older JSON storage. "
            'Run make upgrade-ledger ARGS="--to 3", then try again.'
        )


def activated(root):
    """Whether root's ledger.json is the format 3 activation marker (exactly format 3 and an id) beside
    the SQLite database. A full manifest never counts. Cached by file identity."""
    path = Path(root) / "ledger.json"
    try:
        info = path.stat()
    except OSError:
        return False
    key = info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    cached = _markers.get(path)
    if cached is None or cached[0] != key:
        try:
            marker = json.loads(path.read_bytes())
            value = marker.get("format") == 3 and set(marker) == {"format", "id"}
        except (OSError, ValueError, AttributeError):
            value = False
        cached = _markers[path] = key, value
    return cached[1] and (Path(root) / SQLITE_DATABASE).is_file()


def require_live(path):
    """Refuse ledger.json, data/** (except Trash files) and extensions/** under the nearest activated root,
    by the path as named and by its resolved target. The marker itself is read with read_manifest.

    An export under .format3/exports/ has its own format 2 manifest, so its reads pass."""
    path = Path(path).absolute()
    for target in dict.fromkeys((path, path.resolve())):
        for parent in target.parents:
            if (parent / "ledger.json").is_file():
                parts = target.relative_to(parent).parts
                if activated(parent) and (
                    parts == ("ledger.json",)
                    or parts[0] == "extensions"
                    or parts[0] == "data"
                    and parts[1:2] != ("trash-files",)
                ):
                    raise FrozenFile(
                        f"Format 3 keeps {'/'.join(parts)} in SQLite; read the store or an export"
                    )
                break


def require_jj_history(root):
    """jj history ends at activation: format 3 keeps saves as numbered changes in SQLite."""
    if activated(root):
        raise FrozenFile(
            "Format 3 keeps the save history in SQLite; jj history ends at activation"
        )


def app_version():
    """The application version; its one source is the root VERSION file."""
    return (APPLICATION_ROOT / "VERSION").read_text().strip()


def ordered_manifest(value):
    """Preserve optional fields while fixing manifest and module key order."""

    def arrange(document, keys):
        return {key: document[key] for key in keys if key in document} | {
            key: document[key] for key in sorted(document.keys() - set(keys))
        }

    result = arrange(
        value,
        (
            "format",
            "id",
            "name",
            "defaultCurrency",
            "locale",
            "startDate",
            "modules",
            "extensions",
            "review",
            "auditStart",
        ),
    )
    if "modules" in result:
        result["modules"] = arrange(
            result["modules"],
            (
                "investments",
                "history",
                "weeklyReview",
                "weeklyReviewDay",
                "weeklyReviewEnabledOn",
            ),
        )
    if isinstance(result.get("extensions"), dict):
        result["extensions"] = {
            name: arrange(value, ("ask",)) if isinstance(value, dict) else value
            for name, value in result["extensions"].items()
        }
    return result


def validate_manifest(value, schema, field="ledger.json"):
    """Validate this closed schema using stdlib, including lookup's python -S mode."""
    if "anyOf" in schema:
        for option in schema["anyOf"]:
            try:
                validate_manifest(value, option, field)
                return
            except ValueError:
                pass
        raise ValueError(f"Invalid {field}.")
    types = schema.get("type", [])
    types = types if isinstance(types, list) else [types]
    kind = (
        "null"
        if value is None
        else "boolean"
        if type(value) is bool
        else "integer"
        if type(value) is int
        else "object"
        if isinstance(value, dict)
        else "string"
        if isinstance(value, str)
        else "array"
        if isinstance(value, list)
        else "number"
    )
    if types and kind not in types:
        raise ValueError(f"Invalid {field}: expected {' or '.join(types)}.")
    if "const" in schema and (
        type(value) is not type(schema["const"]) or value != schema["const"]
    ):
        raise ValueError(f"Invalid {field}.")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"Invalid {field}.")
    if kind == "string":
        if len(value) < schema.get("minLength", 0) or (
            "pattern" in schema and not re.search(schema["pattern"], value)
        ):
            raise ValueError(f"Invalid {field}.")
        if schema.get("format") == "uuid" and not re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
            value,
        ):
            raise ValueError(f"Invalid {field}.")
        if schema.get("format") == "date":
            try:
                if date.fromisoformat(value).isoformat() != value:
                    raise ValueError()
            except ValueError:
                raise ValueError(f"Invalid {field}.") from None
    if kind == "object":
        if "propertyNames" in schema:
            for key in value:
                validate_manifest(key, schema["propertyNames"], field)
        for key in schema.get("required", []):
            if key not in value:
                raise ValueError(f"Invalid {field}: missing {key}.")
        properties = schema.get("properties", {})
        for key, item in value.items():
            if key not in properties:
                if schema.get("additionalProperties") is False:
                    raise ValueError(f"Invalid {field}: unexpected {key}.")
            else:
                validate_manifest(item, properties[key], field + "." + key)
                continue
            if isinstance(schema.get("additionalProperties"), dict):
                validate_manifest(
                    item, schema["additionalProperties"], field + "." + key
                )


@lru_cache(maxsize=1)
def manifest_schema():
    return json.loads((APPLICATION_ROOT / "schema/ledger.schema.json").read_text())


def read_manifest(root=None, *, check_format=True, transient=False, raw=None):
    root = Path(root) if root is not None else ledger_root()
    path = root / "ledger.json"

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate manifest key: " + key)
            result[key] = value
        return result

    try:
        manifest = (
            json.loads(
                path.read_text() if raw is None else raw.decode("utf-8"),
                object_pairs_hook=unique,
            )
            if raw is not None or transient or path.exists()
            else {"format": 0}
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        if not transient:
            raise
        raise ManifestReadError(str(exc)) from exc
    version = manifest.get("format") if isinstance(manifest, dict) else None
    if type(version) is not int or version < 0:
        raise ValueError("Invalid ledger format.")
    if check_format:
        pending = root / ACTIVATION / "pending"
        if pending.exists() or (version != 3 and (root / SQLITE_DATABASE).exists()):
            raise ValueError(incomplete_format_change(pending))
        if version < CURRENT_FORMAT:
            raise ValueError(
                f"This ledger uses format {version}; run make upgrade-ledger."
            )
        if version > CURRENT_FORMAT:
            raise ValueError(
                f"This app reads format {CURRENT_FORMAT}; this ledger uses format {version}; a newer AgentExpense is needed."
            )
    if version != CURRENT_FORMAT:
        return manifest
    validate_manifest(manifest, manifest_schema())
    result = deepcopy(manifest)
    result["modules"] = module_settings(result)
    result.setdefault("review", {}).setdefault("storageKey", None)
    return result


def module_settings(manifest):
    """One normalized module contract, also usable with an omitted modules object."""
    value = manifest.get("modules", {})
    return {
        "investments": False
        if value.get("investments") is False
        else {"prices": value.get("investments", {}).get("prices")},
        "history": {"oldLedger": value.get("history", {}).get("oldLedger")},
        "weeklyReview": value.get("weeklyReview", False),
        **{
            key: value[key]
            for key in ("weeklyReviewDay", "weeklyReviewEnabledOn")
            if key in value
        },
    }


def has_extension(manifest, name):
    """Whether ledger.json lists an extension (fuel's screens switch on with it)."""
    return name in (manifest.get("extensions") or {})


def price_source(manifest):
    investments = module_settings(manifest)["investments"]
    return investments["prices"] if investments is not False else None


@lru_cache(maxsize=1)
def deprecated_old_ledger():
    import os
    import warnings

    value = os.getenv("EXPENSES_OLD_LEDGER")
    if value:
        warnings.warn(
            "EXPENSES_OLD_LEDGER is deprecated; set modules.history.oldLedger in ledger.json.",
            FutureWarning,
            stacklevel=2,
        )
    return value


def old_ledger_path(root, *, fallback=None, manifest_root=None):
    """Only advertise readable history, resolving ledger-relative and home paths."""
    import os

    if (Path(root) / "drafts/history-disabled").exists():
        return None
    if manifest_root is None and activated(root):
        from agentexpense_core import format3_committed_read

        manifest = format3_committed_read(
            Path(root) / SQLITE_DATABASE, ["ledger.json"], False, False, False
        )[1]["ledger.json"]
    else:
        manifest = read_manifest(manifest_root or root)
    value = module_settings(manifest)["history"]["oldLedger"]
    value = value or fallback or deprecated_old_ledger()
    if not value:
        return None
    try:
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = Path(root) / path
        path = path.resolve()
        return path if path.is_file() and os.access(path, os.R_OK) else None
    except (OSError, RuntimeError):
        return None


if __name__ == "__main__":
    import sys

    try:
        # An activated ledger keeps its manifest in the store; check the marker instead.
        if not activated(ledger_root()):
            read_manifest()
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))
