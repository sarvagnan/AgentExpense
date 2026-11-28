# Rust core

`core/agentexpense-core` holds shared ledger logic. It takes its inputs from
the caller and has no filesystem access, global state, or Python types.
`core/agentexpense-py` builds the Python extension with PyO3 and maturin.
CI builds and tests the wheel on macOS arm64 and Linux x86_64.

The first port is `store.canonical_text`. CPython encodes the input's JSON
scalars, including the spelling of numbers and escape sequences. Rust owns
the layout, preserves key order, and emits the final newline. Fixture tests
compare UTF-8 bytes with the Python formatter in both layout modes, including
all audit records. Keep Python and Rust byte-identical for existing data.

Format 2 stores money as decimal strings, which the formatter preserves
exactly. When porting arithmetic, use integer minor units with an explicit
decimal scale. Commodity display precision can differ from the precision of
stored prices and estimates.

## Build and test

Use the exact stable Rust toolchain in `rust-toolchain.toml`, maturin 1.16.0,
the Python interpreter pinned by the server, and uv. Provision the server
dependencies in its uv environment and fetch the crates in `core/Cargo.lock`
before working offline.

```sh
make core
make test-core
cargo fmt --manifest-path core/Cargo.toml --all --check
PYO3_USE_ABI3_FORWARD_COMPATIBILITY=1 \
  PYO3_PYTHON="$PWD/review-dashboard/server/.venv/bin/python" \
  cargo clippy --locked --offline --manifest-path core/Cargo.toml --workspace -- -D warnings
```

`make core` puts the wheel in `core/target/wheels/` and installs it in the
server project's uv environment for development. A `.pth` file adds the
wheel's own directory to the interpreter's import path. This keeps the exact
uv sync check passing and leaves `uv.lock` intact. The wheel uses the CPython
3.14 stable ABI. PyO3 0.25.1 uses its stable-ABI forward compatibility setting
when building with the server's CPython 3.15 interpreter.

`make test-core` runs the Rust unit tests and the Python parity tests. The
parity tests skip if the wheel is missing. `AGENTEXPENSE_REQUIRE_CORE=1` makes
that a failure and is set in CI. Keep the core checks separate from `make test`
while the server has no Rust dependency.

## Release distribution decision

When the server starts using the core, should installation download a prebuilt
wheel from the release or build from source? Prefer CI-built stable-ABI wheels
attached to the release for macOS arm64 and Linux x86_64. The release can test
and publish the exact artifacts that owners install, keeping build tools off
servers. Release packaging is deferred.
