# Documentation

Start with [SETUP.md](../SETUP.md) to set up a ledger with a coding agent, and the
[README](../README.md) for an overview.

## Using AgentExpense

| Document | Covers |
| --- | --- |
| [SETUP.md](../SETUP.md) | The setup conversation for a coding agent: prerequisites, the ledger, accounts, starting balances or history, modules, the in-app agent, starting the dashboard |
| [policy/BOOKKEEPING.md](../policy/BOOKKEEPING.md) | The general bookkeeping policy; a ledger's `AGENTS.md` adds personal rules |
| [Ledger template](../templates/ledger/README.md) | What a new ledger holds; its [readers](../templates/ledger/readers/README.md) and [private checks](../templates/ledger/checks/README.md) |
| [CURRENCIES.md](CURRENCIES.md) | Account currencies, formatting, separate totals and currency-change commands |
| [MODULES.md](MODULES.md) | Optional investments, history lookup and weekly review; fuel |
| [EXTENSIONS.md](EXTENSIONS.md) | Ledger-specific entry fields: built-in fuel and a ledger's own extensions |
| [STORE.md](STORE.md) | The ledger's documents: every document and field, the layout and the agent's answer |
| [RULES.md](RULES.md) | Recurring rules, varying amounts and saved bills |
| [READERS.md](READERS.md) | Statement readers (interface 1), generic CSV and spreadsheet options, unknown formats |
| [ADAPTERS.md](ADAPTERS.md) | The in-app agent: choosing an adapter, isolation, sign-in and checks |
| [deploy/](deploy/README.md) | Running the dashboard: local, systemd, launchd, reverse proxy, tailnet; access settings and security notes |
| [RELEASING.md](RELEASING.md) | Updating with `make update`, the update notice, cutting releases, CI |
| [VERSIONS.md](VERSIONS.md) | What versions mean: application, ledger format, interfaces, audit lines |

## Working on the application

| Document | Covers |
| --- | --- |
| [ARCHITECTURE.md](ARCHITECTURE.md) | With diagrams: the parts, what an agent can reach, how its answer is checked, how an expense, a statement, a recurring rule, the weekly review and an update work, and where the code is |
| [AGENTS.md](../AGENTS.md) | Instructions for agents changing the application |
| [ROADMAP.md](ROADMAP.md) | Phases and their status, releases and what comes next |
| [Tasks outside the web client](WEB-CLIENT-GAPS.md) | What the page took over from commands and file edits in 0.3.11, and what still needs the operator |
| [Ledger upgrades](../migrations/README.md) | Database schema steps, and converting an older ledger of JSON files |
| [Dashboard](../review-dashboard/README.md) and [server](../review-dashboard/server/README.md) | Data builds, routes, the API, queue and adapters |
| [Weekly review](../review-dashboard/server/WEEKLY-REVIEW.md) | Schedule and run reviews, read reports and act on findings |
| [Card statement layout](../scripts/statements/README.md) | The fictional example card statement and its reader |
| [Price sources](../scripts/prices/README.md) | Investment price source interface |
| [Browser tests](../review-dashboard/tests/browser/README.md) | Headless browser suites and captures |
| [Setup walkthrough](../scripts/tests/setup_walkthrough.md) | The acceptance test: a fresh agent sets up a fictional person from the docs alone |
