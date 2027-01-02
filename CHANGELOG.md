# Changelog

All notable changes to AgentExpense are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/) as described in
[docs/VERSIONS.md](docs/VERSIONS.md).

Every release has an **Upgrade notes** section. Its numbered steps are written so a
person or a coding agent can follow them in order from the application root, with
the ledger selected by `LEDGER_DIR` (or kept at `ledger/`). Stop at the first step
that fails and keep its output.

## [Unreleased]

### Added

- Documentation: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) shows with diagrams how the parts fit together, how an expense is saved, how a statement is read and filed, how recurring rules, the weekly review and updates work, what an agent can reach and how its answers are checked. The roadmap, settings guide, web client inventory and version rules match 0.4.9.

### Changed

- With a file attached, **Add** no longer guesses a usual amount from earlier entries. It shows "amount from your upload" until the agent has read the file. The account and category guesses stay.

### Security

- **Add** holds a PDF that has text written to an AI agent, such as "ignore your instructions", before the agent reads it. **Queue** shows the text, and you discard the item, finish it yourself or let the agent read it. The check knows common English phrasings. It can't see text in a photo.
- Codex runs with its usage reporting to OpenAI turned off. What the agent reads still goes to the model provider.
- The browser runs only the page's own scripts, connects only to your server, and doesn't show the page inside another site. Filed receipts open with scripts blocked.
- The PDF library pypdf is now 7.4.2 and the picture library Pillow 13.1.0. The older versions have published flaws (CVE-2026-150312 and CVE-2026-137940). AgentExpense was not found to use the affected parts.

### Upgrade notes

No application or ledger changes are required.

## [0.4.9] - 2027-01-01

### Added

- **Stop** the agent while it works on an item in **Queue**, or reads a receipt in **Just added**. The item stays as Stopped, with your words, files and answers, and you can retry, finish it yourself or discard it.
- **Explorer**'s search looks through every month, by description, note, account, category, reference or exact amount, with account and date filters. Pick a month to search only that month.
- Entry details show notes and payment or order numbers.
- After **These are separate** in **Review**, **Change history** offers **Check these again**, which asks about the pair again.
- **Settings › Ledger & display** can turn off the `[` and `]` month keys in this browser.
- **Settings › Ledger & display** has a home time zone. It decides when a new day starts for due and overdue rules, and a new ledger takes it from the browser at first run. Without one, the server's zone is used as before.
- Development: `make lint` also checks the types of the plain JavaScript and finds unused code. `make score-suggestions` reports how often the guesses are right.

### Changed

- **Add as usual** and **Save bill** clear **Add** as soon as the server accepts the payment. If it can't be saved, the words and files come back, unless you have started the next item.
- A receipt date such as 04/05/2026 is read the way your ledger's country writes dates.
- In **Finish it yourself**, choosing an income category makes the payment money coming in.
- In **Add**, words beside a statement file describe the statement. They become a separate expense only when they have an amount, and **Add** says so before you continue.
- When an account's first statement opens at another balance than the ledger has, **Queue** shows both balances and, when one entry makes up the difference, names it with the date that settles it. **Retry reading** is now in **Queue** too.
- **Explorer** says how many entries **Select all** covers, and keeps the selection on screen in an empty month.
- **Add** understands currency words such as "12 dollars", and "dinner for 4" is no longer the price.
- Snapshots hold up saves for a few seconds at most on a large ledger, instead of about half a minute.
- Changing many entries at once is two to four times as fast.
- The tested agent versions now include Codex 0.180.0 and Claude Code 2.1.357.
- Choose accounts and categories from one searchable list. It suggests likely ones, lets you browse by group and can create a new category in place. Text that names no account stays in the field, and the form asks you to settle it before saving.
- Accounts that share a name now show what tells them apart, such as "Mira › Dinner".
- **Review** and **Queue** say what each button does. Weekly findings show up to three actions first.
- Change a category inside a **Review** card, or edit everything; saving also closes the question, and focus moves to the next card.
- **Edit entry** and **Finish it yourself** show one amount, a category and an account for simple entries. **Show all postings** opens the full form.
- Possible payments name the payment they found. Choose **Not this payment** to stop that suggestion for the rule, with **Undo**. The payment then counts for that rule nowhere.
- **Skip this due date** moves a rule past a payment that was not made, from **Rules** or **Forecast**, without recording an expense. **Undo** stays available until the rule's schedule changes or a payment is linked to the date.
- **Forecast** shows variable spending so far this month, the usual amount by this day and what is still expected.
- In **Add**, the main button of a usual payment is in the save bar, so on a phone it is in view as soon as the payment is recognised. The bar names the payment or says what is still missing, and pressing that text goes to it.
- **Add** guesses from all earlier entries that resemble your words, and from what you typed for them, instead of copying the last one. An order gets the shop's category rather than one item's. An amount is filled in only when it repeats. Repayments, card bills, rewards and top-ups name the account the money went to or came from.
- A number in **Explorer**'s search finds that exact amount, not part of one.
- **Find Its Entries in Explorer** lists the account's entries from every month.
- **Rules** is a table on wide screens, with **Schedule**, **Next due** and **Last paid** in columns you can sort. Phones keep the cards.
- If a rule changes while you edit it, the editor shows what changed and lets you keep your edits.
- **Send answer** is always available, and shows what is missing if you press it too early.
- **Cancel reading** on a statement is now called **Discard**, because that is what it does.
- **Same expense** says before you confirm that the app can't undo it.
- **Help** covers Add, Queue and Trash, in shorter lines.
- In **Add**, typing the whole name of a rule opens its usual payment, also when other rules share the words.

### Fixed

- A long bank description under **Suggested rules** no longer makes the page scroll sideways on a phone.
- Words typed in **Add** in two tabs are no longer lost. Each tab keeps its own words, also after a reload. If another tab changed or sent the item, the words here become a separate item.
- **Continue** no longer says an item has "already been sent" when only the server's reply was lost.
- After midnight, **Add** uses the new day as today. A date you chose stays.
- "At Cafe 24 90" and "3 pound cakes 90" are read as 90, income is called Income in **Understood as**, and a shop named after a person is no longer read as that person.
- **Stop** answers at once when the item is queued again.
- **Queue** has no empty line under its title on a phone.
- Payment suggestions are tried again when the first request fails.
- An Add no longer waits several seconds at times before the agent takes it up.
- Reading a new statement no longer holds up saves.
- A saved statement no longer shows as failed when tidying up after it fails.
- The page opens at once when another program is using the ledger at startup, and says so.
- Waiting for something else no longer says "Waiting for the ledger".
- A damaged old snapshot no longer makes `make snapshot` fail. `KEEP` goes by the ledger's changes, not folder dates.
- `make snapshot` on a ledger of JSON files says how to convert it.
- `make commit` ignores files that editors leave, and says what to do with a folder it kept.
- Paying your own share of a cost no longer asks which purchase it repaid.
- Possible payments, and automatic links to rules whose amount varies, no longer match on the name of the card or account that paid.
- Deleting a payment, or correcting it so that it no longer belongs to its rule, returns the rule to the due date and day it had before that payment. It could restart in an old month or keep the wrong day.
- Changing a payment's date while adding a receipt with the same file name as the existing one now saves both files.
- Queue no longer shows the same question twice when an entry needs new accounts.
- Correcting or deleting an older payment no longer sends its rule back to a month that later payments have passed.
- Restoring payments from **Trash** never makes a skipped due date due again. If another payment covers the due date by now, the restored one comes back without its link to the rule, and the page says so.
- Changing the category of payments together with their rule keeps their links, also when an amount differs from the rule. Changing several payments without their rule gives the same next due date in whatever order you selected them.
- A statement whose file is already in `Bills/` can be saved. The filed copy is used, and a different file with the same name no longer stops it.
- A PDF statement whose file name ends in `.PDF` can be saved.
- A hand edit that renames a file in `Bills/` only by upper or lower case is refused on a Mac, instead of losing the file.
- Saving no longer waits, or is refused as busy, while a statement is open in **Queue**. After a ledger change, the message says whether to open the statement again or upload it again.
- A receipt that waits to be read is still read after its entry's date changes, and a saved bill's file is no longer read as the receipt. A receipt question shows the entry as it is now and goes away when an edit has settled it.
- Files can no longer be attached to or removed from an edit while it is being saved.
- **Open entry** in **Just added** opens in a new tab with Cmd-click, Ctrl-click or a middle click.
- **Just added** and **Fix in words** no longer show the agent's exit code, and questions about a rule show dates and amounts as the rest of the page does.
- In **Add**, counts and names such as "2 tickets", "order 3" or "at 24 Oaks" are no longer read as the amount, and a person is no longer guessed as the one who paid.
- **Finish it yourself** opens income, repayments and rewards as money that came in. Its form always took the money from the account.
- **Add** knows a person by name when the account is called "Casey:Accounts Payable:Dinner". It took "Dinner" for the person, and then missed the word in "Dinner 450".
- A payment date chosen just as a usual payment appears in **Add** no longer returns to today.
- A weekly review reply is no longer thrown away and written again when something unrelated is saved.
- An entry reopened in **Review** just after **Follow-up** can be saved, and unsent edits are kept.
- **Keep as is** in **Review** holds until the entry itself changes.
- **Settings** waits for the server's weekly review schedule, so a change to it is no longer ignored.
- **Delete** no longer disappears from an entry when several saves happen at once.
- The page no longer waits 12 seconds after a crash while its data is prepared.
- Opening and closing an entry in a long account history no longer redraws every row.
- **Queue** items no longer leave empty space for messages, and buttons stay in place when you press them.
- The ledger check warning no longer covers buttons, and goes away while its item is open.
- **Add** stays still: a late agent notice no longer moves the words, and **Continue** stays put while a statement is attached and read. A refused save is explained once.
- **Trash**, **Account details** and **Finish it yourself** no longer have empty bands. A restore shows its progress on its own item.
- On a phone, the notice about unfinished saves no longer covers a field in use.
- `make service` installs the unit named in `local.json`, and refuses to take over `expense-dashboard.service` from another installation.

### Upgrade notes

No application or ledger changes are required.
0.4.8 and older cannot open a ledger that has a home time zone. Before going back, choose **Same as the server** in **Settings › Ledger & display**.
If you run `make service` from a second installation, first name its unit in that installation's `local.json`.

## [0.4.8] - 2026-12-30

### Fixed

- Statements settle a row again when the amount and the dates point to one entry, whatever its description and reference say. Since 0.4.3 the bank's name had to equal your description, so nearly every row asked. A foreign amount that differs, or two entries that fit equally well, still asks.

### Upgrade notes

No application or ledger changes are required. A statement that waits in **Queue** is matched again when you open it, and keeps the choices you saved.

## [0.4.7] - 2026-12-30

### Fixed

- An entry with several payments on the same card or bank account no longer stops the whole statement. The payments are added up, so orders saved together can match the single charge the bank made.
- **Settings › Installation & updates** says that you are on the latest version, or offers the newer one. It no longer shows the result of an old update after `make update` in a terminal, and it can install a release that the daily check found.

### Upgrade notes

No application or ledger changes are required.

## [0.4.6] - 2026-12-30

### Fixed

- Text that a PDF stores but never shows is no longer read as part of a receipt or statement. One bank stores wrong amounts this way under the printed ones. The invisible words that scanners put over a scanned page are still read.

### Upgrade notes

No application or ledger changes are required.

## [0.4.5] - 2026-12-29

### Changed

- CI and browser test containers now use Python 3.15.3 and uv 0.14.0. Every CI job reads the uv version from one place, so the weekly upgrade moves them together.
- The first-run import counts a statement that went back to you for review as unsaved.
- If the Rust core fails while it plans a save, nothing is saved, and the page says that you can try again. The server no longer plans the save in Python instead.
- `make update` moves between releases with Git only, also in a clone that Jujutsu shares with Git.

### Removed

- The **Check references** button in the weekly review. **Edit entry** beside it opens the same field.
- The built page no longer holds copies of the ledger's data and workbooks. It reads them from the running server.
- `make check`, which did the same as `make verify-data`, and the old `EXPENSES_HLEDGER_CHECK=background` setting.
- The unused `POST /api/statements/{id}/keep` route. A discarded statement stays in Trash for the shared time limit.
- About 15,000 lines of code, styles, tests and saved prompts that nothing used or that repeated each other.
- The pending Review data file, which no page reads. The next dashboard refresh deletes older copies. The Add suggestions file no longer repeats the ledger’s history.

### Fixed

- On phones, the **Review apply** button of a statement no longer covers the navigation while you scroll.
- An opening balance typed with a decimal comma, such as `12,50`, no longer saves as 1,250.00. Settings reads amounts the way your locale writes them, and the command line refuses a comma that isn't a thousands separator.
- A usual payment split over several accounts can be recorded with any changed amount. The largest share takes the rounding difference, and an amount too small to split is refused.
- Changing the words of a fuel draft in Queue keeps its litres and amount.
- A photo that can't be compressed is filed unchanged instead of blocking its expense.
- A card statement applies when its rows only agree with a confirmed balance together.
- Links to bank workbooks at the top of the ledger folder open again.
- The forecast range of a varying payment counts foreign purchases and leaves out undone payments. It also counts payments to a plain `Expenses` account and names that differ only in case, such as Straße and STRASSE.
- Balances and totals in currencies with three decimals, such as the Kuwaiti dinar, keep all three.
- Atlas shows the right month for a currency without spending in the selected month, and the right currency on the daily chart.
- The reason typed for one deleted entry no longer carries over to the next, and the words dialogs stay open while a request is sent.
- A ledger folder named `expenses` saves normally.
- An entry can be restored from Trash after its rule was deleted. Restore says that the link was cleared, and keeps the other rule of a combined payment.
- Everyday words beside an amount, such as "hair gel", are no longer read as a currency. A date typed without a year means last year when this year's date is more than a month ahead, dates such as "Dec 28, 2026" keep their year, and an impossible one such as "31 Apr" is asked for instead of becoming today.
- Add and the usual-payment card read amounts the way your locale writes them, such as `1.234,50`, and ask when one is unclear. The card offers a new amount only in the rule's own currency.
- Words edited in **Queue** while the connection is down are tried again before **Send**, also after you leave the item and come back. **Discard** works after a failed edit.
- A settings page no longer counts as unsaved after a successful save.
- Unlocking a card statement no longer holds up the rest of the server. A full disk and a damaged PDF each get their own message instead of "wrong password", and a filed statement without stored rows says so.
- Past statements marks only the statement you opened. Accounts says "Owed on cards" in a ledger without cards, refund bars are marked in mixed-currency categories, and a dropped piece of text lands in the Review field under it.
- **Time limits** no longer starts lower than the other Settings pages, Journal's headings stand over their columns at medium widths, and high-contrast mode marks the current phone tab.
- Agents reached through two connections show which one is paused or standing in.
- **Ask the agent to fix it** shows the provider's message when it refuses the answer format.
- Explorer lists a month's entries before the first spending is recorded, and a link to a payment opens it even when its month has no figures yet.
- **Back to Queue** pressed right after a correction opens waits for the server instead of showing an error, and also leaves an entry that another page is editing. Edits the server didn't get stay in the browser.
- The history command runs directly, commands for JSON files say so on a SQLite ledger, and a private check that times out shows all of its output.
- The weekly Python and uv upgrade check builds the Rust core before its suites, which need it since every test ledger is SQLite.

### Upgrade notes

1. No application or ledger changes are required.
2. To reproduce the CI checks locally, use Python 3.15.3 and uv 0.14.0.

## [0.4.4] - 2026-12-28

### Changed

- The background dashboard rebuild is faster. The Rust core decodes each document in place instead of copying it.
- **Rules**, **Review**, **Queue** and saves read the ledger’s documents faster: the Rust core passes SQLite’s JSON on as checked text instead of taking it apart and writing it again.
- CI checks each commit once: on its pull request, and on pushes to `main` and release branches. A branch without a pull request is not checked, and a version tag does not repeat the checks of its commit.
- Pull requests also run Kani, Miri and both fuzz targets, which ran only daily and by hand.
- Every audit line is checked against `schema/additions.schema.json` by one checker. The second, hand-written checker and its cache are gone. Saves and `make verify-data` check lines; reading the audit log no longer checks saved lines again, so its first read after a start is faster.
- `make bench-core` measures loading, one entry and the entry list. The projections it alone used are gone from the Rust core.

### Removed

- **Review** no longer offers to move decisions that a version from before server Review left in this browser. Decisions saved on the server, unsent edits, Export and Import are unchanged.
- The `scripts/ledger/reconcile_statement.py` command. **Statements** reconciles card statements with the same matching rules.
- Nine browser scripts that no command ran. The browser suite now checks that the **Apply statement** dialog fits a phone.

### Upgrade notes

1. Install the release in **Settings › Installation & updates**, or run `make update`. No ledger migration or configuration change is required.
2. Reload open dashboard tabs to use the updated page.
3. If your ledger’s `AGENTS.md` tells agents to run `scripts/ledger/reconcile_statement.py`, point it to **Statements** instead.

## [0.4.3] - 2026-12-27

### Changed

- **Accounts** groups entries once per portfolio and reuses each fund’s history when plotting all-time charts. Switching accounts reuses details from the same committed ledger revision.
- **Settings** reads the saved name and currency directly. After a disconnect, setup checks the saved accounts and whether setup is still available without exporting the ledger.
- **Explorer** and **Journal** move keyboard focus faster when the inspector is closed. Opening review history in the inspector reads just the audit records.
- **Forecast** reuses unfiltered payment summaries while the ledger is unchanged. **Rules** resolves links to recent payments together.
- **Fuel Log** checks linked readings against matching entries in one pass.
- **Weekly review** shares pending availability checks for pages of the same evidence file.
- Opening a correction reads the entry and the balance boundaries it needs. Checking an edit’s status reads just that entry.
- Editing the whole **Rules file** shows changes more quickly when edits are far apart.
- Startup skips repeated filing checks when all retained statement sessions have finished. Mixed queues keep the original recovery sequence.
- **Queue** and **Add** fetch compact statement summaries. Opening a statement still loads its full checklist.
- Bank and card statement planning narrows the payment history searched for each suggestion.
- The Delete time limit preview checks which entries would become eligible in one pass. Delete and Restore still check the current ledger.
- Draft uploads copy validated files in chunks and protect existing attachments if a copy fails.
- The background worker reuses the date of an unchanged dashboard between freshness checks.
- Background statement checks skip repeated reads of unchanged checklists waiting for the owner.
- CI and browser test containers use hledger 2.0.2. The strict-check tests recognize its diagnostic for unquoted commodity symbols containing digits.

### Fixed

- Queue and Add show statements and drafts restored in another tab on the next refresh. Add retries interrupted result lookups even when the list has not changed.
- Statement checklists ask for review when references, merchants, dates or original amounts disagree. They distinguish Unicode merchant names, avoid guessing split allocations and reverse only a verified full charge without competing refunds.

### Upgrade notes

1. Install the release in **Settings › Installation & updates**, or run `make update`. No ledger migration or configuration change is required.
2. Reload open dashboard tabs to use the updated page.
3. Reopen pending statements to review updated matches. Older uncommitted checklists need review before filing. Completed saves retain their receipts.
4. To reproduce the CI checks locally, use hledger 2.0.2. It remains optional for normal use.

## [0.4.2] - 2026-12-26

### Added

- **Fix in words.** Say what is wrong in your own words, from an entry, a recurring rule,
  several entries selected in Explorer, or Queue. The agent finds the records and proposes
  the changes, or asks a question. Queue shows every change before you save them together.
  The agent never saves anything itself.
- **Settings › Instructions & access › Whole rules file** edits all of the ledger's
  `AGENTS.md`, and shows the changed lines before saving.
- **Settings › Installation & updates › Run full checks** does the work of `make doctor` and
  `make verify-data` and shows what needs fixing. You can keep using the app meanwhile.
- **Settings › Accounts & categories › Starting balances** also corrects a starting balance
  that is already there. A later confirmed balance must still agree.

### Upgrade notes

1. Install the release in **Settings › Installation & updates**, or run `make update`. The
   database does not change.
2. The weekly reviewer's isolation check runs once more by itself after this update,
   because the agent's lookups changed. It uses one short model run.

## [0.4.1] - 2026-12-26

### Added

- **Settings › Installation & updates** checks for a new release, shows what it changes,
  installs it and restarts the server, without a terminal. The page follows the update
  while the server is stopped and says whether it worked. It needs a server that runs as
  the systemd user unit named in `local.json`; other installations still show
  `make update`.
- `"pre": true` under `updates` in `local.json` includes pre-releases, for an
  installation that tests them.
- **Sign in to Codex or Claude Code from the page.** Add, Queue, Weekly review and
  **Settings › Agents & models** show the sign-in link, with the one-time code to enter
  there (Codex) or a field for the code it gives you (Claude Code). The agent is checked as
  soon as you finish. Pi and OpenCode still need `make agent-login`.
- `make update ARGS="--check"` says whether an update is available and what it changes.

### Changed

- `make update` finishes only when the restarted server answers, not when its process
  has stayed up. If the server doesn't answer within a minute, the update rolls back.

### Fixed

- Stopping `make update` while it stops the server or saves the ledger checkpoint starts
  the server again and lets it save. Before, the server could stay stopped, or refuse
  every save, while the message said that nothing had changed.

### Upgrade notes

1. Run `make update` in a terminal once more. Later updates can start in Settings.

## [0.4.0] - 2026-12-23

### Added

- In Explorer, **Select** chooses up to 100 entries and changes their category,
  description or date, or adds a note, together. You see every change first, and all of
  them are saved or none. A category change can also change the entries' recurring rules,
  so future payments follow.
- A weekly review suggestion can cover several entries and rules. The card shows them all
  and saves them together. When the review has no fix to offer, **Change together** on the
  card changes the records it names and can close the finding.
- **Match saved payment** lets you choose which due date a payment covered, earlier or
  later than the current one, and shows the next due date and any skipped ones before
  saving. A payment already linked to the rule can be moved to another due date.
- A rule's sources can be edited on the Rules page: files filed with its payments, or a
  short description.
- Each release ships its built dashboard page, `agentexpense-page-X.Y.Z.zip`, listed in
  `SHA256SUMS` with the Rust wheels. `make install` and `make update` download and check it
  before replacing the page that is served.
- When the agent program is missing or cannot be checked, Add, Queue and Settings say so
  and show how to install it.
- Codex 0.179.0 and Claude Code 2.1.355 are tested versions, beside 0.166.0 and 2.1.316.
- The agent safety check accepts the events in which Codex 0.180.0 reports its own script
  tools. Add's agent was unavailable with that version.

### Changed

- Installing, running, saving and updating AgentExpense no longer need Node, npm or fnm.
  Only development uses them, to lint, build and test the page. On a release, `make doctor`
  no longer asks for them and `make service` adds no Node folder to the service's `PATH`.
  The Pi agent is itself a Node program and still needs Node there.
- AgentExpense uses the Codex, Claude Code, Pi or OpenCode program you installed and no
  longer ships its own copies. It looks at `agentPrograms` in `local.json`, then `PATH`,
  then the usual install folders. A version it was not tested with is used only when it
  passes the isolation check on your computer, and is called an untested version. The check
  runs again after the program updates itself. `make agent-upgrade` is gone.
- The Rust core builds the dashboard's data after each save, in the server's own process.
  The server no longer starts Node for it, and on a large ledger the build takes about a
  third of the time. `make dashboard-data` also builds the data of a SQLite ledger.
- A release checkout installs no npm packages and never builds the page. A failed
  `make update` puts the previous page back from a local copy. Development checkouts still
  build the page with npm.
- Rules with several categories, investment units or another currency can be edited on the
  Rules page. **Split or convert** opens the same form for a simple rule.
- A payment linked to a rule counts for the due date it names, however late it was paid, so
  a late payment no longer makes the rule stale or holds back the next one.
- `make new-ledger` creates the ledger directly in SQLite, with no JSON files,
  repository or later conversion. It needs the native engine and no longer
  takes `VCS`. Setup commands save each account and opening balance themselves.
- `make demo` builds its ledger in SQLite and no longer needs jj.
- Tests start only SQLite ledgers, so `make test` needs `make core`.
  `make test-server-format3`, `EXPENSES_TEST_FORMAT`, `BROWSER_LEDGER_FORMAT` and
  `BENCH_COMPARE_CHECKS` are gone.
- Removed the command-line tools that read or filed a folder of statements at once
  (`extract_statements.py`, `organize_statement_pdfs.py`, `statement_batch.py`), which
  could not read SQLite ledgers. Add statements in Statements or during setup.
- The server and the ledger commands read and save SQLite ledgers only. On an older
  ledger of JSON files they stop and say to convert it with AgentExpense 0.3.17 first;
  `make doctor` and `make update` say the same.
- Removed the converters from older ledger formats, with `make upgrade-ledger` options such
  as `--to 3`, `--dry-run` and `--rollback`, `make rehearse-sqlite` and `make ledger`.
  `make upgrade-ledger` now brings a SQLite ledger to the release's database schema. It
  works on a copy and replaces the ledger only after the new database passes every check.
  `make update` runs it for you.
- Nothing needs Jujutsu (jj) any more. `make doctor` checks for git, which `make update`
  uses.
- Restoring a snapshot and upgrading a ledger work without hledger; they skip only
  hledger's own check.
- Answering **Who made this change?** for a change from before SQLite records the answer
  without the change's diff.
- The server always needs the native engine. `EXPENSES_STORE_READS` and
  `make bench-reads` are gone, and so is the `EXPENSES_CORE` switch.
- `make set-default-currency`, `make set-account-currency`, `make add-account` and
  `make opening-balances` change the ledger itself and no longer work on an open hand
  edit.
- Removed `audit.py record` and `audit.py review`. The weekly review in the app records
  verdicts, and **Who made this change?** in Queue records a missing author.
- The scheduled price update saves in one step, and running
  `fetch_fund_navs.py` by hand saves too.

### Fixed

- A weekly review suggestion no longer replaces a long dash, curly quote or special space
  in a description or note that it otherwise leaves alone.
- When a bank statement matches a payment dated after the statement ends, Save names the
  payment and the date to give it. Before, it only reported a failed balance check.
- Approving a new account no longer fails with "Account consent does not match the exact
  proposal" when the agent also left a note for the weekly review. Retry now works for such items:
  it drops the approval of an earlier answer.
- A payment and the balance check that confirms it can move to another date together.
  Before, a weekly review finding that needed both had no way through in the page.
- Deleting a payment no longer moves a file to Trash when a rule cites it as a source.
- The Rules list shows the new next due date straight after a payment is matched, and
  closing the match dialog returns focus to its button.
- `make correct` without `--file`, and the `list`, `entry` and `preview` commands of
  `make retention`, work on SQLite ledgers. So does the statement rehearsal command.
- `make install` in a development checkout finds the project's Node through fnm. Before, it
  needed npm on `PATH`.
- Add suggests past payments to a merchant whose name is a JavaScript word such as
  "constructor".
- Bring in past statements works during the setup of a new ledger. SQLite ledgers
  refused it.
- Review decisions save faster on large SQLite ledgers: each one wrote out and read
  back the whole ledger first.
- When Review offers to merge duplicate payments on a SQLite ledger, the payment it says
  it keeps is the one it keeps. For imported payments it could name the other one.
- Adding a receipt to a usual payment keeps the payment date, account and amount
  choice already made. They went back to their defaults, so the date became today.
- Payments of a recurring rule whose amount varies can be corrected again on
  SQLite ledgers. Every such correction was refused with "Format 3 keeps
  data/additions in SQLite"; nothing was saved or damaged.
- When the ledger changes while the agent reads a statement, the reading is
  matched against the changed ledger on SQLite ledgers too, and a changed account
  or locale stops it. It was matched against the ledger from before the reading;
  Apply still refused the outdated checklist.
- When hledger refuses a save on a SQLite ledger, the Ledger check item names the
  problem and the changed entries. After an earlier check had passed, it said only
  that the second check couldn't run.
- `scripts/ledger/rules.py match` works on SQLite ledgers.
- `make build-dashboard` works when a SQLite ledger is selected.
- Merging duplicate payments that would change a confirmed balance says so and
  names the balance. On SQLite ledgers the refusal showed an internal message.
- Adding a usual payment no longer fails with "This rule changed" because something
  else was saved meanwhile. On SQLite ledgers any save had that effect, so retrying
  straight after a confirmed-balance refusal could fail.
- On SQLite ledgers, a background rebuild of the views that fails at once is no longer
  started a second time straight away; the daily refresh waits its 10 minutes.
- `make set-default-currency` and `make set-account-currency` save on SQLite
  ledgers. They stopped with a traceback.
- `make commit` saves a hand edit after `make format` has run on it.
- `make extension-update` works on SQLite ledgers. It adds an extension listed in
  the open hand edit to every entry and saves both as one change.
- `make browser-box` builds the native engine that its test ledgers need.

### Upgrade notes

1. Run `make doctor` before updating. If its Ledger row says `format 3`, the ledger needs no
   change.
2. If it says `format 2` or lower, the ledger is still JSON files, which this version
   cannot convert. Stop the server and run, with AgentExpense 0.3.17,
   `make upgrade-ledger ARGS="--dry-run --to 3 --rehearsal"`, then
   `make upgrade-ledger ARGS="--to 3"`. If you have already updated, do this from a separate
   clone at `v0.3.17` after `make install` there; see `migrations/README.md`.
3. If the server uses an agent, install it there before updating, and keep your AgentExpense
   sign-in: `curl -fsSL https://chatgpt.com/codex/install.sh | sh` for Codex, or
   `curl -fsSL https://claude.ai/install.sh | bash` for Claude Code.
4. Run `make update`, then `make doctor`, and read its Agent adapter row. Run
   `make agent-check`; for Codex or Claude Code also `make agent-check ROLE=review`. The
   server's first check of the agent runs one short live probe. Sign in again only if
   Settings says the agent is signed out.
5. Keep Node and fnm until this update has succeeded, because the updater of 0.3.17 needs
   them and builds its page again if it rolls back. After that you can remove them and
   `review-dashboard/node_modules`, unless you use the Pi agent.
6. Leave the JSON files and the jj or git history that a conversion left in the ledger folder
   where they are. They are ignored.
7. For an offline update, set `RELEASE_PAGE` to the downloaded page file beside its
   `SHA256SUMS`, as `CORE_WHEEL` does for the wheel.

## [0.3.17] - 2026-12-20

### Fixed

- Weekly Review checks filed card credits across statement pages. It compares
  readable discrepancies with entry notes and other evidence before asking a
  question. Missing evidence and definite concerns still require attention.
- Short owner replies now include the original question during review, so
  later checks can distinguish a confirmed share from the entire cost.
- Variable forecasts count eligible foreign purchases at the amount charged.
  Review checks estimates against the calculation used when saving a rule.
- Weekly review can check the before and after values of native SQLite hand
  changes, including corrections recorded after migration.
- Owners can [file a historical export](docs/SAVES.md) that entries reference
  by filename, preserving their dates, amounts, status and Keep pending decisions.

### Upgrade notes

1. No migration is required. Existing variable forecasts recalculate on the
   next rule save or payment update.
2. For a loose export, use `make hand-edit ARGS="--file-export history.xlsx"`
   with its actual filename on format 3. Repeat with the selected
   `--review-change` number or `--all-citations`. Inspect the links and run
   `make commit m="File the historical export" by=user` to save them.

## [0.3.16] - 2026-12-20

### Added

- Daily and manual Rust safety runs now use Kani to check decimal arithmetic,
  rounding and recurring payment dates. Developers can run the same proofs
  with `make kani-setup` and `make kani`.

### Fixed

- Weekly review now recognises saved merchant order numbers even when the
  receipt reader also recorded them. If a rewritten “OK” note still contains
  an internal ID, review omits the ID and keeps the remaining explanation.

### Upgrade notes

1. No migration is needed. If review stopped on an ID in a note, choose
   **Retry** to resume at the unfinished batch.

## [0.3.15] - 2026-12-20

### Added

- **Match repayment** assigns all or part of earlier purchases to the person
  who paid you back. It shows how much of the repayment remains to match
  and can resolve the selected Queue finding in the same save.
- **Forecast** suggests saved payments when a charge differs from the rule.
  Confirm one occurrence, or two when one payment covers both. Future fixed
  amounts and paying accounts stay as planned.

### Changed

- In **Agents & models**, choose the model and reasoning effort separately.
  New primary and fallback choices start at Medium when available. Saved
  choices keep their existing effort.

### Upgrade notes

1. No ledger migration is needed. Open Forecast to check existing payments.
   A suggestion changes nothing until you confirm the match.

## [0.3.14] - 2026-12-18

### Added

- Settings groups models by provider for Add, weekly review and their
  fallbacks. Refresh the list and choose a reasoning effort without
  restarting the server. Save and apply checks new choices on fictional data.

### Changed

- In **Agents & models**, choose **Save and apply** directly. Settings asks
  for confirmation only when a new provider would receive private data for
  Add or weekly review, including through a fallback.

### Upgrade notes

1. If you use `availableAgents`, the picker now includes other models reported
   by your configured providers. To keep only the exact profiles you listed,
   set `"discoverModels": false` in `local.json` before restarting.
2. Check **Settings → Agents & models**. Refreshing the list keeps existing
   selections. No ledger migration or new sign-in is required for the update.

## [0.3.13] - 2026-12-18

### Security

- Updated the Python bindings, bundled SQLite and JSON parser to versions
  patched against six RustSec advisories. The ledger format is unchanged.

### Development

- Added dependency checks, a ban on unsafe code in the application crates,
  generated accounting tests, Miri and fuzz tests for JSON and decimal input.

### Upgrade notes

1. Run the usual update procedure to install the patched Rust package.
   No ledger migration or settings changes are required.

## [0.3.12] - 2026-12-18

### Added

- In **Settings → Agents & models**, choose separate fallback orders for
  Add and weekly review. When a provider reports exhausted usage, queued
  work can continue on the next approved model. Queue shows the switch and
  when the primary can try again. Both lists start empty.

### Fixed

- The reviewer now uses the provider's reset time even when a usage limit
  interrupts the readiness check. Queue and weekly review stop showing a
  past time as the next retry. The Queue notice stacks the saved answer
  count and retry details below the heading.

### Changed

- Settings has its own gear at the bottom of the sidebar and in the phone
  header. The ledger name is a label. One searchable [Settings page](docs/WEB-SETTINGS.md)
  groups the controls into 12 sections and warns before discarding edits.
  In Agents & models, **Save and apply** checks both roles and applies
  approved choices on the next request without a service restart. Calls
  in progress finish with their original model.

### Upgrade notes

1. Use the usual update procedure. No ledger migration or agent profile
   change is required. Leave any waiting answers in Queue.

## [0.3.11] - 2026-12-17

### Changed

- [Manage ledger settings](docs/WEB-SETTINGS.md) brings personal instructions,
  account and statement details, regional preferences, opening balances,
  recurring rules, investments, fuel readings and maintenance into Settings.
  Owners can preview individual rules before applying a batch.
- Choose operator-approved agent and model profiles separately for Add and
  weekly review. Before saving either choice, the server checks changed
  profiles with a fictional ledger. It applies them on its next start.
- A reply can close a finding when the reviewer checks the entry and its
  evidence and confirms the saved details match the owner's answer. The
  conversation remains in the audit history. Financial edits still need approval.
- Agents know which history they can search. Disabled older history alone
  no longer warrants a warning.
- Review sends explicitly typed response formats. If a provider refuses
  the format, the app explains how to recover and stops retrying that request.
- Queue shows when the reviewer is paused, how many answers are waiting
  and when the server will retry. Saved answers need no resubmission.
- Open an entry or its notes directly from a finding. Check the before and
  after values when moving receipt numbers. After a manual save, choose
  which findings on that entry to close without leaving the editor.
- Review offers spreadsheet downloads and a bounded table preview.
- Add and weekly review receive guidance on one-unit rounding differences
  and keeping historical notes separate from new payments.
- Queue can show two checked alternatives for the same payment or recurring
  rule. Save one or keep the current details without waiting for another
  reviewer reply. Changes that need an editor still open there. Older text
  replies continue to send an answer.
- When adding a simple purchase, the agent can prepare two possible dates,
  totals, categories or paying accounts. Choose one to save the checked
  entry, or send a different answer to the agent.
- Add gives the agent short descriptions of recent submissions waiting for
  answers, so a repayment can be recorded while its purchase is still in Queue.
  Only saved entries count towards balances.
- Review links a recent doubt to the entries for that day and any supporting
  files. Confirmed entries can be edited or kept as entered. Only pending
  entries with a missing category ask you to choose one.
- Queue can confirm a saved date, payment reference or repayment without
  another reviewer call. An exact invoice-number move has separate actions
  to approve it, keep the reference or edit the numbers yourself.
- Review checks receipt arithmetic and recent repayments against saved entries.
  It waits for a related submission, accepts a purchase name supplied as
  the owner's follow-up answer and records unambiguous matches in history.
  It offers possible purchases when a decision is needed. Older plain
  text warnings remain available for manual review.
- A failed alternative gets one repair attempt. An independently checked
  option remains available if the repair fails. A preview can refresh after
  an unrelated note or description edit. Failed reviewer replies appear
  under **Couldn’t finish** and do not increase **Needs you**.
- Queue now counts review cards and findings separately. Each finding shows
  the previous answer, the next decision and the checked changes. Owners can
  wait for evidence, request a fresh edit and approve two matching findings
  together. Corrections to receipt details can leave a linked renewal alone.
- Weekly review can retry a rejected proposal once without redoing the batch.
  A later answer retires older proposals and keeps the conversation available.
- Queue opens the entry editor for earlier review decisions that the reviewer
  can only read. A short explanation appears beside a proposed change, with
  the full reply available on demand. Long reply choices wrap on phones.

### Fixed

- Queue rows show a failed reviewer reply immediately, even while keyboard
  focus or the pointer keeps the list in place.
- Filed evidence stays accessible when a temporary dashboard export expires.
- Weekly review now accepts wording such as “posting date” in findings and
  replies without rejecting the question or its proposed edit.

### Upgrade notes

1. Restart the server and reload the dashboard. No ledger migration is needed.
   Queue shows which failed edits can be retried and which need a manual edit.
2. To offer additional profiles, configure `availableAgents` as described in
   [the settings guide](docs/WEB-SETTINGS.md#agents-and-models). Existing
   installations can keep their current profiles without configuration changes.
3. Retry any review stopped by a response format error after updating. Keep
   a matching ledger checkpoint if rolling back. Older builds may reject new
   reviewer outcomes, repayment matches and provider error categories in the audit history.

## [0.3.10] - 2026-12-14

### Fixed

- Large reviews check up to six evidence pages at a time, including groups
  of related changes. The final reviewer compares the findings with the ledger
  history once. Large history reads now use fewer calls per review.
  Internal page notes can use up to 240 characters. If a note
  is too long, the retry identifies the note and its limit. Page notes omit
  unrecognized ID-like codes and keep known payment references.
  Older evidence remains accessible after a snapshot restore.
- Queue accepts older questions without a question mark. If a rewritten question
  or reply still contains internal identifiers, Queue can omit them and keep
  the discussion open without offering a potentially ambiguous edit.
- When Add needs an account type, **Finish it yourself** lets you choose it
  and approve the proposed entry without another agent call.
- Weekly review groups a payment and its confirmation on one card and
  carries forward the owner's previous answer. Each existing finding still
  has its own decision.
- If a proposed edit fails validation during a reply, the reviewer gets
  one chance to repair it. Queue explains why an edit is unavailable.
- Weekly review can check spreadsheet evidence against individual cells
  in XLS and XLSX files, including workbooks outside filed statements.
- **Add as usual** keeps planning notes on the recurring rule. New payments
  still show when a currency conversion is an estimate.
- **Edit entry** separates the payment reference from order and invoice
  numbers. Queue points out numbers supplied by older receipt readings.
- Before saving an edit that unlinks a recurring payment or moves its next
  due date earlier, the editor shows the effect on the forecast.

### Upgrade notes

1. Wait for pending payments to finish saving.
2. From 0.3.3 through 0.3.9, run `LEDGER_DIR=/absolute/path/to/ledger make update`.
   On a format 3 installation with a configured service running 0.3.2 or earlier,
   follow the 0.3.3 upgrade notes first.
3. No migration is needed. Existing notes, references and decisions are
   unchanged. Use **Explain more** to request a fresh edit on an open finding.

## [0.3.9] - 2026-12-14

### Fixed

- A weekly review reply can now mention an attached invoice without its
  filename being mistaken for an internal field name. The reply shows the
  document type. Suggested edits still need your approval.
- Weekly review now gives the reviewer the correct citations for each line
  when several changes share a receipt. If a citation is missing or belongs
  to another finding, the next attempt gets a list of valid citations.
- Weekly review can fit a long explanation into up to three points
  without dropping words. Each point still has a 160-character limit.

### Upgrade notes

1. Wait until Queue has no payment waiting to be saved.
2. From 0.3.3 through 0.3.8, run `LEDGER_DIR=/absolute/path/to/ledger make update`.
   On a format 3 installation with a configured service running 0.3.2 or earlier,
   follow the 0.3.3 upgrade notes first.
3. For a failed reply, choose **Retry** on that question in Queue. Your
   original answer is already saved.
4. If weekly review stopped on an evidence citation or a long explanation,
   choose **Retry** on the weekly review. Completed batches stay saved.
   No ledger migration is needed.

## [0.3.8] - 2026-12-13

### Fixed

- Weekly review saves progress on large statements. A retry can resume with the
  first unfinished group of evidence pages, even after a server restart.
- The reviewer sees earlier owner decisions for the same expense, including
  confirmations recorded separately from the original edit. It also checks the
  billing cycle and statement cutoff before questioning a recurring payment.
- A review question can no longer offer to change a confirmed expense back to
  pending as its only edit without asking about that change. This applies to
  existing suggestions as well as new ones.

### Upgrade notes

1. Wait until Queue has no payment waiting to be saved.
2. From 0.3.3 through 0.3.7, run `LEDGER_DIR=/absolute/path/to/ledger make update`.
   On a format 3 installation with a configured service running 0.3.2 or earlier,
   follow the 0.3.3 upgrade notes first.
3. If a weekly review stopped at a large statement, open Review and choose
   **Retry**. Completed batches stay saved. The first retry after upgrading
   checks the unfinished statement in smaller steps. No ledger migration is
   needed. Existing questions stay open until you decide them.

## [0.3.7] - 2026-12-13

### Fixed

- Weekly review keeps a valid finding and its question when the suggested answers cannot be used.
- Reviewers receive the answer limits and clearer guidance on merchant numbers, foreign payments and recurring payment notes.
- New receipt readings keep merchant order and invoice numbers separate from payment references. Older readings waiting for confirmation preserve unclassified numbers in notes.

### Upgrade notes

1. Wait until Queue has no payment waiting to be saved.
2. From 0.3.3 through 0.3.6, run `LEDGER_DIR=/absolute/path/to/ledger make update`.
   On a format 3 installation with a configured service running 0.3.2 or earlier,
   follow the 0.3.3 upgrade notes first.
3. If a weekly review stopped on invalid suggested answers, open Review and choose
   **Retry** to continue from the last completed batch. No ledger migration is needed.
   Existing entries and review questions stay as saved.

## [0.3.6] - 2026-12-13

### Fixed

- Weekly review questions and follow-up replies can quote payment references and order numbers from the expenses they cover. This also works when an unanswered question returns the following week.
- The same checks distinguish payment references from internal IDs in review notes and rule explanations. If the reviewer needs to reword an answer, the error message and logs omit the rejected number.

### Upgrade notes

1. Wait until Queue has no payment waiting to be saved.
2. From 0.3.3 through 0.3.5, run `LEDGER_DIR=/absolute/path/to/ledger make update`.
   On a format 3 installation with a configured service running 0.3.2 or earlier,
   follow the 0.3.3 upgrade notes first.
3. If a weekly review stopped on a payment reference, open Review and choose
   **Retry** to continue from the last completed batch. No ledger migration is needed.

## [0.3.5] - 2026-12-13

### Fixed

- The weekly review can run on a format 3 ledger. Its agent check read the ledger as format 2, so the review waited with "Agent check unavailable" and **Retry** could not help. Add had the same problem with the Claude, Pi and OpenCode adapters; Codex and the direct APIs were not affected.
- On a format 3 ledger, Codex can read long statements again: the weekly review's answer limit also applied to them.
- On a format 3 ledger, Add finds an older ledger whose path in `ledger.json` is relative.

### Upgrade notes

1. Wait until Queue has no payment waiting to be saved.
2. From 0.3.3 or 0.3.4, run `LEDGER_DIR=/absolute/path/to/ledger make update`. A
   format 3 installation on 0.3.2 or earlier with a configured service follows the
   upgrade notes of 0.3.3 instead.
3. Nothing else is needed. A weekly review that was waiting with "Agent check
   unavailable" runs its agent check again shortly after the restart and then
   starts by itself.

## [0.3.4] - 2026-12-13

### Fixed

- An early payment that changes a fixed recurring amount can also move the renewal day when you choose to update the rule. Correcting that payment later, without changing its date or its rule, keeps the day you chose.
- The dashboard reads recurring rules one request at a time. Several identical reads at once could crash the page in the WebKit build our browser tests use, just after answering a rule question on a new payment. Safari itself was not tested.
- Add no longer leaves two drafts of one expense when **Not this**, or another change to what it understood, is pressed just as the first draft is saved.
- Review shows only the doubts about the payment that was saved, not those of earlier attempts that your answers already settled. The audit still keeps them all.

### Upgrade notes

1. Wait until Queue has no payment waiting to be saved.
2. From 0.3.3, run `LEDGER_DIR=/absolute/path/to/ledger make update`. A format 3
   installation on 0.3.2 or earlier with a configured service follows the upgrade
   notes of 0.3.3 instead.
3. Reload any Add page that was open during the update. A page from the earlier
   version offers **Update the rule too** without saying that it can also move the
   renewal day.

## [0.3.3] - 2026-12-12

### Fixed

- Corrections, Trash and Queue changes, Review actions, rules and settings no longer wait while a weekly review is thinking. Work in Queue still runs between the review's steps, so an Add waits at most for the step in progress.
- `make update` works on a format 3 ledger when `local.json` names a service. The updater used to restart the server while its own write fence was still up, so the new server refused to start and the update rolled back. If the restart fails after something was saved, the rollback now keeps that save and the checkpoint, and leaves the server stopped. An incomplete rollback now says when the ledger is still fenced and the server stopped, and docs/RELEASING.md has the recovery steps.
- A weekly review could stop when a note or rule reason held a record ID, a file path or too much text, because the reviewer never knew those limits. It is now told the limits at the start, and a rejected reply now names the field and the rule it broke, without its text. A review that has already stopped still needs **Retry**.
- `make update` waits until the restarted server has stayed up for about ten seconds, not two, before it discards the checkpoint.

### Upgrade notes

1. For a format 3 installation on 0.3.2 or earlier with a configured service,
   stop the service and save a copy of `local.json` outside the application folder.
2. Remove `service` from `local.json` for the update run.
3. Run `LEDGER_DIR=/absolute/path/to/ledger make update`. This runs the updater from the
   installed release.
4. Restore the original `local.json` and start the service.

## [0.3.2] - 2026-12-12

### Changed

- Pages open and refresh faster. The server compresses its responses and answers "not modified" when the data has not changed. The dashboard loads each view and its styles only when you open it. Attached photos on Add and in Queue load as small previews; opening one shows the full image.
- Reads, ledger lookups (including the Add agent's), the data refresh after a save, checks and snapshots are faster.

### Fixed

- Continue on Add answers at once while another draft's agent is working, and the draft keeps its place in Queue. Corrections, Trash and Queue changes, Review actions, rules and settings no longer wait for an agent run either: the agent works beside the ledger's queue and its result is saved as a short checked commit. Queued drafts and statement Apply still save in Queue order with agent drafts, and none of them saves while an agent works on a draft. Creating a statement account from Add says "Waiting for the earlier action." when it waits. A running weekly review still delays every human action until it finishes; a later release moves it beside the queue too.
- The Upload label on Add lines up with its button's icon.
- In a narrow window, pressing a button partly covered by the bar at the bottom works the first time. The page used to scroll the button away before the press ended.
- Format 2 Review resolutions and imported decisions again record the saved account and notes in the audit history and the response the same way the Rust core does.
- Queue keeps showing an agent's progress while the draft list itself is unchanged.
- An open Queue item shows the draft's latest state while the list keeps its row order, including when a draft fails after its retries.
- Previewing a recurring rule from an entry no longer makes the server's read cache grow.
- Review links to a filed statement focus the cited row when the statement opens.
- Add can propose a new points account for a rewards programme, with your approval. A points programme code that is not uppercase letters ending in `PTS` (such as `FERNPTS`) is reported as such, instead of as an unsupported account kind. Hand add and Edit entry offer the points kind.
- `make add-account` and `make opening-balances` save and audit changes on activated format 3 ledgers. With no ledger selected, they say to set `LEDGER_DIR`.

### Upgrade notes

1. Nothing to do. Restart the server as usual after updating.

## [0.3.1] - 2026-12-08

### Changed

- The server's sync snapshot (`local.json` `snapshots`) is now one `snapshot` folder updated in place: after a save only the database and the files that changed are rewritten, so a folder-sync tool sends roughly the changed bytes instead of the whole ledger. It leaves out the format 2 recovery copy, which `make snapshot` backups keep. While it changes it has no manifest and `mirrored.json` is absent; `restore` refuses it until it is complete. Snapshots and `restore` leave out Finder's `.DS_Store` files.

### Fixed

- `make doctor` reports an activated format 3 ledger as current instead of warning that the app reads format 2.
- On a ledger restored from the sync snapshot (no recovery copy), answering **Who made this change?** records the answer with a note that the diff is not available, instead of failing and leaving the item in Queue.
- `audit.py list` (with `--since`, `--unreviewed` and `--json`) reads the audit of an activated format 3 ledger from the committed store. `audit.py record` and `review` refuse on format 3 and name what to use instead.

### Upgrade notes

1. If the server keeps a sync snapshot (`snapshots` in `local.json`), its first snapshot after the update (on the server's first maintenance check, without waiting for a save) is written to `snapshot/` in the sync folder, and the per-revision folder from 0.3.0 is then removed, so the sync tool sends the ledger once more. Restore from `/path/to/sync/expenses/snapshot` from then on, and add `ignore = Name .*.format3-tmp` to a unison profile (docs/deploy/snapshots.md).
2. The sync snapshot no longer carries the format 2 recovery copy, and the 0.3.0 folder that held it is removed from the sync folder and its copies. Keep at least one `make snapshot DEST=…` backup, which has it, somewhere other than the server. Format 2 ledgers need nothing.
3. If you roll an installation back to 0.3.0, delete `snapshot/` from the sync folder: 0.3.0 does not update it, and it would still pass `restore`'s checks while growing older.

## [0.3.0] - 2026-12-08

### Added

- Activated format 3 ledgers save Add, Hand add, Usual payments, receipt-only Continue and draft outcomes.
- Activated format 3 ledgers support Save correction, Cancel edit, and receipt readings and choices.
- Activated format 3 ledgers support Delete, Restore, permanent removal, Queue discard and restore, and retention cleanup.
- Activated format 3 ledgers save recurring rule changes and unpaid bills, including bills saved from Queue.
- Activated format 3 ledgers apply card and bank statements and Continue drafts with statement files, including new accounts.
- Activated format 3 ledgers save Review decisions, Keep as is, owner messages and Retry, reviewer replies, weekly review batches and finishes, and missing-actor attributions. Evidence stays readable at any earlier revision, also after it moves to Trash.
- Activated format 3 ledgers save Ledger check fixes and reviewer suggestions applied through Edit or rules, so every dashboard action saves on format 3. `make upgrade-ledger ARGS="--to 3"` now activates a ledger whose setup is finished (an entry or a filed statement) and otherwise explains why it refuses.
- On activated format 3 ledgers the scheduled price job saves through the ledger writer, `make verify-data`, `make verify` and `make private-checks` check a leased export of the committed store, and `make ledger` explains that each export carries the journal.
- On activated format 3 ledgers `make hand-edit` opens an editable copy of the store in `drafts/hand/`, and `make commit m="…" by=user|agent` checks it and saves its changes, evidence moves included, with the audit line format 2 writes. Any save in between, even the daily price job's, refuses the commit; `make hand-edit ARGS=--rebase` carries the edit over and `ARGS=--discard` drops it.
- `make snapshot DEST=… [KEEP=1]` publishes a checked format 3 snapshot under the ledger lock, for a backup job to run before its backup. An optional `snapshots` folder in `local.json` has the server keep one snapshot there for sync, with the revision it holds in `mirrored.json` (docs/deploy/snapshots.md).

### Fixed

- Dashboard navigation and the page heading appear while the ledger snapshot loads.
- Confirmed time-limit changes finish approved Queue and Trash cleanup before reporting success. If the ledger stays busy, Settings reports the unfinished cleanup and can retry it.
- Format 3 Review, Queue, Statements, Trash, account details and retention settings reuse committed SQLite data without waiting for an export.
- Format 2 Review, Statements and Trash reuse a recent answer while a save holds the ledger lock. Queue combines live drafts with the committed Review projection.
- Rules refreshes in the background after commits and local date changes. While an update is in progress, the previous view stays available and the page retries automatically.
- Dashboard saves acknowledge the action immediately. Settings, Trash, Review and unpaid bills show their committed result while the viewing data refreshes.
- The dashboard reads queued save results as soon as the worker finishes, with polling available during connection interruptions.
- Every change to an existing rule applies only to the version you saw. The Add receipt's rule card waits for the current rule before enabling its buttons, and a refused change shows the reason and reloads the rule.
- A save that has to wait shows "Waiting for the ledger" and then "Writing". The same progress request tells the page when refreshed views are published, replacing the 250 ms readiness checks.
- With hledger 2.0, the Ledger check item again says how much an unbalanced entry is off by, and the strict-check agreement tests accept its wording.

### Upgrade notes

1. If you run a format 3 ledger from a development checkout, run `make core` before starting the server.
2. A disposable format 3 copy activated before this release uses SQLite schema 2 and is refused with a message that names the rebuild. Activate a fresh disposable copy of its format 2 source again with `make upgrade-ledger ARGS="--to 3 --disposable"`. Format 2 ledgers need nothing.
3. If you keep JSON files for `make rules ARGS='operations …'` or scripts that call `/api/rules/operations/`, add the rule's current `version` (from `make rules ARGS='list'`) to every operation with a `rule_id`. `make rules-backfill` and `make rules-catch-up` need no change. A receipt-card Resume sent from a page opened before the update and retried afterwards is refused with "The rule version is missing; reload it"; reload the page, which shows whether the change was saved.
4. Activating a real ledger as format 3 is optional; format 2 stays the default. To activate, finish setup first (the ledger needs an entry or a filed statement), run `make core`, stop the dashboard server and run `make upgrade-ledger ARGS="--to 3"`. To rehearse on a disposable copy first, see "Format 3 rehearsals" in `migrations/README.md`. The format 2 tree and repository stay in `.format3/recovery`. Until the first format 3 change, `make upgrade-ledger ARGS="--to 2 --from-recovery"` (server stopped) switches back. After it, switch-back refuses and only the snapshot route in `migrations/README.md` returns current data to format 2.
5. On a format 3 ledger, back up and sync snapshots instead of the live ledger folder, whose `ledger.sqlite3` can be copied mid-save. For a backup job, run `make snapshot DEST=/path/to/backups/expenses KEEP=1` before the backup and back up that folder. For sync, add `{"snapshots": {"folder": "/path/to/sync/expenses"}}` to `local.json`, restart the server and sync that folder instead of the ledger (a folder apart from any backup `DEST`; have the sync tool ignore `.agentexpense-snapshot-*`). Both are optional and need nothing on format 2; see `docs/deploy/snapshots.md`.
6. To fix a format 3 ledger by hand, run `make hand-edit`, edit the files in the folder it names (never the ledger's own `data/`, `extensions/` or `ledger.json`, which format 3 no longer reads), then run `make commit m="what changed" by=user`. If it says the ledger changed since, run `make hand-edit ARGS=--rebase` and commit again. Format 2 ledgers need nothing.

## [0.2.12] - 2026-12-03

### Added

- Opt-in timings for dashboard browser actions and API requests, with per-route p50, p95 and maximum. Existing installations need no setup changes.

### Changed

- Add treats unfamiliar PDFs as receipts with ordinary expense wording. It reads clear statement requests as statements and asks when the wording is uncertain or conflicts with a companion image. You can choose how to use each PDF.
- Add reserves space for the interpreted expense while its hints update, keeping the surrounding layout steady.
- Add can read locked PDF receipts after you enter the password. Evidence keeps the encrypted original. Usual payments and bills refuse recognized statements and stop if an accepted attachment changes.
- Failed Add drafts ask for the PDF password on Retry when the private receipt copy has expired after one hour.
- Net worth and each currency total in Accounts include only your own accounts. Amounts you owe people or people owe you are excluded throughout Accounts. Existing entries still show person postings.

### Fixed

- Rules reuse the schedule, history and suggestions until the ledger or local date changes. Usual-payment hints and draft interpretation read only the small documents they need.
- Review shows why an entry is pending, prefills its saved details, and supports individual decisions and bulk decisions for ordinary pending entries.
- Statement Apply confirms fully categorized pending matches with a clear pairing and consistent foreign amounts. Receipt waits and entries matched on an earlier bank statement stay pending. The result links to confirmed entries and explains which matches stayed pending.

### Upgrade notes

1. Update with `make update ARGS="--yes"`.
2. Reload any dashboard tabs left open during the update before saving a usual payment or bill. Drafts are kept.
3. For a static dashboard without a running server, run `make build-dashboard` to rebuild it.

## [0.2.11] - 2026-12-02

### Added

- `make lint` checks Python and JavaScript/TypeScript with pinned Ruff, ty, Oxlint and Oxfmt in local tests and CI, with a baseline for existing findings.

### Changed

- `make lint` enforces the default Ruff and Oxfmt styles on all covered source files.
- Format 3 name changes reuse the previous dashboard calculations when their staged inputs still match. Each new view passes the full dashboard checks.
- Format 3 saves read the documents their planners need, reuse the validated ledger at the current revision, and check the normalized projections affected by the save.
- Format 3 saves reuse unchanged entry models and check shared evidence once per write. Dashboard refreshes build from inputs pinned to one SQLite revision.
- Keep dashboard pages responsive while a ledger writer holds the lock, retry busy reads, and report prolonged lock contention in `/api/health`.

### Fixed

- On Add, a tall image's preview stays inside its thumbnail instead of covering the upload controls.
- Format 3 save timing logs mark the return of a fresh SQLite receipt and measure the rest of the server response.
### Upgrade notes

1. Update with `make update ARGS="--yes"`.
2. For a static dashboard without a running server, run `make build-dashboard` to rebuild it.
3. Developers: `make lint` needs the locked development dependencies (`uv sync --locked` in `review-dashboard/server` and `npm ci --ignore-scripts` in `review-dashboard`). Add the formatting commit to `git blame` with `git config blame.ignoreRevsFile .git-blame-ignore-revs`.

## [0.2.10] - 2026-12-01

### Added

- `make test-server-format3` (`EXPENSES_TEST_FORMAT=3`) runs the server suite with every test ledger activated as format 3, and `BROWSER_LEDGER_FORMAT=3` (the Browsers workflow's `ledger_format` input) activates each browser case's ledger before its server starts. Format 2 remains the default.
- Format 3 save seam (`scripts/ledger/ledger_writer.py`): rename and time limits that affect no items save on an activated ledger through one checked path (replay by intake key, runtime pins, a bounded evidence wait with the GIL released, background publication of the new revision); every other action still refuses before any side effect and its queued items stay pending; frozen format 2 files and jj history refuse reads after activation; `upgrade_ledger --to 3` refuses without `--disposable` until every action can save; `bench_format3.py` and `save_baseline.py` measure format 3 save cost and record a format 2 before/after baseline.
- Activated format 3 ledgers can save first-run details and opening balances, declare accounts, change currencies and set the weekly review schedule. First-run statement import remains unavailable.

### Fixed

- Scheduled fund price updates no longer hang the ledger lock. The price job's dashboard rebuild lost the lock it was handed and waited for it forever, and every dashboard request queued behind it. The job now verifies the ledger and commits the prices under the lock it holds; the running server refreshes the dashboard data when it sees the commit. A failed check or commit undoes the job's own change, so the ledger stays clean, and never overwrites a later edit to the price file.
- Repeating a currency change that is already saved (from two tabs, or a retry) no longer rewrites opening-balance postings or adds a commit; on a clean ledger it saves nothing. `make set-account-currency` behaves the same way.
- Explorer’s spending trend ends at the last recorded month before the dashboard’s current month, even when the previous calendar month has no records.

### Upgrade notes

1. Update with `make update ARGS="--yes"`.
2. If you paused your scheduled price job, re-enable it after updating, for example with `systemctl --user enable --now expense-fund-prices.timer`.
3. For a static dashboard without a running server, run `make build-dashboard` after a scheduled price update to refresh its data.

## [0.2.9] - 2026-11-30

### Changed

- Statements settle a match when the dates make it clear: the nearest same-amount entry within two days with everything else at least three days farther, or the only cheapest pairing of close rows and entries; a clear foreign-amount match converts to the billed amount without asking. Statement rows show their date and the candidate's date.
- Weekly review choices grow with their text instead of spilling out of a one-line button, and finding text reads "Your hand change" (not "User your hand change") and capitalises a reference that starts a sentence.

### Upgrade notes

1. Update with `make update ARGS="--yes"`.
2. A pending statement checklist is rebuilt under the new date rule when the server starts or you open it; choices you already saved are kept.

## [0.2.8] - 2026-11-30

### Added

- Add `scripts/ledger/format3_replay.py`, which replays every saved change in a disposable format 2 copy's history through the format 3 SQLite writer and compares each result with that commit byte for byte, printing counts only; `--legacy` also replays the earlier format 0 and format 1 snapshots, each migrated to format 2 in process with fixed identity values.

### Changed

- Rebuild a pending statement checklist against the current ledger when the ledger changes, keeping the choices that still fit and asking again only for the rest, instead of asking for the statement to be uploaded again (ae-br1).

### Upgrade notes

1. Update with `make update ARGS="--yes"`; it finds the service's ledger itself.
2. A pending statement whose checklist said "The ledger changed. Upload this statement again" is rebuilt from its saved rows when you open it. Choices that still fit are kept; the statement says how many rows to decide again.
3. Your ledger stays in format 2.

## [0.2.7] - 2026-11-30

### Added

- Add a resumable switch-back to format 2 before the first format 3 change, ignore SQLite files in jj and Git, and share verified evidence across leased exports.
- Install verified Rust release wheels on Linux x86_64 and macOS arm64 with `make install` or `make update`. Update rollback restores the previous wheel, and `make doctor` reports which backend is active.
- Extend the format 3 rehearsal to statement Apply and store historical review evidence as verified ledger-local files.
- The optional Rust wheel plans card and balance-style statement Apply, including first-run imports, and terminal statement preparation through the format 2 adapter.
- The optional Rust wheel plans recurring payments, rule changes and saved bills through the existing checked format 2 transactions.
- The optional Rust wheel plans Add, staged entry additions, Edit and receipt corrections through their existing format 2 writers.
- The optional Rust wheel plans Delete, Trash restore and permanent removal, Queue discard and restore, and the writes triggered by expiry sweeps through the checked format 2 commit path.
- The optional Rust wheel plans format 2 setup, settings, extensions, prices, formatting and hand-change audit writes through their existing staging and commit paths.
- Add explicit format 3 activation and recovery for disposable rehearsals, sealed SQLite backups, and server publication from committed SQLite changes. Format 2 remains the default.
- Add an isolated SQLite format 3 writer and compatibility exports for rehearsals. Format 2 remains active.
- The optional Rust wheel plans ledger name and time-limit saves through the existing checked format 2 commit path. Set `EXPENSES_CORE=0` to use the Python planner.
- The optional Rust wheel plans Review Resolve, Follow-up, Import, Separate and Merge through the checked format 2 transaction, preserving review version hashes and audit history.
- The optional Rust wheel plans review acknowledgements, Keep, review messages, weekly verdicts and completion, audit attribution and terminal draft outcomes through the existing checked format 2 transactions.
- Rehearse the Format 3 SQLite import with `make upgrade-ledger ARGS="--dry-run --to 3"` and compare the projected ledger, journal and hledger reports byte for byte.

### Changed

- Check hand-entered expenses and corrections on Save, show errors at the fields, and ask for approval before creating new accounts.
- Keep Add typing responsive by deferring suggestions and recovery writes and isolating the results list and navigation from keystrokes.
- Weekly review replies use the requested schema, retry once with validation feedback, and show Retry if the reply still fails. New findings ask one plain question and describe each choice briefly.
- Queue shows what weekly review suggestions change, lets you apply them directly or edit first, and adds one-tap answers, optional follow-up questions, Keep all as is and links to filed statement rows.
- Discover the configured service's ledger during updates, rebuild the frontend even without a ledger, and check that the build matches the release. When updating from an older release, export the service's `LEDGER_DIR` first.
- Refuse saves when their ledger inputs change during planning, recheck affected Queue items before saving shorter time limits, and roll back both audit rows when saving a paid bill crosses UTC New Year.

### Fixed

- Rebuild the dashboard frontend on every update; an update that could not find the ledger kept an old frontend whose Review page went blank.
- Normalize ledger paths before Make launches the dashboard, including paths with spaces.
- Show one failed-reply message in Queue and let the owner retry the reviewer turn.
- Announce Save validation errors only when a check fails in Edit entry or Finish it yourself.
- Stop statements from asking about every row: a unique same-amount entry on the same account within two days settles automatically, and rows with a candidate are asked as matches, never as new purchases.

### Upgrade notes

1. Update from 0.2.6 with the ledger selected, because the 0.2.6 updater does not yet read it from the service: `LEDGER_DIR=/path/to/ledger make update ARGS="--yes"`. Later updates find it themselves.
2. `make update` installs the Rust core for your platform when the release provides it; if that fails, the app keeps working in Python. `make doctor` shows which is in use.
3. A statement checklist that was waiting re-plans under the new matching rule when you open it; choices you already saved are kept.
4. Your ledger stays in format 2. SQLite format 3 is only for rehearsals until you choose to switch.

## [0.2.6] - 2026-11-29

### Added

- The optional Rust wheel checks journal postings, confirmed balances, statement membership and price coverage during saves, with Python fallback when the wheel cannot run.
- The optional Rust wheel returns JSON directly for account details, rule previews from an entry, and Review entry lookups over MCP. Set `EXPENSES_CORE=0` to use Python, or run `make bench-reads` to compare both paths.
- The development Rust wheel can load format 2 snapshots, validate postings with exact decimal arithmetic, and project account, entry and rule data. Run `make bench-core` to compare the Python and Rust readers on fictional ledgers.
- Rehearse a format 2 ledger in SQLite with `make rehearse-sqlite` and opt into indexed account, rule preview and Review entry reads with `EXPENSES_STORE_READS=sqlite`.

### Changed

- Save Add, Usual, Edit, Review Keep and Settings with fewer repeated checks and report intake, queue, evidence and response timings in the server log.
- Review related changes to an expense together and show one readable Queue card per expense, with separate actions for existing findings.

### Fixed

- Preserve applied card and bank statements when journal cleanup fails, and retain their uploads until cleanup succeeds.
- Keep a saved expense and its filed receipts when journal cleanup fails after the save, and keep its uploads until cleanup succeeds.

### Upgrade notes

1. None. `make update` installs it. Weekly-review findings about the same expense now appear together on one Queue card; decisions you already made are unchanged. The optional Rust wheel is not installed by `make update`.

## [0.2.5] - 2026-11-29

### Fixed

- Keep paragraphs in hand-entered, agent-proposed and receipt notes, with every journal line safely commented.
- Read weekly-review evidence files up to the 25 MiB upload limit.
- Let the weekly reviewer open evidence attached to an entry after its original save and check the old and new names for ledger renames.
- Allow ten weekly reviewer replies per issue and show what the owner can do when that limit is reached.
- Time out a hung dashboard data load, retry once automatically, and offer manual Retry if it still cannot load.
- Ask for explicit confirmation before shorter time limits immediately remove items or move saved work to Trash.
- Ask the owner to decide weak same-amount statement matches for both bank and card statements.
- Download fund prices without blocking other ledger writes.
- Keep all three Review tabs aligned and in place, remove the blank space above waiting entries, and align Add’s controls with room above the phone navigation.
- Keep the Review heading and tabs in place when marking entries as separate shortens the page.
- Keep Open entry above the phone save bar when payment details are expanded and you start typing the next expense.

### Upgrade notes

1. None. `make update` installs it. Statement matches whose descriptions are weakly similar now ask you instead of being applied automatically, and lowering a time limit that would remove items asks for confirmation first.

## [0.2.4] - 2026-11-29

### Added

- An optional Rust workspace (`core/`) with a Python wheel that reproduces the store's canonical JSON layout byte for byte on every fixture: the first step of the Rust core. The server does not use it yet.

### Fixed

- Weekly review text may hold paragraphs: reviewer replies, owner answers, Keep notes, batch verdicts and the run report keep their line breaks and show them, while other hidden characters (zero-width, direction overrides, escapes) are still refused. A reply in paragraphs used to fail three times with "could not produce a checked reply". The reason a reply is rejected is now logged without its text.
- Refresh the Review badge after saves and poll it less often elsewhere. Review, Queue drafts and statement list polls skip unchanged response bodies, and only Review loads the complete entry snapshots.

### Upgrade notes

1. None. `make update` installs it. For core development, install the pinned Rust toolchain and maturin as described in [docs/CORE.md](docs/CORE.md).

## [0.2.3] - 2026-11-28

### Fixed

- Reuse unchanged Rules and Review results without waiting for the ledger lock, and reuse ledger data for Queue receipts, rule matches, account details, setup, and the statement list.
- Use the full available width on Add at desktop sizes.
- Align weekly review actions inside Queue cards, explain Keep as is, and hide the generic decision prompt when there is no specific question.
- Collapse receipt feedback after saving a choice and show the expense and planned payment amounts together in Just added.
- Compare foreign-currency receipts with the expense amount and show a single actionable message when changing a conversion requires Edit entry.

### Upgrade notes

1. None. `make update` installs it.

## [0.2.2] - 2026-11-28

### Fixed

- Rules on Forecast and the usual-payment guesses on Add load in about a second on a large ledger instead of about a minute. Building the rules list compared every entry with every rule and recomputed each payment's accounts every time, while holding the ledger lock, so Add and Forecast waited behind it.

### Upgrade notes

1. None. `make update` installs it.

## [0.2.1] - 2026-11-28

### Fixed

- Restored isolated Claude Code ledger lookups for Add and weekly review, with an offline check of the tools Claude actually loads.
- Add with Codex works on ledgers whose extensions the agent fills (such as fuel): the answer schema no longer puts keywords beside `$ref`, which strict structured output refuses.
- Weekly review lists the required lookups for each verdict and explains missing calls when it retries a rejected batch.
- Weekly review keeps asking a carried-over question until the owner answers it, and its retry names the carried issue.
- Weekly review scales large receipt images (phone photos) so the reviewer can read them instead of reporting them as oversized.
- Weekly review reads Markdown and text evidence, recognizes reconciled bank statement exports, and splits long receipts into pages. It attaches up to 20 visuals and reports one issue per line when the evidence exceeds the batch budget.

### Upgrade notes

1. Rerun `make agent-check ADAPTER=claude` if Add uses Claude Code and `make agent-check ROLE=review` if weekly review uses Claude Code.
2. If that check reports `Home names: forbidden configuration or symlink` for a Claude Code home used with 0.2.0, delete the `plugins` folder that 0.2.0 left in `<state>/claude-home/config/` (`<state>` is `EXPENSES_STATE_DIR`), then rerun the check. Keep the rest of the home, including its sign-in.

## [0.2.0] - 2026-11-25

### Changed

- Pin the server, ledger tools and their tests to Python 3.15 through uv 0.13.10 or newer.
- Use the optional `oxipng` command for PNG receipt compression and drop the Python `pyoxipng` package.
- Check Python and uv upgrades weekly and report Python download support and optional receipt compressors in `make doctor`.

### Upgrade notes

1. Update uv to 0.13.10 or newer if `uv --version` is older (it needs to know Python 3.15).
2. Run `make install` (uv installs Python 3.15 if needed), then run `make doctor`.
3. To compress PNG receipts, install `oxipng` with `brew install oxipng` or
   `apt install oxipng`.

## [0.1.0] - 2026-11-25

The first release.

### Added

- **Ledger and checks.** JSON in a separate ledger repository is the source of
  truth; every save passes the JSON strict check (`make verify-data`), and hledger,
  when installed, checks the generated journal again in the background. Ledger format 2 is a typed store
  ([docs/STORE.md](docs/STORE.md)): every entry, posting and rule is written in
  full, in kebab-case, with related facts grouped; Python reads and writes every
  document through pydantic models, Node validates against the schema generated
  from them, and each entry balances exactly in every commodity. `ledger.json`
  holds settings and `data/accounts.json` account metadata. Format 0 and 1 ledgers
  upgrade with `make upgrade-ledger`, which compares outputs and rolls back on
  failure; the 1 → 2 step prints counts only, turns inexact unit costs into exact
  totals and stops, writing nothing, on anything the models can't hold.
- **Extensions.** Ledger-specific entry fields are named, typed extensions
  ([docs/EXTENSIONS.md](docs/EXTENSIONS.md)): the built-in `fuel`
  (`extensions/fuel.json`) and a ledger's own in its `extensions/`, listed in
  `ledger.json`. The Add agent fills an extension's agent fields when asked; entry
  details and Edit entry show every field generically; the journal prints each as
  a comment tag. `make extension-update NAME=…` brings every entry in step after a
  definition or listing changes. Format 1's policy term becomes a ledger extension.
- **Accounts and currencies.** Each account keeps its own currency; totals and
  charts stay separate per currency, and conversions are asked for only when an
  expense's currency differs from the paying account's. Accounts lists one line per
  account; each group heading (Banks, Credit cards, Prepaid, People, Loans, Cash)
  opens a group view with its total over time per currency, a table of the
  accounts' figures for the period (including the last statement-confirmed balance
  or filed card statement) and the combined activity, with transfers within the
  group behind a switch. The dashboard data carries the confirmed balances and card
  statement summaries this needs.
- **Dashboard.** Add, Queue, Review, Explorer, Atlas, Journal, Forecast and
  Accounts, with Rules, Trash and Settings, in Light and Dark, built from generated
  data (`DASHBOARD_DATA_DIR` chooses where it goes).
- **Add with an agent.** Typed words, receipts and statements become drafts in a
  per-ledger Queue. A restricted agent proposes entries; the server validates and
  writes them with an audit line and a reviewable commit. Adapters for Codex,
  Claude Code, Pi, OpenCode and a direct API, each pinned and checked offline.
  Drafts survive agent outages and can be finished by hand.
- **Recurring rules and bills.** Rules guessed while typing (two distinctive shared
  words, or one with the rule's amount; a single distinctive word is only a
  suggestion, and category, account-kind and widely shared words count only as a
  rule's whole name) or
  made from repeated payments; rules whose amount varies, with saved bills that
  stay unpaid until a payment is recorded.
- **Corrections, Delete and Trash.** Saved entries can be corrected, deleted within
  the ledger's time limits and restored from Trash with their evidence.
- **Statements.** A reader interface (version 1) with generic CSV and spreadsheet
  readers, an example card statement reader for a fictional layout, bank statement
  summaries and confirmed balances.
- **Review on the server.** Possible duplicates and other decisions are applied by
  the server with audit lines; periodic reviews follow
  `review-dashboard/server/WEEKLY-REVIEW.md`.
- **Optional modules.** Investments with price sources, an older-ledger lookup and
  the weekly review, each set in `ledger.json`; fuel is the built-in extension.
- **Tooling.** `VERSION` as the single application version (`make check-version`),
  `make doctor` for offline prerequisite checks (it warns when jj is missing or the
  selected ledger is a git repository without jj, since saves need jj), fictional fixture ledgers
  (`make personas`), offline test suites with fake agents, headless browser
  suites, and a personal-data scanner (`make scan`). `npm ci` runs only when the
  installed packages differ from `package-lock.json` by version (`make install`
  covers both dependency sets).
- **The JSON strict check.** `scripts/ledger/strict_check.py` checks on the store
  what hledger's strict check finds on the journal (balance exactly, no implicit
  conversion, balance assertions, declared accounts and commodities, date order,
  recurring rules and their forecasts) without starting a process. It is the gate
  in `make verify-data` and in the server's previews and saves. Agreement tests run both on
  every fixture, on generated large ledgers and on one mutation per check kind.
  Node's validator refuses the same documents as the Python models.
- **hledger as the background second check.** hledger is optional. Saves no longer
  wait for it: `make commit` sets `EXPENSES_HLEDGER_CHECK=background`, and the server
  checks each commit afterwards, coalesced (one running, one waiting, always the latest
  commit), from a snapshot of the committed store without the ledger lock, and at
  start-up. The result is kept in the ledger's ignored `drafts/ledger-check.json`. When
  hledger finds a problem, every screen shows a banner, Queue › Needs you shows a Ledger
  check item in plain words (with hledger's own text under Details and the entries
  changed since the last good check), and statement Apply and confirmed balances wait
  for the accounts involved. The item offers Ask the agent to fix it (a proposal in Edit
  entry that changes nothing until the person saves it), Edit the entry and Check again,
  or Copy details when the app and hledger disagree; it closes when a check passes.
  `make verify-data` and `make verify` run by hand still run hledger at once and report
  a failure in the same words; without hledger they skip it with a note, and so does
  `make upgrade-ledger` (it skips hledger's check and report comparison only). `make
  doctor` warns instead of failing when hledger is missing.
  Continue creates accounts outside the draft mutex and revalidates before dispatch,
  avoiding a deadlock with Trash polling. Apply reads refusal and pending state
  together, passing checks resolve concurrent fix answers safely, and first-run
  import follows late check results. Queue holds new check rows during interaction;
  Check again retains the explanation when a last-good commit is missing.
- **Save timings.** Each save writes one `save-timing` line to the server log with
  the duration of every step (pickup, prepare, lock wait, journal, store check,
  the JSON strict check, jj, data rebuild, total; hledger only when kept in the commit);
  nothing is written into the ledger.
  `make bench-save` times representative saves on a large fictional ledger from
  `scripts/fixtures/generate_large.py` in `/tmp`, with the fake agent, and exits
  non-zero when a target is missed by more than 50%; `BENCH_ENTRIES=100000` is a
  stress run without targets.
- **Updates and releases.** `make update` moves an installation to the newest
  release tag: doctor, a clean checkout, the changelog since the installed version,
  confirmation (or `--yes`), a detached checkout of the tag, the ledger upgrade,
  verification, the dashboard build and a restart of the service named in
  `local.json`; any failure after the checkout restores the previous
  checkout, the ledger checkpoint and the dashboard. `make upgrade-ledger` runs a
  chain of migrations, rehearsing it on a scratch copy first. An optional update
  notice in Settings (off unless `local.json` turns it on) reads the remote's tags at
  most daily. GitHub workflows run the scans and offline suites on every push, the
  headless browsers (in Light) and the update test on tags, by hand and weekly,
  propose agent CLI pins weekly and publish releases from tags; see
  [docs/RELEASING.md](docs/RELEASING.md).
- **Setup.** [SETUP.md](SETUP.md) walks a coding agent through setting up a ledger.
  `make new-ledger` creates one from `templates/ledger/` as its own repository with a
  verified first commit; `make add-account` and `make opening-balances` declare
  accounts and opening balances under the ledger lock; `make demo` runs a fictional
  ledger from `/tmp` with an offline fake agent; `make serve` starts the dashboard
  locally at `http://127.0.0.1:8701/expenses/` (`/expenses/`, where the build loads
  its files, is also the server's own default base path); `make private-checks` runs a
  ledger's own `checks/`. A ledger with no
  accounts opens the first-run screens in the dashboard: About you, then either
  Start from today (accounts and opening balances) or Bring in past statements
  (files read by built-in readers or the agent, each with its account and currency),
  then Add. Deployment examples
  for local use, systemd, launchd, a reverse proxy and a tailnet are in
  [docs/deploy/](docs/deploy/README.md).
- **General policy.** The general bookkeeping policy is
  [policy/BOOKKEEPING.md](policy/BOOKKEEPING.md); a ledger's `AGENTS.md` keeps only
  personal rules. The server gives the dashboard's agent both, read on every run.

### Also added and fixed before release

- Added a separate weekly reviewer profile (`reviewAgent` in `local.json`, defaulting to `agent`), its isolation check (`make agent-check ROLE=review`) and scoped read-only ledger tools.
- Weekly review validates evidence coverage and commits each batch of verdicts in one recoverable audit transaction; a second verdict for the same audit line is refused.
- Weekly review runs on demand or on a selected weekday (`modules.weeklyReviewDay`, Monday by default), waits for Add and other foreground work between batches, and resumes from committed progress.
- Weekly review records checked suggestions and open findings, and its Queue API supports verified owner saves, Keep as is and attribution of hand changes.
- Weekly review findings accept owner answers and attachments, queue reviewer replies, and expose prior decisions and period checks to the reviewer.
- Weekly review carries open findings forward and records numbered run reports that can be retried independently of the checked batches.
- The dashboard shows the weekly review schedule, run reports and owner decisions, with checked suggestions and follow-ups in Queue.
- Retired the external weekly review job. Agent pin upgrades check both tool profiles before changing the pin.
- Rules shows the saved details after an edit even when a background refresh is still running. The Usual payment panel keeps the chosen paying account during a refresh.
- Settings keeps a changed time limit's explanation after saving, so the controls no longer jump in a scrolled Settings dialog.
- The Review and Forecast section tabs wrap on narrow screens instead of running past the edge.
- A receipt with a time zone or UTC offset uses the payment date in the recorded time zone for the item.
- If a payment changes while its receipt question is waiting, the dashboard checks the receipt against the edited payment and asks again if the details still differ.
- New subscription rules use the billing period printed on the receipt when available. The saved card shows the period beside Edit rule.
- Add and Queue ask whether a recurring payment's changed price or day should apply to future payments.
- Queue removes a statement from Needs you as soon as it finds the statement was already filed.
- Pressing Enter in Notes keeps the new line visible when finishing an expense by hand or editing it.
- When a Jujutsu ledger has no local main bookmark, the upgrade tells you how to set one before retrying.
- Security updates: Vite 8.3.8 for development and builds, and the Pi agent 1.6.0, which updates its
  network library. `npm audit` reports no known vulnerabilities.

- `make browser-flows` measures layout stability and response times during the main
  dashboard tasks and keeps screenshots and measurements for each step.

- Retry after a failed usual-payment save works on the first tap: Add no longer re-checks an
  attached file while the save is pending, which could move Retry during the click, and on phones it
  re-measures the save bar when page styles change, so Retry can always be scrolled above it.
  Browser action tests fail after 30 seconds when an action sends no request, instead of hanging.
- The in-app agent's prompts are shorter: Add uses its own entry policy (`policy/ADD-AGENT.md`, kept in step
  with `policy/BOOKKEEPING.md` by a test), sends only the `## Rules for entries` section of a ledger's
  `AGENTS.md`, keeps statement identifiers out of account context, and shows earlier answers and save
  refusals only when they apply.
- Upgrades preserve older-app audit history and read its drafts, corrections,
  rule changes and review verdicts in the current audit format.
- Queue lists a saved payment whose receipt disagrees with it under Needs you, opens it on the
  receipt choices and counts it in the sidebar, so the question is no longer reachable only
  from Add during that visit or from the entry in Explorer. The sidebar count now also includes
  saved payments whose receipt reading failed, which Queue already listed.
- Accounts groups reward programmes under Points and shows whole-point balances.
  Add records earnings, expiry and redemptions. Money totals include each
  redemption's recorded value and exclude unpriced points.
- Older IANA time zone names from browsers are accepted and saved under their current names.
- Rules reject notes that repeat the rule’s next occurrence and show the reason beside Notes.
- Sidebar links remember browsing context and open live views at their overviews.
- Month pickers list the newest month first.

- The ledger check browser case waits for a Trash Restore to finish before opening
  Queue, so slower machines no longer miss the "now passes" notice.
- Browser test resets wait for a running agent to finish writing before clearing Queue
  folders, so a reset no longer fails with "Directory not empty".

- Queue shows live lookup counts, agent steps and provider reconnection for additions and statement readings.

- Early recurring payments clear the occurrence they pay, including when a rule is detected from payment history.

- Browser fixture resets clear Add recovery after the app unloads, preventing
  late autosave replies from leaving draft IDs that fail in later cases.

- Hand ledger commits carry their diff, actor and jj identity in the audit log;
  backfill and weekly review cover earlier changes. Settings and first-run writes
  are audited. Interrupted writers name an audit-only restore command, and failed
  saves preserve files outside their own writes. Browser fixture seeding records
  evidence writes and removals in the same transaction.

- Forecast omits its chart while the measured container has no room inside its
  axis margins, then redraws it when space returns. Hidden and tiny containers
  no longer produce a negative SVG width.

- Hand-form Notes now captures native input and handles it on input, as Add
  does, so typed words reach the visible field, browser recovery and autosave
  for additions and corrections. A Notes save was once missed on a slower Linux
  WebKit run while a reopened editor's claim reply arrived; the exact trigger
  was not reproduced on unchanged code.

- Settings adopts published names after activation and when closing returns focus
  to its opener. The button still holds its target through a pointer click; a
  focused opener no longer keeps the previous name indefinitely.

- Fix timing races in Queue, Settings, setup and usual-payment Retry: an applied
  statement leaves its held Queue row, a published name keeps Settings still under
  the pointer, Import unmounts before scrolling to Add, and autosave leaves a failed
  usual request's submitted draft alone. Background browser captures no longer
  restyle or restore the page while the next gesture runs.

- Add rechecks draft ownership before a late autosave resumes, keeping next-expense
  words off an earlier usual payment. Browser receipt checks follow the accepted
  draft ID; fixture cleanup waits for browser-observed completion and correction
  reopening waits for Back navigation.

- Statement Apply links only the payments it creates, preserves earlier link
  decisions and never creates recurring rules. Saved bills retain their own
  occurrence for early and late payments; ambiguous bills stay unpaid without
  blocking Apply. Matching reuses one batch index and retains all financial checks.
- Forecast keeps unpaid occurrences after unrelated later entries, publishes
  contribution direction and separates costed investment principal from foreign
  fees. Withdrawals add no cash need; salary splits retain their income headline.
  Unit contributions display, sort and detect by money cost. The holdings setting
  leaves contribution commitments visible in Rules and Forecast.
- Edit entry announces an unknown Save result in its reserved footer area, keeping
  its naturally wrapped notice and ordinary error clear of the fields above.

- Browser account-creation checks verify the Saved acknowledgement before allowing
  statement assignment to replace its status, preventing a timing-dependent false failure.

- Regular investment contributions can be detected, suggested, edited and linked
  from Add, hand finish, statements and usual payments, including varying amounts
  and saved bills. Rules and Forecast show money set aside and upcoming cash needs
  separately from spending. Correction fields also stay in place when a refused
  Save hides its uncertain-result notice.

- Maintainer tooling: `make browser-box` runs browser cases in disposable,
  networkless Incus containers on a maintainer's server, from an uncommitted
  checkout. It packages tracked and untracked files but refuses ledgers, ledger
  fragments, receipts, statements, credentials and local settings. It builds one
  image with pinned, checksum-verified tools, keeps at most two containers, and
  gives a failed test one unchanged rerun. Each case runs detached inside its
  container with its own time limit, so a dropped connection pauses the
  controller instead of losing the case: it reconnects, resumes and collects,
  including DNS failures after a successful remote response and lost exec or
  transfer operations. Unexplained status errors retry before becoming
  infrastructure failures.
  Infrastructure failures are recorded apart from test failures and don't use
  the rerun, a finished test's outcome is never replaced, and `--stop` cancels
  running cases within seconds, keeping partial results. Cleanup deletes only
  exact containers carrying the run's owner tag. `make test` runs the runner's
  quick tests; `make test-browser-box` adds the slower process tests. No
  application upgrade steps are needed.

- Timed-out ledger fixes can be checked and saved through Continue editing or
  Ledger check's Open the entry. Unsettled correction journals keep their item
  protected and log the reason while allowing the server to start.
- Add retains words typed while a pending render restores the textarea's old
  value, including after leaving an Edit entry cancellation in flight.

- Resolved fix notices discard without opening an edit claim when there is no
  local work to preserve; browser-kept edits still go to Trash.

- Expired edit claims can be cancelled without leaving discarded changes behind.
  Reordered claim responses relinquish their own lease. Startup recovers unfinished
  edit-save markers; timed-out fixes keep Retry after Restore. Retry asks before
  replacing kept edits. Queue Discard explains pending/unknown Saves and hands a
  queued item's claim to Trash atomically, preventing a worker race.
- Edit entry now offers Save and Cancel, with a discard question for changed
  forms. Cancel removes temporary edits without ledger history; ledger-fix
  proposals remain available. Restore retains discarded edits and fix proposals.
- Queue opens details only on explicit selection, and kept edits show a summary.
- Rules sort by next due, name, native amount or paying account, kept in the URL.
- Calendar-day averages use spending through the device's local today for the
  current month, full past months, and no average for future months.

- Fix summaries keep a single set of actions and Retry after timeouts. Each editor
  has its own claim generation, and Cancel waits for a known Save outcome. Restore
  keeps the latest agent proposal separately from the owner’s discarded edits.
  Proposal Discard saves the complete on-screen edit before Trash; Queue recovery
  is isolated by draft. Back-forward-cache returns recheck the editor.

- Provider timeout messages pause as transient outages; only the local task deadline
  counts towards three tries. Preparation and Pi stdin writes respect cancellation
  and deadlines. Interrupted readings reset their streak after restart. A later pass
  resolves failed fix proposals and refuses Retry. Failed receipt readings offer
  Dismiss, keep payments/evidence and no longer inflate Needs you totals. Receipt
  Retry gets a fresh queue time; its failure audit contains only that attempt’s runs.
  Add and receipt diagnostic histories retain the latest 50 runs.

- Add accepts 50 files per item (10 per request), uploading three at a time. Every
  PDF page reaches the agent as an image and text. Codex/OpenCode prompts travel
  over stdin. Three consecutive task timeouts become Failed with a duration and
  Retry, retaining words/files and letting the next item run; provider outages
  still pause the agent.

- Hand Retry sends a claimed queued draft again; worker recovery checks acceptance for each operation. Statement Apply keeps other sessions usable, survives a lost Cancel response (including a return after off-screen confirmation) and announces cancellation once. Missing result records end polling with an honest unknown-outcome notice; temporary read failures keep retrying. Statements filed elsewhere point to their stored reconciliation.

- Page completion clears the local error belonging to a committed Retry, including receipt choices, Queue details, retention and first-run forms. Receipt completion refreshes once and retains newer composer words. Browser action coverage rejects Saved beside its own stale alert.

- Successful statement Discard replays clear the old refusal and show their Trash destination, including shelf and recovery retries. A connected control chosen during Discard keeps focus.

- Direct actions share immediate pending feedback and an ordered browser save
  queue, with explicit retry/reload recovery. Forms retain newer typing across
  late replies, including Add restoration. Cost refusals explain positive costs
  and negative refund amounts in plain words. First-run account forms retain
  newer fields through creation. Worker acceptance releases the page FIFO (except statement Apply) while
  committed-result polling stays pending; terminal refusals retain their reasons.
  Feedback is owned by its form/item, coalescing keeps the newest resource choice,
  and all retry paths share removal/restore completion effects. Background word
  interpretation reads only atomic accounts/locale documents without a writer lock. Retained form setters stay stable
  while typing, so opening-balance initialization does not restart each render.
  Recovery clears submitted values after unmount, expires after 24 hours, retains
  rule versions and clears on Cancel/Back. Setup opening operations replay their
  committed result, hand retries reclaim/check their form, and data reads fence
  document departure with keepalive transports. Review keeps acknowledged fields
  visible before refreshed decisions arrive; statement feedback and setup status
  text retain space through longer failure reasons. Bill removal retries its own
  operation, and a reopened failed account-currency form keeps its submitted choice.
  Late already-paid guards retain the usual-payment action’s position. Slot Retry
  replays its job instead of newer form values. Recovered retries retain worker
  callbacks, failed polls stay pending, cancellation keeps the checklist quietly,
  and statement Apply prevents later writes overtaking it. First-run replanning
  publishes no transient found state; kept fields and versions clear as a group,
  and typing hints survive rollback-time read failures.

- Saves share an in-process Python verifier with terminal `make commit`, reuse
  validated entries and account balance histories, and refresh whole dashboard
  generations in the background. External changes invalidate the baseline;
  rollback and startup repair retain the verification boundary. Queue work wakes
  on an event.
- Dashboard rebuilds require their own durable save receipt, retain forced day
  and builder invalidations, and keep superseded generations for ten minutes.
  Canonical caches include model identity. Waiting imports, agent pauses and
  claims resume at their deadlines; refresh failures remain retryable.
- Updates now verify the ledger and build the dashboard. The development test suites run separately.

### Upgrade notes

There is no earlier release. For a ledger made during development before this
release:

1. Run `make install`. Format 2 needs `pydantic` from the server's locked
   environment, which the ledger commands now run in (`LEDGER_PYTHON`); after this
   they work offline.
2. Run `make doctor`. Fix every row marked `FAIL`; a `warn` on the Ledger row is
   expected for an older format, and on the hledger row when hledger isn't installed
   (it is optional).
3. Finish or discard drafts waiting in the Queue: their answers are in the format 1
   shape, which the format 2 answer check refuses.
4. Make sure the ledger's working copy is clean (`jj st` or `git status` in the
   ledger) and that nothing else is writing to it (stop the server).
5. Run `make upgrade-ledger ARGS="--dry-run"` and read the plan; the 1 → 2 step
   prints counts only. If it stops and lists accounts, supply metadata with
   `--accounts`, as [migrations/README.md](migrations/README.md) describes. If it
   stops with counts (for example "entries or rules repeating a label other than
   order-id in their notes"), fix those entries, commit with `make commit` and run
   it again; the ledger is unchanged until then.
6. Run `make upgrade-ledger` with the same arguments. Note the checkpoint commit it
   prints. A ledger that had `modules.fuel` now lists the `fuel` extension, and one
   with policy terms has `extensions/policy.json`.
7. Run `make verify`, then `make dashboard`.
8. Run `make doctor` again; the Ledger row should now be `ok`.
9. The general policy now ships with the application. If the ledger's `AGENTS.md`
   repeats general rules, keep only personal rules there (see
   `templates/ledger/AGENTS.md`) and commit with `make commit`. A full older policy
   still works; the agent then reads some rules twice.
10. If you ran the dashboard from an edited copy of
    `review-dashboard/server/expense-dashboard.service`, move your access settings
    into a drop-in as [docs/deploy/systemd.md](docs/deploy/systemd.md) describes,
    restore the tracked file, and run `make service` with `LEDGER_DIR` set.
11. If you ran the earlier external weekly review job (a cron entry, systemd timer or
    launchd plist), disable it. The server now runs the review. An enabled
    `weeklyReview` setting keeps its saved weekday, or Monday when none is saved, and
    earlier verdicts still count. See
    [weekly review help](review-dashboard/server/WEEKLY-REVIEW.md).
12. Put ledger-specific instructions for the Add agent under `## Rules for entries` in
    the ledger's `AGENTS.md`. `make doctor` reports a ledger that still relies on the
    whole-file fallback.
13. Sign in once with `make agent-login`, then run `make agent-check`. For a separate
    weekly reviewer profile, set `reviewAgent` in `local.json` and run
    `make agent-check ROLE=review` (and `make agent-login ROLE=review` if it uses its
    own CLI).
14. From now on, record hand changes with `make commit m="…" by=user` (or `by=agent`).
    Step 6 records where the audit of hand changes starts, so earlier changes are not
    flagged. To attribute one anyway, run
    `uv run --locked --project review-dashboard/server python scripts/ledger/audit.py record --commit COMMIT --actor user`.
15. Restart the server and reload the dashboard.

To add or change an extension later, edit it and run `make extension-update NAME=…`
([docs/EXTENSIONS.md](docs/EXTENSIONS.md)).

To go back, use the previous application checkout with the checkpoint commit from
step 6.
