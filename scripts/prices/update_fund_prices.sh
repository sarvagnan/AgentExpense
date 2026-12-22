#!/bin/sh
# Scheduled price update entry point; caller selects LEDGER_DIR.
set -eu
# Resolve caller-relative LEDGER_DIR before changing directory.
app=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
run_python() {
  uv run --locked --project "$app/review-dashboard/server" python "$@"
}
LEDGER_DIR=$(run_python "$app/scripts/project_paths.py")
export LEDGER_DIR
cd "$app"
run_python scripts/ledger_manifest.py
exec uv run --locked --project "$app/review-dashboard/server" python scripts/prices/fetch_fund_navs.py --scheduled
