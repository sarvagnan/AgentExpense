# Ledger upgrades

## A newer database schema

The ledger is a SQLite database, `ledger.sqlite3`, whose `user_version` is its schema
number. A release reads exactly one schema. `make upgrade-ledger` brings the selected
ledger to it, and `make update` runs that for you. On a current ledger it only checks
the database.

Each file here, `NNNN_what_changes.sql`, takes schema NNNN − 1 to NNNN in plain SQL. The
command (`scripts/ledger/upgrade_ledger.py`) refuses while the server runs, then:

1. runs the steps on a private copy, with the triggers that protect history removed;
2. moves every row into a new database made from
   `core/agentexpense-store/src/sqlite/schema.sql`, so every constraint is checked and
   generated columns are computed again;
3. checks the new database as the app does before it uses one, and replaces the live
   file only when that passes. A failure leaves the ledger as it was.

The ledger keeps its revision, history and evidence. Compatibility exports are removed
and built again when something reads them.

To change the schema in a release:

1. Edit `schema.sql`, including its `PRAGMA user_version` and
   `ledger_state.schema_version` check, and raise `SCHEMA_VERSION` in
   `core/agentexpense-store/src/sqlite/format3.rs` and `SQLITE_SCHEMA_VERSION` in
   `scripts/ledger_manifest.py`.
2. Add the step. It only has to leave tables and columns that the new schema has: rename or
   drop what is gone and fill what is new. Constraints, defaults, indexes and triggers come
   from `schema.sql`.
3. Run `make core`, `make test-migrations` and `make test-update`. They take a ledger
   through invented schemas in temporary folders; a test step never belongs here.

Statement readers, audit lines and settings have their own versions
([docs/VERSIONS.md](../docs/VERSIONS.md)).

## An older ledger of JSON files

AgentExpense 0.3.17 is the last release that converts a ledger of JSON files (formats 0
to 2) to SQLite. This release refuses one. Convert it with a separate copy of that release,
then use this one:

1. Stop the dashboard server and keep a copy of the ledger folder.
2. In a clone of the application at that release (`git switch --detach v0.3.17`), run
   `make install`.
3. With `LEDGER_DIR` set to the ledger's absolute path, run
   `make upgrade-ledger ARGS="--dry-run --to 3 --rehearsal"`, then
   `make upgrade-ledger ARGS="--to 3"`. That release's `migrations/README.md` describes
   both, what they need and how to go back.
4. Run this release's `make doctor` with the same `LEDGER_DIR`, and start its server.

The conversion leaves the old JSON files and their jj or git history in the ledger folder,
and a copy in `.format3/recovery/`. This release never reads them, and `make snapshot`
keeps the copy in backups. If such a conversion or its undoing was interrupted, finish it with
0.3.17 too.
