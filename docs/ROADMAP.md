# Roadmap

AgentExpense is being generalised from a single-person expense dashboard into an app
anyone can set up with their own coding agent. Phases 0 to 9 led to the first release and
are done. After them come [what each series brought](#released-in-the-04-series),
[what comes next](#next) and the [principles](#principles).

| # | Phase | Main content | Done when | Status |
|---|---|---|---|---|
| 0 | Mockups | New screens on fictional data: first run, navigation, Add with statements, Drafts with conversions, Review with its badge, empty states, agent notices | Approved | Done |
| 1 | New repository | A scrubbed copy of the app, MIT licence, README, personal-data scanner | Scan clean; builds and fixture tests pass | Done |
| 2 | Foundations | `ledger.json`, ledger format 1 and migrations, account metadata, account currencies with totals per currency, drafts dated by the browser's local time, fixture personas | All suites pass for every persona | Done |
| 3 | Optional modules | Fuel log, investments and price sources, old-ledger lookup, weekly review behind settings | Personas without modules run with every module off | Done |
| 4 | Screens | The approved mockups: navigation, Add with statements, Drafts, conversions, empty states, agent notice, Settings | Graded in Light and Dark, three browser engines | Done |
| 5 | Review on the server | Decisions applied by the server with audit lines, badge rules, migration from browser storage | Same Review count on every device; Export/Import still work | Done |
| 6 | Agent adapters | Adapter contract; Codex, Claude Code, Pi, OpenCode, direct API; each pinned and self-checked | Each shipped adapter passes its live probe | Done. Codex and Claude Code passed their live probes; Pi, OpenCode and the direct APIs have only their offline tests |
| 6a | Agent outages | Failure kinds from every adapter, one shared pause with backoff, finishing a draft by hand, asking before new accounts, Add defaults from history | Drafts survive a usage limit and can be finished without the agent | Done |
| 6b | Today's month | The current month always exists, a daily rebuild after midnight, one variable-spending row per currency in Forecast; recording runs through today, with due payments kept expected and same-day comparisons with the previous month | The page opens on today's month on the 1st, and Forecast and the month views agree | Done |
| 6c | Recurring rules | Rules guessed as you type and added as usual, rules made automatically from whole payments, a Rules screen, weekly-review proposals, a CLI | Usual payments and rules work in every persona and currency | Done |
| 6d | Corrections and receipts | Typed dates for usual payments, "Not this", correcting saved entries through one replacement transaction shared with Review's merge, reading receipts afterwards | A saved entry can be corrected safely from Drafts, Explorer and Journal | Done |
| 6e | Add stays put | One Add panel for expenses, receipts and statements; the save bar confirms the result, a short "Just added" list holds follow-ups, examples sit behind a link, and the input never moves while saving | The input keeps its position and focus from save to the next expense | Done |
| 6f | Confirmed balances, varying bills, Queue and Trash | Readable refusals when a save breaks a statement-confirmed balance, with locked amounts and a date window when correcting; recurring rules whose amount varies, with an estimate and saved bills; Drafts becomes the Queue, Undo gives way to Delete and a Trash with time limits in Settings; receipt dates that never fail a reading; the Accounts list in the Journal's style | A refused save says why, a varying bill is saved without paying it, and a deleted entry comes back exactly from Trash | Done |
| 6g | Accounts groups | One-line account rows; every group heading opens a view with its total over time, per-account changes for the period (confirmed balances, card statements, last used) and combined activity with internal transfers hidden | Group views work in every persona, including mixed-currency groups | Done |
| 6h | Operations that feel instant | A large fictional benchmark ledger, step timings and `make bench-save`; ledger format 2 with one typed entry shape; a strict check on the JSON store as the save gate, with hledger as an optional background second check (failures as a Queue item); a lighter save path; every action shown as pending in place within 100 ms | Targets met on the large fixture: response 100 ms, commit 1 s median, fresh data 2 s; both checkers agree on fixtures and the mutation suite | Done: large fixture saves commit in 0.57–0.95 s at the median, pressed and pending feedback within 36 ms in three engines, one shared pending, failed and Retry pattern for every direct action |
| 6h+ | Attachments and time limits | 50 files per item (10 per request, three uploads at a time), every PDF page sent to the agent, prompts over stdin for every adapter, an item that times out three times in a row shows as Failed without pausing the agent | Offline tests with held fake agents; a large prompt reaches every adapter intact; the upload and Failed cases in three engines | Done; each provider's limit for long PDFs is untested |
| 6h++ | Clear intent | Edit entry's footer says Save and Cancel (Cancel leaves no commit, Trash entry or audit line; a fix's Cancel puts back the agent's latest proposal); Queue never opens an item by itself; Rules sort by next due, name, amount within currency or paying account; the per-calendar-day average runs to today | Held-response tests for every Cancel, claim and Retry race; the affected suites in three engines, four personas, both widths; benchmark guards | Done |
| 6h+++ | Investment rules | Regular transfers into investment accounts are detected, suggested and matched like payments; the Rules editor offers investment accounts; Forecast shows money set aside and the cash still needed apart from spending; statement Apply links only the payments it creates; fixes for the input and layout races found on the way (Add autosave ownership, hand-form Notes, Queue, Settings, setup, the Forecast chart width) | Fictional monthly and yearly contributions in the personas; held-response tests for each race; the full Light browser pass in three engines, four personas, both widths; benchmark guards | Done |
| 6i | A clearer agent prompt | A policy written for the in-app agent, personal rules by heading, prompt sections only when they apply, no hledger wording or statement identifiers; the same for receipt and statement prompts | Golden prompts for a fixed set of fictional drafts; old and new compared live in the phase 6 probes | Done; the live comparison has no recorded result |
| 6j | Catch up with the original app | Hand-made ledger commits recorded in the audit log with who made them; early payments move a rule to its next due date, and rules made from history start after the latest payment; live progress of agent runs in Queue for every adapter; small fixes (rule notes without next dates, the sidebar opens views fresh, newest month first) | Failing-first tests for each case on fictional data; the affected suites in three engines; an upgraded copy of a ledger with recorded hand changes passes its checks | Done |
| 6k | Points accounts | Whole-point balances, earnings, expiry and money-valued redemptions | The fictional rewards programme reconciles and points stay out of money totals and net worth | Done |
| 6l | Weekly review | Scheduled and on-demand in-app review, a separate reviewer profile, numbered reports and owner decisions in Queue | Existing schedules and verdicts carry forward without a ledger migration. The server takes over from the external job | Done |
| 7 | Statements | Reader interface, generic CSV and spreadsheet readers, bank statement summaries, unknown formats read by the agent and checked by code, `startDate` | Fictional statements pass in every persona | Done |
| 8 | Releases | `VERSION`, `CHANGELOG.md`, `make doctor`, `make update`, CI | An update between tagged releases, with a migration, works and rolls back | Done |
| 8a | Checks and generated data | Saves run only the data checks (`make verify-data`); code tests stay in `make verify` and `make dashboard`; generated dashboard data records the ledger it came from, `DASHBOARD_DATA_DIR` chooses where it goes, and a build refuses to replace another ledger's data without `DASHBOARD_DATA_REPLACE=1` | Saves skip the code tests, and switching ledgers never overwrites another ledger's data | Done |
| 9 | Setup | `SETUP.md`, ledger template, demo, first-run screens and both paths, deployment examples | A fresh agent session sets up a ledger from nothing using only the docs | Done |

## Queue and Review in the 0.3 series

### Released in 0.3.17

- Check card credits across pages and compare discrepancies with recorded
  explanations, including the question behind each owner reply.
- Use the settled debit for converted purchases in variable forecasts.
  Check suggested estimates against the amount saving would produce.
- File older exports by explicit selection and read native SQLite changes
  during weekly review.

### Released in 0.3.16

- Weekly review recognises merchant order numbers recorded on receipts.
  If an internal ID remains in a rewritten “OK” note, review removes it
  and keeps the rest of the explanation.

### Released in 0.3.15

- Allocate a repayment across saved purchases and close its Queue finding
  together. Review can check the balance of the connected entries.
- Reconcile changed payments from Add, Forecast and Rules. One combined
  charge can settle two occurrences with the owner's confirmation.

### Released in 0.3.11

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

### Additional fixes in 0.3.11

- **Evidence.** Open files from the permanent ledger after temporary dashboard
  exports expire. Missing evidence has a label. Spreadsheets offer a download
  and a limited preview when the reader can open them.
- **Correct a payment.** Jump to notes, references, date, amount or account.
  Start with the checked proposal when one is available. Review an older
  receipt number before moving it to the order list. The owner decides what
  a number means if the receipt is ambiguous.
- **Close only the findings the edit resolves.** After a manual save, choose
  each finding on that entry to close. These confirmations have separate
  audit records. An interruption leaves the correction saved and any
  unconfirmed findings open. A linked proposal can still close in one save.
- **Queue and replies.** Show why work paused, how many answers are waiting
  and the next retry when known. Preserve the answer and recheck proposals
  before applying them. Keep conversation text, attached files and actions
  aligned on narrow screens.
- **Rounding and recurring payments.** Instruct the agents to accept a
  difference of one minor unit in the components when the total and payment
  agree, and to distinguish template instructions from historical facts.
  Test that recording a usual payment leaves historical notes on its rule.
  These instructions leave earlier warnings available for the owner to review.

Version 0.3.11 also brought prepared choices and
[web settings](WEB-SETTINGS.md). Existing installations keep their configuration.
New audit records can require 0.3.11 to read them. Keep a matching ledger
checkpoint for rollback. Test old and new findings,
interrupted saves, conflicting edits and a second weekly review on both ledger
formats. A resolved question must stay closed when unrelated entries change.

## Released in the 0.4 series

The [changelog](../CHANGELOG.md) lists every change.

| Version | Main content |
| --- | --- |
| 0.4.9 | **Stop** for a working agent, search through every month, one searchable list for accounts and categories, **Skip this due date**, **Not this payment**, a home time zone, a clearer **Review** and **Forecast**, and each Add tab keeps its own words |
| 0.4.6 to 0.4.8 | Statement fixes: text a PDF hides, several payments in one charge, and matching by amount and date |
| 0.4.5 | Fixes, and about 15,000 unused lines removed |
| 0.4.3 and 0.4.4 | Faster pages, saves and rebuilds |
| 0.4.2 | **Fix in words**, the whole rules file, full checks and corrected starting balances in the page |
| 0.4.1 | Updates, restarts and agent sign-in from the page |
| 0.4.0 | See below |

### 0.4.0

- **SQLite only.** The app creates, reads and saves ledgers only in SQLite. The JSON
  ledger format, its converters and Jujutsu are gone; version 0.3.17 is the last that
  converts an older ledger.
- **Bookkeeping without a terminal.** Change several entries or rules together, choose the
  due date a payment covers, and edit every field of a rule in the page. Each change is
  checked and saved as before, with its audit line.
- **No Node on the server.** The Rust core builds the page's data, each release ships its
  built page, and the server runs the agent programs the person installed. Installing,
  running, saving and updating need no Node, npm or fnm. Only development still uses
  them, to build and test the page, and the Pi agent, which is itself a Node program.

Packaging, installers and setup on other people's computers are not part of 0.4.0.

## Web client updates in the 0.3 series

Version 0.3.11 covers items 1–23 of the [web client inventory](WEB-CLIENT-GAPS.md)
and agent selection in [Settings](WEB-SETTINGS.md).
The operator still controls installation, sign-in,
data migrations, service restarts and the approved sources and destinations.

- **Choose agents and models in Settings.** Show active profiles and their
  status. Since 0.3.12, owners can select primary and fallback models
  for Add and weekly review, test them on fictional data and apply them
  on the next request without a service restart.
- **Model discovery.** Version 0.3.14 added refreshable model choices.
  Since 0.3.15, pick a model and then its reasoning effort. New choices
  default to Medium when available. Saved choices keep their effort.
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

## Next

Nothing here has a date.

- **No terminal for normal use.** Keep the books for a while without hand edits, and add
  to the page whatever still needs one.
- **More of the logic in the Rust core**, so that other apps can share it: matching,
  statement layouts and the figures each screen shows.
- **Apps** for macOS, then iPhone and iPad, then Android, with a copy to read offline and
  additions that wait for a connection.
- **Planning.** Scheduled expenses for the next twelve months, and budgets.
- **Other ideas.** Adding expenses from incoming mail or other services, reports built by
  the agent, and several books for one person.

## Operator tasks to investigate

Investigate [items 24–30](WEB-CLIENT-GAPS.md#backlog-for-investigation)
individually. Decide which steps a web client or installer could safely
support and which require the operator. No implementation is scheduled.

- **24. Installation and ledger selection.** How should an existing setup
  open or switch ledgers without exposing unrelated folders?
- **25. Network and access management.** How can owners check who can read or
  write without risking a lockout?
- **26. Agent sign-in and permissions.** Codex and Claude Code sign in from the page
  since 0.4.1. Which other sign-in and recovery steps can
  the app guide without handling credentials?
- **27. Custom integrations.** How can owners inspect installed readers,
  price sources, adapters and checks and understand what they can access?
- **28. Release installation and restart.** Settings does both since 0.4.1 where the
  server is a systemd user unit. What recovery path works if the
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
- **One home time zone per ledger.** It decides "today" for rule status and the daily
  refresh, and is set at first run. Each save still carries the device's local time.
- **The agent proposes; the server writes.** Agents run without shell or file tools, in
  their own home, checked by allow-lists before use.
- **Updates never break data.** Each ledger records its format; migrations are checked
  against the previous outputs and roll back on failure.
