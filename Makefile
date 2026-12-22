.PHONY: scan test-scanner ledger test test-ledger test-server agent-check agent-login agent-upgrade service check dashboard verify verify-data format commit
export PYTHONDONTWRITEBYTECODE = 1
export npm_config_update_notifier = false
# Resolve the installed project Node once; helpers never install or download it.
# These targets leave Node resolution to the commands they call.
ifneq ($(MAKECMDGOALS),$(filter doctor check-version update update-checks core test-core check-rust-deps rust-nightly miri fuzz kani-setup kani bench-core bench-reads rehearse-sqlite snapshot,$(MAKECMDGOALS)))
NODE_BIN := $(shell python3 "$(dir $(abspath $(firstword $(MAKEFILE_LIST))))scripts/node_toolchain.py")
ifeq ($(strip $(NODE_BIN)),)
$(error Cannot resolve .node-version; install its version with fnm install $$(cat .node-version))
endif
export PATH := $(NODE_BIN):$(PATH)
endif
ifneq ($(origin m),undefined)
export EXPENSES_COMMIT_MESSAGE = $(m)
endif
ifneq ($(origin by),undefined)
export EXPENSES_COMMIT_ACTOR = $(by)
endif

HLEDGER ?= $(shell command -v hledger 2>/dev/null || printf '%s' /opt/homebrew/bin/hledger)
# The updater distinguishes a caller selection from an absent default ledger.
ifneq ($(MAKECMDGOALS),update)
LEDGER ?= ledger
endif
LEDGER_DIR ?= $(LEDGER)
# Normalize before npm changes directory into review-dashboard. Make's abspath splits on spaces.
ifneq ($(strip $(LEDGER_DIR)),)
override LEDGER_DIR := $(shell python3 -c 'import os, sys; print("/" + os.path.abspath(sys.argv[1]).lstrip("/"))' \
	'$(subst ','"'"',$(LEDGER_DIR))')
endif
export LEDGER_DIR
# Format 3 keeps the ledger in SQLite; make ledger and check read a leased export of it.
FORMAT3 := $(if $(strip $(LEDGER_DIR)),$(shell test -f '$(subst ','"'"',$(LEDGER_DIR))/ledger.sqlite3' && echo 1))
ifneq ($(strip $(DASHBOARD_DATA_DIR)),)
override DASHBOARD_DATA_DIR := $(abspath $(DASHBOARD_DATA_DIR))
export DASHBOARD_DATA_DIR
endif

# Ledger tools run in the server's locked environment, which has pydantic (the store models).
# --project selects it without changing directory, so relative ARGS still resolve from here.
# Test runs point LEDGER_PYTHON at that installed environment's python: their disposable
# application copies have no server project.
LEDGER_PYTHON ?= uv run --locked --project review-dashboard/server python

ledger:
ifeq ($(FORMAT3),1)
	@echo "Format 3: each export of the store carries the journal; make verify-data checks one."
else
	$(LEDGER_PYTHON) scripts/ledger/generate_ledger.py
endif

test-inside: check-version lint test-browser-box-quick test-ledger test-migrations test-server

.PHONY: doctor check-version lint
# Offline prerequisites table; exits non-zero only for blocking problems.
doctor:
	@HLEDGER="$(HLEDGER)" python3 scripts/doctor.py

check-version:
	@python3 scripts/check_version.py

lint:
	@uv run --locked --offline --project review-dashboard/server python scripts/lint.py

.PHONY: core test-core bench-core bench-reads rehearse-sqlite
# Keep the development wheel separate from the packages managed by uv sync.
core:
	@set -eu; \
	python=$$(uv run --locked --offline --project review-dashboard/server python -c 'import sys; print(sys.executable)'); \
	site=$$("$$python" -c 'import sysconfig; print(sysconfig.get_path("platlib"))'); \
	mkdir -p core/target/wheels; \
	wheels=$$(mktemp -d core/target/wheels.XXXXXX); \
	trap 'rm -rf "$$wheels"' EXIT; \
	PYO3_USE_ABI3_FORWARD_COMPATIBILITY=1 maturin build --release --locked --offline --manifest-path core/agentexpense-py/Cargo.toml --interpreter "$$python" --out "$$wheels"; \
	set -- "$$wheels"/*.whl; \
	test "$$#" -eq 1; \
	wheel="core/target/wheels/$${1##*/}"; \
	mv "$$1" "$$wheel"; \
	uv pip install --offline --no-cache --no-deps --reinstall --python "$$python" --target "$$site/agentexpense-core-dev" "$$wheel"; \
	printf '%s\n' agentexpense-core-dev > "$$site/agentexpense_core_dev.pth"; \
	rm -f "$$site/agentexpense_core_release.pth"

test-core:
	cargo test --locked --offline --workspace --manifest-path core/Cargo.toml
	uv run --locked --offline --project review-dashboard/server python -m unittest discover -s core/tests -v

# Development checks only. Normal builds and releases stay on rust-toolchain.toml.
.PHONY: check-rust-deps rust-nightly miri fuzz kani-setup kani
RUST_NIGHTLY := nightly-2026-11-15
KANI_VERSION := 0.68.0
FUZZ_SECONDS ?= 60

check-rust-deps:
	cd core && cargo deny --locked check
	cd core && cargo deny --locked --manifest-path fuzz/Cargo.toml --config deny.toml check

rust-nightly:
	rustup toolchain install $(RUST_NIGHTLY) --profile minimal --component miri,rust-src
	cargo +$(RUST_NIGHTLY) miri setup
	cargo install cargo-fuzz --version 0.13.2 --locked

miri:
	cargo +$(RUST_NIGHTLY) miri test --locked --offline --manifest-path core/Cargo.toml -p agentexpense-core --lib

kani-setup:
	cargo install --locked kani-verifier --version $(KANI_VERSION)
	cargo kani setup
	cargo fetch --locked --manifest-path core/Cargo.toml

# Keep the proofs sequential to bound peak memory on small machines.
kani:
	cd core && CARGO_NET_OFFLINE=true cargo kani --lib -p agentexpense-core --output-format terse

fuzz:
	@set -eu; cd core; \
	for target in ledger_json decimal; do \
		mkdir -p "fuzz/corpus/$$target"; \
		CARGO_NET_OFFLINE=true cargo +$(RUST_NIGHTLY) fuzz run "$$target" \
			"fuzz/corpus/$$target" "fuzz/seeds/$$target" -- \
			-max_total_time=$(FUZZ_SECONDS) -max_len=4096 -timeout=15; \
	done

# Compare validated format 2 store and indexed read projections, offline.
bench-core:
	uv run --locked --offline --project review-dashboard/server python scripts/bench/bench_core.py $(ARGS)

bench-reads:
	uv run --locked --offline --project review-dashboard/server python scripts/bench/bench_reads.py $(ARGS)

rehearse-sqlite:
	uv run --locked --offline --project review-dashboard/server python scripts/ledger/rehearse_sqlite.py

# npm ci only when installed packages differ from package-lock.json by version.
.PHONY: node-modules install
node-modules:
	@python3 scripts/dependencies.py npm

# Locked dependencies and the matching optional wheel on a release checkout.
install:
	@python3 scripts/dependencies.py install

test-server-inside: node-modules
	HLEDGER_BIN="$(HLEDGER)" uv run --locked --directory review-dashboard/server python tests/run_tests.py

agent-check: node-modules
	@PYTHONDONTWRITEBYTECODE=1 LIVE="$(LIVE)" ROLE="$(ROLE)" ADAPTER="$(ADAPTER)" uv run --locked --directory review-dashboard/server python agent_check.py

agent-login: node-modules
	ROLE="$(ROLE)" ADAPTER="$(ADAPTER)" uv run --locked --directory review-dashboard/server python agent_tools.py login

agent-upgrade: node-modules
	VERSION="$(VERSION)" DRY_RUN="$(DRY_RUN)" ADAPTER="$(ADAPTER)" uv run --locked --directory review-dashboard/server python agent_tools.py upgrade

service:
	python3 scripts/install_expense_service.py

test-ledger-inside:
	HLEDGER_BIN="$(HLEDGER)" $(LEDGER_PYTHON) scripts/ledger/tests/run_tests.py

.PHONY: test-migrations
test-migrations-inside:
	HLEDGER_BIN="$(HLEDGER)" $(LEDGER_PYTHON) scripts/test_python.py -m unittest discover -s scripts/ledger/migration_tests -v

# Saves validate data only; development verify and dashboard also test the code.
# The JSON strict check (in check_store.py) is the gate. hledger is the optional second
# check: run here at once, unless EXPENSES_HLEDGER_CHECK=background (set by make commit,
# so every save), when the server checks each commit in the background instead.
# Format 3 runs the store's validation, then both checks on a leased export (second_check.py).
check:
ifeq ($(FORMAT3),1)
	@$(LEDGER_PYTHON) scripts/ledger/second_check.py verify --root "$(LEDGER_DIR)" --hledger "$(HLEDGER)"
else
	HLEDGER_BIN="$(HLEDGER)" $(LEDGER_PYTHON) scripts/ledger/check_store.py
ifeq ($(EXPENSES_HLEDGER_CHECK),background)
	@echo "hledger second check: in the background (the server checks each commit; make verify-data runs it now)"
else
	@$(if $(EXPENSES_STEP_TIMINGS),python3 scripts/ledger/step_timings.py hledger --) python3 scripts/ledger/second_check.py verify --root "$(LEDGER_DIR)" --hledger "$(HLEDGER)"
endif
endif

format:
	$(LEDGER_PYTHON) scripts/ledger/store.py --format

dashboard-inside: node-modules verify test-migrations
	npm --prefix review-dashboard run data
	npm --prefix review-dashboard run build

# The installation's dashboard data and frontend build, without development tests.
.PHONY: dashboard-data build-dashboard build-frontend update-checks update test-update
build-frontend: node-modules
	npm --prefix review-dashboard run build
	@python3 scripts/check_version.py --frontend

ifeq ($(FORMAT3),1)
dashboard-data:
	@echo "Format 3: the server builds dashboard data from the store."

build-dashboard:
	@LEDGER_DIR="$(LEDGER_DIR)" $(LEDGER_PYTHON) scripts/ledger/format3_dashboard.py
else
dashboard-data: node-modules
	npm --prefix review-dashboard run data

build-dashboard: dashboard-data
	$(MAKE) --no-print-directory build-frontend
endif

# Verify a selected ledger before generating its data. Always rebuild the frontend.
update-checks:
	$(MAKE) --no-print-directory check-version
	@default_ledger="$$(pwd -P)/ledger"; \
	ledger="$${LEDGER_DIR:-$$default_ledger}"; \
	if [ -e "$$ledger" ] || [ -L "$$ledger" ] || [ "$$ledger" != "$$default_ledger" ]; then \
	  $(MAKE) --no-print-directory verify-data LEDGER_DIR="$$ledger" && \
	    $(MAKE) --no-print-directory build-dashboard LEDGER_DIR="$$ledger"; \
	else \
	  echo "WARNING: No ledger selected. Building the frontend without ledger data."; \
	  $(MAKE) --no-print-directory build-frontend; \
	fi

# The GitHub workflows' structure, checked offline with the server environment's PyYAML.
.PHONY: check-workflows
check-workflows:
	uv run --locked --directory review-dashboard/server python ../../scripts/check_workflows.py

# Update to the latest release tag; ARGS="--yes" skips the prompt. See docs/RELEASING.md.
update:
	@HLEDGER="$(HLEDGER)" python3 scripts/update.py $(ARGS)

verify-data: ledger
	$(MAKE) check

verify: test-ledger verify-data

commit:
ifeq ($(FORMAT3),1)
	@$(LEDGER_PYTHON) scripts/ledger/hand_commit.py commit
else
	$(LEDGER_PYTHON) scripts/ledger/commit.py
endif

# Format 3: open an editable copy of the store in drafts/hand/ for make commit
# (ARGS=--rebase onto later saves, ARGS=--discard to drop it).
.PHONY: hand-edit
hand-edit:
	@$(LEDGER_PYTHON) scripts/ledger/hand_commit.py edit $(ARGS)

scan:
	@test -n "$(LIST)" || (echo "Usage: make scan LIST=/path/to/private-list.tsv" >&2; exit 2)
	python3 scripts/check_private.py --list "$(LIST)"

# SCANNER_TESTS optionally selects tests by unittest -k pattern.
test-scanner-inside:
	python3 scripts/test_python.py -m unittest discover -s scripts/tests $(if $(SCANNER_TESTS),-k "$(SCANNER_TESTS)") -v

.PHONY: upgrade-ledger personas
upgrade-ledger:
	HLEDGER_BIN="$(HLEDGER)" $(LEDGER_PYTHON) scripts/ledger/upgrade_ledger.py $(ARGS)

personas-inside:
	@node --version
	@set -e; output=$$(mktemp -d "$${EXPENSES_TEST_TMP}/expense-personas-data-XXXXXX"); server_tests=all; for persona in fixtures/ledgers/*; do \
	  DASHBOARD_DATA_DIR="$$output/$${persona##*/}" LEDGER_DIR="$(CURDIR)/$$persona" $(MAKE) dashboard; \
	  SERVER_TESTS="$$server_tests" DASHBOARD_DATA_DIR="$$output/$${persona##*/}" LEDGER_DIR="$(CURDIR)/$$persona" $(MAKE) test-server; \
	  server_tests=persona; \
	  DASHBOARD_DATA_DIR="$$output/$${persona##*/}" LEDGER_DIR="$(CURDIR)/$$persona" npm --prefix review-dashboard test; \
	  DASHBOARD_DATA_DIR="$$output/$${persona##*/}" LEDGER_DIR="$(CURDIR)/$$persona" $(MAKE) test-scanner; \
	  printf 'PASS %s\n' "$${persona##*/}"; \
	done

.PHONY: set-account-currency set-default-currency
set-account-currency:
	$(LEDGER_PYTHON) scripts/ledger/set_account_currency.py $(ARGS)

set-default-currency:
	$(LEDGER_PYTHON) scripts/ledger/set_default_currency.py $(ARGS)

.PHONY: browser-tests browser-capture
# Maintainer-only remote runner; its unit tests are entirely offline. make test runs the
# quick packaging, refusal, image-hash and parsing tests; test-browser-box adds the slower
# ones that start real controller, guest and fake-client processes (several minutes). The
# slow files skip themselves unless BROWSER_BOX_SLOW_TESTS=1, so scanner discovery skips them too.
.PHONY: browser-box test-browser-box test-browser-box-quick
browser-box:
	@python3 tools/browser-box/browser_box.py $(ARGS)
test-browser-box-quick:
	@python3 -B -m unittest discover -s scripts/tests -p 'test_browser_box.py' -v
test-browser-box:
	@BROWSER_BOX_SLOW_TESTS=1 python3 -B -m unittest discover -s scripts/tests -p 'test_browser_box*.py' -v

browser-tests-inside:
	@node --version
	node review-dashboard/tests/browser/run.mjs

browser-capture-inside:
	CAPTURE=1 node review-dashboard/tests/browser/run.mjs

.PHONY: rules rules-backfill rules-catch-up
rules:
	uv run --locked --directory review-dashboard/server python ../../scripts/ledger/rules.py $(ARGS)

rules-backfill:
	uv run --locked --directory review-dashboard/server python ../../scripts/ledger/rules.py backfill $(ARGS)

rules-catch-up:
	uv run --locked --directory review-dashboard/server python ../../scripts/ledger/rules.py catch-up $(ARGS)

.PHONY: correct
correct:
	uv run --locked --directory review-dashboard/server python ../../scripts/ledger/correct.py $(ARGS)

# Nested test targets share their parent run root and cleanup boundary.
.PHONY: test test-server test-server-format3 dashboard personas browser-tests test-scanner test-ledger test-migrations browser-capture
test:
	@scripts/test-run.sh $(MAKE) --no-print-directory test-inside
test-server:
	@scripts/test-run.sh $(MAKE) --no-print-directory test-server-inside
# The server suite with every test ledger activated as format 3 (SQLite); needs make core.
test-server-format3:
	@EXPENSES_TEST_FORMAT=3 scripts/test-run.sh $(MAKE) --no-print-directory test-server-inside
dashboard:
	@scripts/test-run.sh $(MAKE) --no-print-directory dashboard-inside
personas:
	@scripts/test-run.sh $(MAKE) --no-print-directory personas-inside
browser-tests:
	@scripts/test-run.sh $(MAKE) --no-print-directory browser-tests-inside
test-scanner:
	@scripts/test-run.sh $(MAKE) --no-print-directory test-scanner-inside
test-ledger:
	@scripts/test-run.sh $(MAKE) --no-print-directory test-ledger-inside
test-migrations:
	@scripts/test-run.sh $(MAKE) --no-print-directory test-migrations-inside
# Releases v0.1.0 to v0.2.0 between disposable clones of a local bare repository.
test-update:
	@scripts/test-run.sh $(MAKE) --no-print-directory test-update-inside
test-update-inside:
	AGENTEXPENSE_UPDATE_TEST=1 python3 scripts/test_python.py -m unittest discover -s scripts/tests -p test_update.py -v
browser-capture:
	@scripts/test-run.sh $(MAKE) --no-print-directory browser-capture-inside

# Setup: a new ledger from templates/ledger/, a fictional demo, and a ledger's own checks.
.PHONY: new-ledger demo private-checks
new-ledger:
	@test -n "$(DIR)" -a -n "$(NAME)" -a -n "$(CURRENCY)" || (echo 'Usage: make new-ledger DIR=/path/to/ledger NAME="Your name" CURRENCY=USD [LOCALE=en-US]' >&2; exit 2)
	$(LEDGER_PYTHON) scripts/setup/new_ledger.py --dir "$(abspath $(DIR))" --name "$(NAME)" --currency "$(CURRENCY)" $(if $(LOCALE),--locale "$(LOCALE)")

# Accounts and opening balances during setup (scripts/ledger/setup_ledger.py). Format 3 commits and audits
# the change itself; on format 2, commit the staged files with make commit.
.PHONY: add-account opening-balances
add-account:
	uv run --locked --directory review-dashboard/server python ../../scripts/ledger/setup_ledger.py account $(ARGS) \
		$${KIND:+--kind "$$KIND"} $${LABEL:+--label "$$LABEL"} $${CURRENCY:+--currency "$$CURRENCY"}

opening-balances:
	uv run --locked --directory review-dashboard/server python ../../scripts/ledger/setup_ledger.py opening $(ARGS)

# A fictional ledger (PERSONA=asha|jordan|sam|empty) in /tmp with the fake agent; Ctrl-C stops and removes it.
# Offline: it stops instead of installing anything; SMOKE=1 starts, fetches the page and stops.
demo:
	@uv run --locked --offline --directory review-dashboard/server python ../../scripts/setup/demo.py $(if $(PERSONA),--persona "$(PERSONA)") $(if $(PORT),--port "$(PORT)") $(if $(SMOKE),--smoke)

# The server for the selected ledger on 127.0.0.1:$EXPENSES_PORT (default 8701), serving the
# dashboard that make build-dashboard built under /expenses/ (the build's base path).
# This machine's own writes are allowed unless EXPENSES_DEV=0; see docs/deploy/local.md.
.PHONY: serve
serve:
	@test -f "$(LEDGER_DIR)/ledger.json" || (echo "No ledger at $(LEDGER_DIR); set LEDGER_DIR to your ledger." >&2; exit 2)
	@test -f review-dashboard/dist/index.html || (echo "No dashboard build; run make build-dashboard first." >&2; exit 2)
	@echo "Open http://127.0.0.1:$${EXPENSES_PORT-8701}$${EXPENSES_BASE_PATH-/expenses/} (Ctrl-C stops the server)."
	EXPENSES_DEV="$${EXPENSES_DEV-1}" EXPENSES_BASE_PATH="$${EXPENSES_BASE_PATH-/expenses/}" uv run --locked --offline --directory review-dashboard/server python app.py

# A checked format 3 snapshot in DEST, under the ledger lock, for a backup job; KEEP=1 keeps
# only the newest there. See docs/deploy/snapshots.md.
.PHONY: snapshot
snapshot:
	@case '$(subst ','"'"',$(DEST))' in /*) ;; *) echo "Usage: make snapshot DEST=/absolute/folder [KEEP=n]" >&2; exit 2;; esac
	@$(LEDGER_PYTHON) scripts/ledger/format3_snapshot.py publish --root "$(LEDGER_DIR)" --destination "$(DEST)" $(if $(KEEP),--keep "$(KEEP)")

# Whatever the selected ledger keeps in checks/: unittest files and executable scripts.
private-checks:
	@$(LEDGER_PYTHON) scripts/setup/private_checks.py

# Save timings on a generated large fictional ledger under /tmp, with the fake agent only.
# BENCH_ENTRIES=100000 is a stress run without targets; see review-dashboard/server/bench_save.py.
.PHONY: bench-save
bench-save:
	@scripts/test-run.sh $(MAKE) --no-print-directory bench-save-inside
ifeq ($(BENCH_COMPARE_CHECKS),1)
bench-save-inside:
	uv run --locked --offline --project review-dashboard/server python scripts/bench/bench_reads.py --save-only $(ARGS)
else
bench-save-inside: node-modules
	uv run --locked --directory review-dashboard/server python bench_save.py
endif

# After listing, changing or removing an extension: bring every entry in line, in one verified commit.
.PHONY: extension-update
extension-update:
	@test -n "$(NAME)" || (echo 'Usage: make extension-update NAME=<extension> by=user|agent' >&2; exit 2)
	$(LEDGER_PYTHON) scripts/ledger/extension_update.py "$(NAME)"

.PHONY: retention
retention:
	uv run --locked --directory review-dashboard/server python ../../scripts/ledger/retain.py $(ARGS)
