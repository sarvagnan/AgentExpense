# Price sources, interface version 1

`sources/<id>.py` is an application-owned plug-in. IDs contain lowercase letters,
digits and hyphens and cannot select a path outside this directory. Each module
exports `INTERFACE_VERSION = 1` and `Source(ledger_root)`. Each source instance
exposes `commodities`, the unit commodities it can price, and
`fetch(start, end)`, accepting inclusive Python dates and returning hledger `P`
directives as text. Transport and parsing belong to the source; persistence belongs
to the dispatcher. A source never updates the ledger directly.

The dispatcher validates directives, dates, positive finite values and declared
commodities, merges on `(date, commodity, quote currency)`, retains existing
comments and writes atomically. Without `--from`, it starts seven days before the
oldest latest stored price across the selected commodities. A source with no
stored history needs `--from YYYY-MM-DD` for its first fetch.

Configure `modules.investments.prices` with the automatic fetch source ID. Null or
investments off means the dispatcher does not fetch or read prices. With investments
enabled, journal generation, verification and the dashboard still use any existing
price file, including manually maintained `P` directives, regardless of the fetch
source setting. Without recorded prices, holdings show recorded cost. The shared
output path remains
`data/prices/mutual-funds.prices` for compatibility. `mutual-fund-nav` reads
`data/prices/fund-sources.json` from the ledger, mapping a commodity to the public
AMFI source's house, scheme code and ISIN strings. No fund list lives in source
code. Example shape, using fictional identifiers:

```json
{"DEMOFUND": ["999", "999001", "FICTIONAL0001"]}
```

Use `scripts/prices/update_fund_prices.sh` for scheduled updates. Downloads can
retry for minutes, so they run outside the ledger lock and other writers can
continue. The dispatcher takes the lock to recheck the configured source and
merge into the current price file. Prices changed during the download take
precedence. It holds the same lock through `make verify-data` and the price
commit. If verification or publication fails, it restores the prior price file
under the lock when the job can undo its commit and the file still contains the
job's bytes. The running server refreshes the affected dashboard data when it
sees the commit. For a static dashboard, run `make build-dashboard` from
the application root with the same ledger selected after the scheduled job.

On an activated format 3 ledger the download reads a pinned export of the committed
store (the source's options too), outside the lock. The merge then saves through the
ledger writer under the lock, with the same merge rules, file text and commit message
and, as on format 2, no audit line. The store verifies the change before it commits,
so the `--ledger-locked` phase is not used, and a direct run commits as a scheduled one
does. The save's key is the download, so a rerun of the same download after a stop
finds the saved change and reports no new prices instead of saving again. The server
publishes the new revision when its maintenance check sees it, as on format 2.

For an initial dated fetch, use an explicit date range.

```sh
LEDGER_DIR=/absolute/path/to/ledger uv run --locked --project review-dashboard/server python scripts/prices/fetch_fund_navs.py --from YYYY-MM-DD --to YYYY-MM-DD
```

The direct dispatcher also merges under the shared lock. The shell entry
point's `--ledger-locked` phase is reserved for the dispatcher to verify the
ledger and commit while it holds that lock. Offline tests inject a fake source
and exercise the NAV parser with [fictional response text](fixtures/nav-response.txt).
