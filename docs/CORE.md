# Rust core

- `core/agentexpense-core` owns the pure format 2 types, validation, decimal
  arithmetic, read indexes and pure write planning. It takes its inputs from the caller and has no
  filesystem access, global state or Python types.
- `core/agentexpense-store` reads a format 2 directory and the application's
  built-in definitions and currency catalog. It builds a snapshot after the
  document and cross-document checks pass and provides the write adapter.
- `core/agentexpense-py` builds the wheel with PyO3 and maturin.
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
`make doctor` and the server startup log report the installed core version,
whether it matches the app and which backend the server uses.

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

Format 2 uses Python if no wheel can be installed. A failed update restores
the prior native installation from disk. On a development checkout, use
`make core` to select the development wheel.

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

## Write commands

Each write family owns its typed commands and pure planner in
`core/agentexpense-core/src/commands/`. `plan(command, snapshot, context)`
returns a plan or a refusal with a code, message and optional details. The
caller supplies the clock, local save context, actor and allocated IDs.
The snapshot carries exact dependency versions, ledger documents and any
family-specific facts. A plan carries canonical-format document values,
ordered audit rows, evidence operations, optional exact text files, the commit
description and the operation receipt. Python's existing writer validates and
encodes format 2 documents and audit bytes.

The PyO3 `plan_write` entry point returns a single-use plan or a refusal.
Under the writer lock, capture the clean revision and dependency tokens before
reading any inputs used by the plan. Pass those tokens through
`WritePlan.apply_format2` and the final checked Python callback. Python-only
writes check the same initial tokens at the write boundary. The callback owns
the before-images, verification, evidence, audit append, receipt, commit and
recovery as one operation. A dependency conflict refuses the application.
Python fallback is available during planning and stops before the adapter call.
The SQLite write adapter is reserved for format 3. Both read selections use
format 2 for writes.

Setup, maintenance and time-limit saves use the planner when the wheel is
installed and `EXPENSES_CORE` is enabled. The time-limit planner checks approval against
the established preview, which still reads expiry, statement coverage and
entry origins in Python. The existing follow-up sweep processes the approved
items after the settings commit. The preview leaves Queue records untouched.
The writer checks the affected IDs again at apply time against the current clock
and Queue. Use `EXPENSES_CORE=0` for the Python reference.

Add, Edit and receipt-detail corrections also use the format 2 writer. Their
plans use the checked proposal, the locked ledger revision and pinned uploads.
Python retains input and balance checks, evidence path safety and recurring
payment effects. The terminal entry helper uses a staged plan for the same-day
insertion, keeping its full validation and atomic file replacement before a
separate hand commit. Its dependency tokens include the selected extension
definitions. Its dry run writes no entry file. Statement Apply prepares entries,
rule effects, audit rows and reconciliation before copying evidence or writing
documents. The checked callback rechecks the initial ledger, session and upload
tokens, then publishes through the saved-receipt boundary.

The SQLite dual-run harness covers Resolve, legacy Follow-up, Import, Separate,
Merge and statement Apply. It replays card and balance-style Apply plans,
including first-run imports, through the format 3 writer. Summaries and
membership use typed rows, reader reconciliation documents keep their exact
compatibility bytes, and filed uploads use the evidence intent transaction.
Terminal statement export and organization remain format 2 staging commands.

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
evidence bytes. Schema 2 stores are refused, not migrated, with a message that
names the rebuild: activate a fresh disposable copy from format 2.

### Format 2 write inventory

Paths are ledger-relative. **Audit** appends to `data/additions/<year>.jsonl`.
**Entries**, **rules**, **accounts**, and **statements** mean
`data/expenses/<year>.json`, `data/forecast.json`, `data/accounts.json`, and
`data/card-statements.json` respectively. Checked commits may regenerate the
ignored journal and queue publication. The tables group entry points that
share a writer. Queue and session changes appear where they accompany a
durable write or drive a later one.

| Family and entry point | Files written and audit event | Commit format | Main refusals |
| --- | --- | --- | --- |
| W1 Add via draft Save or Hand Add, `Worker.process` → `Transaction.apply` | Entries, optional accounts/rules, `Bills/<day>/` evidence, audit `draft:added` and optional `rule:bill-paid` | [Dashboard Add](../AGENTS.md) with typed words, saved time, payment, consent, evidence, questions, doubts and agent or hand attribution | Dirty ledger, stale prepared form, input/schema, account consent, evidence collisions, posting/confirmed balance and checked commit |
| W1 `scripts/ledger/add_entry.py` | One entry year | Stages for `make commit` in CLI use | Entry ID/shape/date, undeclared account, evidence path, strict/confirmed balance |
| W1 Entry Corrections route and `make correct` → `corrections.apply` | Entry years, linked rules, optional accounts, filed or moved evidence, audit `correction` | [Dashboard Edit](../AGENTS.md), including fields, reason, rule, evidence and operation | ID/hash or review pin, stale entry, no change, linked statement/account consent, evidence, balance or verification |
| W1 Receipt worker auto-apply and Receipt Choice → `receipts.choose` → correction | Same correction files, audit `correction` with receipt and choice, draft reading receipt | Edit with receipt-reader attribution | Outdated reading or version, totals/choice, statement/balance and normal correction refusals |
| W2 Draft Usual → worker Add, plus Add and statement rule effects | Entries/rules, optional accounts/evidence, audit `draft:added` or `statement`, optional `rule:bill-paid` | Ordinary Add or Reconcile message and rule/bill audit detail | Stale rule or occurrence, unsupported currency/account, missing consent, amount doubt without approval. Ambiguous statement links are left alone |
| W2 Rule operations route and `make rules`, `rules-backfill`, `rules-catch-up` → `rules_service.operate` | Rules, audit `rule`, operation receipt for create/edit/keep/remove, suggestion dismissal, pause/resume/end/restore, backfill and catch-up | `Rules: <action>`, Rule operation ID, Audit and actor | Dirty ledger, request replay mismatch, invalid/stale rule, suggestion or review pin, wrong lifecycle or invalid forecast |
| W2 Draft Bill → worker and direct rule bill-saved/bill-removed operations | Rules, optional billed evidence, audit `rule:bill-saved` or `bill-removed`, draft result | Record bill message in [AGENTS.md](../AGENTS.md) for save, ordinary rule commit for remove | Fixed rule, missing/existing bill, invalid upload or draft, unchecked amount doubt |
| W3 Statement Apply and first-run statement import → `StatementTransaction.apply_statement` (card) | Filed PDF, `data/statements/*-reconciliation.json`, statements, entry years, optional accounts/rules, audit `statement` with optional `confirmed_entry_ids` and optional `rule:bill-paid` | `Reconcile <label> statement ending <end>`, matched/converted/added counts, `Confirmed: <ids or none>`, source, Statement marker and extraction attribution | Dirty ledger, stale/unresolved checklist, already filed, unsafe evidence, printed totals, membership or checked commit |
| W3 Same Apply route and first-run import (balance-style) → `bank_statements.apply_bank` | Filed file, `data/statements/*-reconciliation.json`, statements, entry years including closing assertion, optional accounts/rules, audit `statement` with optional `confirmed_entry_ids` and optional `rule:bill-paid` | Reconcile message with matched/added/skipped counts, `Confirmed: <ids or none>`, source, Statement marker and reader attribution | Card Apply's consent and freshness gates, row dispositions, balance-chain and membership checks |
| W3 `scripts/statements/extract_statements.py` / `.mjs` (batch import preparation) | Extracted statements/transactions JSON at selected output | No commit or audit | Extraction/printed totals, malformed input or output |
| W3 `scripts/statements/organize_statement_pdfs.py` (manual batch preparation) | Moves source PDFs to `Bills/<period-end>/`, updates `data/statements/extracted.json` | Stages for manual commit | Duplicate destination, absent input or existing destination, unknown row source |
| W4 Retention Delete route or `make retention` → `Retention.operate` | Entries, Trash, rules and their links, exclusively owned evidence moved, audit `retention:deleted` | [Delete](../AGENTS.md) with entry, reason, rule, evidence, draft and actor | Stale entry, unknown addition time, closed window, filed statement/bank coverage, unsafe evidence |
| W4 Restore through retention operations/CLI | Trash, entry year at its saved position, rules/links and restored evidence, audit `retention:restored` or `restore-refused` | Restore or Refuse restore with saved context and entry/draft attribution | Missing/expired Trash item, collisions, new statement coverage (recorded refusal) |
| W4 Remove through retention operations/CLI and expiry sweep | `data/trash.json`, rule history links, exclusive evidence and Queue/statement folders, audit `retention:removed-for-good` | `Remove <count> entries for good via dashboard` with selected IDs, reason and draft | Invalid/missing selection or unsafe evidence paths |
| W4 Queue and statement discard/restore routes, retention CLI, saved-work expiry sweep | Draft and statement records and audit `retention:queue-trashed` or `queue-restored` | Discard or Restore Queue item with the retention trailer | Missing/already moved item, completed, active claim or save, dirty ledger, replay mismatch |
| W4 Time limits through retention route or CLI | `ledger.json`, audit `retention:settings-changed`. The approved sweep uses the W4 commands above | `Change time limits via dashboard` with saved context, reason and operation | Invalid choices, missing or stale affected-item approval, dirty ledger, replay mismatch |
| W5 Review Actions route → `review.apply` (resolve/followup, acknowledge, import, separate/merge) | Entry years, optional accounts/rules and moved evidence and audit `review-action` | `Review: <action>`, Review operation ID, Audit and decision count | Stale decision/merge candidates, replay mismatch, dirty ledger, account/evidence/statement and balance guards |
| W5 Weekly issue Keep → `review_decisions.keep` | Audit `review-resolution` | `Keep as is after weekly review` | Closed or unavailable issue, invalid note/ID, dirty ledger, replay mismatch |
| W5 Review attribution route and `audit.py record` → `audit.record` | Audit `change` for earlier hand commits | `Record earlier hand changes in the audit log` | Unavailable/off-main/already recorded commit, own audit line, invalid attribution, dirty ledger |
| W5 Owner Explain/Reply → `review_followup.owner_message` | Audit `review-message`, optional `Bills/Reviews/` uploads, draft receipt | `Record owner message for weekly review` | Closed issue, invalid message/ID, missing/unsafe upload, dirty ledger or replay mismatch |
| W5 Reviewer follow-up worker → `review_followup.turn` | Audit `review-message`. Retry/wait state stays in drafts | `Record weekly reviewer reply` | Stale/closed issue, duplicate/mismatched turn, review limit, invalid response, busy/dirty ledger |
| W5 Manual or scheduled weekly batches → `weekly_review_batch`, `audit.review` and terminal `audit.py review` | Audit `review`/`rule-review`. Weekly also records carry events and `weekly-review-run:batch` | `Weekly review batch`, or CLI `--message` (default `Review the dashboard audit log`) | Stale scopes/suggestions, invalid/duplicate verdict, missing target/reviewer, dirty ledger |
| W5 Weekly finish → `WeeklyReview.finish` | Audit `weekly-review-summary` when present and `weekly-review-run` completion | `Finish weekly review` | Busy/dirty ledger, invalid append, already finished replay |
| W5 Worker outcome flush → `OutcomeTransaction.apply_record` (Add/receipt/statement failure, not-expense and receipt dismissal) | Audit `draft` with terminal outcome; draft/session pending markers | `Record dashboard draft outcome: <outcome>`, Audit ID, Draft and dashboard audit recorder attribution | Dirty ledger defers flush. Mismatched audit ID, append or verification failure |
| W6 Rename via Settings name route → `currency_settings.update_name` | `ledger.json`, audit `change` (including same-name save) | `Change ledger name` with Draft marker | Blank/multiline name, dirty ledger, checked commit |
| W6 Settings weekly-review schedule → `update_weekly_review` | `ledger.json` module settings, audit `change` | `Change weekly review schedule` with Draft marker | Malformed schedule, changed setup request, dirty ledger or verification |
| W6 Default/account currency settings and `make set-default-currency` / `set-account-currency` | Default changes `ledger.json`. Account changes affect accounts, opening entries and possibly rules. Dashboard appends audit `change`. CLI stages | `Change default currency to <code>` or `Change account <account> currency to <code>` with Draft marker. CLI uses hand commit | Unsupported currency, account in use or statement constrained, forecast/opening validation, dirty ledger for dashboard |
| W6 Dashboard account creation (including account for an interpreted statement) and `make add-account` | Accounts and commodity declarations. Dashboard and format 3 CLI append audit `change`. Format 2 CLI stages | `Add <name> account (<currency>)` with Draft marker, or a format 2 hand commit | Invalid name/kind/currency/reader, duplicate declaration, dirty ledger or validation |
| W6 First run About and statement account creation → `first_run.save_about` / `add_account` | `ledger.json` or accounts, audit `change` for a save | `Set name and main currency in first run` or `Add <name> account (<currency>) in first run`, with Draft marker | Setup closed, invalid details, duplicate account, dirty ledger |
| W6 First run Opening and `make opening-balances` | `ledger.json` start date, entry years and declarations as needed. Dashboard and format 3 CLI append audit `change`. Format 2 CLI stages | `Record opening balances for <count> account(s) in first run` with Draft marker, or a format 2 hand commit | Setup closed, invalid dates, balances, duplicate/unknown accounts, conflicting setup request or verification |
| W6 `make new-ledger` → `scripts/setup/new_ledger.py` | A SQLite store holding the manifest, main commodity and empty documents (`format3_create`), then the policy files | Change 1, `Create ledger from the AgentExpense template (app v<version>)`, no audit | Unsafe/nonempty destination, unsupported settings, missing native store, verification |
| W6 `make extension-update` → `extension_update.update` | Entry years and Trash groups. Commits staged manifest/definition changes (format 3: from the open hand edit, through `hand_commit.commit`). Audit `change` for covered changes | `Update extension <name> via make extension-update` with listing, fields, count and actor | Covered pending changes, missing actor, illegal field/definition changes, stale before-images or verification |
| W6 Price update shell and `fetch_fund_navs.py` | `data/prices/mutual-funds.prices` without an audit event | Scheduled `Add fund prices through <date>`. The direct CLI stages prices | Invalid/missing source data, date/directive conflicts and failed fetch, build or commit. Stale overlapping prices are skipped |
| W6 Hand changes → `make commit` | User-edited store, settings and evidence, including rule settings and the optional Fuel Log. Covered changes append audit `change` | Caller message supplied via `m=` | Wrong/missing actor, tracked journal, edited audit, unsuitable jj base, changed files/receipts or failed verification |
| W6 `make format` → `store.py --format` | Canonical store documents and `ledger.json` | Stages for manual commit | Invalid store/schema or lock/write failure |

Verification, journal/data rendering, agent run records, statement extraction
workspaces and source-local operator tools can update derived or runtime files.
Their independent writes are outside the financial transaction inventory.
Ledger upgrades are tracked separately.

### Porting checklist

| Track | Planner, adapter and routing checklist | Parity and documentation checklist |
| --- | --- | --- |
| W1 `add_edit` | Add typed Add/Edit/ApplyReceipt commands and prepared-input versions. Route worker, corrections, receipt choice and operator Add/Edit through the format 2 writer. | Compare same-day insertion, account consent, moved/shared evidence, receipt choices, stale versions and structured balance refusals. Update Add/Edit and CLI contracts here. |
| W2 `rules` | Rule and bill operations plan through the format 2 adapter. Usual uses the Add planner. Add, Edit and statement Apply share the payment effects in `commands/rules/payments.rs`. | Compare each lifecycle and bulk action, no-op receipts, paid bill, amount doubts and stale pins. Update this table and [RULES.md](RULES.md). |
| W3 `statements` | Card and balance-style Apply, first-run import and both preparation commands use the format 2 adapter. Readers and confirmation state stay in Python. Rust shares the W2 payment effects. | Compare filed evidence and rows, ordering, balance assertions, duplicate and stale coverage, totals, membership and interrupted Apply. See the [statement workflow](../scripts/statements/README.md). |
| W4 `retention` | Delete, Restore, Remove, Queue discard/restore and time limits use the format 2 adapter. The sweep invokes the same commands. The snapshot pins ledger and Queue inputs, and the checked writer publishes runtime intents after commit. | Parity covers expiry, confirmation, statement refusals, evidence ownership, replay and rollback/recovery. See [Queue, Trash and retention](../review-dashboard/server/README.md#queue-trash-and-retention). |
| W5 `review` | Review actions, Keep, owner messages, reviewer replies, weekly batch and finish, backfilled attribution, terminal verdicts and draft outcomes use their existing checked format 2 transactions. Rust hashes the final entries for Review action versions. Merge preserves the surviving entry's position and checks statement and balance locks before publication. Apply suggestion uses the linked entry or rule edit. | `test_write_review_parity.py` compares documents, audit order, evidence, refusal messages and rollback across the fictional ledgers. |
| W6 `setup` | Plans setup, settings, account and opening documents, currency relabels, extension updates, price reconciliation, formatting and audited hand commits. The format 2 adapter uses the original staged or checked write path. | `test_write_setup_parity.py` compares paths, bytes, audit rows, commit messages and failures on the fictional fixtures. See [SAVES.md](SAVES.md). |

Use `review-dashboard/server/tests/write_parity.py` and the family's
`test_write_<family>_parity.py`. Start with a fictional fixture, inject matching
clock and IDs, invoke each normal entry point and assert success or the
existing refusal code/message/details. For a staged CLI, pass `expect_clean=False`. The harness compares committed
descriptions, document and evidence bytes, raw audit bytes and results across
both copies. Commit IDs are matched by position on each copy's main. Inject a
fault after the first durable mutation, then check rollback or restart
recovery. Add cases for retries and stale dependencies before enabling routing.
