#!/bin/sh
# Scheduled price update entry point; caller selects LEDGER_DIR.
set -eu
app=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
exec uv run --locked --project "$app/review-dashboard/server" python "$app/scripts/prices/fetch_fund_navs.py"
