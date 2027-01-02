# Releasing and updating

A release is a `vX.Y.Z` tag on `main` whose `VERSION`, package files and changelog
agree. Installations update between release tags with `make update`.
[VERSIONS.md](VERSIONS.md) says what each kind of version change promises.

## Cutting a release

1. Start from a green `main`: CI passes (offline suites for every persona, the update
   test, the browser suites and the scans).
2. Choose the number: patch for fixes and smaller features, minor for larger features, a
   ledger format change or a raised runtime requirement before 1.0, and major for removals
   (see [VERSIONS.md](VERSIONS.md)).
3. Put the number in `VERSION`, `review-dashboard/package.json`,
   `review-dashboard/package-lock.json` (both `version` fields at the top),
   `review-dashboard/server/pyproject.toml` and the `expense-dashboard-server` entry in
   `review-dashboard/server/uv.lock`. Update `workspace.package.version` in
   `core/Cargo.toml` and the four corresponding workspace package entries in
   `core/Cargo.lock`. Update the `agentexpense-core` entry in `core/fuzz/Cargo.lock`
   to the same version. Run `make check-version`.
4. In `CHANGELOG.md`, rename `## [Unreleased]` to `## [X.Y.Z] - YYYY-MM-DD` and start a
   new empty `## [Unreleased]` above it. The section must have **Upgrade notes**: numbered
   steps an agent can follow. A release that raises the database schema says so there.
5. A release that raises the database schema also changes `schema.sql` and its two version
   constants and adds a step, `migrations/NNNN_what_changes.sql`
   ([migrations/README.md](../migrations/README.md) says how). `make test-update` builds
   exactly such a release (the current schema plus one) in a temporary repository, so it
   shows the steps a real one needs.
6. Run `make personas`, `make test-update` and `make doctor`, and run **Browsers and update**
   by hand on the release branch (`gh workflow run browsers.yml --ref <branch>`); it must pass
   before tagging. Then commit "Release X.Y.Z" on `main`.
7. Enable immutable releases in the GitHub repository settings before the first wheel release. Tag and push:
   `git tag -a vX.Y.Z -m "AgentExpense X.Y.Z"` (an annotated tag; in a jj
   repository run it with git, which is colocated), then push `main` and the tag.
   [GitHub immutable release documentation](https://docs.github.com/en/code-security/concepts/supply-chain-security/immutable-releases)
8. The **Release** workflow builds and tests CPython stable ABI wheels for Linux x86_64
   (manylinux with glibc 2.28+) and macOS arm64 (macOS 11+), and builds the dashboard
   page once, with no ledger selected, as `agentexpense-page-X.Y.Z.zip`
   (`scripts/release_page.py pack`). It checks the tag, version
   files and dated changelog section, then uploads both tested wheels, the page and
   `SHA256SUMS` to a draft, publishes it and checks that GitHub made the release immutable.
   The notes come from the version's changelog section.

A pre-release is tagged `vX.Y.Z-rc.N` with the same steps; `make update` ignores it
unless run with `--pre`, and the GitHub release is marked as a pre-release.

## Updating an installation

Run the updater from the application folder on the computer that runs AgentExpense.

```sh
make update               # shows what changed, then asks
make update ARGS="--yes"  # no question
```

The updater uses the shell's `LEDGER_DIR` or the application's `ledger/` folder.
If neither selects a ledger, it uses the absolute `LEDGER_DIR` from the service
named in `local.json`. It reads the systemd user unit's `Environment=` settings
or the loaded launchd agent's plist. It stops if the configured service cannot
be inspected or selects a different ledger.
When updating from a release older than this change, export the service's
`LEDGER_DIR` before running `make update` because the installed updater starts
the process.

Other options: `--check` only shows whether an update is available and what it changes, `--to vX.Y.Z` picks a release other than the newest (never an older
one), `--pre` includes pre-releases, `--remote NAME` reads tags from another remote.

`make update`:

1. runs `make doctor` and stops on blocking problems;
2. refuses when the application checkout has local changes or commits that the release
   doesn't contain. Customisations belong in your ledger (its `AGENTS.md`, rules,
   settings and personal readers) or in the ignored `local.json`;
3. fetches tags from the remote (`updates.remote` in `local.json`, default `origin`),
   picks the newest release above `VERSION` and shows the changelog sections in between;
4. asks for confirmation unless `--yes`; refuses when the ledger is not a SQLite ledger;
5. records where the checkout is, stops the server, seals a checkpoint of the ledger, then checks out the release
   **detached at its tag** with `git switch --detach <tag>`. This also works in a jj
   clone colocated with Git and never moves a branch you keep;
6. runs `make install` to bring the installed dependencies and the server Python
   interpreter in line with the release's lockfiles and interpreter pin, and to
   install the release's verified Rust wheel and [page](#the-dashboard-page). It
   needs no Node and installs no npm packages;
7. runs the release's `make doctor`, then `make upgrade-ledger` for the selected ledger, which
   brings its database to the release's schema;
8. checks version agreement and the built page. With a ledger, it verifies a sealed
   snapshot and builds dashboard data from that snapshot. Without a ledger, it runs
   `make update-checks`, which checks the page without generating ledger data.
9. restarts the server when `local.json` names a service, and waits until it stays up
   and answers on the `EXPENSES_PORT` that its definition sets:

   ```json
   {"service": {"systemd": "expense-dashboard.service"}}
   {"service": {"launchd": "org.example.agentexpense"}}
   ```

   `systemd` restarts a `systemctl --user` unit; `launchd` runs
   `launchctl kickstart -k gui/<uid>/<label>`. Without `service`, no service is touched.

If any step after checkout fails or you press Ctrl-C, `make update` rolls back.
It returns the checkout to where it was (your branch, if you were on one), reinstalls that
release's dependencies where they differ, restores the prior Rust installation and
page from their local checkpoint, restores the ledger's checkpoint if nothing has saved
since, rebuilds the dashboard data when a ledger is selected, and
restarts a configured service. It then prints
the step that failed and each part it restored, or each part it couldn't.

The updater that runs is the installed release's own, so a new release must keep working
with it. To test that, build the previous release's wheel from its tag, then run
`AGENTEXPENSE_UPDATE_FROM=vX.Y.Z AGENTEXPENSE_UPDATE_FROM_WHEEL=/path/to/its.whl make test-update`.
Releases up to 0.3.17 ship no page: they need Node, and their updater builds their own page
again with npm when it rolls back. Remove Node from the server only after the update from
0.3.17 has succeeded.

`make doctor` warns if the installed frontend is unstamped or its version differs
from the application's `VERSION`.

The server needs the wheel. If it is unavailable or fails verification, retry `make install` once the GitHub release is published or use the
local wheel method in [CORE.md](CORE.md#release-wheels), with `RELEASE_PAGE` for the page. With a local Git remote that
has the release tags and cached or installed dependencies, that method also works
for an offline update.

With a ledger, the updater stops the configured service,
fences SQLite writes, and seals a database and evidence checkpoint before changing
releases. It builds the dashboard from a sealed generation. Once the installed
release passes its checks, the updater records the live revision and lifts the
fence. It keeps the checkpoint until the service stays up, or until the checks
finish if there is no configured service.

If the restart fails or is interrupted, the updater stops the service and
reinstates the fence under the ledger lock before comparing the live revision.
If the revision is unchanged, rollback restores the checkpoint and dashboard
pointer with a fresh database incarnation, rebuilds the previous release, then
lifts the fence and restarts the service. Failures before the fence is lifted
follow the same checkpoint rollback. If the revision advanced, rollback restores
the application and keeps the live ledger and checkpoint. The service stays
stopped and SQLite writes stay fenced because the previous release may be
incompatible with the live ledger. Keep the checkpoint under `drafts/` until
recovery succeeds. The fence at `.format3/update` records the checkpoint's
relative path.

The updater runs from the installed release. For a one-time update from 0.3.2
or earlier with an activated format 3 ledger and a configured service:

1. Stop the service and save a copy of `local.json` outside the application
   folder. The updater refuses a folder with files git does not ignore.
2. Remove the `service` setting from `local.json` for this run.
3. Run `LEDGER_DIR=/path/to/ledger make update`.
4. Put the original `local.json` back, then start the service.

### The dashboard page

A release checkout never builds its page. `make install` downloads
`agentexpense-page-X.Y.Z.zip`, checks it as it checks [the wheel](CORE.md#release-wheels)
and only then replaces `review-dashboard/dist`. If the file is missing or its checksum is
wrong, `make install` stops and says so, and the page from before stays in place.
To install a downloaded file instead, set `RELEASE_PAGE=/absolute/path/to/agentexpense-page-X.Y.Z.zip`
and keep the release's `SHA256SUMS` beside it.

Any other checkout, and a release checkout with changes under `review-dashboard/`,
installs the npm packages and builds the page with `make build-frontend`. To build one at
an unchanged release tag, run `npm --prefix review-dashboard ci` and
`npm --prefix review-dashboard run build`.

### Going back by hand

`make update` never downgrades. Stop the server and check out the earlier
application tag (`jj new vX.Y.Z` or `git switch --detach vX.Y.Z`).

Choose a release that supports the live database's schema, or restore a snapshot from
before the update ([snapshots](deploy/snapshots.md)). A successful update removes its
sealed checkpoint. With `LEDGER_DIR` set, run `make install`, `make verify-data` and
`make build-frontend`. Then start the service.

### Finishing an incomplete format 3 rollback

When a rollback can't finish, `make update` says so, names the sealed checkpoint and
leaves the server stopped and the ledger fenced, so nothing can be saved. With the
server still stopped and `LEDGER_DIR` set:

1. Only if the output does **not** say that the ledger moved on, put the checkpoint
   back. This replaces the live ledger, so never run it on a ledger that moved on:
   `uv run --locked --project review-dashboard/server python scripts/ledger/format3_snapshot.py restore-update --root <checkpoint> --destination "$LEDGER_DIR"`.
2. Run `make install`, `make verify-data` and `make build-frontend`. Stop if one fails.
3. Remove `.format3/update` from the ledger, then start the server.
4. Once the dashboard works, remove the `.release-checkpoint-…` folder under `drafts/`.

## Updating from the page

**Settings › Installation & updates** can do the same without a terminal when the server
runs as the systemd user unit that `local.json` names:

- **Check for updates** runs `scripts/update.py --check`: the prerequisites, the checkout
  and the ledger are checked, the tags are fetched, and the page shows the changelog.
- **Update to …** installs the newest release that this check or the daily one found, and no other. It runs
  `scripts/update.py --yes --to …` in a transient unit, `<service>-update.service`,
  because stopping the server's own unit would stop the update with it.
- **Restart server** restarts the unit.

Only someone who may change the ledger can start these ([deployment](deploy/README.md)).
The updater records each step and its result in `update-run.json` in the server's state
directory; the page reads it until the server is back. A result from before `make update` changed the version is not shown. For the full output, run
`journalctl --user -u expense-dashboard-update.service`.

If the server does not come back, use the terminal: see [Going back by hand](#going-back-by-hand).
On launchd, and for a server started by hand, the page shows the `make update` command.

## The update notice

The dashboard can show when a newer release exists. It is off unless `local.json`
turns it on:

```json
{"updates": {"notice": true, "remote": "origin"}}
```

When on, the server lists the remote's tags with `git ls-remote` at most once a day
(the time is kept in its state directory, so restarts don't add checks) and sends
nothing else. Settings then says that you are on the latest version, or offers the newer
one with **Update to …**, or with the `make update` command where the page can't update.
Opening Settings never contacts the remote. Without the notice, only **Check for updates**
does. `"pre": true` includes pre-releases, for an installation that tests them.

## Continuous integration

`make lint` also runs as part of `make test`. After installing the locked development
dependencies, the checks run offline and report new Ruff, ty and Oxlint diagnostics,
type errors in the plain JavaScript of `scripts/` and `review-dashboard/scripts/`
(`review-dashboard/tsconfig.scripts.json`), files, exports and packages that nothing
uses (`review-dashboard/knip.json`), and source files that differ from the Ruff or
Oxfmt default formatting (Markdown is not formatted). ty reads the types of the Rust
binding from `tools/typings/agentexpense_core.pyi`; change them with the binding, and
`core/tests/test_typings.py` fails when its names or parameters differ. Two Oxlint rules
of our own (`tools/oxlint-clock-rules.mjs`) refuse page tests that read or wait on the real
clock. A diagnostic can move to a different line without changing its baseline entry. To shrink [the baseline](../tools/lint-baseline.json)
after fixing findings, run `make lint` first, then
`uv run --locked --offline --project review-dashboard/server python scripts/lint.py --write-baseline`
and review the baseline diff. Dashboard TypeScript still has its own check in
`npm --prefix review-dashboard run lint` and the build.
Run `git config blame.ignoreRevsFile .git-blame-ignore-revs` to skip the formatting commit in `git blame`.

The six GitHub Actions workflows live under `.github/workflows/`.
`make check-workflows` checks their structure offline, including that every third-party
action is pinned to a full commit SHA (the release it came from is noted beside it), that
every job has a time limit, and the trigger split below.
Downloaded tools are checked too: gitleaks against its release checksums, and jj and
hledger against the `JJ_SHA256` and `HLEDGER_SHA256` pins in `.github/actions/setup`.
CI uses the hledger version development uses, not Ubuntu's older package. To move to a newer action or tool, look
up the release's commit SHA or archive digest and change both together.

- **CI** (`ci.yml`), on every pull request and every push to `main` or a `release-*`
  branch: the personal-data scan with an empty list made in the job (the real list stays
  private), a pinned gitleaks secret scan, then for each fictional persona `make doctor`,
  `make dashboard`, the server tests, the dashboard tests and `make test-scanner`.
  The Asha job also runs `make lint` once for the checkout.
  These install no browser, so the browser cleanup probe in `make test-scanner` is
  skipped with its reason.
  The Rust jobs run the property tests with 1,024 cases per property on Linux and macOS.
- **Rust safety** (`rust-safety.yml`) checks both Rust dependency graphs at the
  same times as CI, daily and by hand. All but pushes also
  run Kani in a separate job alongside Miri and both fuzz targets. Fuzzing tries new
  inputs each time, so it can fail a pull request for an older bug.
  See [Rust checks](#rust-checks) below.
- **Browsers and update** (`browsers.yml`), on `v*` tags, by hand (`workflow_dispatch`,
  before each release) and weekly: one `make test-update` job, and the headless browser suites with
  Playwright 1.64.1 in Chromium, Firefox and WebKit, every persona and size, in Light
  only (`THEMES=light`; Dark is for the grading round). Each engine and persona is its own
  job (12 in parallel, about 35 minutes). The Chromium Asha job
  also runs the browser cleanup probe, which must not be skipped there. To check a change before a
  release, run it by hand from the Actions tab.
- **Agent programs** (`agent-programs.yml`), weekly: installs the newest tested version of
  each agent program, and the newest release of Codex and Claude Code, in a temporary
  folder and runs `make agent-check` on it offline. A failure of the newest release means
  that agent will pause where the program updates itself; see
  [Installed programs](ADAPTERS.md#installed-programs). CI never signs in or runs a model.
- **Python and uv upgrades** (`python-upgrade.yml`), weekly and by hand: verifies the
  newest stable uv archive against its GitHub release digest, then uses uv to select
  the newest stable CPython. When either pin moves, the job syncs the server lock,
  reports package version changes and source builds, builds the Rust core, and runs
  the offline ledger, migration and server suites. A passing run opens one pull
  request for the pins that moved. This needs **Settings › Actions › General › Allow
  GitHub Actions to create and approve pull requests** in the repository. GitHub does
  not start CI for a pull request that a workflow opens; close and reopen it to run
  the checks. Merge it for a minor release with numbered Upgrade notes to run
  `make install`, then `make doctor`.
- **Release** (`release.yml`), on a `v*` tag: see step 8 above.

## Rust checks

The three application crates inherit `unsafe_code = "forbid"` from the workspace.
The separate fuzz package uses the same lint. It applies to our own Rust code.
SQLite, Python and third-party dependencies still need integration tests.

Run these from the application root. The fetch, installation and dependency
check steps need network access. CI pins the Linux cargo-deny download by SHA-256.

```sh
cargo install cargo-deny --version 0.22.3 --locked
cargo fetch --locked --manifest-path core/Cargo.toml
cargo fetch --locked --manifest-path core/fuzz/Cargo.toml
make check-rust-deps
PROPTEST_CASES=1024 cargo test --locked --offline --manifest-path core/Cargo.toml -p agentexpense-core --test properties
make rust-nightly
make miri
make fuzz FUZZ_SECONDS=60
make kani-setup
make kani
```

- cargo-deny reads `core/deny.toml` for both lockfiles. It blocks known
  vulnerabilities, yanked packages, unapproved licenses, unexpected registries
  and Git sources. Review duplicate-version warnings when updating pins.
- Proptest checks split payments, single-unit discrepancies, currency transfers
  with and without costs and corrections across decimal scales. Keep a failing
  seed or a minimized regression test when fixing a failure.
- `make rust-nightly` installs the pinned development toolchain, Miri and
  cargo-fuzz. Miri interprets the pure Rust ledger unit tests. The SQLite and
  Python tests run natively in `make test-core` and the Linux writer parity job.
- `make kani-setup` installs the pinned Kani verifier and fetches the locked
  dependencies. Run it once and again when the pin or dependencies change.
  `make kani` checks the pure Rust library offline, one proof at a time.
  Normal builds and tests do not require Kani.
- The [money proofs](../core/agentexpense-core/src/money/proofs.rs) check
  addition and multiplication from −99 to +99 cents, mixed scales for
  single-digit coefficients and ties-to-even rounding from two digits to one.
  The [calendar proofs](../core/agentexpense-core/src/commands/rules/payments/proofs.rs)
  check month lengths, consecutive month boundaries and monthly and annual
  occurrences. They cover years 1–9999, anchor days 1–31 and signed 32-bit
  offsets. The occurrence proof checks a returned date or refusal and excludes
  destruction of the error's recursive JSON payload. Keep unwinding checks
  enabled when adjusting these bounds.
- Each fuzz target gets the time budget in seconds. Use fictional seeds only.
  The first corpus directory is writable and ignored. Tracked examples in
  `core/fuzz/seeds/` are read-only inputs. CI uploads crash inputs on failure.
  To reproduce one on Linux, run the following with its target and artifact.

```sh
cd core
cargo +nightly-2026-11-15 fuzz run ledger_json fuzz/artifacts/ledger_json/crash-REPLACE
```
