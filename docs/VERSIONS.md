# Versions and compatibility

AgentExpense versions several things separately. This page says what each version
means and what a change to it asks of you.

| What | Where it is declared | Current |
| --- | --- | --- |
| Application | `VERSION` | see the file |
| Ledger format | `ledger.json` `format` in each ledger | 2 |
| Statement reader interface | `INTERFACE` in each reader module | 1 |
| Agent adapter interface | `Description.interface_version` | 1 |
| Audit lines | `version` on each line of `data/additions/<year>.jsonl` | 1 |
| Review export files | `reviewVersion` in an exported file | 2 |
| Node | `.node-version` (selected with fnm) | see the file |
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

- **Patch** (`0.1.0` → `0.1.1`): fixes only. Same ledger format, interfaces and
  settings. Updating needs no ledger step.
- **Minor** (`0.1.x` → `0.2.0`): new features. It may raise the ledger format (the
  update runs the migration for you) or add optional settings, audit fields and
  interface features. Anything that worked keeps working, except where the Upgrade
  notes say otherwise while the version is below 1.0.
- **Major** (`1.x` → `2.0`): may remove things: an old reader or adapter interface,
  a setting, or support for upgrading from a very old ledger format. The Upgrade
  notes say what to change first.

Before 1.0 a minor release may also contain a breaking change; its Upgrade notes
then say so and give the steps.

## Ledger format

Optional manifest keys go forward only: an older build with a closed schema
can reject a new optional key even when the ledger format is unchanged. Downgrade
the application together with its ledger checkpoint; removing the key is not a
migration and must never reset an audit boundary.

Each application version reads exactly one ledger format and carries migrations
from every older one. A ledger without `ledger.json` is format 0. Every entry point
reads `ledger.json` first:

- an **older** format stops with "run `make upgrade-ledger`";
- a **newer** format stops and asks for a newer AgentExpense.

`make upgrade-ledger` takes the ledger lock, requires a clean working copy,
records a checkpoint commit, runs each migration in turn, verifies the result and
compares the journal, hledger reports and dashboard data with the checkpoint. It
commits "Upgrade ledger format k → k+1 (app vX.Y.Z)". Going back means the previous
application version together with the checkpoint commit. See
[migrations/README.md](../migrations/README.md).

Format 2, the typed store ([STORE.md](STORE.md)), is strict: every document holds
every key, and an unknown key is an error. Existing data would fail a new or renamed
store field, so such a field gets a new format number and a migration, as does
any change that rewrites stored data. Ledger extensions ([EXTENSIONS.md](EXTENSIONS.md))
change without a format number: `make extension-update NAME=…` brings the entries in
step. Format 1 could gain optional fields without a new number; `migrations/README.md`
keeps those additions as history.

## Statement readers

Reader modules declare `INTERFACE = 1` ([docs/READERS.md](READERS.md)). The server
discovers built-in readers and personal readers in `<ledger>/readers/`, and stops
discovery for an interface it does not support rather than guessing. New optional
reader features keep interface 1. A change existing readers cannot satisfy gets
interface 2, and a release that drops interface 1 is a major release that says how
to update personal readers.

## Agent adapters

Adapters declare `interface_version=1` ([docs/ADAPTERS.md](ADAPTERS.md)). The same
rules apply as for readers. Each shipped CLI adapter also pins its CLI version in
`review-dashboard/package.json`; changing a pin goes through `make agent-upgrade ADAPTER=<id>`
and the offline allow-list checks, and is a patch or minor change of its own.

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
| Node | the version in `.node-version`, through fnm | One tested runtime for builds, tests and the agent CLIs; without fnm, Node on `PATH` is used with a warning. `engines.node` in `package.json` must include it. |
| npm | ships with that Node | Installs the locked dashboard and agent CLI packages. |
| System `python3` | 3.11 or newer | Standard-library launchers such as `make doctor`, `make install` and `make update`. |
| Server Python | the minor in `review-dashboard/server/.python-version` and minimum in `pyproject.toml` | Server, ledger tools and their tests. `make install` can download it through uv. Python and uv pins are tested together by the [weekly upgrade check](RELEASING.md#continuous-integration). |
| uv | a recent release that can provide the pinned Python or use an installed interpreter | Runs the server environment from `uv.lock`. `make doctor` warns when uv offers no stable download and the pinned interpreter is absent. |
| `jpegtran`, `oxipng` | optional | Compress JPEG and PNG receipts, respectively. Missing tools leave receipts of that format uncompressed. |
| hledger | 1.25 or newer, optional | The second check and the hledger reports; see below. |
| jj or git | jj 0.47.1+ for writes; git for legacy history | Ledgers are version-controlled; dashboard saves commit with Jujutsu colocated with git. |

**hledger 1.25.** hledger is optional: the JSON strict check is the gate, and without
hledger only the hledger reports, the background second check and, during a ledger upgrade,
hledger's own check and report comparison are missing (the upgrade's other checks still run). When it is
installed, the app writes a journal with `account` and `commodity`
declarations, quoted commodity names, total costs (`@@`), balance assertions and
periodic `~` rules, then runs `hledger check -s ordereddates` (strict checks of
declared accounts and commodities, plus date order) and `--forecast=START..END`.
The migration comparison reads `print`, `register`, `balance --flat` and
`balance --flat -B`. hledger's manual gives 1.25 as the release from which signed
costs, which `-B` totals depend on, behave as they do now; every other feature above
is older. So 1.25 is the minimum. The test suites run only on the hledger installed
where they run, so versions between 1.25 and that one are expected to work but are
not exercised. Raise this minimum when the app starts to use a newer feature.


Jujutsu 0.47.1 is the minimum supported version for audit templates (`json`,
`stringify`, `Commit.diff().files()`, and git patch formatting). It is the tested
floor, rather than a claim that all these features first appeared in that release.
`make doctor` checks this offline and refuses older installed versions. History
checks emit one batched log over main; no remote repository is contacted.
