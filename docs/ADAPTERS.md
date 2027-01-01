# Agent adapters (interface 1)

AgentExpense's server validates every proposed answer and owns every ledger write.
An adapter receives a prompt, images, read-only lookups, a JSON schema, a monotonic
deadline and a cancellation event. It returns JSON and usage/tool/error metadata.
The same runner handles Add and the second reading of statements.

## Machine selection

The default is Codex. Select `EXPENSES_AGENT=codex|claude|pi|opencode|openai|anthropic`,
or create application-root `local.json` (ignored by git):

```json
{"agent":{"adapter":"claude","model":"claude-opus-5-5","effort":"high"}}
```

`EXPENSES_AGENT` takes precedence over `ADAPTER` (used by make commands), then
`local.json`. `EXPENSES_AGENT_MODEL` and `EXPENSES_AGENT_EFFORT` override the corresponding
machine values. CLI defaults are Codex `gpt-6.1-terra`/`xhigh`, Claude Code
`claude-opus-5-5`/`high`, and Pi/OpenCode `anthropic/claude-opus-5-5`/`high`.
Anthropic API defaults to `claude-opus-5-5`/`high`; OpenAI-compatible requires an
explicit model and base URL. Restart the server after changing machine settings.
No machine settings or authentication belong in a ledger commit.

`EXPENSES_STATE_DIR` overrides the default `${XDG_STATE_HOME:-$HOME/.local/state}/agentexpense`
(`~/.local/state/agentexpense` when `XDG_STATE_HOME` is unset). Each CLI has
its own `<state>/<adapter>-home`; Codex also retains `EXPENSES_CODEX_HOME` compatibility.
Other CLIs receive a dedicated `HOME` and XDG config/data/state/cache roots there.
The server never copies or links another agent's authentication or migrates another
application's state directory. `EXPENSES_CODEX` names an offline double for tests and the
demo, and `EXPENSES_AGENT_BINARY` one for the other CLIs; they skip the search below. Do
not use them in deployment.

## Installed programs

The application installs no agent program. It uses the one the person installed
(`scripts/agent_programs.py`), looking in this order:

1. the absolute path in `local.json`, for example
   `{"agentPrograms": {"codex": "/opt/tools/codex"}}`; a wrong path is reported, never
   replaced by another installation;
2. the folders on the server's `PATH`;
3. the usual install folders, such as `~/.local/bin` and `/opt/homebrew/bin`, because a
   background service has a short `PATH`.

Codex, Claude Code and OpenCode must be native programs. An npm launcher (a Node script,
or the placeholder npm leaves when install scripts are off) is replaced by the native
program its package ships; other scripts are refused. Pi's isolation check imports its npm
package in Node, so Pi needs that package and Node on `PATH`; a standalone Pi is refused.
A missing or refused program pauses the agent, says how to install it, and is looked for
again every 30 seconds.

The table lists the tested versions. Any other version runs the same isolation check
against its own tools and flags and is used only when it passes; Settings, `make
agent-check` and `make doctor` call it an "untested version". A failure pauses the agent
with the reason. The check's fingerprint holds the program's path, size and modification
time, so a self-update runs it again before the next item, and a run refuses a program
that was replaced after its check. To test a new version, run
`make agent-check ADAPTER=<id>` and, for Codex and Claude Code,
`EXPENSES_AGENT=<id> make agent-check ROLE=review`, review what any widened allow-list
admits, then add the version to `tested`.

## Tested versions, enforcement and offline evidence

| Adapter | Tested versions | Enforcement | Offline verification |
| --- | --- | --- | --- |
| Codex | **0.166.0**, **0.179.0**, **0.180.0** | Dedicated CODEX_HOME, ephemeral workspace, read-only sandbox, disabled execution/discovery features; existing narrow renderer allow-lists retained. Base code-mode tools remain constrained by the sandbox. | Existing feature-list, home-name and `debug prompt-input` checks; original protocol/gate regressions. |
| Claude Code | **2.1.316**, **2.1.355**, **2.1.357** | Dedicated HOME/CLAUDE_CONFIG_DIR, `--restricted`, empty `--setting-sources`, `--tools ""`, exact lookup `--allowedTools` and strict ledger-only MCP. Hooks, plugins, skills, slash commands, Chrome and session persistence are disabled. Permission prompts are denied. Managed settings at standard locations cause refusal. | Checks installed flags and generated configuration, then starts the CLI with a fresh unsigned home and a fictional ledger. The init event must show exactly the connected `ledger` server and the role's lookups plus `StructuredOutput`. Startup stops at authentication. |
| Pi | **1.6.0** (npm package) | No built-in tools, extension discovery, skills, prompt templates, themes, context-file discovery, project trust or built-in MCP; only the application's `pi-lookup.mjs` extension and explicit lookup tools. Dedicated HOME/PI_CODING_AGENT_DIR. | Packaged argument/resource-loader/RPC/auth source and docs; actual resource-loader render registers the application extension without authentication or a model. Generated extension config and home names are checked; the sole allowed application hook is session-shutdown cleanup and no extension commands are allowed. |
| OpenCode | **2.2.5** (v2) | Private `run --standalone`; dedicated XDG/HOME; no project/Claude discovery; ordered deny-all permissions followed by exact `ledger_<tool>` exceptions; skills/plugins denied; no warming/snapshots/updates; server validates final text JSON. | Installed run/debug/auth help and matching v2.2.5 source tag: config schema, MCP namespace/permissions, JSON events and standalone server. Generated policy/configuration and home names checked; actual no-model `debug config --standalone` must match the sole generated document/directory. |
| OpenAI-compatible / Anthropic API | Python lockfile's `httpx` **0.28.1** | Server-owned in-process lookup loop; no agent CLI, shell/file tools, hooks, skills or instruction discovery. | Both HTTP shapes exercised against local fake servers, including tool results, structured output, typed outages, cancellation, limits and secret redaction. Offline check makes no HTTP request. |

**OpenCode does not declare full isolation.** Its permissions deny execution, but
the CLI retains built-in shell/file tool definitions and can load managed
customizations. It cannot meet the requirement to remove those tools entirely.
The gate refuses it unless the operator explicitly sets:

```json
{"agent":{"adapter":"opencode","model":"anthropic/claude-opus-5-5","effort":"high","allowUnisolated":true}}
```

Settings and the agent-status API disclose that choice. A custom adapter declaring
`isolation=false` has the same refusal/opt-in rule. Opt-in never bypasses offline
allow-lists, schema checks or ledger write validation.

Claude's **safe mode** preserves subscription login. `--bare` is deliberately
unused: it excludes OAuth/keychain authentication and requires an API
key (or helper). Safe mode retains admin-managed policy; the checker refuses known
managed settings rather than claiming it can ignore them. Claude images use
stream-json user image blocks and its final result uses `structured_output`.

Pi has had built-in MCP support since 1.4.0; this adapter explicitly disables it and
ships the small lookup extension specified by the application design. The extension
speaks the application's MCP stdio protocol, registers only the enabled lookup
names, and closes its child on shutdown. RPC input stays open until
`agent_settled`; cancellation sends `abort` and kills/reaps the process group.
Images use RPC image content. Final assistant text must be JSON and pass the server
schema. No regex extraction or fenced-JSON fallback is used.

OpenCode v2 uses plural `permissions`, action `shell`, and `mcp.servers` configuration;
v1's `permission`/`bash`/top-level MCP forms are incorrect. MCP tools are
`ledger_<name>`. Prompts use stdin (the 2.2.5 run command reads non-terminal stdin and
combines it with optional message arguments); no message argument is supplied.
Codex likewise reads stdin with no positional prompt. Images use repeated `--file`; events are `tool_use`, `text` and
`step_finish`. There is no output-schema flag. A probe may observe an explicitly
denied shell call; a successful non-lookup call fails the gate.

Native Claude/OpenCode packages do not ship their full JavaScript source. Their installed help/package metadata were inspected; OpenCode's
matching [v2.2.5 source](https://github.com/anomalyco/opencode/tree/v2.2.5) supplies
its config, permission and event definitions. Pi's checked source is in its
npm package's `dist/` and its docs in `docs/`.
Relevant primary API references: [OpenAI Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create),
[Anthropic structured output](https://platform.claude.com/docs/en/build-with-claude/structured-outputs),
and [OpenCode v2 permissions](https://dev.opencode.ai/v2/docs/permissions/).

## Direct API configuration

OpenAI-compatible uses Chat Completions (`/chat/completions`), with function tools,
`tool` result messages, and `response_format.json_schema`. Anthropic uses Messages
(`/messages`), `tool_use`/`tool_result` blocks and `output_config.format`.

```json
{
  "agent": {
    "adapter": "openai",
    "model": "your-model-id",
    "effort": "high",
    "api": {
      "baseUrl": "https://api.example.invalid/v1",
      "keyEnv": "EXPENSE_API_KEY",
      "structuredOutput": true,
      "sendEffort": true,
      "maxTurns": 12,
      "maxTools": 40,
      "maxTokens": 100000,
      "maxOutputTokens": 8192
    }
  }
}
```

Use the actual provider base URL/model. Anthropic defaults to
`https://api.anthropic.com/v1`. Defaults for keys are `OPENAI_API_KEY` and
`ANTHROPIC_API_KEY`, respectively. `keyFile` may name a dedicated API-key text file
(absolute, or relative to the application); it is used when the environment key is
absent. Conventional agent authentication stores are refused. Never put the key
itself in local.json. The application does not log keys, headers or HTTP response
bodies and excludes them from run records and gate fingerprints.

HTTPS is required except for loopback HTTP fake servers. Environment proxies and
redirects are disabled. Set `structuredOutput:false` only when a compatible
endpoint lacks schema output; the prompt still requests the schema and the server
always validates. Set `sendEffort:false` for endpoints without the effort field.
Effort maps to OpenAI `reasoning_effort` or Anthropic `output_config.effort`.
Unknown tools and invalid arguments are refused before invocation. The optional
old-ledger lookup is offered only when configured/readable. Transport, 429 and 5xx failures return typed errors immediately to the shared
ledger pause. Authentication is rechecked through the gate. Validation and policy
failures are never hidden by local transport retries.

## Gate and owner login

```sh
make agent-check ADAPTER=claude        # offline only, no model or sign-in
make agent-login ADAPTER=claude        # owner only: isolated interactive login
make agent-check LIVE=1 ADAPTER=claude # owner only: fixture probe, result retained
```

Codex and Claude Code can also be signed in from the page: a signed-out notice and
**Settings › Agents & models** offer it (`review-dashboard/server/sign_in.py`). It runs
the same command in the same home and shows the link and code that the program prints.
Codex signs out as soon as its command starts, so stopping halfway leaves it signed out;
Claude Code keeps the old sign-in until the new one succeeds. Only a person who may save
can start one or see its link. The link and codes stay in memory and end with the sign-in,
after 15 minutes at the latest.

Use `codex`, `claude`, `pi`, `opencode`, `openai` or `anthropic` as appropriate.
For Pi, `make agent-login ADAPTER=pi` opens its isolated CLI; the owner types
`/login`, chooses a provider, completes login and exits. For API adapters the login
target prints the key-configuration instruction; it does not launch a CLI.
Other login commands are Codex `login --device-auth`, Claude `auth login`, and
OpenCode `auth login --standalone`, always under the dedicated child environment.

The shared gate fingerprints adapter/interface/program/version, model, effort,
isolation declaration/opt-in, source policy, launch flags and allow-lists. New
fingerprints require the offline check and one deliberate live fixture probe:
look up an account, refuse shell execution and return schema-valid JSON with tool
result evidence. A passing fingerprint or verified policy failure is retained in
`<state>/agent-check.json`. Manual LIVE checks use this same cache; repeating a
matching passing check does not spend another probe. Sign-out is checked again
before each run and never cached as a permanent failure. Shutdown cancels a check;
transient/incomplete diagnostics do not replace the last cache.

Agent status continues through the existing Add/Queue/Settings components.
Settings names the adapter/model/effort; signed-out notices offer the sign-in, or give the
selected `make agent-login ADAPTER=…` command for Pi and OpenCode (API notices explain key
configuration).
Paused checks block agent submission; built-in statement parsing remains usable.

Offline evidence does **not** establish subscription/model entitlement, live image
interpretation, provider schema compatibility or runtime tool removal. Those are
what the owner-run probe and a subsequent fictional image draft must confirm.
No real live probe or login was performed while implementing this phase.

## Custom adapters

Register trusted operator code in machine local.json:

```json
{"agent":{"adapter":"custom","module":"ledger:adapters/my_adapter.py","model":"custom-model","effort":"high"}}
```

`ledger:` resolves in the selected ledger. An absolute module path is also allowed;
other relative paths resolve from the application. Registration is explicit and
never discovered from model output, instructions or uploaded files. The module
exports `create_adapter(settings)`. Operator modules execute in the server process;
they must themselves honor the server's isolation/secret contract.

Use the dataclasses in `review-dashboard/server/adapters/base.py`:

- `describe() -> Description`: `id` must match selection, `interface_version=1`,
  display name, tested version (`pinned_version`), truthful `isolation`, and an enforcement explanation.
- `run(Task) -> Result`: task has `prompt`, `images`, `lookups.command` (MCP stdio),
  `lookups.definitions`, `lookups.call(name, arguments)` (in-process), `schema`,
  monotonic `deadline`, `cancel` (`threading.Event`), and a disposable `work` directory.
  Call `task.remaining()` around bounded I/O/tool work. Return `answer`, numeric
  `usage`, normalized `lookups`, safe `errors` and `duration`. Raise `AdapterError`
  with partial usage/lookups, never raw provider diagnostics. The server revalidates
  all answers and does all writes.
- `offline_check(work, stop=None)`: no model; render/inspect every offered tool,
  MCP server, instruction, skill/plugin/hook and settings source; fail closed on any
  extra/missing source using `OfflineFailure` or `PolicyFailure`.
- `live_probe(work, account, stop=None)`: deliberate fictional probe only; validate
  both final JSON and the successful account lookup's actual tool-result evidence.
- `signed_in(work, stop=None) -> bool`, `login_command() -> list[str]`, and
  optional `environment() -> dict`: only dedicated homes, never copied/linked authentication.
- Optional gate hooks `version(work, stop=None) -> str` and `fingerprint() -> JSON object`:
  include exact executable/package identity, all launch settings, tool allow-lists
  and custom dependency source hashes; omit secrets and volatile work paths. Without
  these hooks, the gate uses the declared pinned version, description and custom
  module source hash. The six required contract methods suffice. Login defaults to
  a dedicated HOME/XDG environment when no environment hook is provided.

Do not expose write tools through lookup callables. `Result.lookups` uses the
existing `{type, server, tool, arguments, status, error, result}` shape. Run records
add optional `adapter`/`errors` fields to audit version 1; old records remain valid
and are never rewritten. A custom non-isolating adapter needs the same explicit
`allowUnisolated:true` as OpenCode and is disclosed in Settings.

Add offline doubles/tests before registration. All tests, fake credentials and
homes must remain under `/tmp`; no test may run a real model or sign in.

### Failure contract

Only the application’s own deadline uses `timeout`. Provider/gateway timeout text
(including 504, request/idle timeouts and provider deadline errors) is `transient`. They never
pause other tasks: two immediate retries per item, then Failed on the third
consecutive timeout, with its files/words retained and the configured duration in
the reason. Retry and any non-timeout result reset the count. Server cancellation
is an interruption, and so is the owner’s Stop, which sets the same `cancel` signal and
leaves the item Stopped. This applies to Add, receipt and statement readings and ledger
fix proposals; connections/authentication/usage limits keep the shared pause.
Every PDF page prepared for an adapter carries an image and its text; there is no
12-page truncation. Statement extraction retains its own 100-page bound.


`AdapterError` carries `kind` (`usage_limit`, `auth`, `transient`, `timeout`, `bad_answer`),
optional ISO `reset_at`, bounded provider `errors`, `stderr_tail`, usage and lookup
metadata. CLI error events fail a run even with exit status zero. Adapters classify
provider events and HTTP statuses; the worker never classifies diagnostic text.
Credentials are redacted from retained diagnostics. Custom adapters should use
these fields; an omitted kind means `bad_answer` for compatibility.

A confirmed `usage_limit` can move the same job to the next explicitly
[approved fallback](WEB-SETTINGS.md#when-a-model-runs-out-of-usage).
Use `quota_exhausted=False` for ordinary throttling, including a bare HTTP
429. This preserves the current provider. With selection enabled, the
ledger's ignored `drafts/agent-quotas.json` stores the retry time and
attempt count against a hash of the adapter, model, API options and agent
home, or the operator's explicit `quotaGroup`. Both roles see these limits.

Other pauses survive restarts in `drafts/agent-pause.json` for Add and
`drafts/weekly-review/agent-pause.json` for Review. Usage limits retry
after 15, 30 and 60 minutes or at the supplied reset instant. Transient
episodes use 5, 15, 45 seconds then 15 minutes. Authentication
and isolation-check pauses recheck every 30 seconds. A successful answer resets
the episode. Outages retain the original queue position, run record and repair
allowance. Health/status and draft reads expose `agent_pause` separately from the
isolation gate. Parser-only statements and human proposals remain available.

Adapters return these failures immediately to the worker without rapid
local outage retries. The legacy
`agent.api.retries` option remains accepted for configuration compatibility. Turn,
tool, token, output and deadline bounds remain enforced.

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

### Weekly reviewer profile

Set `reviewAgent` in the application’s `local.json` to select a separate weekly
review adapter, model or effort. It accepts the same fields and uses the same
defaults as `agent`. When omitted it inherits the resolved Add profile, including
its environment settings. An explicit profile selects its own values. Its
`api.keyEnv` or `api.keyFile` selects the API credential source.

CLI profiles on the same adapter share its dedicated home. Run
`make agent-login ROLE=review` to sign in and `make agent-check ROLE=review`
for the offline isolation check. Both commands reject combining `ROLE=review`
with `ADAPTER`. Review requires an adapter that enforces its read-only policy.
Use `make agent-check LIVE=1 ROLE=review` for the owner-run live fixture probe.
Restart the server after editing machine profiles in `local.json`. Switching
between approved profiles in [Settings](WEB-SETTINGS.md#agents-and-models)
takes effect on the next call without a restart.
