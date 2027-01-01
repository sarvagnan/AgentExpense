# AgentExpense dashboard

A React/Vite dashboard for the SQLite ledger, with Overview, Explorer, Journal, Accounts, Forecast, Review, Add, Queue and Statements. Each account keeps its own currency; totals and charts keep currencies separate. Fuel links, fund valuations and the example card statement reader are built in.

From the application root set `LEDGER_DIR` to an absolute ledger directory, then run `make dashboard`. The fictional `fixtures/ledgers/asha/` is the public example. JSON under `app/data/` and compressed payloads under `public/data/` are generated beneath `DASHBOARD_DATA_DIR` (default this dashboard directory). A private `app/data/.source-ledger.json` stamp records the resolved ledger path; a different source refuses before writing. Choose another output root or explicitly use `DASHBOARD_DATA_REPLACE=1` to replace data and stamp. The stamp stays out of browser assets and `/data/`. Relative output roots resolve from the caller before npm changes directory. Node follows the root `.node-version` through fnm; npm update notifications are disabled. Generated files are local; keep them out of version control. `npm --prefix review-dashboard test` runs Node unit and server-rendering checks with disposable application copies and no browser. See [tests/BROWSERS.md](tests/BROWSERS.md) for future browser coverage.

## Data and reporting

The Rust core builds the data files (`npm --prefix review-dashboard run data` or `make dashboard-data` runs `scripts/ledger/build_dashboard_data.py`). Account declarations and schema validation belong to the ledger tools. Row IDs are stable and unique: a store ID, or one per separately funded currency. Forecast rules are commitments kept separate from actuals. Funds hold units at recorded costs with their own currencies, valued in the selected price's quote currency. Fuel and price files are optional. See [Account currencies](../docs/CURRENCIES.md) for the generated data contract and currency-change commands.

Sources retain their original order; explicit statement membership takes priority in evidence labels. Receipt/image matching and fuel links need explicit confirmation. An amount/date coincidence is not proof. Reimbursements retain their group and party and do not become personal expenses. Typed variable-estimate exclusions and policy terms stay in the store.

Accounts lists reward programmes under Points with individual whole-point balances.
Money totals and net worth exclude these balances. Journal shows points activity,
and redemptions contribute their recorded money value to spending.

## Routing and static builds

Vite development uses `/`; production builds use `/expenses/`. `scripts/build-static-views.mjs` writes a directory index for every route because plain file servers have no SPA fallback. A [release](../docs/RELEASING.md#the-dashboard-page) ships its build. The server provides the generated payloads and ledger evidence at runtime.

Typing in Explorer's search looks through every month (`app/explorer-search.ts`): each word must match a description, note, account, category or reference, or be an exact amount. The address holds the search and its limits (`in=all`, `q`, `account`, `from`, `to`, `category`); without `in=all`, `q` searches the month shown.

The sidebar and phone navigation return to the last place in Explorer, Atlas, Journal, Forecast, Accounts and Review without replaying one-time messages or opening forms. Live views such as Add, Queue and Trash open at their default addresses.

The Python server serves the built dashboard, evidence and API; see [server/README.md](server/README.md). For local development, `EXPENSES_DEV=1 EXPENSES_PORT=8701` enables Vite's `/api/` proxy to a local server. Evidence may contain private data: use trusted access controls on any real deployment.

## Review storage

Review decisions and counts come from the server and are shared across devices. Browser storage, scoped by ledger identity or its configured legacy key, keeps unsent edits and failed requests for explicit retry/discard. Export retains version 2; Import previews valid, unknown and changed entries, then applies valid decisions in one audited commit. See [server Review](server/README.md#server-review) for the write and recovery contract.

For card statement parsing or adaptation, read [the example layout and reader](../scripts/statements/README.md). Payment shortcuts are `card` (Rewards card), `savings` (Savings account), `salary` (Salary account), `wallet` (Shopping wallet), `appstore` (App store balance) and `cash`. Both wallet accounts appear as prepaid balances, and bank-funded top-ups appear as Balance top-up.

All data builders read an export of the ledger, with its format 2 `ledger.json`. `make personas` builds and tests the fictional fixtures. Missing optional fuel and price files produce empty data.
