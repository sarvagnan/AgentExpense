# Manage ledger settings

Open **Settings** from the gear at the bottom of the sidebar or in the phone
header. Choose **Manage ledger settings**.
Pick a task in **Manage**. Changes apply to the shared ledger. Anyone with
dashboard write access can use these controls. Use **Preview** to check the
details, **Edit** to go back or **Confirm changes** to save. If another person
changed the same settings, reload and check the current values first.

## Agents and models

The operator configures the active Add profile in `agent` and an optional
weekly reviewer in `reviewAgent` in the installation's ignored `local.json`.
The selector is off until the operator adds a nonempty `availableAgents`
list using the same profile format. The server automatically includes the
configured Add and review profiles alongside these alternatives. Enabling
the list keeps the current defaults unless there is a valid saved selection.
For example, this adds an alternative effort setting for the default adapter.

```json
{
  "availableAgents": [
    { "adapter": "codex", "effort": "high" }
  ]
}
```

Merge this key with the installation's existing settings and restart the
service. Check that every offered profile can run on this host and is approved
to receive ledger data. Keep credentials and sign-in on the host. The
dashboard displays adapter, model and effort. It does not accept commands,
URLs, secrets or a custom adapter path. Weekly review requires a built-in
adapter. Explicit operator overrides for adapter, model, effort or binary
disable web selection.

Under **Agents and models**, check the running profiles and their status.
Choose an approved profile for each job. Confirming tests each changed
profile with a fictional ledger and the response formats for its job. Each
test uses a model call. The server checks sign-in, available tools and access
to the model before saving either choice. A failed check leaves both previous
choices in place. OpenCode requires operator opt-in for Add and is unavailable
for weekly review. Finish active work before the operator restarts the service.
Removing or changing a selected profile invalidates the saved pair and restores
the operator defaults.

## Bookkeeping and accounts

- **Personal instructions** edits only the Rules for entries section.
  Compare both versions before saving. Have the operator separate that
  section first if an older ledger sends the whole file to Add.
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
  the shared start date. First run can also use an earlier start date.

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

**Installation and backups** shows the app version, ledger format, installed
reader count, update check setting and local snapshot status. Daily release
checks use the operator's update source. For full diagnostics the operator
can run `make doctor` and `make verify-data`.

With a configured [format 3 sync folder](deploy/snapshots.md), request a new
local snapshot and reload to check its timestamp. The revision reflects
ledger changes. Check the timestamp separately after changing personal
instructions or history access. Confirm the external backup separately.

**Export journal** downloads a private accounting journal. Store it securely.
Full recovery requires the ledger and evidence. Protect ledger-local settings
in `drafts/` when moving installations. Fresh format 3 snapshots include a
withdrawal of older-record access. Profile choices are specific to the host.
