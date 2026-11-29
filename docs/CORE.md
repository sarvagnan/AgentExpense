# Rust core

- `core/agentexpense-core` owns the pure format 2 types, validation, decimal
  arithmetic and read indexes. It takes its inputs from the caller and has no
  filesystem access, global state or Python types.
- `core/agentexpense-store` reads a format 2 directory and the application's
  built-in definitions and currency catalog. It builds a snapshot after the
  document and cross-document checks pass.
- `core/agentexpense-py` builds the development wheel with PyO3 and maturin.
  CI exercises it on macOS arm64 and Linux x86_64.

## Format 2 parity

The first port, `canonical_text`, lets CPython encode JSON scalars and uses
Rust to lay out their exact spellings in key order with a final newline.
Fixture tests compare bytes in both layout modes, including the audit records.

The loader mirrors `store.load`, the models in `store_models.py` and
`ledger_manifest.read_manifest`. The model types use serde for wire values,
with strict decoding that tracks the document, array indexes and field names
through aliases, discriminated statements and ledger-specific extensions.
Compare accepted values to the Python values and compare rejections at the
same field, or containing record for model-level checks. Historical quirks,
including manifest normalization and extension definition parsing, follow
Python. The native JSON reader rejects lone surrogate escapes and non-finite
constants that Python accepts in some settings. Snapshot loading ends after
document and cross-document validation.

Monetary values use a signed integer coefficient and explicit decimal scale.
The coefficient grows with the input. Stored text is preserved, including
trailing zeros and negative zero. Posting balance counts total costs in the
cost commodity with the posting's sign, and unit costs as price times
quantity. The compatibility reducers use Python's half-even contexts, at 200
significant digits for posting balance and 28 for account balance reads.
Balance residues use Python's decimal string spelling. Account and running
balances use fixed decimal strings.

## Snapshot and projections

With the application's `scripts/ledger` on the Python import path,
`agentexpense_core.load_snapshot(root)` returns an immutable snapshot. Its
`signature` is the key from `store.store_signature(root)`, including the
composed Python model and file identities. The binding checks the key before
and after reading, and raises `SnapshotChanged` across a revision change.
A caller still coordinates with writers when building a committed view.
`documents()`, `manifest()` and `extension_definitions()` expose plain
document values. Projection results are fresh Python values on each call.

| Rust snapshot method | Python behavior it reproduces |
|---|---|
| `entries()`, `entry(id)` | `store.entries` in stable date order and the ID selection in `rules_service.from_entry` and `review_lookup.ReviewLookup.entry` |
| `account_metadata(name)`, `list_accounts(…)` | Account declarations selected by `currency_settings.account_details` and the scoped alias list from `lookups.LookupStore.list_accounts` |
| `account_balance(name, code)`, `balances()`, `commodity_balances()` | The raw posting sum used for `currency_settings.account_details` and `confirmed_balances.failures`, grouped by account and commodity or by commodity alone |
| `posting_history(name)`, `histories()`, `balances_on(name, day)` | Posting order and running sums from `confirmed_balances.failures` and the account selection in `confirmed_balances.correction_locks`. Date queries return the last balance through that day |
| `rule_list()`, `match_inputs()` | Forecast order and `next_due` from `rules_service._snapshot`, plus the exact input tuple from `rules_service.match_inputs` |

The server uses the wheel when it imports and `EXPENSES_CORE` is unset or
different from `0`. Account details and rule previews share a native snapshot
per store signature. Review entry lookup over MCP uses the grant's pinned
store revision. These endpoints return the JSON bytes produced by Rust.
Python handles Add and Review account alias searches, grants, Review audit
overlays and cursor and receipt rules. The direct adapters retain their
Python object caches for tool callers. A store revision change during a native
load falls back to Python silently. Other native read errors log their
exception class before falling back.
`make doctor` reports whether the optional wheel is enabled.

## Build and test

Use the exact stable Rust toolchain in `rust-toolchain.toml`, maturin 1.16.0,
the Python interpreter pinned by the server, and uv. Provision the server
dependencies in its uv environment and fetch the crates in `core/Cargo.lock`
before working offline.

```sh
make core
AGENTEXPENSE_REQUIRE_CORE=1 make test-core
cargo fmt --manifest-path core/Cargo.toml --all --check
PYO3_USE_ABI3_FORWARD_COMPATIBILITY=1 \
  PYO3_PYTHON="$PWD/review-dashboard/server/.venv/bin/python" \
  cargo clippy --locked --offline --manifest-path core/Cargo.toml --workspace -- -D warnings
```

`make core` builds an optimized wheel in `core/target/wheels/` and installs it
for development in the server's uv environment. A `.pth` file adds the
wheel's directory to the interpreter's import path, leaving `uv.lock` intact.
The wheel uses the CPython 3.14 stable ABI, with PyO3's forward compatibility
setting for the server's CPython 3.15 interpreter.

`make test-core` runs workspace tests and Python parity tests for all checked-in
ledgers, a generated large ledger and validator mutations. The Python tests
skip if the wheel is missing. CI sets `AGENTEXPENSE_REQUIRE_CORE=1` to require
it. The ordinary server suite exercises both backends when the wheel is installed.

## Benchmark

`make bench-reads ARGS="--fixture both --entries 4500 --repeats 20"` compares
HTTP requests and in-process lookup tool calls in milliseconds. The writer
holds the real ledger lock for a controlled interval before atomically
replacing an unchanged document. Account alias rows use Python.

```sh
make core
make bench-core
make bench-core ARGS="--fixture asha --repeats 20"
make bench-core ARGS="--fixture large --entries 700 --repeats 7"
```

The full command runs Asha and the default 4,500-entry generator target, with
20 repetitions per operation. Cold timings include a fresh validated load
with a warm filesystem cache. Warm timings reuse a loaded snapshot, including
conversion to Python values. Peak RSS includes the Python interpreter and
imports and is measured in separate processes for each language and phase.

| Local workload | Python p50 / p95 | Rust p50 / p95 |
|---|---:|---:|
| Asha, cold load | 7.061 / 45.337 ms | 3.559 / 41.828 ms |
| Asha, warm account aliases | 0.124 / 0.127 ms | 0.021 / 0.023 ms |
| Generated, 2,002 entries, cold load | 111.575 / 226.890 ms | 149.375 / 257.267 ms |
| Generated, 2,002 entries, warm account aliases | 2.148 / 4.427 ms | 0.044 / 1.087 ms |
| Generated, 2,002 entries, warm full entry list | 0.581 / 0.845 ms | 20.172 / 57.546 ms |

The generated sample used seven repetitions. These timings came from a
shared Mac under load. Large warm return values can spend more time
materializing Python objects than the Python reference takes to reuse
existing objects.

## Release distribution decision

When the server starts using the core, prefer CI-built stable-ABI wheels
attached to the release for macOS arm64 and Linux x86_64. CI can test the exact
artifacts that owners install, keeping build tools off servers. Release
packaging is deferred.

## SQLite rehearsal

Format 2 remains authoritative. With the development wheel installed, set
`EXPENSES_STORE_READS=sqlite` to use the SQLite shadow for Account details,
Rule from entry and Review entry over MCP. `make doctor` reports the selected
read source. The shadow is stored under `drafts/format2-shadow-v1.sqlite3`.
Live reads compare file identities before refreshing under the ledger lock.
The live account and rule projections can reuse a current shadow after a
price-only change. Exact exports and sealed grants require current price rows.
Review grants use a sealed shadow that the server prepares for the read-only
lookup process. Cache keys include the database identity and only the change
numbers the projected result depends on.

On a disposable copy, run `make rehearse-sqlite LEDGER_DIR=/path/to/copy` to
check the database, export the documents and compare their bytes. The command
prints counts and timings. `make bench-reads` reports the shadow build time and
size, and compares cold, warm, price-only and held-save reads across the three
sources. The cold comparison includes separate timings for a live shadow
refresh and a first request against an already current shadow. It also times
the first account-details read after a checked edit and after a price-only
change. Use `BENCH_COMPARE_CHECKS=1 make bench-save` for the Python and Rust
checked-edit comparison alone. Both accept `ARGS="--fixture both --entries 4500 --repeats 20"`.

## Save checks

The shared commit gate uses the wheel for exact posting and balance assertion
checks, forecast validation, card and bank membership, and price coverage.
The candidate goes through the same Python model, audit and canonical-byte
checks, with Rust checking the store document evidence and Trash paths. Rust validates the forecast templates from the same
calendar expansion the journal uses. Save errors keep their existing Python
exception types, messages and refusal payloads.

A current baseline lets Rust check changed postings, affected statement
accounts and changed balance suffixes. The server advances the baseline only
at commit and invalidates its signature on rollback. If the wheel cannot run
the gate, one log line identifies the error class and that save uses the
Python checkers. The optional hledger check keeps its existing schedule.
