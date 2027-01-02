# Settings

Click the gear at the bottom of the dashboard sidebar. On a phone, tap the
gear in the header, then pick a section from the menu. Use **Search settings**
to narrow the list. For example, search for “starting balances” and press
Enter to open that task. **Back** returns to the view you came from. If you
switch sections or leave with unsaved edits, you can keep editing or discard
them.

- **General** includes Ledger & display, Agents & models, Weekly review and
  Instructions & access.
- **Bookkeeping** includes Accounts & categories, Statements, Recurring
  payments, Investments and Extra fields.
- **Data & system** includes Time limits, Backups & export and Installation
  & updates.

Appearance and **Use the [ and ] keys to change the month** apply to this browser.
Ledger changes are shared. Anyone with
dashboard write access can use these controls. Save ledger details, the
weekly schedule or time limits directly to return to the dashboard. Where
**Preview** appears, check the details, use **Edit** to revise them or
**Confirm changes** to save. If another person changed the same settings,
reload and check the current values first.

## Agents and models

The operator configures the active Add profile in `agent` and an optional
weekly reviewer in `reviewAgent` in the installation's ignored `local.json`.
The selector is off until the operator adds a nonempty `availableAgents`
list using the same profile format. The server automatically includes the
configured Add and review profiles alongside these alternatives. Enabling
the list keeps the current defaults unless there is a valid saved selection.
This example enables model discovery for the default adapter and includes
an explicit high-effort profile.

```json
{
  "availableAgents": [
    { "adapter": "codex", "effort": "high" }
  ]
}
```

Merge this key with the installation's existing settings and restart the
service. Approve only providers that can receive this ledger's data.
To restrict the picker to the exact profiles in the file, set
`"discoverModels": false` beside `availableAgents`. Keep API keys on the host.
The dashboard cannot supply commands, URLs, secrets or a custom adapter path. It can
[sign in Codex and Claude Code](ADAPTERS.md#gate-and-owner-login). Explicit operator
overrides for adapter, model, effort or binary disable web selection.

When you open **Agents & models**, the server asks the configured CLIs or API
endpoints for model names and effort levels. Discovery sends no ledger data
and requests no generated answer. Pi and OpenCode only offer providers
already named in a profile. Custom adapters keep their configured profiles.
The server reuses results for 15 minutes. **Refresh models** checks again
without restarting. If a provider is unavailable, its last list stays
visible and the server retries on the next visit after a minute.

Check the running profiles and their status. Choose a primary for each
role, then select **Reasoning effort** when the model offers a choice.
Each connection lists a model once. Newly chosen primary and fallback models
start at **Medium** if supported, otherwise the provider default or the first
available effort. Opening Settings preserves saved effort levels.
A model can appear in the list even if your account lacks access or the
model cannot use the required tools. Refreshing the list never changes
your selections, including a saved model a provider stops listing.

Under **When the usage limit is reached**,
use **Add a fallback** to select one or more alternatives in priority order.
Use **Move up** to reorder them or **Remove** to stop using one. Leave the
list empty to wait for the primary. Fallbacks have their own effort settings.
Each role has its own list. Add also
handles receipt and statement readings. Review includes saved answers.

Choose **Save and apply**. Changing the model, effort or fallback order
within a role’s existing providers needs no extra confirmation. If a primary
or fallback would give a new provider access to that role’s data, Settings
lists the provider and what it can receive. Choose **Allow and apply** to
continue or **Edit** to go back without making a model call. Add and Review
have separate permissions, even when they use the same provider.

The server checks new choices with a fictional ledger and the response
formats for the role. Each check uses model quota. If a check fails, both
roles keep their previous settings. OpenCode requires operator opt-in for
Add and is unavailable for weekly review.

Once the checks pass, the next request uses the updated choices without restarting
the server. A call in progress finishes with its original model. Work
waiting on a usage limit can resume with an available replacement. You
do not need to resubmit saved answers. Switching reviewers keeps completed
batches and rechecks unfinished evidence with the new reviewer.

Changes to the operator's approved list in `local.json` still require a
service restart. Check both roles again after changing that list. An
invalid saved selection is ignored.

### When a model runs out of usage

Only a reported usage limit switches providers. A brief rate limit, a
sign-in problem, a timeout or an invalid answer does not trigger a switch.
Queue keeps the original work and shows which model is in use. If all
choices run out, work waits for the earliest retry. New work uses the
primary again when its wait ends. A weekly review finishes the current
batch with the selected reviewer while it remains approved and available.

Changing effort alone does not give a model a separate allowance. If
different models share an allowance, the operator can give their profiles
the same nonempty `"quotaGroup"` value in `local.json`, for example
`"quotaGroup": "team-plan"`. Apply it consistently to the relevant
`agent`, `reviewAgent` and `availableAgents` profiles and restart the
service. Exhausting one member makes both roles skip the whole group
until the retry time.

## Bookkeeping and accounts

- In **Ledger & display**, main currency sets the default for new accounts.
  To change an existing account, open **Accounts & categories → Account
  currency**. A transaction fixes its currency. Opening balances alone
  still allow a change. Amounts are never converted.
- **Personal instructions** edits only the Rules for entries section.
  Compare both versions before saving. Have the operator separate that
  section first if an older ledger sends the whole file to Add.
- **Whole rules file** edits all of the ledger's `AGENTS.md` and shows the changed
  lines before saving. It must keep one `## Rules for entries` heading, and that
  section stays within 12,000 characters. The app keeps no older version of this file.
- **Home time zone**, in **Ledger & display**, decides when a new day starts for due
  and overdue rules. A new ledger takes it from the browser at first run. Without one,
  the server's zone is used. Each save still carries the device's own time. Version
  0.4.8 and older can't open a ledger that has one; choose **Same as the server**
  before going back.
- **Numbers and dates** previews a shared language tag. Clear it for browser
  defaults. Times still use each viewer's local time.
- **Older records** controls future agent access to the journal the operator
  configured. Withdrawing access cannot recall material already sent.
- **Names and aliases** changes display and matching without renaming the
  underlying account. **Statement readers and columns** lists compatible
  readers, masks saved identifiers and accepts an optional sample for
  a preview. Clearing the mapping affects future imports only.
- **New account or category** supports custom paths and points programmes.
  **Category groups** lists the affected categories. Grouping can change
  past reports. **Starting balances** supplies missing opening balances on
  the shared start date. First run can also use an earlier start date. For
  an account that has one, the same form corrects it. The save is refused when a
  later confirmed balance would no longer agree.

## Recurring payments, investments and extra fields

- **Automatic rules** excludes categories and their descendants from new
  automatic rules. Existing rules continue. **Find recurring payments**
  proposes rules from confirmed payments. **Catch up schedules** advances
  due dates past recorded payments. Select the rows to apply. Neither
  action creates payments.
- **Views and price source** controls investment views and price processing.
  **Fund mappings** matches holdings to the configured source. **Enter a
  price** previews a replacement for the specified date. **Check prices**
  contacts the configured external source after confirmation. Check the
  latest price dates after the job finishes.
- **Fields for Add** changes which installed fields Add should fill. Stored
  values remain intact. Preview the built-in fuel requirements before asking
  the operator to [install or migrate fields](EXTENSIONS.md). **Fuel readings**
  adds and corrects unlinked readings. Edit linked readings with the expense.

## Installation and exports

**Installation & updates** shows the app version, ledger format, installed
reader count and update check setting. Where the server runs as a systemd user unit,
**Check for updates** contacts the configured update source and shows what a new release
changes, **Update to …** installs it, and **Restart server** restarts the app
([details](RELEASING.md#updating-from-the-page)). Saving is unavailable for a minute or
two during an update. Daily release checks use the same source.

**Run full checks** does the work of `make doctor` and `make verify-data`: this computer's
setup, then every entry, filed document and balance, and hledger when it is installed. It
reads a copy, so saving goes on meanwhile. The result stays until the server restarts.
A ledger's own `make private-checks` still runs in a terminal.

**Backups & export → Local snapshots** shows the last local snapshot.
With a configured [format 3 sync folder](deploy/snapshots.md), request a new
local snapshot and reload to check its timestamp. The revision reflects
ledger changes. Check the timestamp separately after changing personal
instructions or history access. Confirm the external backup separately.

**Export journal** downloads a private accounting journal. Store it securely.
Full recovery requires the ledger and evidence. Protect ledger-local settings
in `drafts/` when moving installations. Fresh format 3 snapshots include a
withdrawal of older-record access. Profile choices are specific to the host.
