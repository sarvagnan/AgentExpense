"""Read, check and write the format 2 JSON store through the pydantic models (no financial imports).

``load`` reads every store document, validates each against the ledger's models
(the core composed with the extensions ``ledger.json`` lists) and then checks
what spans documents. ``dump`` validates one whole document against its model
and writes it in the canonical layout, so every write is checked and every file
stays byte-stable. In memory a document is the plain JSON value, in format 2's
key order. docs/STORE.md describes the shape.
"""

from __future__ import annotations

import argparse
import hashlib
from collections import Counter, OrderedDict
from decimal import Decimal
from functools import lru_cache
import json
import json.encoder
import os
from pathlib import Path
import re
import secrets
import stat
import threading
from typing import Any

# Direct script execution puts this directory on sys.path; share the application helper.
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from project_paths import APPLICATION_ROOT, ledger_root
from ledger_manifest import (  # noqa: F401
    FrozenFile,
    activated,
    ordered_manifest,
    read_manifest,
    require_jj_history,
    require_live,
)
from pydantic import ValidationError
import store_models as m

ROOT = ledger_root()
KINDS = {
    "accounts.json": "accounts",
    "forecast.json": "forecast",
    "card-statements.json": "card-statements",
    "recurring-settings.json": "recurring-settings",
    "trash.json": "trash",
}

# A bounded, opt-in model cache owned by the server's save service. It is a leaf
# lock: no ledger/draft/statement lock is ever acquired while it is held. Keys
# include the composed model and exact JSON (1, 1.0 and true are distinct).
# Full CLI checks do not enable it. Cross-document checks below always run.
_model_memos = {}

# Thread-safe bounded LRU cache for read-only validated store documents.
# Callers of ``load_readonly`` must never mutate the returned documents;
# ``load`` and ``load_parsed`` always return fresh mutable dicts for writers.
_READONLY_LOCK = threading.RLock()
_READONLY_CACHE: OrderedDict[tuple[Path, Path], tuple[tuple, dict[Path, Any]]] = (
    OrderedDict()
)
_READONLY_MAX = 8


def _invalidate_readonly(resolved_root: Path) -> None:
    with _READONLY_LOCK:
        stale = [key for key in _READONLY_CACHE if key[1] == resolved_root]
        for key in stale:
            del _READONLY_CACHE[key]


_CANONICAL_ENCODER = json.JSONEncoder(
    ensure_ascii=False, separators=(", ", ": "), allow_nan=False
).encode
_COMPACT_ENCODER = json.JSONEncoder(
    ensure_ascii=False, separators=(",", ":"), allow_nan=False
).encode
_ENCODE_STR = json.encoder.encode_basestring
_INDENTS = tuple("  " * i for i in range(16))
_YEAR_FILE = re.compile(r"\d{4}\.json")

_CORE_CANONICAL_UNSET = object()
_CORE_CANONICAL = _CORE_CANONICAL_UNSET


def _core_canonical_text():
    global _CORE_CANONICAL
    if os.environ.get("EXPENSES_CORE") == "0":
        return None
    if _CORE_CANONICAL is _CORE_CANONICAL_UNSET:
        try:
            import agentexpense_core

            _CORE_CANONICAL = getattr(agentexpense_core, "canonical_text", None)
        except ImportError:
            _CORE_CANONICAL = None
    return _CORE_CANONICAL


def _file_stat(path: Path) -> tuple[int, int, int, int]:
    info = path.stat()
    return (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


class ModelMemo:
    def __init__(self, canonical_cache=None):
        self.lock = threading.RLock()
        self.rows = {}
        self.row_key_by_id = {}
        self.row_canonical = {}
        self.documents = {}
        self.loaded = None
        self.file_cache = {}
        self.validated_sig = None
        self.canonical_cache = canonical_cache if canonical_cache is not None else {}
        self.canonical_stats = {}
        self.canonical_values = {}
        self.audit_lines = set()

    def unchanged(self, path, document, *, root=None):
        verdict = self.canonical_cache.get(path)
        if verdict is None or verdict[0] is not canonical_model(path, root):
            return False
        raw = verdict[1]
        try:
            st = _file_stat(path)
        except OSError:
            return False
        with self.lock:
            stat_entry = self.canonical_stats.get(path)
            if stat_entry is None or stat_entry[0] != st or stat_entry[1] != raw:
                if path.read_bytes() != raw:
                    return False
                self.canonical_stats[path] = (st, raw)
            known = self.canonical_values.get(path)
            if known is None or known[0] != raw:
                known = (raw, _COMPACT_ENCODER(json.loads(raw)))
                self.canonical_values[path] = known
            return _COMPACT_ENCODER(document) == known[1]

    def _remember_row(self, entries_model, key, value, canonical_entry=None):
        row_id = getattr(value, "id", None)
        if row_id is not None:
            id_key = (entries_model, row_id)
            old_key = self.row_key_by_id.get(id_key)
            if old_key is not None and old_key != key:
                self.rows.pop(old_key, None)
                self.row_canonical.pop(old_key, None)
            self.row_key_by_id[id_key] = key
        self.rows[key] = value
        if canonical_entry is not None:
            self.row_canonical[key] = canonical_entry

    def _trim_rows(self):
        if len(self.rows) > 200000:
            self.rows.clear()
            self.row_key_by_id.clear()
            self.row_canonical.clear()

    def validate(self, model, document, *, entries_model=None):
        if entries_model is None or not isinstance(document, list):
            return model.model_validate(document)
        with self.lock:
            encoded_rows = [_COMPACT_ENCODER(row) for row in document]
            document_key = (
                model,
                hashlib.sha256("\n".join(encoded_rows).encode()).digest(),
            )
            cached_doc = self.documents.get(document_key)
            if cached_doc is not None:
                return cached_doc
            values = []
            new_rows = []
            for row, encoded_row in zip(document, encoded_rows, strict=True):
                key = (entries_model, encoded_row)
                value = self.rows.get(key)
                if value is None:
                    try:
                        value = entries_model.model_validate(row)
                    except ValidationError:
                        # The full document keeps its normal indexed error paths.
                        return model.model_validate(document)
                    new_rows.append((key, value))
                values.append(value)
            result = model.model_construct(root=values)
            if len(self.rows) + len(new_rows) > 200000:
                self._trim_rows()
            for key, value in new_rows:
                self._remember_row(entries_model, key, value)
            self.documents[document_key] = result
            if len(self.documents) > 24:
                self.documents.pop(next(iter(self.documents)))
            return result

    def serialize_expenses(self, model, entries_model, document):
        """Validate and canonically format an ExpenseYear list reusing per-entry cache."""
        with self.lock:
            if not document:
                return "[]\n", model.model_construct(root=[])
            values = []
            parts = []
            new_entries = []
            for row in document:
                key = (entries_model, _COMPACT_ENCODER(row))
                value = self.rows.get(key)
                text = self.row_canonical.get(key)
                if value is None:
                    try:
                        value = entries_model.model_validate(row)
                    except ValidationError:
                        parsed = model.model_validate(document)
                        return canonical(parsed), parsed
                    text = "  " + _render_canonical(
                        value.model_dump(by_alias=True), 1, True
                    )
                    new_entries.append((key, value, text))
                elif text is None:
                    text = "  " + _render_canonical(
                        value.model_dump(by_alias=True), 1, True
                    )
                    new_entries.append((key, value, text))
                values.append(value)
                parts.append(text)
            parsed = model.model_construct(root=values)
            if len(self.rows) + len(new_entries) > 200000:
                self._trim_rows()
            for key, value, text in new_entries:
                self._remember_row(entries_model, key, value, text)
            return "[\n" + ",\n".join(parts) + "\n]\n", parsed


def new_id(used: set[str], *, reserve: bool = True) -> str:
    """Allocate an ID outside both namespaces, reserving it for writers."""
    while (value := secrets.token_hex(8)) in used:
        pass
    if reserve:
        used.add(value)
    return value


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) == len(pairs):
        return result
    seen: set[str] = set()
    for key, _ in pairs:
        if key in seen:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        seen.add(key)
    return result


def read_bytes(path: Path) -> bytes:
    require_live(path)
    return Path(path).read_bytes()


def read_json(path: Path, *, raw: bytes | None = None) -> Any:
    if raw is None:
        require_live(path)
        raw = path.read_bytes()
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except ValueError as error:
        if not str(error).startswith("Duplicate JSON key"):
            raise
        # Name the document, as Node does (parseStoreJson).
        path = Path(path)
        label = (
            path.relative_to(ledger_of(path))
            if path.is_relative_to(ledger_of(path))
            else path.name
        )
        raise ValueError(f"{label}: {error}") from None


def ledger_of(path: Path) -> Path:
    """The ledger root that holds a store document."""
    path = Path(path)
    return (
        path.parent
        if path.name == "ledger.json"
        else path.parents[2]
        if path.parent.name == "expenses"
        else path.parents[1]
    )


def kind_of(path: Path) -> str | None:
    """Which store document a path is: manifest, a KINDS value, expenses, or None for any other JSON."""
    path = Path(path)
    if path.name == "ledger.json":
        return "manifest"
    if path.parent.name == "expenses" and path.parent.parent.name == "data":
        return "expenses"
    return KINDS.get(path.name) if path.parent.name == "data" else None


@lru_cache(maxsize=32)
def _models(listed: str, texts: tuple[str, ...]) -> m.LedgerModels:
    names = json.loads(listed)
    extensions = tuple(
        m.LedgerExtension(name, bool(settings["ask"]), text)
        for (name, settings), text in zip(names.items(), texts)
    )
    return m.models_for(extensions)


def extensions_of(root: Path = ROOT) -> tuple[m.LedgerExtension, ...]:
    """The definitions of the extensions ``ledger.json`` lists, in order, checked for clashes.

    The format number isn't checked here, so a migration can write a typed store while a
    later format's migration is still to run; ``load`` and ``validate`` check it."""
    return m.ledger_extensions(
        root, read_manifest(root, check_format=False).get("extensions") or {}
    )


def ledger_models(root: Path = ROOT) -> m.LedgerModels:
    """The models of one ledger: the core composed with its listed extensions."""
    if activated(root):
        from ledger_writer import store

        backend = store(root)
        _, documents = backend.snapshot(["ledger.json"])
        return snapshot_models(documents["ledger.json"], backend)
    extensions = extensions_of(root)
    listed = json.dumps({item.name: {"ask": item.ask} for item in extensions})
    return _models(listed, tuple(item.text for item in extensions))


def snapshot_models(manifest, backend):
    listed = manifest["extensions"]
    definitions = backend.extension_definitions() if listed else {}
    return _models(
        json.dumps(listed),
        tuple(
            definitions[f"{'@' if name == 'fuel' else ''}extensions/{name}.json"]
            for name in listed
        ),
    )


def canonical_model(path: Path, root: Path | None = None):
    """Identity of the definition that decides this document's canonical order."""
    return (
        ordered_manifest
        if kind_of(path) == "manifest"
        else ledger_models(root or ledger_of(path)).document(kind_of(path))
    )


def _error(path: str, error: ValidationError) -> ValueError:
    first = error.errors()[0]
    where = ".".join(str(part) for part in first["loc"])
    more = f" (and {error.error_count() - 1} more)" if error.error_count() > 1 else ""
    return ValueError(f"{path}:{where}: {first['msg']}{more}")


def check_document(path: Path, value: Any, root=None, *, model=None) -> None:
    """Validate one whole document against its model."""
    root = ledger_of(path) if root is None else root
    try:
        (model or ledger_models(root).document(kind_of(path) or "")).model_validate(
            value
        )
    except ValidationError as error:
        raise _error(
            str(Path(path).relative_to(root))
            if Path(path).is_relative_to(root)
            else Path(path).name,
            error,
        ) from None


def _render_canonical(item: Any, level: int, flat: bool) -> str:
    t = type(item)
    if t is str:
        return _ENCODE_STR(item)
    if item is None:
        return "null"
    if item is True:
        return "true"
    if item is False:
        return "false"
    if t is int:
        return str(item)
    if t is list or isinstance(item, list):
        if not item:
            return "[]"
        pad = _INDENTS[level] if level < 16 else "  " * level
        inner = _INDENTS[level + 1] if level + 1 < 16 else "  " * (level + 1)
        return (
            "[\n"
            + ",\n".join(
                inner
                + (
                    _ENCODE_STR(x)
                    if type(x) is str
                    else _render_canonical(x, level + 1, flat)
                )
                for x in item
            )
            + "\n"
            + pad
            + "]"
        )
    if t is dict or isinstance(item, dict):
        if not item:
            return "{}"
        if flat:
            for v in item.values():
                if isinstance(v, (dict, list)) and v:
                    break
            else:
                return _CANONICAL_ENCODER(item)
        pad = _INDENTS[level] if level < 16 else "  " * level
        inner = _INDENTS[level + 1] if level + 1 < 16 else "  " * (level + 1)
        parts = []
        for key, val in item.items():
            if key == "postings" and isinstance(val, list) and val:
                inner2 = _INDENTS[level + 2] if level + 2 < 16 else "  " * (level + 2)
                text = (
                    "[\n"
                    + ",\n".join(inner2 + _CANONICAL_ENCODER(x) for x in val)
                    + "\n"
                    + inner
                    + "]"
                )
            else:
                text = _render_canonical(val, level + 1, flat)
            key_text = _ENCODE_STR(key) if type(key) is str else _CANONICAL_ENCODER(key)
            parts.append(f"{inner}{key_text}: {text}")
        return "{\n" + ",\n".join(parts) + "\n" + pad + "}"
    return _CANONICAL_ENCODER(item)


def canonical_text(value: Any, *, flat: bool = True) -> str:
    """The canonical layout: two-space indentation and a final newline.

    Each posting, and (with ``flat``) each object that holds only plain values,
    sits on one line. A list of strings has one item per line.
    """
    native = _core_canonical_text()
    if native is not None:
        return native(value, flat=flat)
    return _render_canonical(value, 0, flat) + "\n"


def _serialize_with_parsed(
    path: Path, value: Any, root: Path | None = None, *, memo: ModelMemo | None = None
) -> tuple[str, Any, Any]:
    """Return ``(canonical_text, model_cls_or_None, parsed_or_None)``."""
    path = Path(path)
    kind = kind_of(path)
    if kind == "manifest":
        return (
            canonical_text(ordered_manifest(value), flat=False),
            ordered_manifest,
            None,
        )
    if kind is None:
        # Not a store document (a reconciliation record, for example): plain layout, no model.
        return canonical_text(value, flat=False), None, None
    root = ledger_of(path) if root is None else root
    models = ledger_models(root)
    model = models.document(kind)
    try:
        if memo is not None and kind == "expenses" and isinstance(value, list):
            text, parsed = memo.serialize_expenses(model, models.entry, value)
            return text, model, parsed
        parsed = model.model_validate(value)
    except ValidationError as error:
        raise _error(
            str(path.relative_to(root)) if path.is_relative_to(root) else path.name,
            error,
        ) from None
    return canonical(parsed), model, parsed


def serialize(path: Path, value: Any, root: Path | None = None) -> str:
    """The canonical bytes of one document, validated and in the model's key order."""
    path = Path(path)
    kind = kind_of(path)
    memo = (
        _model_memos.get((root or ledger_of(path)).resolve())
        if kind == "expenses"
        else None
    )
    return _serialize_with_parsed(path, value, root, memo=memo)[0]


def canonical(parsed: Any) -> str:
    """The canonical bytes of a document the models have already validated."""
    return canonical_text(parsed.model_dump(by_alias=True))


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        if path.exists():
            temporary.chmod(stat.S_IMODE(path.stat().st_mode))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def dump(path: Path, value: Any, root: Path | None = None) -> None:
    """Validate a whole document against its model and write it canonically."""
    path = Path(path)
    kind = kind_of(path)
    memo = _model_memos.get((root or ledger_of(path)).resolve()) if kind else None
    if memo and memo.unchanged(path, value, root=root):
        return  # already validated, canonical and byte-identical; no write
    text, model_cls, parsed = _serialize_with_parsed(path, value, root, memo=memo)
    write_text(path, text)
    if kind:
        _invalidate_readonly((root or ledger_of(path)).resolve())
    if memo is not None:
        # serialize validated this whole document and produced its canonical
        # bytes. Reuse that exact verdict; external byte changes still miss it.
        raw = text.encode("utf-8")
        memo.canonical_cache[path] = (model_cls, raw)
        try:
            st = _file_stat(path)
        except OSError:
            st = None
        if st is not None:
            with memo.lock:
                memo.canonical_stats[path] = (st, raw)
                if kind != "manifest" and parsed is not None:
                    memo.file_cache[path] = (st, model_cls, text, parsed, None)


def store_paths(root: Path = ROOT) -> list[Path]:
    return [
        root / "data/accounts.json",
        *sorted((root / "data/expenses").glob("*.json")),
        root / "data/forecast.json",
        root / "data/card-statements.json",
        *(
            [root / "data/recurring-settings.json"]
            if (root / "data/recurring-settings.json").exists()
            else []
        ),
        *([root / "data/trash.json"] if (root / "data/trash.json").exists() else []),
    ]


def settings_paths(root: Path) -> list[Path]:
    """The ledger files that decide how the store is read: ledger.json and the ledger's own extensions."""
    folder = root / "extensions"
    return [
        root / "ledger.json",
        *(sorted(folder.glob("*.json")) if folder.is_dir() else []),
    ]


def copy_settings(source: Path, target: Path) -> None:
    """Copy ledger.json and the ledger's extensions into a scratch ledger."""
    import shutil

    for path in settings_paths(source):
        destination = target / path.relative_to(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)


@lru_cache(maxsize=1)
def currency_codes() -> frozenset[str]:
    return frozenset(read_json(APPLICATION_ROOT / "schema/currencies.json"))


# A commodity directive the journal can hold: a symbol, or an amount that shows the symbol's
# style with "." as its decimal mark, since every amount the journal writes uses ".". hledger
# reads "1.000,00 INR" or "1,000 INR" as declaring "," and then misreads every amount, and it
# refuses a number without a decimal mark or an unquoted symbol with a digit.
_SYMBOL = r'"[^"\r\n]+"|[^\s\d"\-.,;]+'
_STYLE = r"-?\d+(?:,\d+)*\.\d*"
_DIRECTIVE = re.compile(
    rf"(?P<alone>{_SYMBOL})|(?P<before>{_SYMBOL}) ?{_STYLE}|{_STYLE} ?(?P<after>{_SYMBOL})"
)


def bare_symbol(symbol: str) -> bool:
    """A commodity symbol hledger reads unquoted: letters, or currency signs such as $."""
    import unicodedata

    return bool(symbol) and (
        symbol.isalpha() or all(unicodedata.category(ch) == "Sc" for ch in symbol)
    )


def commodity_symbol(directive: str) -> str:
    """The symbol a commodity directive declares, or ValueError with what to write instead."""
    found = (
        _DIRECTIVE.fullmatch(directive.strip())
        if "\n" not in directive and "\r" not in directive
        else None
    )
    symbol = next(
        (value for value in (found.groupdict().values() if found else ()) if value),
        None,
    )
    if symbol and (symbol.startswith('"') or bare_symbol(symbol)):
        return symbol.strip('"')
    raise ValueError(
        f"Commodity directive {directive!r} must be one symbol (quoted when it holds anything but letters "
        'or currency signs), or an amount with "." as its decimal mark, such as 1,000.00 INR'
    )


def commodity_directive(code: str) -> str:
    """The directive that declares ``code``: bare when hledger reads it bare, otherwise quoted."""
    return code if bare_symbol(code) else json.dumps(code, ensure_ascii=False)


def commodities(declarations: dict) -> set[str]:
    """The declared commodity symbols; ValueError for a directive the journal can't hold."""
    return {commodity_symbol(directive) for directive in declarations["commodities"]}


def points_codes(accounts):
    return {
        metadata["currency"]
        for metadata in accounts.values()
        if metadata.get("kind") == "points"
    }


def extension_mismatch(
    documents: dict[Path, Any], root: Path, listed: list[str]
) -> None:
    """Entries whose extension groups don't match ledger.json, counted, with what to run."""
    held, differing, names = Counter(), 0, set()
    listed_tuple = tuple(listed)
    listed_len = len(listed_tuple)
    listed_set = set(listed_tuple)
    for path, document in documents.items():
        if path.parent.name == "expenses":
            items = document
        elif path.name == "trash.json":
            items = [item.get("entry", {}) for item in document]
        else:
            continue
        for entry in items:
            groups = entry.get("extensions") if isinstance(entry, dict) else None
            if not isinstance(groups, dict):
                continue
            if listed_len == 0:
                if not groups:
                    continue
            elif len(groups) == listed_len and tuple(groups) == listed_tuple:
                continue
            differing += 1
            names |= groups.keys() ^ listed_set
            for name in groups.keys() - listed_set:
                held[name] += groups[name] is not None
    for name in sorted(held):
        if held[name]:
            raise ValueError(
                f'{held[name]} entries hold values of the extension "{name}", which ledger.json does not list. '
                "List it again, or clear those values first."
            )
    if differing:
        raise ValueError(
            f"{differing} entries have extension groups that differ from ledger.json; run make extension-update "
            "NAME=" + (sorted(names)[0] if names else "<name>")
        )


def validate(
    documents: dict[Path, Any],
    root: Path = ROOT,
    *,
    manifest=None,
    models=None,
    prevalidated: dict[Path, Any] | None = None,
) -> dict[Path, Any]:
    """Validate every document against the models, then the checks that span documents.

    Returns each document's validated model, so a caller can serialise it (``canonical``)
    without validating it again."""
    manifest = read_manifest(root) if manifest is None else manifest
    models = ledger_models(root) if models is None else models
    extension_mismatch(documents, root, list(manifest["extensions"]))
    parsed = {}
    memo = _model_memos.get(root.resolve())
    for path, document in documents.items():
        if path.name == "ledger.json":
            continue
        if prevalidated is not None and path in prevalidated:
            parsed[path] = prevalidated[path]
            continue
        kind = kind_of(path)
        try:
            parsed[path] = (
                memo.validate(
                    models.document(kind),
                    document,
                    entries_model=models.entry if kind == "expenses" else None,
                )
                if memo
                else models.document(kind).model_validate(document)
            )
        except ValidationError as error:
            raise _error(str(path.relative_to(root)), error) from None
    accounts = documents[root / "data/accounts.json"]
    declared_commodities = commodities(accounts)
    for name, metadata in accounts["accounts"].items():
        if (
            metadata.get("currency")
            and metadata["currency"] not in declared_commodities
        ):
            raise ValueError(f"{name}: account currency is not a declared commodity")
    declarations = accounts["accounts"]
    points = points_codes(declarations)
    if any(
        meta.get("kind") != "points" and meta.get("currency") in points
        for meta in declarations.values()
    ):
        raise ValueError(
            "A points code must be distinct from other account commodities"
        )
    codes = currency_codes()
    ids: dict[str, Path] = {}
    actual: dict[str, dict[str, Any]] = {}
    for path, document in documents.items():
        kind = kind_of(path)
        if kind in ("manifest", "accounts", "recurring-settings", "trash"):
            continue
        if kind == "expenses" and not _YEAR_FILE.fullmatch(path.name):
            raise ValueError(f"Not a calendar-year filename: {path.name}")
        previous = ""
        for entry in document:
            identity = entry["id"]
            if identity in ids:
                raise ValueError(f"Duplicate id {identity}: {ids[identity]} and {path}")
            ids[identity] = path
            if kind == "expenses":
                actual[identity] = entry
            if kind == "card-statements":
                if entry["start"] > entry["end"]:
                    raise ValueError(f"{identity}: statement start is after end")
                if entry["end"] < previous:
                    raise ValueError(
                        f"{path.name}: statements out of end-date order at {identity}"
                    )
                previous = entry["end"]
                continue
            for posting in entry["postings"]:
                metadata = declarations.get(posting["account"], {})
                currency = metadata.get("currency")
                if points:
                    unit = posting["commodity"]
                    cost = posting["cost"]
                    assertion = posting["assert"]
                    if cost and cost["commodity"] in points:
                        raise ValueError(
                            f"{identity}: points cannot be a cost currency"
                        )
                    if unit in points:
                        if kind == "forecast":
                            raise ValueError(
                                f"{identity}: recurring rules cannot include points"
                            )
                        quantity = Decimal(posting["amount"])
                        if quantity != quantity.to_integral_value() or (
                            assertion and Decimal(assertion["amount"]) % 1
                        ):
                            raise ValueError(
                                f"{identity}: points postings and balances must use whole points"
                            )
                        if metadata.get("kind") != "points" and posting[
                            "account"
                        ] not in (
                            "Income:Rewards",
                            "Expenses:Points Expired",
                            "Equity:Opening Balances",
                        ):
                            raise ValueError(
                                f"{identity}: points must use a points account or its rewards, expiry or opening counterpart"
                            )
                        if cost and (
                            metadata.get("kind") != "points"
                            or quantity >= 0
                            or cost["commodity"] not in codes
                        ):
                            raise ValueError(
                                f"{identity}: only outgoing points can have a cost in money"
                            )
                if not currency:
                    continue
                unit_holding = (
                    metadata.get("kind") == "investment"
                    and posting["commodity"] not in codes
                )
                if posting["commodity"] != currency and not unit_holding:
                    raise ValueError(
                        f"{identity}: {posting['account']} must use its account currency {currency}, got {posting['commodity']}"
                    )
                if (
                    unit_holding
                    and Decimal(posting["amount"]) != 0
                    and (
                        not posting["cost"] or posting["cost"]["commodity"] not in codes
                    )
                ):
                    raise ValueError(
                        f"{identity}: investment units need a cost in a currency"
                    )
                assertion = posting["assert"]
                if (
                    assertion
                    and assertion["commodity"] != currency
                    and not (
                        metadata.get("kind") == "investment"
                        and assertion["commodity"] not in codes
                    )
                ):
                    raise ValueError(
                        f"{identity}: assertion must use its account currency {currency} or investment units"
                    )
            if kind == "expenses":
                if entry["date"][:4] != path.stem:
                    raise ValueError(
                        f"{identity}: date {entry['date']} does not belong in {path.name}"
                    )
                if entry["date"] < previous:
                    raise ValueError(f"{path.name}: dates out of order at {identity}")
                previous = entry["date"]
            else:
                from recurring import occurrence, simple_payment, period_for

                if occurrence(entry) != entry["date"]:
                    raise ValueError(
                        f"{identity}: schedule.from must agree with anchor-day"
                    )
                if entry["amount"] == "varies" and not simple_payment(
                    entry, declarations
                ):
                    raise ValueError(
                        f"{identity}: only simple two-posting payments in one currency can vary"
                    )
                bill = entry["bill"]
                if bill and period_for(entry, bill["occurrence"]) != bill["occurrence"]:
                    raise ValueError(
                        f"{identity}: bill must name the current occurrence"
                    )

    rules = {r["id"]: r for r in documents.get(root / "data/forecast.json", [])}
    for identity, entry in actual.items():
        if entry["rule"] and entry["rule"]["id"] not in rules:
            raise ValueError(f"{identity}: rule link must name an existing rule")
        for link in entry["possible-duplicate-of"]:
            if link["id"] not in actual:
                raise ValueError(
                    f"{identity}: duplicate link must name an existing, greater actual entry ID"
                )
    trash = documents.get(root / "data/trash.json", [])
    trashed = {item["entry"]["id"] for item in trash}
    if len(trashed) != len(trash) or trashed & actual.keys():
        raise ValueError("Trash entries must be unique and absent from the ledger")
    if len({item["id"] for item in trash}) != len(trash):
        raise ValueError("Trash operation IDs must be unique")
    stored_paths = set()
    for item in trash:
        originals = [file["original"] for file in item["files"]]
        kept = [file["path"] for file in item["kept"]]
        sources = {
            source
            for source in item["entry"]["evidence"]
            if source.startswith("Bills/")
        }
        if (
            len(set(originals + kept)) != len(originals + kept)
            or set(originals + kept) != sources
        ):
            raise ValueError("Trash evidence must map every Bills source exactly once")
        for file in item["files"]:
            if (
                not file["stored"].startswith("data/trash-files/" + item["id"] + "/")
                or ".." in Path(file["original"]).parts
                or file["stored"] in stored_paths
            ):
                raise ValueError("Trash files must stay inside their operation folder")
            stored_paths.add(file["stored"])
        if any(".." in Path(source).parts for source in kept):
            raise ValueError("Kept Trash evidence must stay inside Bills")
    for rule in rules.values():
        evidence = [
            *((rule["origin"] or {}).get("entry-ids", [])),
            *((rule["removal"] or {}).get("entry-ids", [])),
        ]
        if any(
            identity not in actual and identity not in trashed for identity in evidence
        ):
            raise ValueError(
                f"{rule['id']}: rule evidence must name existing actual entries"
            )
    return parsed


_REAL_VALIDATE = validate
_REAL_LEDGER_MODELS = ledger_models
_REAL_READ_JSON = read_json


def _store_unpatched() -> bool:
    return (
        validate is _REAL_VALIDATE
        and ledger_models is _REAL_LEDGER_MODELS
        and read_json is _REAL_READ_JSON
    )


def load(root: Path = ROOT) -> dict[Path, Any]:
    return load_parsed(root)[0]


def _stat_entry(path: Path) -> tuple:
    try:
        s = os.stat(path)
        followed = True
    except OSError:
        s = os.lstat(path)
        followed = False
    return (
        path,
        followed,
        s.st_dev,
        s.st_ino,
        s.st_size,
        s.st_mtime_ns,
        s.st_ctime_ns,
        s.st_mode,
    )


def _builtin_extension_paths() -> list[Path]:
    folder = m.BUILT_IN_EXTENSIONS
    return sorted(folder.glob("*.json")) if folder.is_dir() else []


def _readonly_signature(root: Path, paths: list[Path]) -> tuple:
    all_paths = [*paths, *settings_paths(root), *_builtin_extension_paths()]
    return tuple(_stat_entry(path) for path in all_paths)


def load_readonly(root: Path = ROOT) -> dict[Path, Any]:
    """Return cached, validated read-only store documents keyed by file stats.

    Callers MUST NOT mutate the returned documents or nested entries/postings.
    Use ``load`` for any code path that modifies documents.
    """
    root = Path(root)
    require_live(root / "data/accounts.json")
    cacheable = _store_unpatched()
    try:
        paths = store_paths(root)
        sig = _readonly_signature(root, paths) if cacheable else None
    except OSError:
        sig = None
    key = (root, root.resolve())
    if sig is not None:
        with _READONLY_LOCK:
            hit = _READONLY_CACHE.get(key)
            if hit is not None and hit[0] == sig:
                _READONLY_CACHE.move_to_end(key)
                return hit[1]
    documents, _ = load_parsed(root, readonly=True)
    if sig is not None:
        try:
            after_sig = _readonly_signature(root, store_paths(root))
        except OSError:
            after_sig = None
        if after_sig == sig:
            with _READONLY_LOCK:
                _READONLY_CACHE[key] = (sig, documents)
                _READONLY_CACHE.move_to_end(key)
                while len(_READONLY_CACHE) > _READONLY_MAX:
                    _READONLY_CACHE.popitem(last=False)
    return documents


def file_signature(paths):
    """Identify atomic replacements and in-place edits without reading document bodies."""
    return tuple(
        (path, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
        for path in paths
        for s in [path.stat()]
    )


def store_signature(root: Path, paths=None):
    """The typed store files, manifest and selected extension definitions."""
    paths = store_paths(root) if paths is None else paths
    return ledger_models(root), file_signature([*paths, root / "ledger.json"])


def load_parsed(
    root: Path = ROOT, *, readonly: bool = False
) -> tuple[dict[Path, Any], dict[Path, Any]]:
    """The validated documents and their models (``validate``'s result).

    When ``readonly=True``, callers must not mutate the returned documents; this
    allows ``ModelMemo`` to share already-parsed dicts for unchanged files.
    """
    manifest = read_manifest(root)
    paths = store_paths(root)
    memo = _model_memos.get(root.resolve()) if _store_unpatched() else None
    if not memo:
        documents = {path: read_json(path) for path in paths}
        parsed = validate(documents, root, manifest=manifest)
        return documents, parsed
    models = ledger_models(root)
    sig_entries = file_signature([*paths, root / "ledger.json"])
    stamp = (models, sig_entries)
    stat_by_path = {entry[0]: entry[1:] for entry in sig_entries[:-1]}
    documents: dict[Path, Any] = {}
    prevalidated: dict[Path, Any] = {}
    missed: list[tuple[Path, tuple[int, int, int, int], Any, str]] = []
    with memo.lock:
        validated_sig = memo.validated_sig
        file_cache = memo.file_cache
        for path in paths:
            model_cls = models.document(kind_of(path) or "")
            path_stat = stat_by_path[path]
            cached = file_cache.get(path)
            if cached is not None and cached[0] == path_stat and cached[1] is model_cls:
                # Duplicate JSON keys and model validation already passed for this exact file stat.
                if readonly:
                    doc_value = cached[4]
                    if doc_value is None:
                        doc_value = json.loads(cached[2])
                        file_cache[path] = (
                            cached[0],
                            cached[1],
                            cached[2],
                            cached[3],
                            doc_value,
                        )
                    documents[path] = doc_value
                else:
                    documents[path] = json.loads(cached[2])
                prevalidated[path] = cached[3]
            else:
                missed.append((path, path_stat, model_cls, ""))
    if not missed and validated_sig == stamp:
        return documents, prevalidated
    filled_missed: list[tuple[Path, tuple[int, int, int, int], Any, str]] = []
    for path, path_stat, model_cls, _ in missed:
        raw_bytes = read_bytes(path)
        documents[path] = read_json(path, raw=raw_bytes)
        filled_missed.append((path, path_stat, model_cls, raw_bytes.decode("utf-8")))
    parsed = validate(
        documents, root, manifest=manifest, models=models, prevalidated=prevalidated
    )
    if store_signature(root, paths) == stamp:
        with memo.lock:
            for path, path_stat, model_cls, raw_text in filled_missed:
                # Keep an isolated parsed copy for readonly hits when this call
                # returned a mutable document to its caller.
                cached_doc = documents[path] if readonly else None
                memo.file_cache[path] = (
                    path_stat,
                    model_cls,
                    raw_text,
                    parsed[path],
                    cached_doc,
                )
            memo.validated_sig = stamp
    return documents, parsed


def entries(documents: dict[Path, Any]) -> list[dict[str, Any]]:
    # Sorting only the date preserves the original sequence among same-day entries.
    return sorted(
        (
            entry
            for path in sorted(p for p in documents if p.parent.name == "expenses")
            for entry in documents[path]
        ),
        key=lambda e: e["date"],
    )


def empty_entry(root: Path = ROOT, **values: Any) -> dict[str, Any]:
    """A format 2 entry with every field empty, then ``values`` (by store name, kebab-case)."""
    entry = {
        "id": None,
        "date": None,
        "status": "confirmed",
        "description": None,
        "evidence": [],
        "statement": None,
        "references": None,
        "classification": None,
        "original-amount": None,
        "reimbursement": None,
        "excluded-from-estimate": None,
        "extensions": ledger_models(root).empty_extensions(),
        "rule": None,
        "possible-duplicate-of": [],
        "notes": [],
        "postings": [],
    }
    unknown = set(values) - set(entry)
    if unknown:
        raise ValueError("Unknown entry fields: " + ", ".join(sorted(unknown)))
    entry.update(values)
    return entry


def posting(
    account: str,
    amount: str,
    commodity: str,
    *,
    cost: dict | None = None,
    assertion: dict | None = None,
    notes: list[str] | None = None,
) -> dict[str, Any]:
    """A format 2 posting with every field present."""
    return {
        "account": account,
        "amount": amount,
        "commodity": commodity,
        "cost": cost,
        "assert": assertion,
        "notes": notes or [],
    }


def format_store(root):
    """Stage the canonical representation of the selected format 2 store."""
    from ledger_lock import ledger_lock
    from setup_writes import documents_at, plan_setup
    from write_commands import store_versions
    from write_format2 import WriteInputs

    read_manifest(root)
    with ledger_lock(root):
        inputs = WriteInputs(lambda: store_versions(root))
        documents = {path: read_json(path) for path in store_paths(root)}
        manifest = root / "ledger.json"

        def persist(candidates):
            validate(candidates, root)
            inputs.check()
            for path, document in candidates.items():
                dump(path, document, root)
            return len(candidates)

        native = plan_setup(
            root,
            "format",
            documents | {manifest: read_json(manifest)},
            versions=inputs.read,
            expected=inputs.expected,
        )
        if native:
            return native(lambda plan: persist(documents_at(root, plan)))
        for path, document in documents.items():
            if path.parent.name == "expenses" and isinstance(document, list):
                document.sort(key=lambda entry: entry["date"])
            elif path.name == "card-statements.json" and isinstance(document, list):
                document.sort(key=lambda statement: statement["end"])
        return persist(documents | {manifest: read_json(manifest)})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--format", action="store_true", help="Rewrite all store files canonically"
    )
    parser.add_argument(
        "--root", type=Path, default=ROOT, help="Ledger repository root"
    )
    args = parser.parse_args()
    if args.format:
        print(f"Formatted {format_store(args.root.resolve())} JSON store files")
    else:
        load(args.root)


if __name__ == "__main__":
    main()
