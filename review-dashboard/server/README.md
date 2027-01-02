# Live expense server

For fictional local checks, select `LEDGER_DIR="$PWD/fixtures/ledgers/asha"` from the application root before changing directories. The server checks `ledger.json` at startup and on requests; a ledger of JSON files must first be converted with AgentExpense 0.3.17 (see [migrations](../../migrations/README.md)).

Build the existing dashboard with `make dashboard` at the application root.
From this directory run `EXPENSES_DEV=1 uv run app.py`; it binds to 127.0.0.1.
Application `local.json` may also name the service for `make update` to restart
(`{"service": {"systemd": "expense-dashboard.service"}}` or `{"service": {"launchd": "<label>"}}`)
and turn on the update notice (`{"updates": {"notice": true, "remote": "origin"}}`). With the
notice on, the worker lists the remote's tags with `git ls-remote` at most once a day, keeping
the time in `<state>/update-check.json`; see [releasing](../../docs/RELEASING.md).
On the server host, `make service` fills the tracked `expense-dashboard.service` with this
installation's path, the selected `LEDGER_DIR` and `uv`, installs it under the unit name in
`local.json` when changed, reloads systemd and restarts it. Without a name it uses
`expense-dashboard.service`, and refuses when that unit runs from another folder. It stops with an explanation on hosts without a user systemd session
or without a selected ledger. Keep access settings in a systemd drop-in, never in the tracked
unit; see [running the dashboard](../../docs/deploy/README.md) for systemd, launchd, reverse
proxy and tailnet examples. The unit sets `EXPENSES_STATE_DIR=%S/agentexpense`, using
systemd's user state root; override it in the drop-in if you need another directory.
`make serve` (application root) runs the server in a terminal with local writes allowed.
For Vite development, enable `EXPENSES_DEV=1 EXPENSES_PORT=8701` in the dashboard
process as well to proxy only `/api/` to the local server. See `../README.md`.

| Environment | Default |
| --- | --- |
| `EXPENSES_PORT` | `8701` |
| `EXPENSES_BASE_PATH` | `/expenses/`, where the dashboard build loads its files |
| `EXPENSES_ALLOWED_HOSTS` | empty, comma-separated extra hostnames |
| `EXPENSES_ALLOWED_LOGINS` | empty, comma-separated Tailscale logins |
| `EXPENSES_DEV` | off (`1`, `true`, `yes`, `on` enable local writes) |
| `LEDGER_DIR` | application `ledger/`; relative values use caller cwd |
| `EXPENSES_AGENT` | `codex`; overrides `agent.adapter` in application `local.json` |
| `EXPENSES_AGENT_BINARY` | an offline double for the non-Codex CLIs, for tests only |
| `EXPENSES_CODEX` | an offline double for Codex, for tests and the demo only |
| `EXPENSES_STATE_DIR` | `${XDG_STATE_HOME:-$HOME/.local/state}/agentexpense` (`~/.local/state/agentexpense` without `XDG_STATE_HOME`) |
| `EXPENSES_CODEX_HOME` | `<state>/codex-home` |
| `EXPENSES_AGENT_MODEL` | adapter default; `local.json` model when supplied |
| `EXPENSES_AGENT_EFFORT` | Codex `xhigh`, other adapters `high`; machine setting when supplied |
| `EXPENSES_AGENT_TIMEOUT` | `600` seconds (ten minutes per attempt so tasks have a fixed end) |
| `EXPENSES_OLD_LEDGER` | deprecated fallback; use `modules.history.oldLedger` in `ledger.json` |

`browser_policy.py` adds the security headers to every response, refusals included. The page
may run its own files and the inline scripts of the built `index.html`, by hash; a new inline
script needs a rebuild, and a script, style, font, picture or connection from another site is
refused. API answers and ledger files run nothing (`sandbox`). PDFs and pictures go without
`sandbox`, because Chromium doesn't show a sandboxed PDF.

127.0.0.1, localhost and testserver are always allowed hosts. Writes require an
allowed `Tailscale-User-Login`, except in dev mode. A supplied Origin must use an
allowed host. Only use identity headers behind the trusted local Tailscale proxy;
other local processes have the same trust as the user. No CORS permission is added.

When another Add is waiting for an answer, the Add agent can see a short
description of it. Each attempt includes up to five earlier submissions from
the 24 hours before this submission, newest first. Each hint includes the local
submission date and up to 160 characters of the proposed description or, if
absent, the submitted words. Other drafts’ attachments, questions, answers
and unsent edits stay out of this context. A hint can explain a missing
purchase or prompt a duplicate check. It cannot establish payment details.
The worker rebuilds hints for each attempt and does not save them on the new draft.

All endpoints below are relative to the browser base path. Both `/api/…` after a
proxy strips the prefix and direct `/expenses/api/…` work. Static directories use
index.html, without an SPA fallback. `/data/` always reads `public/data/`, without
an HTTP Content-Encoding header for the already compressed .gz data; the browser
loader handles its gzip payload. Traversal and evidence links outside the allowed
ledger locations are refused.

| Method and path | Body / effect |
| --- | --- |
| GET `api/health` | Health, worker status and `agent: {state, reason}` |
| GET `api/update` | `{enabled, current}`; when `local.json` sets `updates.notice`, also `latest` (a newer release or null), `checkedAt`, `failed` and `command`. Never contacts the remote Adds `manage` and, when true, `run`: the last check, update or restart for the installed version (`maintenance.py`), and `latest` also from that check. |
| POST `api/update` | `{action: check, install or restart, to}` starts it and answers 202 with the same status; 409 while another runs, for a release the last check didn't offer, or when `manage` is false. |
| GET `api/full-check` | `{running, result}`: the last full check since the server started, with `computer` (`make doctor` rows) and `ledger` (`make verify-data`). |
| POST `api/full-check` | Starts both checks and answers 202 with the same status; a running check is not started again (`full_check.py`). |
| POST `api/agent-sign-in` | `{action: status, start, code or cancel, adapter, code}` signs Codex or Claude Code in and answers `{run}`: its state with the link and code while they are needed (`sign_in.py`). Reading is a POST too, so only those who may save see them. |
| POST `api/drafts` | Optional JSON `{text, pieces, client_updated_at, client_time, client_zone}`; returns editing draft (201) |
| GET `api/drafts` | Active drafts; `?include_added=true` includes retained results |
| GET `api/drafts/{id}` | Full record, including runs, questions, result and error |
| PATCH `api/drafts/{id}` | Partial `{text, pieces, client_updated_at, client_time, client_zone}` while editing |
| POST `api/drafts/{id}/files` | Multipart `files` repeated; upload while editing (201) |
| GET `api/drafts/{id}/files/{file_id}` | Original upload for thumbnail/preview |
| DELETE `api/drafts/{id}/files/{file_id}` | Remove while editing |
| DELETE `api/drafts/{id}/uploads/{upload_id}` | Cancel one upload, including a late arrival |
| PATCH `api/drafts/{id}/unsent-answer` | `{question_index, answer, updated_at}`; keep an answer without sending |
| POST `api/drafts/{id}/restore` | Restore from Trash (edits/fixes in Needs you; words in Saved for later) |
| POST `api/drafts/{id}/save` | JSON `{client_time, client_zone}`; save time and FIFO queue |
| POST `api/drafts/{id}/answer` | `{answer: "…"}` from question state; queue again |
| POST `api/drafts/{id}/retry` | Failed draft or receipt reading; reset timeout/check-repair counts and requeue; resolved fixes refuse Retry |
| POST `api/drafts/{id}/stop` | `{attempt}`, the item’s `queued_at`; [stop the agent](#stopping-the-agent) on a working item or its receipt reading |
| POST `api/drafts/{id}/receipt-dismiss` | End a failed receipt reading; keep its saved payment/evidence and queue a record-only dismissal audit |
| DELETE `api/drafts/{id}` | Move an unfinished item to Trash (204) |

Add's create, edit and Save requests and statement uploads carry `client_time` (ISO local time with
an explicit ±HH:MM offset within ±14:00) and `client_zone` (a known IANA name).
Both must be supplied together; times more than 48 hours ahead are rejected, but
older save times remain valid for retries. Requests without these fields and old
stored drafts use the server's local zone, recorded in the same fields. Retries,
answers and statement handover retain the original save context. Receipt and
statement calendar dates remain as printed; undated entries and relative dates
use the draft's local save date. Displays use the viewer's zone and the ledger's
optional locale, otherwise the viewer's locale.

The server translates old IANA time zone names to their current names on arrival
and when looking up its own zone. After a tz release, regenerate the alias file
from the repository root with
`python3 scripts/generate_zone_aliases.py /usr/share/zoneinfo/tzdata.zi review-dashboard/server/zone_aliases.json`.

The commit's save line is `Saved: <YYYY-MM-DD HH:MM> <±HH:MM> <IANA zone>`.
Draft audit events optionally carry `client_time` and `client_zone`; version 1
lines written before these fields were introduced remain valid and unchanged.

`client_updated_at` and unsent-answer `updated_at` are client revision timestamps
used to choose between local recovery and a newer server copy. Keeping an unsent
answer never queues the agent; Send records the answer and clears that recovery
copy. The question index must identify the current unanswered question.

A removed item disappears from active lists and the worker queue immediately.
A late GET returns its Trash tombstone, so in-flight reads never turn Discard
into a 404. Late writes still refuse it. Restore returns ordinary words to Saved for later and corrections/fix proposals
to Needs you with their exact form and correction identity. It never queues an agent. Added entries leave the Queue.

An individual file upload may include an `upload_id` multipart field (32 hex
characters). Cancellation records that token before removing its file. A late
request with the same token cannot recreate the file. Retrying a cancelled upload
needs a new token; other uploads are unaffected.

Files are recognised from contents, saved with generated names, and limited to
50 per item and 25 MiB each, with at most 10 files per upload request.
Add sends at most three file requests at a time: waiting files do not start their
two-minute request timeout until a slot is free. Supported: JPEG, PNG, WebP, PDF. Original names stay
in metadata. Multi-file requests validate the whole batch before writing files.
Before an agent reads an Add, `agent_text.py` looks for text written to an AI agent in the
printed text of its PDFs and in the file names. A match puts the item in `question` with
`file_warning` (an id for exactly these files, and the quotes). `POST answer` with that id as
`file_warning` and the answer `Read it anyway` continues; a typed answer gets 409. The agent is
then told not to follow the text, and never sees this question. Photos have no text to check,
and receipt readings, statements and the weekly review don't run it.
State conflicts return 409, missing resources 404, upload limits 413, unsupported
contents 415. Typed text and answers are limited to 100,000 characters; pieces is
an optional JSON object. Blank answers are refused.

One worker lease prevents two server instances processing the same ledger.
The worker has two threads. Its FIFO line runs `Worker.call` operations, drafts
that already carry a proposal (hand forms, usual payments, bills, approved
accounts), saving receipt details, statement Apply and maintenance. Its agent
lane runs Add and ledger-check fix drafts, receipt readings and statement
readings in FIFO order, then one weekly batch, report or follow-up step when idle. An
agent result commits from the agent lane through the same checked transaction
under the ledger lock, so a human operation waits at most for a commit already in
progress, never for an agent's thinking. Drafts and statement Apply keep Queue
order with agent drafts: the lane starts an agent draft only after line work queued
before it has saved, and while an agent draft runs the line starts no draft or
statement work, so the agent judges the ledger as its result is saved. The lane
checks for queued work between weekly steps. Review state writes use a revision
check to preserve owner actions during a step. The state mutex never spans a
model run or acquisition of the ledger lock.
Queued and interrupted working drafts resume on restart. A ready proposal waits
while another writer holds the ledger lock, retrying and exposing `waiting` in the draft.
Every writer takes the shared `.lock`. A save is one SQLite transaction with its
receipt, so a stopped save left nothing or everything: startup finds the receipt and
completes the item before repeating work ([SAVES.md](../../docs/SAVES.md)). Saves answer after commit with `data_stale` and `data_pending` while a coalesced
background rebuild runs. A failed rebuild retains the previous generation and
`refresh_error`. The page polls `api/data-status` while stale and automatically
loads one immutable generation. `POST api/data-refresh` retries a failed build.
Only the candidate's own durable receipt authorizes its build; old result reads
cannot release a newer candidate. Forced day/builder invalidations survive
coalescing, and generation retention starts at supersession. Refresh startup or
cleanup failures do not stop intake or strand the builder. Completed checks wake
waiting statements; the idle deadline also covers pause and claim expiry.
[Verified saves](../../docs/SAVES.md) describes indexes, source invalidation,
crash repair, lock order and publication.

When another program holds the ledger lock at startup, the page is served at once. Until
recovery has finished, data comes from the last published files, `api/data-status` and
`api/save-progress` answer, and every other `api/` request, `api/health` included, answers
that the ledger is busy: 503 for reads, 409 for changes. A recovery that fails stops the
server, as before, so the service manager starts it again.

`not_expense` is a successful terminal result (`state=added`,
`result.outcome=not_expense`) with an explanation and a record-only audit commit. All
completed results leave the active list immediately; records last 24 hours and
uploads are deleted. Other states persist until discarded. Retry retains earlier
runs/questions and resets the proposal/error/check-repair allowance and consecutive timeout count.

### Live run progress

Each run appends to `events.jsonl` beside its draft or statement session. The
file expires with that folder. Events have a `type` and UTC `at`. Start records
carry the adapter and model. Prompt records mark dispatch. Lookup records carry
the tool, arguments as JSON text, and the result size in UTF-8 JSON bytes when
available. A run can also record progress text, provider reconnection, errors,
and its exit outcome. Prompt contents and lookup result bodies are omitted.

Each run can write 128 events, with two slots held for a terminal error and exit.
Progress snippets and model names are capped at 240 characters. Lookup arguments
are capped at 512 characters, including the ellipsis for a truncated preview.
`GET api/drafts/{id}/events` and `GET api/statements/{id}/events` return up to 128
lines per read. Start at `after=0` and reuse the returned byte cursor. Incomplete
lines wait for a later read. Queue uses its existing refreshes.

## Adapter isolation and readiness

The server selects Codex, Claude Code, Pi, OpenCode, OpenAI-compatible or Anthropic
API through `EXPENSES_AGENT` or application-root ignored `local.json`. Custom modules
have the same version-1 contract. See [ADAPTERS.md](../../docs/ADAPTERS.md) for tested
versions, flags, machine/API configuration, login, offline evidence and custom registration.
The server uses the agent programs the person installed: `agentPrograms` in `local.json`,
then PATH, then the usual install folders. See
[Installed programs](../../docs/ADAPTERS.md#installed-programs).

Adapters run in an empty disposable workspace and their own dedicated home under
`EXPENSES_STATE_DIR`; other agent authentication/configuration is never copied or
linked, and no existing state directory is migrated. The server validates every answer and owns every write. Only the enabled
read-only ledger lookups are offered; old history is optional. Every PDF page provides
a PNG at twice its point dimensions plus its extracted text, and images reach each adapter's image protocol.
The Add prompt reads [the Add policy](../../policy/ADD-AGENT.md) and the ledger's
`## Rules for entries` section on each run. It includes the draft's browser save
time and includes earlier answers and check refusals when present. Execution/schema errors retain the existing bounded retry.

Codex and OpenCode receive prompts on stdin, as Claude and Pi already do; image
filenames remain CLI arguments where needed. Preparation renders one PDF page at
a time, closing its bitmap/text/page handles before the next. Peak rendering memory
scales with the largest page (roughly 4 bytes per rendered pixel, plus encoder/PDF
buffers); all extracted text and image paths remain in memory. Disk holds every
compressed page PNG until the adapter finishes. Claude/Pi/API image encoding also
holds base64 images in memory. Long PDFs therefore need disk proportional to all
pages and can exceed a provider's context limit. The disposable work directory is
removed on success, preparation/adapter failure, timeout and ordinary cancellation;
an uncatchable process/host termination can leave it behind. Statement extraction
keeps its separate 100-page limit.

Each ordinary agent attempt has a ten-minute default budget. A fixed deadline and
the three-consecutive-timeout cutoff ensure a task never waits indefinitely.
Only the application’s own deadline is a timeout. Provider/gateway timeout messages
are transient outages and use the shared pause. A timeout is a per-task failure: the first two consecutive
timeouts retry immediately in the same FIFO position; the third stops that task
and lets the next item run. The reason names three tries and the configured timeout.
Retry and every non-timeout result reset the count; stopping the server remains an
interruption. Add and ledger-fix drafts become Failed under Needs you, retain words
and files, and offer Retry (a fix still needs the person's approval). Statement
readings show Failed with Retry reading and retain their file. Receipt readings
show Failed under Needs you and beside the saved entry, with Retry and Dismiss; their reason
says the payment is already saved and no receipt details changed. Only the failed
audit record is committed; if the ledger itself is invalid, that ordinary record
stays pending until a correction lets verification pass. Connection, authentication and usage-limit failures
retain the shared provider pause.

### Stopping the agent

The owner’s Stop works on every item the agent is working on: an addition, Fix in
words, a ledger-check fix, a statement and a background receipt. The item then shows
Stopped, with its words, files, answers and earlier runs, and the actions of a failed
one. The run’s outcome is `stopped`. It is no failure: nothing pauses, no timeout
counts and no `failed` audit line is written.

`agent_stop.py` decides who wins, under the mutex of the drafts or the statements. A
Stop that comes before the worker accepts the agent’s answer ends the run, and the
answer is dropped. After that the Stop answers 409, “Too late to stop. It is being
saved.”, and the save finishes. The request names the attempt by its `queued_at`, so a
late Stop never ends the run that Retry started. The route waits up to three seconds
for the agent’s processes to end, then returns the item. `stop_requested` is stored, so
a restart in between leaves the item Stopped instead of running it again.

Stopped is stored as `state: "failed"` with `stopped: true` (also in
`receipt_reading`), and for a statement as `state: "couldnt_read"` with
`failure_reason: "stopped"`. Read each flag together with its state.

The gate runs offline checks, then one fictional live probe for a new fingerprint
(adapter/interface/program/version, flags, model, effort, allow-lists and policy source).
The probe verifies a successful account lookup, unavailable/refused shell execution
and schema-valid JSON. Passing/policy-failed fingerprints persist in
`<state>/agent-check.json`; temporary diagnostics and sign-out are not cached.
Shutdown cancels process groups before joining the worker. Owner commands:

```sh
make agent-check ADAPTER=claude          # offline, no model
make agent-login ADAPTER=claude          # owner signs in under dedicated home
make agent-check LIVE=1 ADAPTER=claude   # owner only; fixture probe and retained gate result
```

The defaults remain Codex when ADAPTER is omitted. Pi login opens its isolated CLI;
the owner types `/login` then exits. Direct API login prints key-configuration
instructions. Never copy authentication. Review any widened allow-list before shipping.

Codex retains its established read-only sandbox, disabled shell features,
`--ignore-user-config`, `--ignore-rules`, disabled skills/plugins/hooks/apps and
narrow `debug prompt-input` allow-lists. `agents.max_threads=1` prevents spawning;
code-mode exec/base/subagent definitions remain under the sandbox. The offline
renderer omits exec-only ignore flags and checks dedicated-home names instead.
It verifies configured features and allows only known prompt sections, top-level
exec/wait/model listing/collaboration, nested sandboxed apply_patch/resource/clock functions and
the enabled ledger MCP names. Authentication contents are never inspected.

Claude's safe mode retains subscription login; bare mode is not used. Pi disables
all discovery and built-in MCP and loads only the application lookup extension.
OpenCode cannot remove its built-in tool definitions completely: it declares that
limit, requires explicit `agent.allowUnisolated:true`, and discloses it in Settings.
Its generated deny-all policy still allows only exact ledger execution exceptions.
The direct APIs run a bounded in-process read-only tool loop with no CLI tools.

`GET api/health` keeps readiness state/reason. `GET api/agent-status` additionally
returns adapter description/pin/isolation, model/effort, selected login command and
an isolation warning when applicable. Reads never run diagnostics or a model.
States remain checking, ready, signed out, paused and unavailable. The existing
Add/Queue/Settings notice offers the sign-in or explains the selected login/key action. Signed-out and
paused states block agent submission; edits/uploads and built-in statement parsing
remain usable. The signed-out watcher checks every 30 seconds. Unavailable checks
retry on the next draft. Both threads stop with the application.

Run the fast offline tests from the application root:

```sh
make test-server
make test
make verify
```

For a run that writes no bytecode or environment updates in the application,
use `PYTHONDONTWRITEBYTECODE=1 UV_NO_SYNC=1 make test-server` after dependencies are
installed. The test launcher groups fixture applications and ledgers under its
owned temporary root. `make test-server` activates the installed server venv through `uv`, so
terminal `make commit`/`make verify-data` invocations reuse its dependencies even with
`UV_OFFLINE=1` and an empty `/tmp` `UV_CACHE_DIR`. Browser fixture APIs activate
the same environment explicitly while using its Python directly; neither path
needs pre-filled caches or a venv resync.

The suite uses unittest, TestClient, temporary fixture ledgers in SQLite
and `tests/fake_agent.py`. It never runs a model or contacts an external network. Direct API protocols use
local loopback fake HTTP servers.
Complete discovery runs in two isolated worker processes by default. Whole test classes
stay together; modules with module fixtures stay together as well. Each worker
uses normal unittest fixture/error/subtest handling, and the runner checks the
executed test inventory against discovery before reporting success. No writable
repository or process environment is shared between workers. Set
`EXPENSES_TEST_WORKERS=1` for serial diagnosis or another positive value to tune
the worker count. Builds still wait until every worker has finished.
Each fixture checks source dashboard data, build files and ledger files at cleanup.
The writer guard rejects attempts to open the application ledger for writes. The
cleanup guard accepts a SQLite commit on the same database file and incarnation
when the revision advances. Replacement files, deletions, symlinks and changes to
dashboard data or build files fail the guard. See the tests in
[tests/test_isolation.py](tests/test_isolation.py).
Browser fixture APIs likewise receive disposable
application copies for data refresh and serving; production settings are unchanged.
Commit verification skips only the server suite to avoid recursive integration
tests; `make verify` runs the ledger suite plus data verification. Saves run the JSON strict check in-process under the lock, without code tests or hledger (see "The second check" below). `EXPENSES_FAKE_CONFIG` belongs to tests
only and has no effect on the production agent runner.

For per-test wall timings, run
`EXPENSES_TEST_TIMINGS='/tmp/server-{persona}.json' make personas` (or set an
explicit `/tmp` JSON path with `make test-server`). The runner still discovers
the complete unittest suite and preserves its normal failure/skip reporting;
`{persona}` is replaced with the selected ledger directory's name.
The server runner limits each test and fixture phase to 3,600 seconds of wall time.
Some integration cases run full ledger verification multiple times.
Set `EXPENSES_TEST_TIMEOUT` to a positive integer in seconds to override that limit.
A timeout reports the stalled test and its thread stacks, stops that worker's
process group, and runs the remaining tests in a fresh worker. A fixture timeout
counts the remaining tests in that batch under one error. Shutdown after a batch
has at most 30 seconds, subject to the configured limit.

The daily price job downloads without the lock, then merges and saves under it. The
running server refreshes dashboard data when it sees the new revision. Schedule the job externally when desired. From the application root,
manual writers can take the same lock with
`uv run --locked --project review-dashboard/server python scripts/ledger/ledger_lock.py -- COMMAND`.

## Structured audit and Statements

Live actions append version 1 records to `LEDGER_DIR/data/additions/YYYY.jsonl`.
`schema/additions.schema.json` and `scripts/ledger/audit.py` define and check every
line. An addition and its audit line share one commit. Failed and not-expense
outcomes get record-only saves; a discarded draft is recorded after its
Trash lifetime, before its record is purged. They use the same lock and save path.
Failed audit saves remain
pending in the draft, with `audit_error`, for the worker to retry. See
[weekly review help](WEEKLY-REVIEW.md) for the schedule, reports and owner actions.
`audit.py list --unreviewed` remains available for diagnostics.

Statement Apply links only entries it creates to their unique recurring
rule, including investment contributions, and advances it within the same locked,
verified transaction. The statement audit retains `rule_changes`; paid saved bills
also retain their ordinary bill-paid audit event, with the statement file and
doubts. Existing entries keep both their links and their absence of a link.
Apply never detects or creates rules. A unique bill needs an exact amount,
matching currency and payee; its recorded occurrence owns early and late payments.
Ambiguity leaves the rule unchanged and does not fail Apply. Recurring effects
reuse one ordered actual/signature/history index and locked audit snapshot,
updating linked buckets as rows advance rules. Typed validation and strict checks
remain within the same checked save.

Statements uses the same FIFO worker and ledger lock. A version-1 reader registry
loads built-ins from the application and trusted personal readers from the ledger.
The [example card PDF layout](../../scripts/statements/README.md) retains PDFium
extraction. Unknown formats use a dedicated cited-reading adapter task; code
checks each source value, printed total and required running balance before
matching. Recognised reader failures never fall through to an agent. Generic CSV, XLSX and XLS readers use
explicit account mappings, exact decimals, printed totals where available, running
balances and continuity; their errors never invoke an agent. No system PDF
executable is needed. A wrong-file result never imports rows. Already-filed
statements link to stored rows and cannot be applied again. See
[READERS.md](../../docs/READERS.md) for the precise interface, configuration,
source citations, signed bank summaries, overlap and start-date rules.

| Method/path | Purpose |
| --- | --- |
| GET `api/statements` | Sessions (`checklist_stale` when the ledger changed since the checklist was made), filed summaries, declared accounts and reader descriptions |
| GET `api/statements?view=queue-v1` | Active session IDs, status, filename, creation time, error, duplicate and Trash markers, and statement captions for Queue and Add |
| POST `api/statements` | Multipart `file` (configured PDF/CSV/XLSX/XLS or personal format, at most 25 MiB), `client_time`, `client_zone` |
| GET `api/statements/filed/{end}` | Stored summary and reconciliation rows |
| GET `api/statements/{id}` | Durable state, checks, checklist and result |
| POST `api/statements/{id}/unlock` | JSON `{password}`; memory only, never echoed |
| POST `api/statements/{id}/account` | Select a compatible account for `account_needed` or `currency_mismatch` |
| POST `api/statements/{id}/mapping` | `{enabled:boolean}` stages a verified reusable mapping until Apply |
| POST `api/statements/{id}/review` | Found statement → checklist |
| PATCH `api/statements/{id}/rows/{serial}` | `{action:"match",entry_id}`, `{action:"account",account}`, `{action:"pending"}` or `{action:"reset"}` |
| POST `api/statements/{id}/apply` | Queue checked apply, 202; all needs-you rows must be decided |
| POST `api/statements/{id}/stop` | `{attempt}`, the session’s `queued_at`; [stop the agent](#stopping-the-agent) reading this file |
| DELETE `api/statements/{id}` | Move the session to Trash and cancel reading, 204 |
| POST `api/statements/{id}/restore` | Restore a discarded session |
| POST `api/drafts/{id}/statements` | Hand recognised evidence over; soft discard draft |

The global poll requests `view=queue-v1` and uses only `sessions`. Older servers
ignore the parameter, and unknown views return the full list. Each view has
its own ETag. A checklist edit can leave the Queue ETag unchanged. Setup,
statement details and recovery continue to request the full list.

Passwords are used only to decrypt the PDF in memory. The readable copy stays in
`drafts/statements/{id}/read.pdf` until apply or the discarded session’s recovery expires. Passwords are absent
from session metadata, audit events, subprocess arguments, logs and responses.
A failed password response is generic, including malformed password values.
The encrypted original is kept only for this session. Applying files the readable
statement, membership and explicitly approved conversion changes, new entries, summary, reconciliation rows
and audit line in one save. A failure changes nothing.
Balance-style Apply adds a closing hledger assertion and explicit per-row membership;
ambiguous overlaps remain important Review items without booking a second movement.
Changed entries, accounts, rules or statements invalidate an old checklist.
Completed uploads are removed, and completed session records expire after 24 hours.

Add detects statement text before running the expense agent. A locked PDF can be
opened in Statements to establish its contents. An agent `not_expense` statement
result also offers handover. Statement attachments remain until handover/discard;
Handover moves the file to a statement session in Queue. Once checked Apply starts, wait for it to finish.

### Statements recovery and cancellation

The session list contains work in progress. Applied/already-filed results remain
addressable by session URL and appear through Past statements, rather than in the
work list. The list also returns `recoverable`, including expiry times. Discarded
statements retain their source file and decisions for the shared Trash time limit.
The `restore` route reopens the session. A handover can be recovered for 24 hours.

Upload may include a 32-hex `upload_id`. `DELETE statements/uploads/{token}`
records cancellation before or after arrival; the same token cannot create a late
session. Upload ownership stays in the app across route changes. A full browser
departure during transmission warns about the unfinished upload.

`POST statements/{id}/stop` ends the agent’s reading and keeps the file, for Retry.
`DELETE statements/{id}` also cancels reading without waiting for extraction;
late reader results cannot resurrect a discarded or restored generation.
`POST statements/{id}/cancel` cancels queued Apply until `apply_started` is true.
The worker rechecks that state under the ledger lock immediately before mutation.
Once the checked transaction starts it finishes or rolls back, preserving the
existing transaction guarantees. Stale fingerprints return `failure_reason:
stale_checklist`, keep the old choices, and refuse another Apply on that checklist
until opening the statement has rebuilt it.
Stored rows include entry links and conversion notes only where actual membership
and recorded notes establish them; no historical matching rule is inferred.

## Currency settings

The currency endpoints, opening-balance lock rules and generated amount contracts are documented in [Account currencies](../../docs/CURRENCIES.md). Both settings writes use the existing write-access checks and the one save path.

Optional fuel fields, investment price sources, history tools and the weekly review
schedule follow the selected manifest. See [module settings](../../docs/MODULES.md).


## Shell and Settings

`GET /api/agent-status` returns the gate’s current `state` and safe `reason`.
It is read-only: it never starts a check or a model run. The dashboard polls with
the existing draft refresh cadence (30 seconds idle, three seconds while working,
paused while hidden). In-flight read-only requests finish with keepalive transport;
caller cancellation is immediate and departed views cannot publish stale data.
This avoids WebKit teardown errors. Writes retain transport cancellation and all
requests retain their network deadlines. Only Add, Queue and Settings explain agent readiness.
Signed-out and paused states disable agent submission, answer and retry controls;
editing and uploads remain available. An unavailable check retries on the next
draft. While signed out, a separate server watcher checks for login every 30
seconds, including after a previously ready login expires. Both check threads
stop with the application. Isolation pauses are rechecked every 30 seconds as well; unchanged failed
checks are rerun so corrected configuration can recover. Unavailable checks retry
with the next draft.

`POST /api/settings/name` accepts `{"name":"River Ledger"}`. Names are trimmed,
nonblank, single-line and at most 200 characters. It shares the
ledger lock, checks, save path and dashboard refresh used by
currency writes. The Settings dialog saves changed fields through their respective
endpoints; each field makes its own verified commit. A failed later field leaves
the dialog open and reloads the committed state before retrying.

`GET /api/accounts/details?account=…` returns metadata, `currencyEditable`, a
fixed-currency reason, and an opening balance for the relabelling preview. Its
read-only calculation uses the same transaction, forecast and filed-statement
rules as the currency write endpoint. Fixed currency is plain text in the dialog;
account name and kind are informational. Opening-only currency edits use the
existing `POST /api/accounts/currency` endpoint.

Headless fixture browser tests and captures are documented in
[the browser harness](../tests/browser/README.md).


### Add and Queue currency workflows

Add owns expense/receipt composition and statement uploads. The legacy Statements
page redirects to Add; sessions, checklists, filed reconciliations and recovery now
live in Queue (`?session=…` / `?filed=…&account=…`). Statements remain independent
of agent readiness when the built-in reader can read them.

An agent question with an incomplete two-posting foreign expense or transfer yields
`currency_request` on the durable draft. `POST /api/drafts/{id}/currency` accepts
exactly one positive decimal `amount` or `rate` and an `estimate` boolean. The server
rounds half up using `schema/currency-minor-units.json`, adds the total cost to the
proposed original posting, retains both native amounts, records the answer, and
queues the ordinary validated transaction. It does not ask an agent to write.
An expense estimate is disclosed in the entry notes; replacing it with the statement
amount requires an explicit checklist decision (`action: conversion`).

The prompt specifies the incomplete proposal explicitly: only when the charged or
received amount is the sole missing detail, return a question with that posting's
amount `"0"` in its declared account currency and both costs null. This is an
unknown-amount marker, never a valid ready entry. Known charges and other questions
keep their ordinary answer workflow; the server checks the marker and currencies
before presenting the linked form.

A printed currency mismatch produces a blocked `currency_mismatch` session, never
an agent reinterpretation. `POST /api/statements/{id}/account` only accepts a declared
bank/card account in that printed currency, then rereads and validates the PDF.
`POST /api/accounts` takes kind, name and currency, and uses the settings writer's
ledger lock, checks, save path and refresh.
The inline form creates an account before assigning the session. These two actions
can be retried independently; an account that was created remains available if
assignment fails.

For an unused explicitly assigned account, the first statement proposes its printed
previous balance as a starting entry on the period start. The checklist and Apply
confirmation disclose it. Nothing financial is written until Apply, which files the
PDF, starting entry, rows, membership, summary and audit together. Existing activity
still requires its original opening/statement chain.

Draft storage exposes a condition notified after each durable write. Offline lifecycle
tests synchronize on states and audit completion through that condition; the timeout
is solely a deadlock guard. They still check the HTTP response and every commit,
evidence, refresh and purge assertion.

### Server Review

`GET /api/review` returns the authoritative items, plain waiting count and
important count. `GET /api/review?summary=true` returns only the counts.
`GET /api/review/details` adds the complete entry snapshots, export identities,
saved decisions, accounts and change history. All three responses, the drafts
list and the statements list send an ETag. Send it as `If-None-Match` on the
same URL to receive a bodyless 304 while that response is current. Pending entries, pairs
linked in the store, and unreviewed doubtful Add outcomes from the last seven days
are included; an entry represented by a pair/doubt is not counted again as pending.
Only duplicate pairs and recent doubts are important. The clock is injectable by
offline tests and defaults to UTC now; amounts never affect importance.

`POST /api/review/actions` accepts a 32-hex `request_id`, `action`, entry IDs and
`versions` keyed by entry ID. Resolve/followup also take a version-2 `decision`
(status, account, label, notes, updatedAt). Resolve replaces the first review
account's matching postings, confirms the entry, uses a nonblank label as its
description and appends notes as lines. Followup changes only the audit log and
leaves the entry waiting. Acknowledge settles a doubt without changing postings.
Separate removes a canonical pair. Check-again takes `undoes` (the audit line of that
decision) and no `versions`; it puts the link back with its first reason, so the pair waits
in Review again. History offers it (`check_again`) while both entries exist and the pair is
still separate; after a deletion, a merge or a newer decision it is refused in plain words.
A merge cannot be undone. Reversal records from before the first release remain readable.
Merge keeps statement membership first, then the earliest committed/audited
addition (ID breaks a same-commit tie), unions sources and notes in retained-first
order and retargets other unresolved links. Both-statement pairs are refused until
their membership is reconciled. The confirmation identifies both entries by
merchant, date, account and amount, and lists moved sources/notes.

Every action re-reads policy, holds the ledger lock,
validates expected hashes and saves its documents with a version-1
`review-action` audit event. Reusing an identical request ID returns its audit receipt;
reusing it with a different payload is refused. Original audit lines remain intact. Decision changes retain their original export identity so a resolved decision can still be imported into an unchanged ledger copy.

`POST /api/review/import-preview` accepts the existing reviewVersion-2 export and
returns valid/unknown/changed/already counts and a preview token. Import actions
include `payload` and `preview_token`; all valid decisions share one audited commit.
A changed preview requires another preview. Legacy derived IDs require a unique
match on date, description, amount, source, reference, account and currency when
present. Browser storage contains only unsent work and failed requests. Retry and discard are explicit; Export retains version 2.

### Shared pauses and finishing by hand

Agent failures have typed kinds; see [failure contract](../../docs/ADAPTERS.md#failure-contract).
Health, agent status and draft responses include `agent_pause`. A statement needing
a second reading waits as `agent_waiting` and resumes automatically. Built-in
readers and checked human proposals continue during agent outages.

A queued, failed or question draft can be claimed for 30 minutes. Claim renewal,
expiry, selection and transitions use the draft mutex. The page stores its token
in session storage; ordinary reads expose only the expiry. Activity renews the
claim. Release/expiry retain the form and FIFO position and revoke consent.

| Method/path | Body/effect |
| --- | --- |
| POST `api/drafts/{id}/claim` | Optional `claim_token`; acquire/renew, return token and prefilled form |
| POST `api/drafts/{id}/hand-form` | `claim_token`, `proposal`; persist even invalid work, return checks/new accounts/hash |
| POST `api/drafts/{id}/hand-add` | `claim_token`, `proposal_hash`, `approved_accounts`; queue checked human proposal |
| POST `api/drafts/{id}/release` | `claim_token`, optional `proposal`; retain form and release |
| POST `api/drafts/{id}/approve-accounts` | `proposal_hash`; approve exact retained agent proposal and queue without an agent call |

Uploads use the existing files endpoint and checks with multipart `claim_token`.
Upload and remove answer 409 while the form's correction is being saved.
Removal accepts that token as a query parameter. A hand proposal uses the form shape
(`Form` in `scripts/ledger/store_models.py`: the agent's answer plus every listed
extension's fields), with `account-metadata` for new balance-sheet accounts;
metadata must pass the store models. The server discovers new accounts from its
postings and every new account requires a separate tick. Agent proposals creating
a new root or a points account ask for consent. An account-check failure also asks a person.
Free-text answers clear retained consent. Consent hashes the complete proposal,
including metadata and attachment names; the audit reader recomputes it.

`Transaction.prepare(answer)` is the shared side-effect-free interface for 6c/6d:
it returns the converted `entry`, `declarations`, `new_accounts`, `accounts_requiring_consent` and
`proposal_hash`, after the models and the JSON strict check (`scripts/ledger/strict_check.py`) in scratch files.
`Transaction.apply(answer, session)` repeats preparation under the ledger lock,
checks exact consent, compresses evidence and saves the entry, audit line and receipt
together. Callers own FIFO selection. `Worker.call(operation)` schedules checked human services on the
same FIFO independently of agent readiness; Review actions use it. Offline hosts
without a worker invoke the identical service synchronously. Human
proposals follow the same worker and apply method. `finished_by` retains actor and
reason; the commit trailer identifies the human. No agent runs for a human save.

Receipt compression uses optional commands on the server's PATH. Install
`oxipng` for PNGs (`brew install oxipng` or `apt install oxipng`) and
`jpegtran` for JPEGs (`jpeg-turbo` on Homebrew or `libjpeg-turbo-progs` on
Debian). The server files receipts unchanged when their compressor is missing.

Weekly review takes idle FIFO turns while the agent lane is idle. A readiness
check, one reviewer attempt and publication each take separate turns. The worker services runnable Add,
statement, receipt, ledger-check fix and human save jobs between those turns.
Review has its own provider pause. Preparation and inference share a 180-second
deadline or the configured timeout when lower. A deadline splits independent
work into smaller batches. Related entry lines stay together and can retry up
to three consecutive times.
Publication takes the writer lock nonblocking and waits while it is held.

The reviewer reads source files up to 25 MiB, the same cap as receipt and
statement uploads, so an accepted file is eligible for reading. Each batch
keeps its independent budget of 20 prepared visuals and 16 MiB total to bound
the model request.

- `GET /api/review/weekly` accepts `offset` and `limit`. It returns the current
  schedule, gate and pause, the active run with committed progress, and paged
  finish records with history diagnostics and their committed numbered reports.
  Carried findings keep their Queue identity and first-raised date. Report
  decisions include the current resolution when one has been recorded.
- `POST /api/review/weekly` accepts `action` (`start`, `retry`, `retry-summary` or
  `close-partial`) and a 32-hex `request_id`. Retry and close also take a
  `run_id`. Start joins an active run or queues a manual run. After a reviewer
  profile change, Retry continues the outstanding work in a new run. The
  summary runs after the final batch in its own idle turn. The active run then
  shows `stage: "summary"` and can return `retry_action: "retry-summary"`
  after a failure. Retry resumes summary work from the committed verdicts.
- `POST /api/settings/time-zone` accepts `timeZone`, an IANA name or null for the
  server's zone, and stores the current name for an older one.
- `POST /api/settings/weekly-review` accepts `enabled`, `day` and a 32-hex
  `request_id`. The schedule uses server-local dates. Disabling it keeps the
  weekday, allows manual starts and leaves active work running.
- `GET /api/drafts?include_review=true` returns `drafts` and `review`. Use the
  committed `review.revision`, `review.items` and `review.needs_you` for the
  Queue list and badge. Findings with the same `target` share a card and
  retain their individual IDs. Each finding has a committed audit source at
  its `source_href` (`GET /api/review/sources/{id}`) and may have related
  sources covered by the same finding.
- `GET /api/review/issues/{issue_id}/suggestion/{suggestion_id}` returns the checked
  prefill, target version and saved baseline. For entries, the existing
  correction-form POST accepts both IDs and opens the prefilled draft. Pass
  `review_issue_id` and `review_suggestion_id` with the version when saving in the
  normal entry or rule editor. Pass `review_proposal_id` to the rule operation
  when keeping or removing a rule with a weekly removal proposal.
- `POST /api/changes/preview` accepts `issue` and `suggestion`, or `entries`, `field`
  (`category`, `date`, `description` or `note`), `value`, `linked` and `issue` (empty
  when no finding closes). It returns `changes` with each record before and after,
  `skipped` entries with a reason, and a `version`. `POST /api/changes` repeats that body
  with the `version` and a 32-hex `operation` and saves all of it once. `draft` and an
  empty `issue` preview or save what a Fix in words request proposes. See `docs/SAVES.md`.
- `POST /api/changes/words` puts a Fix in words request in Queue: `text` up to 2,000
  characters, `records` with up to 100 entry or rule IDs, a 32-hex `operation` and the
  client time. `draft` with `text` answers the agent; `draft` alone tries a failed one again
  (`fix_in_words.py`).
- `POST /api/review/issues/{issue_id}/keep/{operation_id}` accepts an optional
  `note` up to 2,000 characters. `POST /api/review/unattributed/{commit}` accepts
  `actor` as `user` or `agent` for an eligible full commit ID.
- `POST /api/review/issues/{issue_id}/{answer|explain}/{operation_id}` accepts
  `text` up to 2,000 characters. Answer also accepts an editable upload
  `draft_id`. Retry posts an empty object to `/api/review/issues/{issue_id}/retry/{reply_id}`.
  A waiting reply counts as in progress. A failed reply or a finding with ten
  reviewer replies in the server's local ISO week returns to Needs you. Ten
  rounds should be enough to clarify an expense.
- Add `review_issue_id`, `review_offset` and `review_limit` to the Queue read for
  issue history. `GET /api/entries/{entry_id}/review-history` accepts `offset`
  and `limit` and returns messages, resolutions and linked saves.

The FIFO worker also checks the dashboard's `meta.today` at startup and every
30 seconds. A stale or missing date triggers the existing data-refresh path only
when a nonblocking ledger lock is available. The worker
cannot run this maintenance during one of its transactions; external writers
share the same lock. Build/read failures are logged, leave the worker running,
and defer the next attempt for ten minutes. Production dates use the server's
local calendar; tests may set `DASHBOARD_TODAY=YYYY-MM-DD`.

### Recurring rule services

The [recurring API and CLI reference](../../docs/RULES.md) documents read routes,
`POST api/drafts/{id}/usual`, idempotent `POST api/rules/operations/{op-id}`, rule
lifecycles, detection, suppression, history backfill, catch-up. Payment removal uses Delete and Trash.
These services use the shared transaction/FIFO without an agent call. Additions
link/advance or create rules in their existing verified addition commit. UI for
these services is implemented separately; no due-payment list is added to Add.

Recurring dashboard UI and weekly review: see `docs/RULES.md` at the application
root. Editing drafts accept optional `declined_rules`, a unique list of 16-hex
rule IDs; this is ignored runtime state and never queues a payment. Completed
recurring receipts expose their rule and next due date. Receipt reads use the
audit lines of one committed SQLite revision. Payment removal is offered separately
by the inspector's retention endpoint, with all conditions rechecked on Delete.
The built rule snapshot is a fallback: live reads start independently, and a
late snapshot cannot replace a known live result. Rules keeps its edit state
across dashboard refreshes; Overview retains its existing data-version reset.
GET rules also returns
compact payments for the page's chosen-period disclosure. Suggestion dismissal
uses a removed-rule suppression record, recomputed from current evidence under
the normal checked operation; no caller-supplied postings are trusted.

Data refresh and `/data/` use the `DASHBOARD_DATA_DIR` captured at server startup (default `review-dashboard/`). Refresh builds in the server's process and reports provenance refusal as a refresh failure. It preserves the existing output. The private source stamp is never served. The daily check uses this same output root and provenance. The service installer writes the resolved Node binary directory into its PATH for the agent CLIs.


### Varying recurring rules and bills (6f B)

See [Recurring rules](../../docs/RULES.md#varying-recurring-rules-and-saved-bills-6f-b)
for store/API/CLI and audit contracts. `POST api/drafts/{id}/bill` uses the same
FIFO worker, lock and save path as rule operations, filing
uploads as evidence. It saves no actual entry. Paying a bill
uses the usual transaction, retaining its sources and appending `bill-paid` in
the addition commit. The stored postings are the median estimate; link,
correction and a switch to Varies share `recurring.recompute_estimate`, ready for
Delete and Restore as well.

Amount checks use the last six matching payments without discarding outliers.
An unusual amount requires explicit `amount_anyway: true`; its structured check
and accepted doubt remain auditable. Calendar dates and commodity are passed as
data for page-local formatting. Automatic detection, tolerance and existing
fixed payment matching remain unchanged.

### Correcting entries and reading filed receipts

`POST /api/entries/{id}/correction-form` opens a hand form with a saved entry hash.
`POST /api/entries/{id}/corrections/{32-hex operation}` accepts `version`, a checked
wire `proposal`, existing `sources`, optional `reason`, `approved_accounts` and an
optional upload `draft_id`. Corrections and Review merges share the replacement
service and transaction publication: hash checks, preserved IDs/hidden membership,
strict checks, evidence move planning, audit and one
save in the FIFO worker. A changed date moves exclusively cited evidence
from its old date folder, using a fresh filename on collision. Files are never
removed without retaining them at their new location. Statement payment fields
are locked; correcting again provides the way back.

`make correct ARGS='<entry-id>'` prints a prefilled correction JSON. Save the edited
JSON and run `make correct ARGS='<entry-id> --file /tmp/correction.json --op-id <32-hex-id>'`.
HTTP and CLI use the identical locked service. Select a ledger with `LEDGER_DIR` or
CLI `--root`. A repeated ID with the same payload replays the audit result.

Usual payments file their receipt and save without a model call, then queue a
separate adapter task using a strict receipt schema. Only contained, non-symlink
files under `Bills/` can be read. The shared agent pause delays readings while human
work continues. Unknown facts are null. Matching details pass through corrections;
disagreements retain structured dates/amounts/accounts for page formatting and ask
Use the receipt / Keep the entry (`POST /api/drafts/{id}/receipt-choice`, `choice` =
`use` or `keep`). Either choice retains receipt notes. Changed split totals or
conversions require the correction form; statement locks also apply. Unreadable
receipts change nothing. Pending readings/questions bypass the completed-draft
24-hour expiry. Restart retains extraction results and operation identity.
A queued reading reads only the files attached with the payment, by their contents, so
it follows a changed date. A paid bill's files, statements and files attached later are
left out; a payment without files of its own has no reading, and one whose files were
removed ends. The worker compares a waiting question again after every save: it shows
the entry as it is now, or saves the details without asking once they agree.

Add uses one editing draft for words and attachments. `POST /api/add/interpret`
recognises statement words; `POST /api/drafts/{id}/interpret` uses the reader
registry and returns file choices, account, period, currency and checks to come.
Interpretation never starts an agent or writes financial data. PDF passwords are
accepted in an unvalidated JSON body to avoid echoing secrets in validation errors;
they remain in memory and are never part of a draft or response.
Add keeps a private decrypted copy of a locked receipt while it is queued,
running, or waiting on a question. Failed items expire the copy one hour after
unlocking and ask for the password on Retry, and completion, discard or attachment
removal delete the copy.

`POST /api/drafts/{id}/continue` rechecks the interpretation and answers at once:
it queues the expense draft (queued at Continue time) and opens statement sessions
without waiting for the worker. Only a staged new statement account takes a FIFO
turn, because it commits; a page that sends `X-Save-Attempt` hears "Waiting for the
earlier action." after 100 ms of waiting. Each statement file gets its own existing statement session. Receipts and
expense words stay together in the expense draft. With only statement files attached,
words are an expense only when they have an amount besides account names, dates and
periods (`words_have_amount`); otherwise they describe the statement. The response supplies both sets
of IDs. A failed reading leaves its file available while other sessions continue;
`POST /api/statements/{id}/retry` retries a failed reading. Ambiguous PDFs require
Statement / Receipt; currency mismatches require a matching account or a staged
new account. Account creation uses the existing checked settings service only on
Continue. Internal completed intake containers are omitted from draft lists and
expire after 24 hours. Retries return the retained intake receipt.

Add remembers up to three result IDs in guarded, ledger-specific session storage.
It uses the live caption for active statements and fetches the other records
explicitly, including applied statements omitted by normal queues. Result rows
use the records' actual states. Just added opens the entry
inspector over Add; completed expenses appear in Explorer, rather than Queue.

### Statement-confirmed balances (6f A)

All additions (usual, hand-finished and agent proposals) and replacements (including
receipt choices) run the JSON strict check before writing, and the shared commit service runs the locked final gate
using its validated baseline (or a full check after external changes); hledger then checks the commit in the background. `scripts/ledger/confirmed_balances.py`
computes partial assertions directly from ordered store postings. A refused save
returns `kind: confirmed_balance`, account/label, assertion date and entry ID,
asserted/calculated/difference decimal amounts with their commodity, a structured
statement or confirmed-balance source, nearby possible duplicates and diagnostic
`detail`. The browser formats every financial date and amount. Correction-boundary
refusals also name `restriction` (`locked_posting`, `date_window`, `same_day_order`).
No override is offered. Words, proposals and attachments remain available.

Failed agent drafts retain the same reason in their version-1 draft audit event.
This refusal never triggers a repair run or a provider pause; Retry is refused.
`POST /api/drafts/{id}/resolve-refusal` accepts `action: edit` (retain words/files in
an editing draft) or `answer` (ask the owner for a changed account or date).
Hand-form preview returns the structured reason alongside its failed checks.
Correction forms expose `balance_locks` with posting indices and neighbouring
assertion boundaries; the server recomputes them under the ledger lock. Locked
postings keep amounts/accounts/currencies/costs, while description, category and
notes stay editable. Dates must preserve their position between the assertions,
including same-day order. Existing filed-card wording and membership locks remain.
A normalized card statement (`source-balance-style: "debt"`) adds no closing
assertion, because purchases dated before its close may be billed later; its
members keep the filed-card membership lock ([statement readers](../../docs/READERS.md)).
All built-in adapters share the confirmed-balance instruction in `agent.prompt_for`.

### Queue, Trash and retention

`/queue/` replaces `/drafts/` (which redirects, preserving its query). Both and
`/trash/` retain production directory indexes. Queue lists only unfinished work:
Needs you, In progress (worker then FIFO), Saved for later. Completed receipt
follow-ups stay with Just added and the entry inspector, outside Queue. The
inspector uses the same live poll, so another device can settle a pending receipt
question even without the original Add visit.

Optional `ledger.json.retention` holds `delete_days`, `trash_days` (1, 3, 7, 14,
30; default 7) and `saved_hours` (12, 24, 72, 168; default 24). These are shared
Settings. The defaults give the owner a week to act or recover something and
keep unfinished work available overnight. The choices let the owner trade a
shorter cleanup window for more recovery time. Omitted settings use defaults
without a migration. The settings preview lists immediate permanent removals,
saved-item expiry and reopened Delete windows. If a shorter limit would remove
items now, Settings asks the owner to confirm the count. The server checks the
confirmation token against the affected items under the ledger lock. The worker
sweeps every 30 seconds, outside active writes.

Deleted entry snapshots live in canonical `data/trash.json`; exclusive evidence
moves to `data/trash-files/<operation id>/`. Both are committed inside the ledger.
Shared evidence stays in Bills while another entry, bill or Trash record cites it.
Trash entries do not count as actual entries or totals. Restore retains identity,
postings, same-day position and original Bills paths. Permanent removal also
removes retained Bills files only when nothing remaining cites them. Queue items
stay in ignored `drafts/`; they survive restarts and restore as Saved for later.

Delete needs no statement membership/covering paying-account assertion, a known
addition time and an unexpired window. The first ledger commit's IDs stay
protected, including imports with retained audit lines. For other entries, audit
addition time wins; the store keeps the first revision of each entry as
the fallback. No request scans history. Restore is refused and audited when a statement now covers
the date without that entry. A removed entry cancels receipt work before it can
apply details. Delete/Restore recompute linked varying estimates through the shared
service and restore/consume the original saved bill.

| Method/path | Contract |
| --- | --- |
| GET `api/entries/{id}/retention` | Hash, eligibility/reason, deadlines, owned/shared files and linked rule |
| GET `api/trash` | Newest-first items and shared limits |
| GET `api/settings/retention` | Current limits with defaults |
| POST `api/settings/retention-preview` | Complete candidate limits. Returns a `confirmation_token` when items would expire immediately. |
| POST `api/retention/operations/{32-hex id}` | `delete` + entry_id/version; `restore` + item_id; `remove` + items; `queue-discard` / `queue-restore` + item_id; `settings` + limits and `confirmation_token` if required by the preview. Optional reason/client_time/client_zone. |

Operations use the FIFO, runtime policy, ledger lock and save path. Audit lines retain version 1 and kind
`retention`, action, request hash/operation, selected IDs, details and result.
Identical retries replay; changed payloads are refused. Runtime changes recover
from committed receipts after a restart. Historical payment reversal audit lines
remain valid; the old operation and eligibility/countdown API are removed.

The retention commands plan the store, evidence and Queue changes in Rust from facts
collected under the ledger lock, and recheck the relevant Queue records before saving.
Confirmed time-limit changes and periodic sweeps invoke those same commands.

Operator commands use these same services, never a model:

```sh
make retention ARGS='list'
make retention ARGS='entry <entry-id>'
make retention ARGS='preview /tmp/time-limits.json'
make retention ARGS='operations /tmp/retention-operation.json --op-id <32-hex-id>'
make retention ARGS='sweep'
```

Receipt prompts request ISO calendar dates. Invalid dates, amounts or printed
times become null with a retained “Receipt … not understood” note. Numeric
slash/dash dates need an evident day (>12); the server never guesses which number is
the month. Other receipt facts still apply.

### The second check (hledger, in the background)

Server lock order is **ledger lock → drafts.mutex → statements.mutex**, taking only
the locks an operation needs. Continue releases drafts before creating an account,
retains successful stages, then revalidates its inputs and active state before
dispatching statements. Audit enrichment of draft responses happens only on reads,
after releasing drafts. Checker guards read only their record under the condition;
the condition never waits for drafts or statements. Fix-worker answers merge under
the draft mutex and cannot undo a passing check's resolution.

hledger is optional; the JSON strict check is the gate every save waits for.
[`ledger_check.py`](ledger_check.py) checks each save with hledger afterwards, when
hledger is installed (`HLEDGER_BIN`, `HLEDGER` or `hledger` on `PATH`). Without it no
check runs, nothing is recorded, no banner shows and `GET api/ledger-check` answers
`available: false`.

- **Triggers:** every save the server makes (`format3_server.py` calls
  `ledger_check.committed`), start-up, Check again, and the worker's tick, which compares
  the current revision with the last checked one at most every 30 seconds (saves from a
  terminal or the price job).
- **Coalescing:** one check runs and at most one waits; the waiting one reads the newest
  revision when it starts, so many quick saves cost at most two runs and the last covers
  the latest save.
- **Snapshot:** `scripts/ledger/second_check.py snapshot` runs in its own process with
  the server's Python. It exports the committed revision with its journal into a
  temporary folder, runs `hledger check -s ordereddates`, and on a failure also runs the JSON strict check
  on that snapshot and lists the entries changed since the last good check. It never
  takes the ledger lock.
- **Record:** `LEDGER_DIR/drafts/ledger-check.json` (ignored, temporary): `commit`,
  `checked_at`, `outcome`, `good` (the last passing commit and time), `failure`
  (finding, hledger's text, `app_problem`, changed entries) and
  `fix` (the agent's fix draft). A pass clears the failure and the fix.

| Method/path | Contract |
| --- | --- |
| GET `api/ledger-check` | `available`, `checking`, `commit`, `checked_at`, `outcome` and `item` (null unless the last check failed): kind, title, summary, details, `app_problem`, target `entry`, changed `entries` (up to 50, `more`), `since`, `changes` and `block` (`accounts`, null for every account, and the `reason`), `fix` |
| POST `api/ledger-check/run` | Check again: checks the latest commit and answers with the status when done (one request waits; others answer at once with `checking: true`); 409 without hledger |
| POST `api/ledger-check/fix` | Ask the agent to fix it: 201 with a correction draft queued for the agent; 409 for an app problem or no named entry; asking again returns the same draft |

The fix draft is an ordinary Edit entry draft (`correction`) with `ledger_fix`. The
worker gives it to the agent (`agent.ledger_fix_prompt`: the finding, the saved
values in the answer model, declared accounts and the ledger's rules for entries).
It checks the answer with the answer model (one retry with the error) and puts
it in the draft's `hand_form`. Nothing is saved: the person opens it in Queue, checks it
and saves it through the usual correction (`Added-by: user (correction)`, Reason
"Ledger check: …"). A question or a failed run leaves the entry's own form for the
person. While the item is open, `Statements.queue_apply` and first-run import refuse
the accounts in `block` with its reason, and `Statements.work` asks again under the ledger
lock just before applying: a session refused there goes back to review (a first-run one to
failed) with the reason and commits nothing. While a check of a commit newer than the last
good one runs, a queued Apply waits for its result. These checks read the record only,
never drafts, so they keep the drafts → statements lock order. The page disables Review
apply with "Waits for the ledger check" beside it and a short reason in the slot below it.

A pass marks open fix proposals `resolved`: Edit entry says the check now passes and offers
Discard. `fix()` is serialised, so two quick requests make one draft. A check that can't
run (a timeout, an export error) is recorded as an app problem for that commit, so the item
explains it and the tick doesn't retry it every 30 seconds; Check again does. Stopping the
server kills a running snapshot process instead of waiting for it. When the last good
commit has left the history (a rollback), the item says so and the record forgets it.

### Save timings

Each save writes one line to the server log (stderr, so the service journal), never
into the ledger: `save-timing {"operation": …, "outcome": "ok"|"error", "total": …,
"steps": {…}}`, in seconds. [`save_timing.py`](save_timing.py) lists the steps (pickup,
agent, prepare, lock wait and commit). Background data builds log their timings
separately. Terminal commands can write steps to `EXPENSES_STEP_TIMINGS`. Save lines include the actual commit
boundary; the bench reports the separate background build and commit-to-fresh time. `EXPENSES_TIMING_LOG=0`
keeps the lines out of stderr; the offline tests set it.

Set `EXPENSES_ROUTE_TIMING=1` before starting the server to log a
`route-timing` JSON record for each API request. It includes method, API route
template, status and elapsed wall time in milliseconds. Unknown requests share
`<unmatched>`. The lock wait sums blocking file-lock acquisitions, including
format 3 export leases and timed-out waits. A synchronous FIFO call carries its
request's measurement to the worker. Background work continues to use the
existing save and data timing logs.

`cache_hit` is `true` when every measured server projection lookup hit, `false`
if any missed and `null` when no measured cache was consulted. HTTP 304 is
recorded independently. The logs omit raw URLs, query parameters and payloads.
Pass log files or pipe the service log through
`python3 scripts/bench/summarize_routes.py` for nearest-rank percentiles,
lock waits, cache hits and status counts grouped by method and route.

`make bench-save` (application root) generates a large fictional ledger with
`scripts/fixtures/generate_large.py` under the test run's `/tmp` root, builds it into
SQLite and runs Add
(fake agent), hand form, Edit, Delete, Restore, a rule bill, statement Apply, a Review
decision and a settings change through the in-process server. It prints per-operation
medians and 95th percentiles of the response, the time to the commit and every step,
and exits 1 when a target (commit median 1 s and 95th percentile 2 s, data rebuild
2 s, Add pickup 0.2 s) is missed by more than 50%. `BENCH_ENTRIES=100000` reports a
stress run without targets; `BENCH_REPS`, `BENCH_SEED`, `BENCH_REPORT`, `BENCH_JSON`
and `BENCH_KEEP=1` are described in [`bench_save.py`](bench_save.py). Run it with
nothing else busy on the machine. It never runs a model.

### Temporary files

Every test launcher owns one `agentexpense-run-*` root. Nested make targets,
Node tests, Python workers, fake agent/gate homes, browser profiles/downloads and
oracle caches inherit it through `AGENTEXPENSE_TEST_ROOT`, `EXPENSES_TEST_TMP`
and `TMPDIR`. Completion and SIGINT/SIGTERM/SIGHUP remove it, pass or fail.
Failures first copy only failing trace ZIPs into a printed
`/tmp/agentexpense-failures-<timestamp>/` folder. `KEEP_ARTIFACTS=1` retains the
whole run; test-helper folders removed during normal teardown are archived under
its `kept/` directory. Production temporary-directory defaults are unchanged.

### Persona test coverage

Plain `make test-server` runs full discovery for the selected `LEDGER_DIR`.
`SERVER_TESTS=persona make test-server` runs only tests marked with module-level
`PERSONA_SENSITIVE = True` or `@persona_sensitive` from `tests/persona_guard.py`.
`make personas` runs full server coverage once for the default fictional fixture
(first in the fixture list), then the marked subset for each remaining fixture.
All other persona checks still run for every fixture.

The selected-manifest confirmed-balance tests, the agent-gate class and two
agent-check methods that read the manifest indirectly are marked. The two explicit
all-fixture import/backfill tests are conservatively marked at method scope
because they read the selected fixture as part of their matrix. Other tests
build independent disposable ledgers. Discovery checks direct selection reads
(`LEDGER_DIR`, `PERSONA`, ledger-root helpers) for a mark; a runtime filesystem
audit catches unmarked selected-ledger reads hidden behind helpers. The common
Fixture's one fixed fictional policy input is selection-independent. Guard tests
verify detection and exact marked-test selection. Timing JSON records mode,
discovered/executed counts and elapsed seconds.

### First run

A ledger with no entries and no accounts opens the first-run screens
(`app/first-run.tsx`). Their endpoints live in `first_run.py`; each write is one
save under the ledger lock, and account names and opening balances
come from `scripts/ledger/setup_ledger.py` (the same code as `make add-account` and
`make opening-balances`). Every write refuses once the ledger holds an entry or a filed
statement.

- `GET /api/setup` returns `fresh` and the declared balance-sheet accounts.
- `POST /api/setup/about` saves `name`, the main `currency` and the browser's
  `timeZone` as the ledger's home zone, unless the ledger already has one.
- `POST /api/setup/opening` takes `start` (the browser's date) and `accounts`
  (`kind`, `label`, `currency`, `balance` as typed: owed for cards and loans), declares
  them and records each opening balance as a balance assertion on `start`, which
  becomes `startDate`. An account declared earlier with the same kind and currency is
  opened as it is. An optional 32-character hexadecimal `operation_id` identifies
  the settings transaction. Repeating that ID and body returns its original
  committed result before the freshness check; changing its body refuses.
- `GET /api/setup/operations/{id}` reads or recovers that opening transaction
  without resubmitting it; an unknown/uncommitted ID returns `{committed:false}`.
- `POST /api/setup/accounts` adds one bank or card account for a statement file.
- `POST /api/setup/statements/{id}/account` assigns a file to an account, also after it
  was read or could not be read; the file is read again. An agent reading of the same
  file is checked again from its saved, cited answer instead of asking the agent twice.
  A reading whose printed currency differs from the account waits as
  `currency_mismatch` with the checked answer kept.
- `POST /api/setup/import` queues the read files in period order. Rows nobody decided
  go in as pending entries for Review (their audit decisions say `by: first run`).
  Repeating an already-accepted first-run session set returns its current applying
  or applied sessions before checking freshness; it does not queue another apply.
  Before each apply the worker rebuilds a later statement's checklist against the
  ledger the earlier one changed, from the file or the saved answer, never the agent.


Direct-write responses keep their existing API shapes and commit semantics.
The browser now queues direct writes and polls worker-backed hand-add, usual,
bill and statement Apply responses until their authoritative committed result.
Answer/form validation errors use practical field instructions; a non-positive
cost explains how to represent a refund. See [verified saves](../../docs/SAVES.md).

`GET /api/settings` reads the ledger name, default `currency` and `commit_id`
from one committed SQLite snapshot. With `?account=<exact account>` it also
returns `account` and `account_currency` from that snapshot. An unknown account
or one without a currency returns 409. The browser uses this read to confirm a
metadata write after a lost response before deciding whether to submit again.

Words-only /api/add/interpret reads accounts and the manifest from one committed
SQLite revision. A typing hint can be blank after a read failure. The checked
save reads the ledger again under the writer lock.
Store cross-field proposal failures are translated at `ProposalError`, including
same-currency costs and a zero posting with a total cost.

The browser keeps accepted statement Apply ahead of later direct writes until
the result settles; its cancel endpoint bypasses page ordering. A cancelled
Apply returns the real review session without an error. The initiating page
shows a quiet checklist-kept acknowledgement, while review with an error remains
a refusal. First-run replanning reads into a private session copy and publishes
once, preserving applying throughout the rebuild. Typing interpretation catches
account/manifest read errors and returns an empty expense hint.

Unsupported ledger formats retain their normal rejection, including typing hints.
Only transient document-read/JSON-parse failures take the blank-hint path.

Preparation shares the task deadline with adapter execution. Cancellation and deadline
checks run between attachments and PDF pages (statement extraction keeps 100 pages).
Pi uses nonblocking writes for both the initial prompt and bounded abort, so a child
that stops reading stdin cannot trap shutdown or deadline handling.

An interrupted receipt or statement reading resets its timeout streak on restart;
statement sessions persist an explicit in-flight run to distinguish queued work.
Resolved ledger fixes show “The ledger check now passes”, refuse Retry and can be
discarded. Failed receipt Dismiss keeps the payment and filed evidence and records
only an audit outcome; saved payments do not count towards Needs you totals. Receipt
Retry takes a fresh FIFO timestamp. Add and receipt diagnostics retain the latest 50
runs; a failed receipt audit includes only its current retry attempt’s runs.

Resolved fix notices open without claiming the correction form. Discard acts directly;
Edit entry explicitly opens the claimed form, avoiding a late-claim/Discard race.

### Cancelling an unsaved correction

`POST /api/drafts/{id}/cancel-edit` accepts `claim_token`. Ordinary temporary edit
folders are removed under the draft mutex, without invoking a ledger transaction,
Trash or audit. Fix items retain their latest agent proposal and attachments, and
release their claim. The browser serializes Cancel after any pending autosave and
clears recovery only after acknowledgement. GET /api/drafts/{id}/edit-status
compares the stored correction version with the current committed entry. The
browser opens the current entry when a recovered or restored edit is stale.

New claims accept a browser-generated 64-hex token, stored on the device before
the request, so a reload can recover an unread claim reply. Existing claims still
require their exact token. Release is idempotent for already released, removed or
trashed items and never overwrites newer form data without an active claim.


Edit cancellation follows ledger lock → drafts mutex. Accepted correction saves
mark the draft before waiting for the FIFO and complete it before unlocking the
ledger, so Cancel refuses an unresolved/committed Save. Claims rotate per mounted
editor using the prior token for recovery; obsolete tokens cannot release or
write a successor's form. Fix drafts keep `agent_proposal` independently from
owner `hand_form`; Restore preserves both, and Cancel restores the current agent
baseline. Queue list serialization uses cached correction baselines.


Second-round edit intent: `GET api/drafts/{id}/retry-check` returns whether Retry
would replace kept edits and a fingerprint. POST retry accepts that fingerprint
as `replace_edits`; a changed proposal must be reviewed again. DELETE drafts may
carry the current `claim_token`, so the server records its discard marker before
releasing the claim. Both discard endpoints reject `correction_save` before FIFO
submission. Startup recovers accepted-save markers after obtaining the worker
lease; Cancel can reclaim an expired unowned edit rather than silently succeed.


### Hand changes and the audit

Every save of covered ledger data carries an audit line. Settings and first-run changes
append `change` records from their own before-images; other saves keep their
operation-specific lines. Hand changes use `make hand-edit` and
`make commit m="…" by=user|agent`; see [SAVES](../../docs/SAVES.md) for covered paths and
[weekly review](WEEKLY-REVIEW.md#hand-changes) for review.

### Reviewer isolation

The optional `reviewAgent` machine profile inherits Add when omitted. Review has
its own isolation cache (`agent-check-review.json` in the state directory) and
ledger-local pause (`drafts/weekly-review/agent-pause.json`). The reviewer
descriptor and pause are under `reviewer` in `GET /api/agent-status`.
`make agent-check ROLE=review` uses a fictional ledger and no model by default.
`make agent-login ROLE=review` selects the same profile. The
[adapter guide](../../docs/ADAPTERS.md#weekly-reviewer-profile) describes the
shared homes and configuration.
