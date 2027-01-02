# Versions and compatibility

AgentExpense versions several things separately. This page says what each version
means and what a change to it asks of you.

| What | Where it is declared | Current |
| --- | --- | --- |
| Application | `VERSION` | see the file |
| Ledger format | `ledger.json` `format` in each ledger | 3 (SQLite); exports and hand edits hold format 2 files |
| Database schema | `user_version` in each ledger's `ledger.sqlite3` | 3 |
| Statement reader interface | `INTERFACE` in each reader module | 1 |
| Agent adapter interface | `Description.interface_version` | 1 |
| Audit lines | `version` on each line of `data/additions/<year>.jsonl` | 1 |
| Review export files | `reviewVersion` in an exported file | 2 |
| Node, for development | `.node-version` (selected with fnm) | see the file |
| Server Python | `review-dashboard/server/.python-version` (selected with uv) | see the file |

## Application version

`VERSION` holds one [semantic version](https://semver.org/). The dashboard's
`review-dashboard/package.json` (and its lock file) and the server's
`review-dashboard/server/pyproject.toml` (and `uv.lock`) carry the same number
as the Rust workspace and its three local packages in `core/Cargo.lock`.
`make check-version` checks these files, the Node pin against `package.json`
`engines.node`, and the server Python pin against `pyproject.toml` `requires-python`.
`make test` and `make doctor` include these checks.
Releases are tagged `vX.Y.Z` and described in [CHANGELOG.md](../CHANGELOG.md),
whose **Upgrade notes** list the steps for each release. `make update` moves an
installation between release tags and never downgrades; [RELEASING.md](RELEASING.md)
describes it and how a release is cut.

What a release number promises:

- **Patch** (`0.1.0` → `0.1.1`): fixes, and while the version is below 1.0 also new
  features. Same ledger format, database schema and interfaces. Updating needs no
  ledger step. A new optional setting can keep an older version from opening the
  ledger once you use it; the Upgrade notes say so.
- **Minor** (`0.1.x` → `0.2.0`): larger new features. It may raise the database schema (the
  update brings the ledger to it for you) or add optional settings, audit fields and
  interface features. Anything that worked keeps working, except where the Upgrade
  notes say otherwise while the version is below 1.0.
- **Major** (`1.x` → `2.0`): may remove things: an old reader or adapter interface,
  a setting, or support for upgrading from a very old database schema. The Upgrade
  notes say what to change first.

Before 1.0 a minor release may also contain a breaking change; its Upgrade notes
then say so and give the steps.

## Ledger format

Optional manifest keys go forward only: an older build with a closed schema
can reject a new optional key even when the ledger format is unchanged. Restore a
snapshot from before the change to go back; removing the key is not enough.

A ledger is one SQLite database (format 3). Each application version reads exactly one
database schema and carries the steps from every schema since 0.3. Opening a ledger checks
both:

- an **older schema** stops with "run make upgrade-ledger";
- a **newer** schema stops and asks for a newer AgentExpense;
- a ledger of **JSON files** (formats 0 to 2) stops with "Convert it with AgentExpense
  0.3.17 first". 0.3.17 is the last release that converts one.
  [migrations/README.md](../migrations/README.md#an-older-ledger-of-json-files) gives
  the steps.

`make upgrade-ledger` needs a stopped server. It builds and checks a new database beside
the old one and then replaces it, so a failure changes nothing. Going back
means the previous application version together with a snapshot from before the upgrade;
`make update` makes one and restores it when an update fails.

The typed documents ([STORE.md](STORE.md)) are strict: every document holds
every key, and an unknown key is an error. Existing data would fail a new or renamed
store field, so such a field needs a schema step, as does any change that rewrites stored
data. Ledger extensions ([EXTENSIONS.md](EXTENSIONS.md)) change without one:
`make extension-update NAME=…` brings the entries in step.

## Statement readers

Reader modules declare `INTERFACE = 1` ([docs/READERS.md](READERS.md)). The server
discovers built-in readers and personal readers in `<ledger>/readers/`, and stops
discovery for an interface it does not support rather than guessing. New optional
reader features keep interface 1. A change existing readers cannot satisfy gets
interface 2, and a release that drops interface 1 is a major release that says how
to update personal readers.

## Agent adapters

Adapters declare `interface_version=1` ([docs/ADAPTERS.md](ADAPTERS.md)). The same
rules apply as for readers. The person installs the agent programs; the application lists
the versions it was tested with in `scripts/agent_programs.py` and uses another version only
when its [isolation check](ADAPTERS.md#installed-programs) passes. Adding a tested version
is a patch or minor change of its own.

## Audit lines

Each audit line carries its own `version` (currently 1, defined by
`schema/additions.schema.json`). Lines are append-only and never rewritten. New
kinds and optional fields are added within version 1. A new line version is only
added alongside the old one: the application keeps reading every older line
version, so history stays valid without a migration.

## Review export files

Exported Review files carry `reviewVersion` 2. Import accepts that version.

## Tools

`make doctor` checks these offline and prints a fix for each problem:

| Tool | Requirement | Why |
| --- | --- | --- |
| Node | the version in `.node-version`, through fnm; development only | One tested runtime for building and testing the page. A release ships its page, so there `make doctor` asks for no Node, fnm or npm. Without fnm, Node on `PATH` is used with a warning. `engines.node` in `package.json` must include it. |
| npm | ships with that Node; development only | Installs the locked packages that build the page. |
| System `python3` | 3.11 or newer | Standard-library launchers such as `make doctor`, `make install` and `make update`. |
| Server Python | the minor in `review-dashboard/server/.python-version` and minimum in `pyproject.toml` | Server, ledger tools and their tests. `make install` can download it through uv. Python and uv pins are tested together by the [weekly upgrade check](RELEASING.md#continuous-integration). |
| uv | a recent release that can provide the pinned Python or use an installed interpreter | Runs the server environment from `uv.lock`. `make doctor` warns when uv offers no stable download and the pinned interpreter is absent. |
| `jpegtran`, `oxipng` | optional | Compress JPEG and PNG receipts, respectively. Missing tools leave receipts of that format uncompressed. |
| hledger | 1.25 or newer, optional | The second check and the hledger reports; see below. |
| git | any recent release | `make update` fetches releases with it. |

**hledger 1.25.** hledger is optional: the JSON strict check is the gate, and without
hledger only the hledger reports, the background second check and hledger's check of a
restored or upgraded ledger are missing. When it is
installed, the app writes a journal with `account` and `commodity`
declarations, quoted commodity names, total costs (`@@`), balance assertions and
periodic `~` rules, then runs `hledger check -s ordereddates` (strict checks of
declared accounts and commodities, plus date order) and `--forecast=START..END`.
hledger's manual gives 1.25 as the release from which signed
costs, which at-cost (`-B`) totals depend on, behave as they do now; every other feature above
is older. So 1.25 is the minimum. The test suites run only on the hledger installed
where they run, so versions between 1.25 and that one are expected to work but are
not exercised. Raise this minimum when the app starts to use a newer feature.
