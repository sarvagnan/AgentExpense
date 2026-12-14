# AgentExpense

AgentExpense is a personal expense ledger with a browser dashboard. Type a few
words or drop a receipt on the Add page. An agent proposes an entry, and the
server checks it before saving it with the evidence and an audit record. You
can also reconcile statements against your entries. Each account has its own
currency, and the dashboard shows totals separately for each currency.

You host AgentExpense on your own computer or server. Your ledger and evidence
stay separate from the application code. To use an existing installation,
open its dashboard URL in a browser. Only the computer running the server
needs the software below.

Direct actions show their pending result in place. Retry replays the saved request;
its committed result clears that action’s earlier refusal and keeps newer words.
The pending shelf makes the same recovery available after navigation or reload.

## Quick start

On the host, install Git, Make, a system `python3` (3.11 or newer), uv and fnm.
For a new ledger, install Jujutsu (jj) for format 2 saves. Optional hledger
1.25+ adds reports and a second check of saves.

Copy the repository's clone URL from **Code** and the latest published tag
from **Releases**. Substitute them for `REPOSITORY_URL` and `vX.Y.Z` below.

```sh
git clone --branch vX.Y.Z REPOSITORY_URL AgentExpense
cd AgentExpense
fnm install "$(cat .node-version)"
make install
make doctor
make demo          # optional local dashboard with fictional data, Ctrl-C to stop
```

`make install` uses uv to set up the pinned server Python and installs the
locked dependencies. On a published release it also downloads and verifies
the [native ledger engine](docs/CORE.md#release-wheels) for the host.
The two `.whl` files on the release page are Python packages containing the
compiled Rust engine. One runs on Apple Silicon Macs (macOS 11 or later),
the other on Linux x86-64 (glibc 2.28 or later). The installer chooses the
file automatically. You don't need a Rust compiler to use these packages.

Then start your coding agent in this folder and ask it: **"Set up AgentExpense for me,
following SETUP.md."** It creates your ledger with `make new-ledger`, asks for your
name, main currency and accounts, records your starting balances or brings in past
statements, connects the dashboard's agent, and starts the dashboard at
<http://127.0.0.1:8701/expenses/>.

## Where your records live

- **Format 2** is the default for new ledgers. It stores [JSON files](docs/STORE.md)
  in a separate ledger repository and records saves through jj. It can run
  in Python if the native engine is unavailable.
- **Format 3** requires the native engine. It records
  [saves and history](docs/SAVES.md#format-3-saves) in SQLite without jj.
  A small `ledger.json` identifies the ledger. Use the app to edit records
  and a [snapshot](docs/deploy/snapshots.md) to back up the database and evidence.

Installing the engine leaves your ledger in its current format. Switching to
format 3 is a separate, optional step after the first entry or filed statement.
Read the [activation and recovery notes](migrations/README.md#format-3-rehearsals)
before switching.

## Documentation

- [SETUP.md](SETUP.md): the setup conversation, step by step, for a coding agent.
- [policy/BOOKKEEPING.md](policy/BOOKKEEPING.md): the general bookkeeping policy every
  ledger follows; a ledger's own `AGENTS.md` holds only personal rules.
- [docs/](docs/README.md): accounts and currencies, modules, statement readers, agent
  adapters, recurring rules, running the dashboard, versions and releases.
- [AGENTS.md](AGENTS.md): instructions for agents working on the application itself.
- [CHANGELOG.md](CHANGELOG.md) and the [roadmap](docs/ROADMAP.md).

## Development and checks

Every value in `fixtures/ledgers/` is invented: `asha` (INR, every module),
`jordan` (USD with a EUR travel account), `sam` (a move from GBP to EUR) and `empty`.
From the application root:

```sh
export PYTHONDONTWRITEBYTECODE=1
export LEDGER_DIR="$PWD/fixtures/ledgers/asha"
export DASHBOARD_DATA_DIR="$(mktemp -d /tmp/expense-example-data-XXXXXX)"
make verify
make dashboard
make test-server
npm --prefix review-dashboard test
make test-scanner
```

With no ledger selected (no `ledger/` and no `LEDGER_DIR`), the test targets and
`npm --prefix review-dashboard test` use `fixtures/ledgers/asha/` and say so in one
line, so a fresh clone passes its own tests. `make personas` verifies, builds and tests
every fixture. Server tests use disposable repositories and a fake agent and run no
model; browser suites are separate (`make browser-tests`).

The project selects the Node version in `.node-version` through fnm (supported versions
are in `review-dashboard/package.json`); without fnm, launchers warn and use Node on
PATH. To change Node, run `fnm install <v>`, change `.node-version`, and run
`make personas` while nothing else is running.

`LEDGER_DIR` selects the ledger (default: the application's ignored `ledger/`);
relative paths resolve from the caller's working directory, so pass an absolute path
across commands that change directories. Ledger Python CLIs also accept `--root`.
Schemas stay in the application's `schema/`. See [extensions](docs/EXTENSIONS.md)
for custom fields and [ledger migrations](migrations/README.md) for older ledgers.

On format 2, `make commit m="…"` holds the ledger lock while running the shared
Python data verifier and committing the result. When installed, hledger then
checks the generated journal in the background on the server (`EXPENSES_HLEDGER_CHECK=now make commit` keeps it in the commit). `make
verify-data` and `make verify` run by hand also run hledger at once when it is installed.
`make verify` also runs the ledger code tests.

`DASHBOARD_DATA_DIR` selects a generated-output root containing `app/data/` and
`public/data/` (default `review-dashboard/`). A private source stamp follows the
ledger's real path, and builds refuse another ledger's output unless
`DASHBOARD_DATA_REPLACE=1`. Tests and persona runs always use temporary output roots.
See the [dashboard](review-dashboard/README.md) and [server](review-dashboard/server/README.md)
documentation.

Before committing, run `make scan LIST=/path/to/private-identifiers.tsv` with a list
kept outside the repository (`label<TAB>value` per line); output contains only labels
and locations. Review the scanner's limits in `scripts/check_private.py`.

## Versions

The application version is in `VERSION`; `make check-version` confirms the package
files follow it. [CHANGELOG.md](CHANGELOG.md) describes each release with upgrade steps,
and [docs/VERSIONS.md](docs/VERSIONS.md) explains the ledger format, interface and audit
versions. `make update` moves an installation to the newest release and rolls everything
back if a step fails; see [docs/RELEASING.md](docs/RELEASING.md).

## Licence

MIT; see [LICENSE](LICENSE).
