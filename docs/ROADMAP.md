# Roadmap

AgentExpense is being generalised from a single-person expense dashboard into an app
anyone can set up with their own coding agent. This is the public plan; each phase ends
with its checks passing for every fixture ledger.

| # | Phase | Main content | Done when | Status |
|---|---|---|---|---|
| 0 | Mockups | New screens on fictional data: first run, navigation, Add with statements, Drafts with conversions, Review with its badge, empty states, agent notices | Approved | Done |
| 1 | New repository | A scrubbed copy of the app, MIT licence, README, personal-data scanner | Scan clean; builds and fixture tests pass | Done |
| 2 | Foundations | `ledger.json`, ledger format 1 and migrations, account metadata, account currencies with totals per currency, drafts dated by the browser's local time, fixture personas | All suites pass for every persona | Done |
| 3 | Optional modules | Fuel log, investments and price sources, old-ledger lookup, weekly review behind settings | Personas without modules run with every module off | Done |
| 4 | Screens | The approved mockups: navigation, Add with statements, Drafts, conversions, empty states, agent notice, Settings | Graded in Light and Dark, three browser engines | Built; graded with all screens at the end |
| 5 | Review on the server | Decisions applied by the server with audit lines, badge rules, migration from browser storage | Same Review count on every device; Export/Import still work | Done |
| 6 | Agent adapters | Adapter contract; Codex, Claude Code, Pi, OpenCode, direct API; each pinned and self-checked | Each shipped adapter passes its live probe | Built; live probes pending |
| 6a | Agent outages | Failure kinds from every adapter, one shared pause with backoff, finishing a draft by hand, asking before new accounts, Add defaults from history | Drafts survive a usage limit and can be finished without the agent | Done |
| 6b | Today's month | The current month always exists, a daily rebuild after midnight, one variable-spending row per currency in Forecast; recording runs through today, with due payments kept expected and same-day comparisons with the previous month | The page opens on today's month on the 1st, and Forecast and the month views agree | Done |
| 6c | Recurring rules | Rules guessed as you type and added as usual, rules made automatically from whole payments, a Rules screen, weekly-review proposals, a CLI | Usual payments and rules work in every persona and currency | Done; final browser pass runs with 8a |
| 6d | Corrections and receipts | Typed dates for usual payments, "Not this", correcting saved entries through one replacement transaction shared with Review's merge, reading receipts afterwards | A saved entry can be corrected safely from Drafts, Explorer and Journal | Done |
| 6e | Add stays put | One Add panel for expenses, receipts and statements; the save bar confirms the result, a short "Just added" list holds follow-ups, examples sit behind a link, and the input never moves while saving | The input keeps its position and focus from save to the next expense | Done |
| 6f | Confirmed balances, varying bills, Queue and Trash | Readable refusals when a save breaks a statement-confirmed balance, with locked amounts and a date window when correcting; recurring rules whose amount varies, with an estimate and saved bills; Drafts becomes the Queue, Undo gives way to Delete and a Trash with time limits in Settings; receipt dates that never fail a reading; the Accounts list in the Journal's style | A refused save says why, a varying bill is saved without paying it, and a deleted entry comes back exactly from Trash | Done |
| 6g | Accounts groups | One-line account rows; every group heading opens a view with its total over time, per-account changes for the period (confirmed balances, card statements, last used) and combined activity with internal transfers hidden | Group views work in every persona, including mixed-currency groups | Done |
| 6h | Operations that feel instant | A large fictional benchmark ledger, step timings and `make bench-save`; ledger format 2 with one typed entry shape; a strict check on the JSON store as the save gate, with hledger as an optional background second check (failures as a Queue item); a lighter save path; every action shown as pending in place within 100 ms | Targets met on the large fixture: response 100 ms, commit 1 s median, fresh data 2 s; both checkers agree on fixtures and the mutation suite | Done: large fixture saves commit in 0.57–0.95 s at the median, pressed and pending feedback within 36 ms in three engines, one shared pending, failed and Retry pattern for every direct action |
| 6h+ | Attachments and time limits | 50 files per item (10 per request, three uploads at a time), every PDF page sent to the agent, prompts over stdin for every adapter, an item that times out three times in a row shows as Failed without pausing the agent | Offline tests with held fake agents; a large prompt reaches every adapter intact; the upload and Failed cases in three engines | Done; long-PDF limits per provider wait for the phase 6 probes |
| 6h++ | Clear intent | Edit entry's footer says Save and Cancel (Cancel leaves no commit, Trash entry or audit line; a fix's Cancel puts back the agent's latest proposal); Queue never opens an item by itself; Rules sort by next due, name, amount within currency or paying account; the per-calendar-day average runs to today | Held-response tests for every Cancel, claim and Retry race; the affected suites in three engines, four personas, both widths; benchmark guards | Done |
| 6h+++ | Investment rules | Regular transfers into investment accounts are detected, suggested and matched like payments; the Rules editor offers investment accounts; Forecast shows money set aside and the cash still needed apart from spending; statement Apply links only the payments it creates; fixes for the input and layout races found on the way (Add autosave ownership, hand-form Notes, Queue, Settings, setup, the Forecast chart width) | Fictional monthly and yearly contributions in the personas; held-response tests for each race; the full Light browser pass in three engines, four personas, both widths; benchmark guards | Done |
| 6i | A clearer agent prompt | A policy written for the in-app agent, personal rules by heading, prompt sections only when they apply, no hledger wording or statement identifiers; the same for receipt and statement prompts | Golden prompts for a fixed set of fictional drafts; old and new compared live in the phase 6 probes | Built; live comparison with the phase 6 probes |
| 6j | Catch up with the original app | Hand-made ledger commits recorded in the audit log with who made them; early payments move a rule to its next due date, and rules made from history start after the latest payment; live progress of agent runs in Queue for every adapter; small fixes (rule notes without next dates, the sidebar opens views fresh, newest month first) | Failing-first tests for each case on fictional data; the affected suites in three engines; an upgraded copy of a ledger with recorded hand changes passes its checks | Done |
| 6k | Points accounts | Whole-point balances, earnings, expiry and money-valued redemptions | The fictional rewards programme reconciles and points stay out of money totals and net worth | Done |
| 6l | Weekly review | Scheduled and on-demand in-app review, a separate reviewer profile, numbered reports and owner decisions in Queue | Existing schedules and verdicts carry forward without a ledger migration. The server takes over from the external job | Built. Owner sign-in and first live run at switch-over |
| 7 | Statements | Reader interface, generic CSV and spreadsheet readers, bank statement summaries, unknown formats read by the agent and checked by code, `startDate` | Fictional statements pass in every persona | Done |
| 8 | Releases | `VERSION`, `CHANGELOG.md`, `make doctor`, `make update`, CI | An update between tagged releases, with a migration, works and rolls back | Done; 0.1.0 is released just before the switch-over |
| 8a | Checks and generated data | Saves run only the data checks (`make verify-data`); code tests stay in `make verify` and `make dashboard`; generated dashboard data records the ledger it came from, `DASHBOARD_DATA_DIR` chooses where it goes, and a build refuses to replace another ledger's data without `DASHBOARD_DATA_REPLACE=1` | Saves skip the code tests, and switching ledgers never overwrites another ledger's data | Done |
| 9 | Setup | `SETUP.md`, ledger template, demo, first-run screens and both paths, deployment examples | A fresh agent session sets up a ledger from nothing using only the docs | Done |

## Queue and Review in the 0.3 series

### Implemented locally, awaiting release

- **Give Add and Review the right context.** Distinguish an earlier submission
  waiting in Queue from a saved expense. Offer checks relevant to the warning,
  such as opening a receipt or comparing a possible repayment. Ask for a
  category only when one is missing.
- **Show each finding and its history.** Count cards and findings separately.
  Keep earlier answers visible, show checked edits and retry a rejected
  proposal once. Let the owner edit a payment’s notes or references without
  changing its recurring rule.
- **Choose a checked change.** See two proposed edits to the same payment
  or recurring rule. Save one or keep the saved values to close that finding
  without another reviewer call. Changes requiring an editor still open there.
  Earlier text choices remain replies. A payment and its renewal are separate
  decisions.
- **Choose a purchase.** Add can offer two complete purchases that differ
  only in date, total, category or payment account. Save one without another
  agent call or send a different answer.
- **Keep ordinary financial language.** Accept terms such as “posting date”
  in findings and replies. Keep checks for internal identifiers and paths.
- **Fix the Queue reply layout.** Load the review styles when Queue opens
  directly. Separate the attachment and action rows, space the buttons and
  align the conversation with the finding.

### Remaining work

- **Restore evidence links.** Serve filed evidence from the permanent ledger
  with the existing access checks. A temporary SQLite export can disappear
  after a dashboard build. Test that links still work after its removal and
  after deployment. Offer **Download spreadsheet** for workbooks and a table
  preview where practical. Show **Evidence unavailable** for missing files.
- **Make manual corrections easy to find.** Offer **Edit entry** on every
  applicable finding, replacing **Review saved numbers**. Open the relevant
  field and offer **Edit notes** for note corrections. Keep the owner’s place
  in Queue and leave an unrelated recurring rule unchanged.
- **Offer to close findings when saving an edit.** Check which findings the
  correction actually resolves. Let the owner confirm those in the same save.
  Leave unrelated questions open, including ones on the same payment.
- **Separate invoice and payment references on older entries.** Show a
  checked before-and-after correction when the evidence identifies each
  number. Preserve valid payment references and existing order numbers.
  Ask when a label is ambiguous.
- **Explain reviewer pauses in Queue.** Show why the reviewer paused and how
  many answers are waiting. Confirm that answers are saved and need no further
  action. Show the next automatic retry in the viewer’s local time. A retry
  does not guarantee that a usage limit has reset. Update the notice after
  each retry and clear it when work resumes.
- **Ask only for what is missing.** Let the owner complete a prepared edit
  with a date, amount or account when the app can validate the result. Send
  questions and evidence that need interpretation to the agent. Make that
  distinction clear before the owner chooses. Treat older text choices as
  replies unless a checked action is available separately.
- **Keep decisions across retries.** Preserve the answer if preparation or
  saving fails. Show an edit as ready only after validation. Check the current
  entry, rule and evidence again before saving. A retry must not save twice.
  Recover open findings from their history. Ask again only when something
  relevant changed or a specific fact is still missing.
- **Avoid unnecessary rounding questions.** When the printed total and the
  actual payment agree, suppress a warning solely about a difference of one
  minor currency unit in the component sum. Still flag a mismatched payment,
  an unexplained split or a larger discrepancy.
- **Check for stale notes on recurring payments.** Trace older templates,
  receipt readings and new payments. Keep reusable instructions on the rule.
  Verify that a previous payment's date, receipt or conversion estimate cannot
  become a fact about the next payment. Cover the existing **Add as usual**
  behaviour with regression tests.
- **Finish checking the reply layout.** Check the remaining conversation
  indentation with borders, long replies and attachments on desktop and
  mobile in both themes.

Prepared choices are a narrow exception to the 0.3.x
[patch policy](VERSIONS.md#application-version). Preserve ledger and audit
formats, settings and compatibility with earlier clients. Test old and new findings,
interrupted saves, conflicting edits and a second weekly review on both ledger
formats. A resolved question must stay closed when unrelated entries change.

## Planned for 0.4.0

- **Start new ledgers in SQLite.** Create a format 3 ledger directly from the
  owner's name and main currency, without a Jujutsu repository, JSON ledger
  files or a later conversion. Test both opening balances and first statement
  import on an empty database, then verify saves, history, backup and restore.
  Keep existing ledgers working when the application updates.
- **Simplify installation.** Walk through a fresh install on macOS and Linux
  before choosing how to package the app. Show someone who wants to host it
  exactly what to download for their computer, how to install it and how to
  open the dashboard. Someone connecting to an existing server should only
  need its URL. Test the instructions on clean machines, including what happens
  if a prerequisite is missing, how to update and how to keep the ledger safe
  when reinstalling.

## Planned web client work

The [web client inventory](WEB-CLIENT-GAPS.md) lists the current gaps and
proposed controls. Items 1–23 are in scope. Their release and implementation
order remain open. Agent and model selection is a separate feature.

- **Choose agents and models in Settings.** Show available agents and their
  supported models for Add and weekly review. Show the current choices and
  sign-in status, validate changes before saving, and explain when a choice
  needs setup. Let work already in progress finish with its original settings.
- **[1–6. Everyday preferences](WEB-CLIENT-GAPS.md#first-priority-for-owners).**
  Personal instructions, account names and aliases, statement readers,
  column mappings, automatic rule exclusions and regional formatting.
- **[7–16. Owner workflows](WEB-CLIENT-GAPS.md#other-owner-workflows).**
  Standalone accounts and categories, category grouping, historical openings,
  bulk rule creation and catch-up, investment views, price sources and manual
  prices, extra field preferences and fuel readings.
- **[17–23. Tasks shared with the operator](WEB-CLIENT-GAPS.md#tasks-shared-with-the-operator).**
  Older ledger access, extension setup, price refresh, snapshot status and
  requests, update notices, diagnostics and journal export. Use approved
  sources and destinations. Keep credentials and arbitrary paths off the page.

## Backlog

Investigate [items 24–30](WEB-CLIENT-GAPS.md#backlog-for-investigation)
individually. Decide which steps a web client or installer could safely
support and which require the operator. No implementation is scheduled.

- **24. Installation and ledger selection.** How should an existing setup
  open or switch ledgers without exposing unrelated folders?
- **25. Network and access management.** How can owners check who can read or
  write without risking a lockout?
- **26. Agent sign-in and permissions.** Which sign-in and recovery steps can
  the app guide without handling credentials?
- **27. Custom integrations.** How can owners inspect installed readers,
  price sources, adapters and checks and understand what they can access?
- **28. Release installation and restart.** What recovery path works if the
  dashboard fails to restart?
- **29. Storage migration, restore and rollback.** How can someone rehearse a
  restore and verify the result before switching?
- **30. Audit repair and exceptional edits.** Which problems can the app
  diagnose and guide an owner through while preserving the audit history?

## Principles

- **Generic products only.** The app never names a real bank, card, card network,
  wallet, payment app or store. A person's own statement readers live in their ledger.
- **Currencies belong to accounts.** Totals are added up per currency and never
  converted. A conversion is asked only when an expense's currency differs from the
  paying account's.
- **No time zone setting.** Each draft carries the browser's local time.
- **The agent proposes; the server writes.** Agents run without shell or file tools, in
  their own home, checked by allow-lists before use.
- **Updates never break data.** Each ledger records its format; migrations are checked
  against the previous outputs and roll back on failure.
