# Web client inventory

The tables preserve the original gaps and proposed locations from the 0.3
development tree. **Items 1–23 and agent selection are available locally**
under [Settings](WEB-SETTINGS.md). The guide lists
the actual controls and the work an operator still needs to do. A release
has yet to be assigned. **Items 24–30 remain in the investigation backlog.**

An **owner** makes bookkeeping decisions. An **operator** manages the computer
running the app. One person can do both. Today the server checks who may
[write to the ledger](deploy/README.md). It has no separate web administrator
role. A dashboard writer should never need general access to the server's files.

File names below identify where settings live. On format 3, follow the
[checked hand-edit workflow](SAVES.md) for supported store changes. The old
JSON files at the ledger root are frozen. Personal instructions and machine
configuration live outside the store.

## First priority for owners

These are recurring decisions people can make without managing the server.
Today they require write access to the ledger or its personal instructions.

| Task | Current route and gap | Proposed control |
| --- | --- | --- |
| 1. Change personal bookkeeping instructions | The whole file is now in **Settings → Instructions & access → Whole rules file**. Before, edit [Rules for entries](../SETUP.md#5-personal-rules-and-optional-modules) in the ledger's `AGENTS.md`. Older files can send the entire file to Add. | **Settings → Bookkeeping**. Show what Add receives, preview changes and edit only this section. Flag older files before splitting them. |
| 2. Change account display names and aliases | [Account setup](../scripts/ledger/setup_ledger.py) accepts labels and aliases. Existing accounts need a `data/accounts.json` change. | **Accounts → Account details**. Edit the label and words used to identify the account. Keep the underlying account path stable. |
| 3. Choose a statement reader and printed identifier | Setup accepts `--reader` and `--identifier`. [Statements](../review-dashboard/app/live/statement-account.tsx) can assign a file to an account and [Apply can save reader details](../review-dashboard/server/bank_statements.py). There is no independent editor. | **Account details → Statements**. Choose a compatible installed reader, display a masked identifier and check a sample file. |
| 4. Inspect, change or forget a saved column mapping | [Apply can remember a mapping](../review-dashboard/app/live/statement-detail.tsx). Changing saved [generic reader options](READERS.md) independently requires account metadata access. | **Account details → Statements**. Preview dates, amounts and columns before saving. Offer reset for future imports. |
| 5. Exclude categories from automatic recurring rules | [Recurring preferences](RULES.md) use `never-automatic` in `data/recurring-settings.json`. Pausing an individual rule has a different scope. | **Rules → Preferences**. Select categories, explain which subcategories match and leave existing rules alone. |
| 6. Choose shared number and date formatting | [Ledger creation](../SETUP.md) accepts `LOCALE`. Later changes require the ledger's `locale` field. | **Settings → Display**. Preview a number and date, or return to browser defaults. Keep time zones automatic. |

## Other owner workflows

These need ledger write access. Put each action next to the records it affects.
For changes affecting several records, show the proposed changes before saving.

| Task | Current route and gap | Proposed control |
| --- | --- | --- |
| 7. Create accounts or categories before using them | [First run](../review-dashboard/app/first-run.tsx) and imports cover common cases. [Manual entry](../review-dashboard/app/live/hand-finish.tsx) can create exact account paths and points accounts during a save. `make add-account` also works independently. | **Accounts → Add**. Support standalone creation, including points programme codes and optional custom paths. |
| 8. Manage category names and grouping | An entry can be reclassified. The inherited category on an [expense account](../scripts/ledger/store_models.py) lives in `data/accounts.json`. | **Accounts → Categories**. Preview affected subcategories and past reports before changing labels. |
| 9. Start on an earlier date or supply missing opening balances | [First run](../SETUP.md) uses today for balances and also offers statement import. `make opening-balances` accepts a date, respects an existing start date and refuses duplicate openings. | **Setup → Starting balances**. Explain how earlier statement rows are treated. The same screen now corrects an existing opening. |
| 10. Create qualifying rules from past payments | `make rules-backfill` invokes a [bulk action](../review-dashboard/server/rules_service.py) with no corresponding Rules button. | **Rules → Find recurring payments**. Preview proposed rules and allow the owner to skip unsuitable ones. |
| 11. Advance stale schedules past recorded payments | [Rules](../review-dashboard/app/rules.tsx) can catch up one rule. `make rules-catch-up` applies the operation across rules. | **Rules → Catch up**. Preview each old and new due date. Explain that this uses payments already recorded and creates no new ones. |
| 12. Show or hide investment views | [Investment settings](MODULES.md) use `modules.investments`. Disabling it also disables price processing. | **Settings → Investments**. Explain the price effect and preserve recorded transactions. |
| 13. Select a price source and map holdings | Configure `modules.investments.prices` and the [source's fund mapping](../scripts/prices/README.md). The operator supplies the source and any scheduled job. | **Investments → Prices**. Choose an installed source, map holdings and show missing matches and last price dates. |
| 14. Maintain manual prices | Enter dated prices in `data/prices/mutual-funds.prices`. Accounts already shows the resulting values. | **Investments → Prices**. Validate commodity, date and amount. Preview replacements. |
| 15. Decide which extra fields Add should ask about | [Edit entry](EXTENSIONS.md) supports installed fields. Each listed extension's `ask` flag controls what the agent is asked to fill. | **Settings → Extra fields**. Let owners change this preference for installed fields, including fuel, while retaining existing values. |
| 16. Maintain fuel readings | [Review](../review-dashboard/app/review/fuel-log.tsx) displays the fuel log. The underlying `data/fuel-log.json` needs separate maintenance. | **Fuel log**. Add or correct readings with checks for existing links to expenses. |

## Tasks shared with the operator

The owner needs visibility or a decision here. The operator must first provide
a trusted source, destination or service. These controls would require new web
support even where a command already exists.

| Task | Current access | Proposed boundary |
| --- | --- | --- |
| 17. Allow the agent to consult older records | The operator sets [`modules.history.oldLedger`](MODULES.md) to a readable journal. This grants the agent access to additional private data. | **Settings → History** could show the approved source and allow consent or withdrawal. Keep arbitrary file selection on the host. |
| 18. Enable fuel tracking or install new fields | [Extension setup](EXTENSIONS.md) can require a definition, a fuel log and `make extension-update` across existing entries. | **Settings → Extra fields** could show prerequisites and preview built-in setup. Keep custom definitions and migrations with the operator. |
| 19. Check prices now or diagnose stale prices | The operator runs or schedules [the price job](../scripts/prices/update_fund_prices.sh), which can contact an external source. | **Investments → Prices** could show the last result and request a refresh of the configured source. Keep scheduling and code on the host. |
| 20. Check backup readiness or request a snapshot | The operator configures [format 3 snapshots](deploy/snapshots.md), a sync folder and delay, or runs `make snapshot` with a destination and retention limit. | **Settings → Backups** could show the last checked snapshot and request one at an approved destination. A local snapshot alone does not confirm an external backup. |
| 21. See whether updates are available | [Settings](../review-dashboard/app/live/update-notice.tsx) shows a notice only when enabled in [`local.json`](../scripts/local_settings.py). The operator chooses the release source. | **Settings → Updates** could always show the installed version, check status and whether daily checks are enabled. Explain any network access before offering an opt-in. |
| 22. Diagnose installation or data problems | The [Queue ledger check](../review-dashboard/app/live/ledger-check.tsx) already supports rechecking a save and requesting help. `make doctor`, `make verify-data` and `make private-checks` have wider scope. | **Help → Diagnostics** could show safe summaries and next steps. **Settings → Installation & updates** now runs `make doctor` and `make verify-data`. Private scripts stay on the host. |
| 23. Obtain the full accounting journal | Review exports decisions. The [generated journal](SAVES.md) comes from a consistent store export. | **Export** could offer an explicitly authorised journal download. It contains private history and cannot restore the ledger and its evidence. |

## Backlog for investigation

These tasks currently require the operator. They affect the host, execute
code or can replace history. The [roadmap](ROADMAP.md#backlog) lists the
questions to investigate before deciding how much of each task belongs in
the web client, installer or terminal.

| Task | Access and reason |
| --- | --- |
| 24. Install the app, create a ledger folder or switch ledgers | [Setup](../SETUP.md), `make new-ledger` and `LEDGER_DIR` require filesystem and process access. Keep these in the installer or launcher. |
| 25. Configure network access and service startup | [Deployment](deploy/README.md) covers the service, port, base path, proxy, trusted hosts and allowed writers. Changing these can grant access or lock people out. |
| 26. Set up agent credentials and runtime permissions | [Adapter setup](ADAPTERS.md) covers sign-in, keys, endpoints, binaries, isolation checks and upgrades. These require access to the agent's host environment. Since 0.4.1, Codex and Claude Code can be [signed in from the page](ADAPTERS.md#gate-and-owner-login). |
| 27. Install custom readers, price sources, adapters or private checks | [Readers](READERS.md), [price sources](../scripts/prices/README.md), [adapters](ADAPTERS.md) and [checks](../templates/ledger/checks/README.md) execute trusted code. Keep installation and dependencies outside the dashboard. |
| 28. Install releases, rebuild the dashboard or restart services | [Updates](RELEASING.md) and [build commands](../Makefile) change running code and may require rollback even when the dashboard is unavailable. Since 0.4.1, [Settings](RELEASING.md#updating-from-the-page) can install a release and restart a systemd service. Recovery stays in the terminal. |
| 29. Upgrade storage, restore a backup or roll back | [Migrations](../migrations/README.md) and [snapshot restore](deploy/snapshots.md) need a checked destination, recovery plan and control over writers. |
| 30. Repair audit history or apply exceptional changes to the store | [Audit commands](../scripts/ledger/audit.py) and [hand edits](SAVES.md) require direct ledger access and verification. Keep recovery operations separate from normal corrections and weekly review decisions. |

## Already covered

The following have working web paths even though related commands or files exist.

- [Settings and Account details](../review-dashboard/app/settings-dialog.tsx) cover the owner's name, default currency, eligible account currency changes, appearance, time limits and the weekly review schedule.
- [Fix in words](SAVES.md) covers corrections described to the agent, for one or many entries and rules.
- [Rules](../review-dashboard/app/rules.tsx) covers individual rule changes. [Entry editing](../review-dashboard/app/live/hand-finish.tsx) covers corrections, notes and references subject to the entry's existing restrictions.
- [Statements](../review-dashboard/app/live/statement-detail.tsx) covers import and reconciliation. [Review](../review-dashboard/app/review/page.tsx) covers decisions and their export and import. [Weekly review](../review-dashboard/server/WEEKLY-REVIEW.md) covers runs, reports and follow-up.

This is a source inventory of [commands](../Makefile), [server routes](../review-dashboard/server/app.py), configuration and client controls. It excludes developer tests, release engineering and internal identifiers such as the audit baseline and legacy Review storage key.
