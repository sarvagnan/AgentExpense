# Rust core

- `core/agentexpense-core` owns the pure ledger types, validation, decimal
  arithmetic, read indexes and pure write planning. It takes its inputs from the caller and has no
  filesystem access, global state or Python types.
- `core/agentexpense-store` keeps the ledger in SQLite: it opens the database,
  reads committed revisions and applies plans. It also reads the same documents
  as files (an export or a hand edit) with the
  application's built-in definitions and currency catalog.
- `core/agentexpense-dashboard` builds the dashboard's data files from a folder of
  documents: `dashboard.json`, `pending-transactions.json`, `add-patterns.json`,
  `fuel-log.json` and their compressed public copies. The browser's modules in
  `review-dashboard/scripts/` repeat some of its rules (recurring dates, payment
  accounts, currencies); `review-dashboard/tests/` compares both over the fixtures
  and `fixtures/page-data/`.
- `core/agentexpense-py` builds the wheel with PyO3 and maturin.
  CI exercises it on macOS arm64 and Linux x86_64.

## Document parity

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

The server needs the wheel, because every ledger it serves is in SQLite. Account
details and rule previews share a native snapshot per store revision. Review entry
lookup over MCP uses the grant's pinned store revision. These endpoints return the JSON bytes produced by Rust.
Python handles Add and Review account alias searches, grants, Review audit
overlays and cursor and receipt rules. The direct adapters retain their
Python object caches for tool callers. A store revision change during a native
load falls back to Python silently. Other native read errors log their
exception class before falling back.
`make doctor` and the server startup log report the installed core version,
and whether it matches the app.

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
it. The server suite always needs it.

## Benchmark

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

## Release wheels

`make install` and `make update` install the wheel on a matching release
checkout for macOS arm64 or Linux x86_64 with glibc 2.28 or newer. The release
workflow runs `make test-core` against each wheel before publishing it. Rust
and maturin are needed only to build a development wheel.

The installer looks up the checked-out tag on the configured GitHub remote.
It requires a published immutable release that resolves to the same commit,
checks the downloaded files against the GitHub asset digests, then checks the
wheel against `SHA256SUMS`. GitHub locks the tag and assets together when
the draft is published. This lets CI calculate the checksums after building
from the tag. Private GitHub releases can use a read-only `GH_TOKEN` supplied in
the environment, or the local wheel method.

For an offline install, get the wheel and the matching `SHA256SUMS` from the
trusted immutable release and keep them in the same folder. Preserve the
original wheel filename. The offline installer checks the wheel against that
local manifest, so keep the manifest from the verified release.

```sh
UV_OFFLINE=1 npm_config_offline=true \
  CORE_WHEEL=/absolute/path/to/agentexpense_core-X.Y.Z-cp314-abi3-macosx_11_0_arm64.whl \
  make install
```

Use the same variables with `make update`. An offline update also needs a local
Git remote with the release tags. Install or cache the locked dependencies
before going offline.

The server cannot open a ledger without a wheel. A failed update restores
the prior native installation from disk. `make install` gets the release's dashboard
page the same way; see [RELEASING.md](RELEASING.md#the-dashboard-page). On a development checkout, use
`make core` to select the development wheel.

## Save checks

Python composes the checks of a save: the typed models, identities and references,
exact balances, confirmed balances, card and bank membership, evidence paths and price
coverage. The store commits the plan only while the revision it was built on is current.
[SAVES.md](SAVES.md#checks-before-a-save) describes the order. The optional hledger
check runs afterwards in the background.

## Write commands

Each write family owns its typed commands and pure planner in
`core/agentexpense-core/src/commands/`. `plan(command, snapshot, context)`
returns a plan or a refusal with a code, message and optional details. The
caller supplies the clock, local save context, actor and allocated IDs.
The snapshot carries exact dependency versions, ledger documents and any
family-specific facts. A plan carries canonical-format document values,
ordered audit rows, evidence operations, optional exact text files, the commit
description and the operation receipt.

The PyO3 `plan_write` entry point returns a single-use plan or a refusal.
`scripts/ledger/ledger_writer.py` captures the revision and its dependency versions
under the ledger lock before it reads any input of the plan, then passes the inspected
plan to `WritePlan.apply_format3`. That call writes the documents, evidence, audit rows
and receipt in one SQLite transaction. A changed dependency refuses the whole save.
The time-limit planner checks approval against the preview, and the follow-up sweep
processes the approved items after the settings commit.

Statement summaries and membership use typed rows, reader reconciliation documents
keep their exact compatibility bytes, and filed uploads use the evidence intent
transaction.

Format 3 SQLite schema 3 keeps SHA-256 and size metadata in `review_objects`.
Each `evidence_files` row records the change that created it and the change
that retired it, so a revision token `<incarnation>-<number>` reads any path that
was live at that change. Retired bytes are linked into `.format3/review-evidence/`
under the evidence guard before the old path is unlinked. An attributed legacy
commit is linked by the audit row's `resolved_revision`, set when the row is
inserted. `format3_review.py history --change N` prints one change and its items.
Historical evidence bytes live at `.format3/review-evidence/<sha256>` and are
verified on lookup and publication. Ledger-local compatibility generations
hard-link verified filed and historical evidence on the same filesystem. App
writers replace or remove evidence paths and treat the bytes as immutable.
Readers hold a lease on their generation, and publication prunes older
generations once their readers finish. Offline snapshots keep independent
evidence bytes. A store with another schema is refused; `make upgrade-ledger` takes an
older one to this release's schema ([migrations](../migrations/README.md)).

### Write inventory

Paths name the documents as an export or a hand edit shows them; a save changes them in
`ledger.sqlite3`. **Audit** appends to `data/additions/<year>.jsonl`.
**Entries**, **rules**, **accounts**, and **statements** mean
`data/expenses/<year>.json`, `data/forecast.json`, `data/accounts.json`, and
`data/card-statements.json` respectively. The table groups entry points that
share a writer. Queue and session changes appear where they accompany a
durable write or drive a later one.

| Family and entry point | Files written and audit event | Commit format | Main refusals |
| --- | --- | --- | --- |
| W1 Add via draft Save or Hand Add, `Worker.process` → `Transaction.apply` | Entries, optional accounts/rules, `Bills/<day>/` evidence, audit `draft:added` and optional `rule:bill-paid` | [Dashboard Add](../AGENTS.md) with typed words, saved time, payment, consent, evidence, questions, doubts and agent or hand attribution | Stale prepared form, input/schema, account consent, evidence collisions, posting/confirmed balance and checked commit |
| W1 `scripts/ledger/add_entry.py` | One entry year | Works on an open hand edit; `make commit` saves it | Entry ID/shape/date, undeclared account, evidence path, strict/confirmed balance |
| W1 Entry Corrections route and `make correct` → `corrections.apply` | Entry years, linked rules, optional accounts, filed or moved evidence, audit `correction` | [Dashboard Edit](../AGENTS.md), including fields, reason, rule, evidence and operation | ID/hash or review pin, stale entry, no change, linked statement/account consent, evidence, balance or verification |
| W1 Receipt worker auto-apply and Receipt Choice → `receipts.choose` → correction | Same correction files, audit `correction` with receipt and choice, draft reading receipt | Edit with receipt-reader attribution | Outdated reading or version, totals/choice, statement/balance and normal correction refusals |
| W2 Draft Usual → worker Add, plus Add and statement rule effects | Entries/rules, optional accounts/evidence, audit `draft:added` or `statement`, optional `rule:bill-paid` | Ordinary Add or Reconcile message and rule/bill audit detail | Stale rule or occurrence, unsupported currency/account, missing consent, amount doubt without approval. Ambiguous statement links are left alone |
| W2 Rule operations route and `make rules`, `rules-backfill`, `rules-catch-up` → `rules_service.operate` | Rules, audit `rule`, operation receipt for create/edit/keep/remove, suggestion dismissal, pause/resume/end/restore, backfill and catch-up | `Rules: <action>`, Rule operation ID, Audit and actor | Request replay mismatch, invalid/stale rule, suggestion or review pin, wrong lifecycle or invalid forecast |
| W2 Draft Bill → worker and direct rule bill-saved/bill-removed operations | Rules, optional billed evidence, audit `rule:bill-saved` or `bill-removed`, draft result | Record bill message in [AGENTS.md](../AGENTS.md) for save, ordinary rule commit for remove | Fixed rule, missing/existing bill, invalid upload or draft, unchecked amount doubt |
| W3 Statement Apply and first-run statement import → `StatementTransaction.apply_statement` (card) | Filed PDF, `data/statements/*-reconciliation.json`, statements, entry years, optional accounts/rules, audit `statement` with optional `confirmed_entry_ids` and optional `rule:bill-paid` | `Reconcile <label> statement ending <end>`, matched/converted/added counts, `Confirmed: <ids or none>`, source, Statement marker and extraction attribution | Stale/unresolved checklist, already filed, unsafe evidence, printed totals, membership or checked commit |
| W3 Same Apply route and first-run import (balance-style) → `bank_statements.apply_bank` | Filed file, `data/statements/*-reconciliation.json`, statements, entry years including closing assertion, optional accounts/rules, audit `statement` with optional `confirmed_entry_ids` and optional `rule:bill-paid` | Reconcile message with matched/added/skipped counts, `Confirmed: <ids or none>`, source, Statement marker and reader attribution | Card Apply's consent and freshness gates, row dispositions, balance-chain and membership checks |
| W4 Retention Delete route or `make retention` → `Retention.operate` | Entries, Trash, rules and their links, exclusively owned evidence moved, audit `retention:deleted` | [Delete](../AGENTS.md) with entry, reason, rule, evidence, draft and actor | Stale entry, unknown addition time, closed window, filed statement/bank coverage, unsafe evidence |
| W4 Restore through retention operations/CLI | Trash, entry year at its saved position, rules/links and restored evidence, audit `retention:restored` or `restore-refused` | Restore or Refuse restore with saved context and entry/draft attribution | Missing/expired Trash item, collisions, new statement coverage (recorded refusal) |
| W4 Remove through retention operations/CLI and expiry sweep | `data/trash.json`, rule history links, exclusive evidence and Queue/statement folders, audit `retention:removed-for-good` | `Remove <count> entries for good via dashboard` with selected IDs, reason and draft | Invalid/missing selection or unsafe evidence paths |
| W4 Queue and statement discard/restore routes, retention CLI, saved-work expiry sweep | Draft and statement records and audit `retention:queue-trashed` or `queue-restored` | Discard or Restore Queue item with the retention trailer | Missing/already moved item, completed, active claim or save, replay mismatch |
| W4 Time limits through retention route or CLI | `ledger.json`, audit `retention:settings-changed`. The approved sweep uses the W4 commands above | `Change time limits via dashboard` with saved context, reason and operation | Invalid choices, missing or stale affected-item approval, replay mismatch |
| W5 Review Actions route → `review.apply` (resolve/followup, acknowledge, import, separate/merge) | Entry years, optional accounts/rules and moved evidence and audit `review-action` | `Review: <action>`, Review operation ID, Audit and decision count | Stale decision/merge candidates, replay mismatch, account/evidence/statement and balance guards |
| W5 Weekly issue Keep → `review_decisions.keep` | Audit `review-resolution` | `Keep as is after weekly review` | Closed or unavailable issue, invalid note/ID, replay mismatch |
| W5 Review attribution route | Audit `change`, without a diff, for a hand change imported from a ledger of JSON files that has no author | `Record earlier hand changes in the audit log` | Unavailable or already recorded change, invalid attribution |
| W5 Owner Explain/Reply → `review_followup.owner_message` | Audit `review-message`, optional `Bills/Reviews/` uploads, draft receipt | `Record owner message for weekly review` | Closed issue, invalid message/ID, missing/unsafe upload or replay mismatch |
| W5 Reviewer follow-up worker → `review_followup.turn` | Audit `review-message`. Retry/wait state stays in drafts | `Record weekly reviewer reply` | Stale/closed issue, duplicate/mismatched turn, review limit, invalid response, busy ledger |
| W5 Manual or scheduled weekly batches → `weekly_review_batch` and `audit.review` | Audit `review`/`rule-review`. Weekly also records carry events and `weekly-review-run:batch` | `Weekly review batch` | Stale scopes/suggestions, invalid/duplicate verdict, missing target/reviewer |
| W5 Weekly finish → `WeeklyReview.finish` | Audit `weekly-review-summary` when present and `weekly-review-run` completion | `Finish weekly review` | Busy ledger, invalid append, already finished replay |
| W5 Worker outcome flush → `OutcomeTransaction.apply_sqlite` (Add/receipt/statement failure, not-expense and receipt dismissal) | Audit `draft` with terminal outcome; draft/session pending markers | `Record dashboard draft outcome: <outcome>`, Audit ID, Draft and dashboard audit recorder attribution | Busy ledger defers flush. Mismatched audit ID, append or verification failure |
| W6 Rename via Settings name route → `currency_settings.update_name` | `ledger.json`, audit `change` (including same-name save) | `Change ledger name` with Draft marker | Blank/multiline name, checked commit |
| W6 Settings weekly-review schedule → `update_weekly_review` | `ledger.json` module settings, audit `change` | `Change weekly review schedule` with Draft marker | Malformed schedule, changed setup request or verification |
| W6 Default/account currency settings and `make set-default-currency` / `set-account-currency` | Default changes `ledger.json`. Account changes affect accounts, opening entries and possibly rules, audit `change` | `Change default currency to <code>` or `Change account <account> currency to <code>`, with a Draft marker from the dashboard | Unsupported currency, account in use or statement constrained, forecast/opening validation |
| W6 Dashboard account creation (including account for an interpreted statement) and `make add-account` | Accounts and commodity declarations, audit `change` | `Add <name> account (<currency>)`, with a Draft marker from the dashboard | Invalid name/kind/currency/reader, duplicate declaration or validation |
| W6 First run About and statement account creation → `first_run.save_about` / `add_account` | `ledger.json` or accounts, audit `change` for a save | `Set name and main currency in first run` or `Add <name> account (<currency>) in first run`, with Draft marker | Setup closed, invalid details, duplicate account |
| W6 First run Opening and `make opening-balances` | `ledger.json` start date, entry years and declarations as needed, audit `change` | `Record opening balances for <count> account(s) in first run`, with a Draft marker from the dashboard | Setup closed, invalid dates, balances, duplicate/unknown accounts, conflicting setup request or verification |
| W6 `make new-ledger` → `scripts/setup/new_ledger.py` | A SQLite store holding the manifest, main commodity and empty documents (`format3_create`), then the policy files | Change 1, `Create ledger from the AgentExpense template (app v<version>)`, no audit | Unsafe/nonempty destination, unsupported settings, missing native store, verification |
| W6 `make extension-update` → `extension_update.update` | Entry years and Trash groups. Commits the manifest and definition changes of the open hand edit through `hand_commit.commit`. Audit `change` for covered changes | `Update extension <name> via make extension-update` with listing, fields, count and actor | Covered pending changes, missing actor, illegal field/definition changes, stale before-images or verification |
| W6 Price update shell and `fetch_fund_navs.py` | `data/prices/mutual-funds.prices` without an audit event | `Add fund prices through <date>` | Invalid/missing source data, date/directive conflicts and failed fetch. Stale overlapping prices are skipped |
| W6 Hand changes → `make commit` | User-edited store, settings and evidence, including rule settings and the optional Fuel Log. Covered changes append audit `change` | Caller message supplied via `m=` | Wrong/missing actor, edited audit, a save since the hand edit opened, files the store does not keep, or failed verification |
| W6 `make format` → `store.py --format` | Canonical store documents and `ledger.json` of an open hand edit | `make commit` saves them | Invalid store/schema or lock/write failure |

Verification, journal/data rendering, agent run records, statement extraction
workspaces and source-local operator tools can update derived or runtime files.
Their independent writes are outside the financial transaction inventory.
Ledger upgrades are tracked separately.

### Testing a write

`review-dashboard/server/tests/write_case.py` runs one write on a copy of a fictional SQLite
ledger, with a fixed clock and IDs, and returns the saved files, audit lines, change messages and
result. Each family has a `test_write_<family>.py`. Call the entry point the app calls, and compare
with literal expected values. A write that must be refused names its message and code in
`refusals`; without it, a refusal fails the test. `failing_save` stops a save just before the store
writes. Cover retries and stale inputs too.
