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
if [ "${1:-}" != "--ledger-locked" ]; then
  exec uv run --locked --project "$app/review-dashboard/server" python scripts/prices/fetch_fund_navs.py --scheduled
fi
# The dispatcher calls this phase after merging changed prices under its lock.
: "${EXPENSES_LEDGER_LOCK_FD:?--ledger-locked is internal to the price dispatcher}"
prices="$LEDGER_DIR/data/prices/mutual-funds.prices"
# The live server refreshes its views when it sees the price commit.
make verify-data > /dev/null
message=${EXPENSES_PRICE_COMMIT_MESSAGE:-}
if [ -z "$message" ]; then
  latest=$(awk '/^P / {day = $2} END {print day}' "$prices")
  message="Add fund prices through $latest"
fi
(
  cd "$LEDGER_DIR"
  jj --quiet commit -m "$message" data/prices/mutual-funds.prices
  jj --quiet bookmark set main -r @-
)
echo "Verified the ledger with the new prices and committed them."
