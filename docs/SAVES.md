# Verified saves and fresh views

The server and the terminal writers save through one path: a plan is checked against
the SQLite store's current revision and committed in one transaction with its audit
line and receipt. A stopped save leaves either the old revision or the new one, so
startup has no files to repair; it completes Queue items from the receipts it finds.

The server reads and saves only SQLite ledgers (format 3). It refuses to start on an
older JSON ledger and says to convert it with AgentExpense 0.3.17 first
(see `migrations/README.md`).

Raw edits to the store's files or its audit log bypass these checks. Use
`make hand-edit` and `make commit` for changes by hand.

## The save path

Review, Queue, Statements, Trash, account details, retention settings and their
previews read committed SQLite data without opening the compatibility export. Each cache
miss captures the revision with its documents and audit in one read transaction.
Review also observes the doubt window. Queue drafts, statement sessions and
weekly reviewer progress are read live alongside the cached ledger data.

Every save goes through `scripts/ledger/ledger_writer.py` to the ledger's SQLite store.
`LedgerWriter(root).session()` takes `.lock` once per entry point, before `drafts.mutex`
and `statements.mutex`. `session.plan` plans eagerly from the store snapshot (a refusal
raises `WriteRefusal`), and the returned callable runs the family's `checks` and `session.pins` on the inspected plan, applies it with
`WritePlan.apply_format3(store, key, before_apply)` and runs the post-commit hook, which asks
the dashboard publication for the new revision (`DataRefresh.request(revision)`: saves coalesce
and a build publishes only while its revision is still wanted).

- **Dashboard inputs.** The preparer reads documents, prices and audit lines in one
  SQLite read transaction and gives its revision to the publication state machine.
  Compatibility exports remain available to readers that need the journal or evidence.
  The first such reader, including the background hledger check, builds the export on demand.
- **Replays.** The intake `key` is stored as the receipt's request hash. `session.prior(op, key)`
  returns the saved result or refuses another request with the same operation ID; it also
  matches receipts imported by the conversion to SQLite. Rust rechecks only native receipts. After any error
  the seam looks the receipt up again: a receipt means the save committed.
- **Busy evidence.** The evidence guard waits up to 10 seconds with the GIL released, so an
  export holding it can finish; a longer wait raises `StoreBusy` (a `LedgerBusy`), and the
  route answers with a retry message or the Add worker retries the same proposal.
- **Open actions.** `ledger_writer.ACTIONS` lists the actions the dashboard’s write gate opens.
  A correction's operation marker and a receipt reading's operation ID
  let startup finish their Queue results from durable receipts. Setup computes intermediate changes
  from the snapshot before committing the documents and one audit row. Other routes answer 409 before any change.
- **Several changes together.** `change_sets.py` plans a set of entry and rule changes as
  one save: one detail of up to 100 entries chosen in Explorer, or a weekly review suggestion
  that covers two to ten records. Each record goes through the planning of a single edit, rules
  before entries, so statement, currency, evidence and rule limits are the same. Only confirmed
  balances and the strict check wait until every change is in place: a payment stays between
  its neighbouring balance checks, and a balance check that moves must cover exactly the
  payments it covered before. `POST /api/changes/preview` returns each record before and after
  with a version of everything it shows. `POST /api/changes` plans again inside the save and
  refuses the whole set when that version differs. It writes one `change` line, and a
  `review-resolution` line when it closes a finding. Its operation ID replays like any other.
- **Fix in words.** `fix_in_words.py` turns the owner's words into the same kind of save.
  `POST /api/changes/words` puts a request in Queue, where the Add agent reads the ledger
  through its read-only lookups and returns only the fields that change, a question, or why it
  can't be done. Its answer is planned once before the owner sees it. The draft keeps those
  fields, never whole records, so each preview starts from the ledger as it is then and keeps
  newer edits of other fields. The owner saves the preview through `POST /api/changes`, whose
  message quotes the owner's words, and the draft then leaves Queue. Nothing the agent returns
  is saved without that approval.
- **Retention.** Delete uses committed addition times and statement coverage from SQLite.
  Runtime changes to Queue drafts and statement sessions use a durable intent in
  `drafts/format3-settle/`. Settlement checks the recorded item versions and the
  save receipt before applying each change. Startup settles pending intents before
  purging drafts or resetting worker state. Once the time limits commit, a failed
  cleanup can continue on retry or at the next sweep.
- **Rules and bills.** Standalone rule operations replay by their request digest.
  A no-op catch-up or backfill keeps its receipt in `drafts/rules/` without a new
  ledger revision. A queued bill uses its draft ID, stages its compressed evidence,
  and completes from the saved receipt on restart.
- **Statements.** Reading uses a pinned export, and rebuilding a checklist reads one
  committed revision; the checklist pin is the
  incarnation and the accounts, entries, rules and statements change numbers, so audit-only
  saves and price updates do not ask for the upload again. Apply replays by session ID and
  generation; the receipt is checked before the ledger-check and stale refusals. The card
  check uses the final combined rows for balances. The bank path validates its
  final documents. Both checks run just before the write. Busy evidence leaves the
  session queued and waiting. Startup completes an Apply from its receipt and files other
  attempts at the same period. Continue writes `intake_account_pending` before creating an
  account (operation ID from the draft and file), and startup records it from the receipt.
- **Review.** A Review decision is computed on the session's export and commits the changed
  documents (`decided`), validated again before the write. Keep, owner messages, reviewer
  replies, weekly batches (key: run and batch, with the verdict `seen` guard) and finishes
  (run) replay by their intake key; a crash before `state.json` is updated finds the receipt
  or the run marker. An owner-message attachment draft carries `reserved_op` while its message
  saves: its file, patch and discard routes refuse, and startup completes it from the receipt
  or releases it. Draft and statement `audit_pending` outcomes flush through the seam.
- **Outside the dashboard.** The price job saves through the seam (`setup` prices plan, keyed by
  its download) and adds no audit line; the server's tick publishes it. `make verify-data` runs the store's
  `validate()` and then the full JSON checks and hledger on a leased export, never the frozen
  root files; each export carries its journal, and
  `make private-checks` runs the ledger's checks on a leased export (shared, with evidence
  linked to the live files, so checks must not write). Hand changes go through `make hand-edit` and
  `make commit` (below). Backups and sync use snapshots
  (`make snapshot`, and the server's optional `local.json` `snapshots` folder), which the
  store writes with SQLite's backup API (docs/deploy/snapshots.md). The sync snapshot takes
  the ledger lock without waiting and tries again later when a save holds it: the backup's
  pins would otherwise make a planned save stale.
- **Frozen files.** `store.read_json`, `store.read_bytes` and `audit.records`
  refuse `ledger.json`, `data/` (except Trash files) and `extensions/` under the root, also
  through a symbolic link. A converted ledger may still hold its old JSON files and jj or git
  history there; nothing reads them. Exports under `.format3/exports/` read normally. In format 3 test mode
  the harness also makes those root files unreadable outside `checkpoint()` seeding.
- **File an older export on format 3.** If entries cite a CSV, XLS or XLSX
  by filename and the original is in the ledger root, select that file explicitly.
  For example, run `make hand-edit ARGS="--file-export history.xlsx"`.
  The first run lists matching pending groups and counts without staging changes.
  Repeat with `ARGS="--file-export history.xlsx --review-change 7"`, substituting
  the reported change number, to link the still-pending entries in that decision.
  To link every exact citation instead, choose `--all-citations`.
  The command stages one copy under `Bills/` dated to the latest matching entry
  and leaves the original in place.
  Check the staged changes, including which entries will share the full export.
  The reviewer can read the whole spreadsheet when any linked entry is in scope.
  Run `make commit m="File the historical export" by=user` to save or
  `make hand-edit ARGS=--discard` to cancel. No payment is confirmed or reconciled.
  Filing alone preserves a previous Keep pending decision. A later change to
  the entry still brings it back into Review. The reviewer has no direct access
  to loose files in the ledger root.
- **Hand changes** (`scripts/ledger/hand_commit.py`). `make hand-edit` writes the current
  revision's export to `drafts/hand/<id>/`, with evidence copied rather than linked to the live
  `Bills/`, and `base.json` (revision, store versions, file digests). A second `make hand-edit`
  names the open folder; `ARGS=--discard` drops it. The owner edits the JSON files there. Under
  the ledger lock, `make commit m="…" by=user|agent` diffs the folder against `base.json`: changed
  documents and text files, and evidence added, moved (the same bytes at a new path) or removed.
  The audit log, removed documents, changed reconciliation files, evidence changed in place and
  files the store does not keep are refused by name, and a folder with no change writes nothing.
  It then runs `make verify-data`'s checks on the folder and applies one plan through the store's
  `replay_plan` path, pinned to the base revision, with the key sha256(base revision + diff).
  The plan carries the `change` audit line (actor from `by=`, required for `data/`
  and `Bills/` changes). A file that changes in the folder during the checks
  refuses the commit; one that changes after the write keeps the folder (no longer open, its
  `base.json` renamed to `base.json.committed`) and is named: carry over what the ledger does not
  have in a new hand edit, then delete the kept folder. Files that editors leave (swap files, `~`
  backups, `.DS_Store`) are ignored. Otherwise the folder is renamed and removed; a commit
  stopped before that finds its receipt and only removes the folder. Publication follows the
  server's tick. Any save in between, even the price job's, refuses as stale, naming the files
  saved since, and keeps the folder.
  `make hand-edit ARGS=--rebase` copies those files into the folder and moves its base to the
  current revision, refusing with the files both sides changed (per file, not per entry).

`review-dashboard/server/tests/test_ledger_writer.py` holds the seam tests. `bench_format3.py`
times saves and publication on a disposable ledger (`--fixture asha` or `--fixture large`).

### Checks before a save

Planned writes pin the store versions and every other input (uploads, the accepted
session generation, the checklist) under the ledger lock before reading candidate
inputs, and check them again just before the write. A change during planning refuses
the save before anything is written.

Every changed entry passes its typed model, and the strict checks run on the proposed
documents: identities and references, exact balances, confirmed balances, evidence
paths and price coverage. `make verify` and `make verify-data` always run the full
checks on an export.

Statement Apply prepares the full change before filing evidence. It links only newly
created entries to rules and never creates rules; saved bills use their explicit
occurrence, exact amount, currency and payee, and an ambiguous payment leaves the rule
alone without failing Apply. Bill-paid events retain the statement file and doubts.

**Not this payment** and **Undo** use the payment-match FIFO and the existing
payment-match endpoint. The request identifies the rule and payment and supplies
the version shown with the offer or returned by the dismissal. The writer
checks the current pair and latest decision under the ledger lock. The audit
event and receipt commit together without changing a payment or rule document.
Identical retries replay the receipt. Linking the payment clears the dismissal
in the same save.

## Dashboard publication

After a commit `review-dashboard/server/data_refresh.py` marks the views stale in
`drafts/data-refresh.json` and copies the builder inputs of the current revision, in
one read transaction, into a private immutable snapshot in
`LEDGER_DIR/drafts/dashboard-inputs/`. No evidence files or authentication homes are
copied. The save answers while the build runs; the independent background hledger
check is requested after every server commit, including bank-statement Apply.

At most one dashboard build runs and one waits. A newer waiting snapshot replaces
the previous waiting one. Only the newest requested snapshot can publish. The Rust
core (`core/agentexpense-dashboard`) reads the snapshot once and builds every file in
the server's own process, with gzip level 6 and Brotli quality 6 copies.
Published `provenance.json` records the build day and the fingerprint of the
installed core and the schemas, so a start after an update rebuilds the data.
A forced rebuild stays outstanding until a generation satisfying it publishes.
Unexpected startup failures become refresh errors while the server remains
available. Async daily failures back off for ten minutes, and maintenance never
replaces an in-progress Retry.

The browser first reads `GET api/data-status`, then pins every file to the same
immutable `GET api/data/<generation>/<name>.json.gz`. Whole files and a complete
successful generation are published before readiness changes. The page keeps the
last complete views labelled stale while work runs, polls readiness every 250 ms
only while stale, and reloads automatically. It clears the stale label only after
all files load. Older health/status responses and superseded data loads cannot
replace newer state. Observing a new server epoch retires the previous epoch, so
its late ready reply cannot relabel old totals as current. Hidden pages pause
readiness polling. The normal live health
poll also discovers data changes from another tab or device.

Ordinary browser API requests have 12 seconds to tolerate a slow connection
while keeping failures actionable. The small connection check gives the server
five seconds and shows offline only after two consecutive failures, so a brief
delay or a waking server doesn't interrupt the owner. Uploads and large saves
get 120 seconds to transfer files or finish a checked write on a busy ledger.
Loading viewing data has 12 seconds per attempt, including readiness and the
complete snapshot. A timeout shows “Trying again…” and retries once. Another
timeout offers manual Retry. Existing views keep the last complete snapshot.

A fresh page waits for an active rebuild before choosing setup or entry routes.
An existing page keeps its complete prior views. The Settings gear stays
in place when a new ledger name arrives. Opening Settings keeps the previous
view mounted so returning to it preserves drafts and filters. Stale data cannot reopen
completed setup; the active setup flow retains its acknowledged name/currency
across Back while its generation is still building.

A committed Add remains in Just added while data catches up; Open entry becomes
available when that generation contains it. Queue results, statement outcomes and
corrections acknowledge the commit immediately. A failed build retains the old
complete generation and a visible failure; `POST api/data-refresh` retries without
making a financial commit. A killed process leaves the durable stale marker; the
next start rebuilds. A terminal commit or sync is detected by maintenance within
30 seconds. A local-day change rebuilds all date-sensitive data.

Old generation inputs are removed after building. Complete output generations
remain for at least ten minutes **after being superseded** for in-flight readers;
the newest generation is
always retained. Generated immutable outputs live under `DASHBOARD_DATA_DIR/.live-data/`; the usual
`app/data` and `public/data` locations remain compatibility outputs, replaced one
file at a time. Source provenance is published atomically and continues to guard
the output root. Cleanup/status I/O failures cannot strand a dead builder as
running; a failed thread start keeps the receipted financial commit and exposes a
retryable refresh error.

## Queue wakeup and measurement

The FIFO worker wakes on an event from producers; the same event wakes its agent
lane, which runs model work beside the line (server README, Worker). An agent
result is checked against the ledger as it is when it commits: a change during
the run that breaks it gets the existing correction run, then a question or a
failure with its reason. It clears the event before
inspecting work, so a notification arriving during inspection is retained. Its
idle deadline is the earliest of maintenance (30 seconds), agent-pause expiry,
claim expiry, or 0.5 seconds while a statement waits for another ledger change or
check. Completed ledger and pause checks signal the worker directly. This is not
a shorter queue poll. Later first-run statements on the same account wait for
earlier imports before replanning their history.
Expiry maintenance does not traverse addition history. Deletion eligibility and
limit previews refresh the read-only history cache under the ledger lock before
using it, so outside commits are current at the decision that needs them.

Save timing lines report the commit timestamp separately from the response.
The non-overlapping phases are intake, queue wait, work before snapshot,
snapshot, candidate writes, commit and response tail. Evidence and size-classed
compression are detail timings inside those phases. Queued saves end at the
durable result, before the browser's next result request.
Settings record `committed` when the native writer returns a fresh
receipt, after SQLite commits and before the server's publication hooks. If the server recovers an
already-durable receipt after a native error, the save still answers
successfully and the timing line omits `committed`.
The benchmark waits for the background build outside its response measurement and
reports build duration and commit-to-fresh-data time. Its Add pickup measurement
and the held-worker event test check the 200 ms target.


## Direct actions in the browser

The page owns a FIFO for direct writes (`review-dashboard/app/live/direct-writes.ts`), shared by
hand additions, corrections, retention, rules, bills, statement Apply, Review,
setup and settings. Reads and draft autosaves stay independent. A reserved status
slot acknowledges that the page received the save. Each rule has its own slot and
retry request. A later write waits until the earlier HTTP request is accepted. A synchronous
write holds that place through its commit; an accepted statement Apply also holds
it through completion. Other worker-accepted writes release it while
its own result stays pending. The
server's lock and verification remain the authority across pages and devices.
Identical in-flight requests share one result only when they are the newest choice
for that path and resource; EUR → USD → EUR retains all three choices. A second correction with an older
version is refused by the server rather than overwriting the first correction.

A queued worker response is not a saved result. Hand additions, usual payments,
bills and statement Apply keep their pending state until a result read reports
`added` with a result or `applied`. Receipt choices require their own completed
receipt correction, and nested receipt refusals remain structured refusals. Only
`queued`, `working` and `applying` keep waiting. One bounded progress request per page wakes after a terminal record write, then the page reads that attempt's result. Network errors and 5xx result reads stay pending and retry. A 404 on the result read releases the page FIFO with an interrupted, non-retryable notice: the result is unavailable and may already have saved; check the entry, statement history or Queue. It does not claim failure or Saved, and retains the form. Imports retain already known committed results without rereading purged records. Any known terminal state ends the wait with
its reason, including an unread or already-filed import, an
editing draft or an item in Trash. While progress is unavailable, results are polled every 250 ms and progress reconnects with backoff. After two minutes the status
becomes “Still in Queue” and fallback polling slows to once a second. This is
not a failure and does not authorize another write. A refusal keeps its reason
and recovery controls; an impossible replay does not offer Retry. A successful
financial commit with stale views remains saved while data publication catches up.
The same request carries lock waits, acquisitions and view publication or failure.
During an interruption, the dashboard checks readiness on its usual timer.

Statement busy state and late replies belong to their session: another statement stays usable while Apply waits. A confirmed Apply removes its own row from the held Queue snapshot immediately; a pending list refresh or newer detail focus cannot keep it in Needs you. Unrelated background rows still wait for interaction to end. A cancellation mark survives a lost Cancel response until the Apply job ends; cancellation is announced once. Confirmation remains known when another statement was shown, even if no announcement was made there. An already-filed refusal directs the person to the stored reconciliation in statement history.

Navigation does not cancel a queued write. Pending saves remain available in the
page's save shelf. A local pending or failed form slot carries feedback while
that form is shown, leaving its controls clear. Only that same job is omitted
from the shelf; unrelated work remains reachable. Feedback belongs to the mounted
form/item or Review request ID, so a reopened form never adopts an old Saved notice.
Long reasons are keyboard-scrollable, with a visible scroll cue on phones. Settings, rule edits and first-run fields have ledger-specific
session recovery; hand forms also keep their existing server claim/recovery path,
and Review keeps its existing browser outbox. Leaving a hand form during a
queued or retried hand save keeps its claim for that write. Kept correction forms
retain their original entry version. An outdated server draft opens the current
entry and retains the old edits in Queue. A browser recovery copy from an older
version remains available for copying, with saving refused. Discard kept edits
explicitly starts from the current saved entry. A rule edit refused because the rule
changed reads it again and lists what changed; Keep my edits puts the typing on the
current rule, and nothing is saved until Save rule. A late Add restore or save cannot
clear newer words. An autosave rechecks draft ownership when a held draft read returns: a usual-payment retry or newer composer prevents that old read from writing next-expense words onto the earlier payment. An ordinary Add save returns focus to the input only while
its initiating interaction is still current; a newer chosen focus stays put.
A late Settings or rule save cannot close a form that now holds
newer typing or a newer pointer/keyboard/focus interaction. Correction acknowledgement
retains the original form in place. Background bar/refresh-notice measurement
updates clearance without scrolling an older caret into view. Add retains its
measured page height while scrolled; returning to the top, explicitly clearing
the input, or an unchanged own save releases that reach.
Retained form setters keep the same identity across renders, so effects that
initialize untouched opening rows run only when their inputs change.

Reload warns while a write is in flight and retains its exact method, path, body
and operation identity in session storage. Recovery copies expire after 24 hours. The next page labels unfinished work
interrupted, preserves an existing refusal reason and its retry policy, and does
not silently start a new financial write. The person checks the entry or
Queue and can explicitly Retry the original request. Worker-backed retries first
read an operation-specific accepted or completed result. Hand accepts queued/working only with `finished_by` and no claim, or added with a result; account approval accepts queued only after its question is removed, or added with a result. Statement Apply accepts applying/applied. Usual payments and bills replay the exact POST so the server validates the original request body and returns its idempotent result. Other direct paths retain their original operation identities and server replay checks. Metadata retries read committed
settings under the ledger lock before deciding whether another write is needed.
Settings saves use explicitly edited fields instead of comparing against a
possibly older published dashboard. Every edited field enters the FIFO together,
so a later save cannot overtake a field waiting for an earlier response.
A successful shelf retry also acknowledges
the active hand form, composer or Review outbox. Newer usual-payment words start
a separate draft, so autosave cannot change the submitted payment’s audit text.
A retryable failure keeps the submitted draft reserved for Retry. A stale-rule
refusal releases it for editing and refreshes the suggestion before another save.
Ordinary saves, shelf retries and reload recovery share the same API completion
path for tombstones and notifications. A Queue discard keeps its last visible row
in a distinct pending-removal slot until the committed response, even when a poll
omits it. New composer words during that removal use another draft identity.
Restore clears its tombstone through that same completion path.
Server version, claim, consent and operation replay checks still apply. Closing the tab discards session recovery;
server-accepted work continues in Queue. No password or authentication is stored
by this direct-write recovery path.

First-run account forms retain their fields per statement session. A late
creation cannot close a form holding a newer name or kind, or overwrite another
mounted form's recovery. Its local Retry resumes creation and assignment; the
reserved feedback is scoped to the submitted account. Independent failed account
declarations and Review decisions remain retryable when a later action uses the
same endpoint. A fresh value supersedes an earlier edit of the same setting or a newly checked
attempt on that same draft; independent declarations and decisions stay separate.
An open account form stays mounted through statement re-reading. File headers
and account options wait while the person uses their controls; leaving the
controls or taking an explicit file action releases that snapshot. A newer
account draft must be saved or cancelled before finishing the import, and an
explicitly edited currency is never replaced by a later reading.
An account declaration still completes after leaving Import. Its follow-up file
assignment runs only in the same mounted import with the same file version and
account choice. A newer choice stays in place; after leaving, choose the created
account for the file when returning.

Rules cache the serialized list by the ledger's home date and store revision, and the typing index
by revision. Both read the small documents directly from SQLite. A contended or
rebuilding index supplies the prior hint, if available, with `fresh: false` and Add as
usual disabled. Words-only interpretation may use prior or empty typing context without
a freshness flag. These reads never save.

Form and agent answer refusals translate model failures into practical field
instructions. A non-positive cost explains that refunds use a negative posting
amount with a positive cost. Model validation, strict checks and consent are
unchanged.

Local form recovery is created by edits, never by loading server defaults. Cancel
and Back clear browser copies; a successful write clears only the submitted
storage bytes, including after unmount. Newer edits survive. Kept rule drafts
retain their base version and expose the same stale/discard recovery as entry
corrections. Hand worker failures reclaim the form and Retry runs the checks again.
An uncertain correction with newer edits asks the person to compare the saved entry.
First-run completion clears its setup keys. Its scroll reset runs after the old Import controls unmount, keeping those controls still until the completed Add view replaces them. Opening requests carry a durable
operation ID; explicit recovery reads the original committed result before
resubmitting. An accepted/imported set of statement sessions is also recognised.
Moving focus cannot strand a committed setup step; newer typing exposes Continue
without writing the opening balances twice.

Runtime data fetches use keepalive and a departure generation. Every asynchronous
continuation checks that generation before decoding, starting another fetch or
publishing. Persisted pagehide/pageshow resumes readiness checks, while a new
document still loads normally and real load failures retain their visible Retry.

Review keeps acknowledged form values mounted until the person closes or edits
them, even before the refreshed decision arrives. A further edit uses the returned
entry version; its submitted browser recovery is still cleared at commit. Merge
and import have their own request-scoped feedback. A recovery panel is shown for
a recovered outbox, rather than inserted above cards for each live request.
Statement feedback has a separate header row, and setup status/error text keeps
space so longer refusal text cannot wrap or move the action.

A failed bill removal retries that removal operation, rather than the rule
editor’s Save action. An account-currency form reopens with its own unfinished
submitted choice, so its local Retry cannot silently use an older server default.
Hand reclaim/recheck keeps the existing check-result space while disabling save;
a failed reclaim invalidates that result and directs the person back to Queue.
Review retains the Discard button’s place as a disabled Edits saved acknowledgement
until the person closes or edits the form.

An already-paid usual-payment guard appears after the action row, so a late
payment refresh cannot push the action down while newer Add words keep the card
open. The disabled action describes that guard; explicit consent still gates
another payment for the same period.

Slot Retry replays its displayed job ID and exact submitted body. Newer form
values are a separate Save. Kept fields, including an absent field and its base
version, clear together only when every captured value still matches. A form
mounted before recovery can adopt its own recovered owner when jobs publish.

Accepted statement Apply retains the page FIFO through its committed or terminal
result so later metadata/Hand writes cannot stale its checklist. Cancel queued
apply bypasses that FIFO. This page’s successful cancellation ends quietly with
“Apply cancelled. Your checklist is kept.” A review result carrying an error is
still a refusal. Other worker writes release the page FIFO at acceptance, including
recovered Retry. Failed result reads remain pending in Still in Queue and retry
after one second; only known terminal refusals authorize Hand reclaim/recheck.
First-run replanning publishes its final applying/terminal snapshot from a private
copy, never a transient found state. Hint reads return a blank hint during rollback
read/parse errors; locked save validation is unchanged.

A pending statement checklist is rebuilt from its stored rows at startup, when
it is opened, before a row decision and before Apply, whenever it was made under an
earlier matching rule or over a ledger that has changed since (including after an
Apply refused as stale). The rebuild plans from one committed revision without the
ledger lock or the statements mutex, so a save, the list and other requests never
wait for it; a choice or a ledger change made meanwhile starts it again. The list
never rebuilds: it marks an out-of-date checklist with `checklist_stale`, and the
page then reads that statement by itself if it is open. Until then its state in the
list and in Queue is the stored one. Saved row choices the current ledger still offers are kept and stay
reserved; a match whose entry is no longer a candidate, an account no longer
declared, or a choice for a row that now settles by itself is reset with a
`ledger changed` history line, and the statement says how many rows to decide
again. A rebuild finds a statement filed meanwhile (already filed) or one that now
predates the latest filed statement. While setup is open (no entries or filed
statements) a ledger change leaves the checklist to setup's own re-read at
import, and a checklist that only a fresh reading can plan is kept as it is; both
are retried only after the ledger changes again. Apply refuses once when its rebuild changed
the checklist, so the owner sees it first. An accepted Apply keeps its checklist;
only a checklist that cannot be rebuilt from its stored rows asks for a fresh upload.

Setup import consumes the same committed-session event for ordinary saves, local
Retry, shelf Retry and recovery. It merges the real applied sessions before
continuing. Newer files remain in Queue with a clear Continue, without another
import POST. Account replay also retains a newer statement-account choice.

A statement Discard replay completes the same local transition from its slot, shelf or recovery: clear its earlier refusal, remove the current statement card and show the Trash destination. The surrounding statement history region stays mounted.
Discard completion preserves focus on a connected control chosen outside the removed statement card. If the focused card control disappears, the Trash destination receives focus.


Page completion is observed through `live/write-completion.ts` for ordinary saves,
slot and shelf Retry, and recovered Retry. `useCommittedError` records the failed
job that produced a form's local error; only that job's committed result clears it.
A later failed job with the same words keeps its own error. Read and validation
errors remain separate. Coalesced declarations retain every participating owner.
Receipt choices use the shared committed callback to clear their local refusal and
refresh the real reading once, while newer composer words and focus remain intact.

## Edit entry intent and Queue recovery

Edit entry has a top Back action and footer Cancel and Save actions. Save in
Edit entry and Save and add in the hand form check the submitted fields before
starting the checked write. A failed check keeps the draft and focuses the
field that needs attention. If the entry creates accounts, tick each one under
“These accounts will be created” and press Save again. The server verifies the
exact approved account list during the write.
Back keeps typed edits in Queue and returns to the entry, Queue overview or Ledger
check that opened it. Cancel asks Discard changes / Keep editing when there are
changes; unchanged forms leave immediately. `POST /api/drafts/{id}/cancel-edit`
requires the form claim, waits behind pending form writes and removes an ordinary
temporary correction without a commit, audit event or Trash record. It clears the
browser recovery too. For a ledger-fix item it restores the latest agent proposal and
releases the claim, retaining the agent's work. Discard proposal and balance
refusal Discard remain explicit Trash actions. Hand finishing Add keeps Back to Queue.

Other departures retain the existing recovery. Queue never chooses a draft,
statement or Ledger check automatically: explicit links select details; otherwise
desktop shows Choose an item and phones show the list. Kept edits open a summary
with Continue editing and Discard. Reloading a direct Edit entry returns to Queue.
Restoring a discarded correction/fix retains its form, sources, reason and proposal
in Needs you. Before continuing, the server compares the entry version; a changed
entry opens the current entry with an explanation, retaining old edits for comparison.

Each mounted editor stores a new random ownership token before claiming. It supplies
the previous token only to transfer a held claim atomically. This preserves a lost
claim reply across reload while rejecting writes/releases from an obsolete editor
or a duplicated tab's old generation. Late callbacks clear only their own token
and recovery snapshot. Duplicate release is harmless. Queue Discard
flushes this browser's recovered form, sources and reason before releasing its
claim and moving the item to Trash, preserving the exact edits for Restore.
The open editor also marks its browser history entry before loading the form.
Reload returns to Queue even when navigation timing metadata is unavailable;
fresh explicit editor links and explicit statement/check links retain their intent.

Older fix records whose correction payload was already erased offer the current
entry for a fresh correction. Erased temporary details cannot be reconstructed.

While Cancel is in flight, its discarded form is locked and its confirmation
stays open. A late acknowledgement clears only the unchanged recovery snapshot
and cannot navigate a newer page or release a claim during cancellation.
Hand-form Notes also captures its native input before bubbling and handles it on
input, as Add does, so a pending controlled render cannot replace the words
before the handler updates the local form, recovery and existing 500 ms autosave. Empty Notes clears
the captured value too; ownership and obsolete-claim release checks are unchanged.

Add captures native textarea words before input bubbles, so a pending controlled
render cannot replace new typing with the previous form value. The input event
then retains those captured words through the normal composer/recovery path.


Cancel is disabled while Save is pending or its outcome is unknown, with a plain
explanation. The correction's unknown-result notice lives in the reserved footer status area,
with a hidden sizing copy and an always-mounted polite live region. Inserting and
clearing its text announces a new unknown outcome without leaving a gap above the
fields or moving them; its warning and ordinary error retain separate space.
The server records an accepted correction before FIFO execution. Cancel takes
the ledger lock then `drafts.mutex`, refuses a started/committed save,
and cannot remove a draft being applied. Completion marks the draft added before
releasing the ledger lock. A confirmed Cancel removes that draft's failed retry
shelf entries; a lost Cancel reply is confirmed by an idempotent replay.

A fix's `agent_proposal` retains the latest agent form, source selection, reason
and files separately from `hand_form`, which holds the owner's edits. Every new
agent proposal replaces that baseline. Trash/Restore preserve both versions;
Cancel restores the agent baseline, including after Back or Restore. Ordinary
edits compare against the saved entry, its original evidence and no uploads or
reason. The whole form, sources, reason and attachments determine whether Cancel
asks. Both proposal-discard controls flush the full current edit before release
and Trash through the same path. Browser recovery is keyed by draft, so two kept
edits of one entry cannot supply each other's values.

A fix restored after its queued/working run was stopped becomes failed with Retry
and Discard available. Fix summaries have one set of actions; failed proposals
retain Retry. A page restored from the back-forward cache reloads the Queue
overview instead of reusing a released claim. List serialization never rebuilds
all kept forms: newly opened corrections cache their display baseline once.

### Expired claims, Retry and interrupted edit saves

Cancel reclaims an expired or released claim when no live editor owns the draft.
It then removes the ordinary temporary edit or restores a fix's latest agent
baseline. A different live editor gets a plain refusal; an unclaimed fix is never
silently acknowledged while leaving owner edits behind. An obsolete successful
claim response releases only its own token and sends no form, allowing a later
reopen after reordered requests without disturbing a successor.

Startup resolves `correction_save` markers under the ledger lock, after acquiring
the real worker lease: complete the draft from the correction's receipt, or clear an
uncommitted mark.
Normal completion removes the mark too. Queue Trash/Restore runtime changes clear
legacy marks, and a timed-out fix restores as failed with its failure details and
Retry intact. A failed ledger fix can also be completed by hand: Continue editing
and Ledger check's Open the entry use the same checked correction Save, retaining
the entry ID. It stays failed until the commit completes, so leaving without Save
keeps Retry. Ordinary failed correction drafts do not gain this permission.

Fix Retry first flushes this draft's browser recovery before checking the whole
form, sources, reason and files against its agent baseline (or the saved entry
before any proposal). Kept changes require “Ask the agent again” / “Keep my
changes”. Confirmation includes a fingerprint of the reviewed fields; newer
server or browser edits require a fresh confirmation. Accepted replacement
restores the baseline before queuing, so the next proposal cannot mix new agent
fields with discarded owner sources or reason. Matching browser recovery is
cleared only after Retry is acknowledged. An unchanged baseline retries directly.

Queue Discard is disabled, with a reason, while this item's Save is active,
unknown or already acknowledged. The API also refuses an accepted Save before
queuing any Trash work. A claimed discard flushes its complete form and keeps the
claim while DELETE records `discard_requested` under the drafts mutex. The worker
skips that marker. Checked Trash releases ownership after commit. An unclaimed queued
fix without local recovery goes directly to Discard. A resolved notice without
local recovery or a retained claim also discards directly, without opening an
edit claim. Kept edits still flush before Trash. If the worker has already
started, Discard returns plain words and becomes available again when it finishes.
