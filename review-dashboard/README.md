# AgentExpense dashboard

A React/Vite dashboard for the JSON ledger, with Overview, Explorer, Journal, Accounts, Forecast, Review, Add, Queue and Statements. Each account keeps its own currency; totals and charts keep currencies separate. Fuel links, fund valuations and the example card statement reader are built in.

From the application root set `LEDGER_DIR` to an absolute ledger directory, then run `make dashboard`. The fictional `fixtures/ledgers/asha/` is the public example. JSON under `app/data/` and compressed payloads under `public/data/` are generated beneath `DASHBOARD_DATA_DIR` (default this dashboard directory). A private `app/data/.source-ledger.json` stamp records the resolved ledger path; a different source refuses before writing. Choose another output root or explicitly use `DASHBOARD_DATA_REPLACE=1` to replace data and stamp. The stamp stays out of browser assets and `/data/`. Relative output roots resolve from the caller before npm changes directory. Node follows the root `.node-version` through fnm; npm update notifications are disabled. Generated files are local; keep them out of version control. `npm --prefix review-dashboard test` runs Node unit and server-rendering checks with disposable application copies and no browser. See [tests/BROWSERS.md](tests/BROWSERS.md) for future browser coverage.

## Data and reporting

The Rust core builds the data files (`npm --prefix review-dashboard run data` or `make dashboard-data` runs `scripts/ledger/build_dashboard_data.py`). Account declarations and schema validation belong to the ledger tools. Row IDs are stable and unique: a store ID, or one per separately funded currency. Forecast rules are commitments kept separate from actuals. Funds hold units at recorded costs with their own currencies, valued in the selected price's quote currency. Fuel and price files are optional. See [Account currencies](../docs/CURRENCIES.md) for the generated data contract and currency-change commands.

Sources retain their original order; explicit statement membership takes priority in evidence labels. Receipt/image matching and fuel links need explicit confirmation. An amount/date coincidence is not proof. Reimbursements retain their group and party and do not become personal expenses. Typed variable-estimate exclusions and policy terms stay in the store.

Accounts lists reward programmes under Points with individual whole-point balances.
Money totals and net worth exclude these balances. Journal shows points activity,
and redemptions contribute their recorded money value to spending.

## Routing and static builds

Vite development uses `/`; production builds use `/expenses/`. `scripts/build-static-views.mjs` writes a directory index for every route because plain file servers have no SPA fallback. The browser loads the gzip JSON payloads itself; serve them as bytes without an extra Content-Encoding header. Build outputs are local artifacts. A [release](../docs/RELEASING.md#the-dashboard-page) ships its build, made with no ledger selected. The build copies data and links evidence only for a ledger with readable files; for a SQLite ledger the server provides both.

The sidebar and phone navigation return to the last place in Explorer, Atlas, Journal, Forecast, Accounts and Review without replaying one-time messages or opening forms. Live views such as Add, Queue and Trash open at their default addresses.

The optional Python server serves the built dashboard, evidence and API; see [server/README.md](server/README.md). For local development, `EXPENSES_DEV=1 EXPENSES_PORT=8701` enables Vite's `/api/` proxy to a local server. Evidence may contain private data: use trusted access controls on any real deployment.

## Review storage

Review decisions and counts come from the server and are shared across devices. Browser storage, scoped by ledger identity or its configured legacy key, keeps unsent edits and failed requests for explicit retry/discard. Export retains version 2; Import previews valid, unknown and changed entries, then applies valid decisions in one audited commit. Review offers to move pre-existing browser decisions into the ledger. See [server Review](server/README.md#server-review) for the write and recovery contract.

For card statement parsing or adaptation, read [the example layout and reader](../scripts/statements/README.md). Payment shortcuts are `card` (Rewards card), `savings` (Savings account), `salary` (Salary account), `wallet` (Shopping wallet), `appstore` (App store balance) and `cash`. Both wallet accounts appear as prepaid balances, and bank-funded top-ups appear as Balance top-up.

All data builders read an export of the ledger, with its format 2 `ledger.json`. `make personas` builds and tests the fictional fixtures. Missing optional fuel and price files produce empty data.
