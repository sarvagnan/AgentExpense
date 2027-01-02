# How AgentExpense fits together

One server on your computer serves the page, runs the agent and writes the ledger.
The ledger is a folder of its own, apart from the application. Only the page, in a browser,
and the model provider are elsewhere.

## The parts

```mermaid
flowchart TB
    page["<b>Page</b><br/>in your browser"]
    server["<b>Server</b><br/>checks, Queue and worker"]
    subgraph agents["Agents, each with its own read-only role"]
        direction LR
        add["<b>Add agent</b><br/>entries, receipts,<br/>unknown statements,<br/>Fix in words"]
        review["<b>Review agent</b><br/>weekly review<br/>and its replies"]
    end
    provider["Model provider"]
    core["<b>Rust core</b><br/>commits saves,<br/>builds the page's data"]

    subgraph ledger["Ledger folder"]
        direction LR
        drafts["<b>drafts/</b><br/>Queue items, uploads"]
        store[("<b>ledger.sqlite3</b><br/>records, audit log")]
        bills["<b>Bills/</b><br/>receipts, statements"]
    end

    check["hledger check<br/>optional"]
    snapshot["Snapshot<br/>for backups"]

    page <-->|"changes, page data"| server
    server <-->|"prompts and files,<br/>proposals and findings"| agents
    add <--> provider
    review <--> provider
    server <--> drafts
    server <--> core
    core --> store
    core --> bills
    agents -.->|"read-only lookups"| store
    review -.->|"opens the files<br/>it was given"| bills
    store --> check
    store --> snapshot
    bills --> snapshot
```

- **Page.** It holds no ledger data of its own. It loads one complete set of data files and
  sends every change to the server. Unsent words stay in the browser.
- **Server.** It checks who may write, keeps the Queue and runs one worker per ledger. The
  worker has a line for saves and a lane for agent runs, so a save never waits for an
  agent to think. See the [server guide](../review-dashboard/server/README.md).
- **Rust core.** It reads the store, plans each change, commits it and builds the page's
  data. Python composes the checks of a save. Both run in the server's process. See
  [CORE.md](CORE.md).
- **Agents.** The two agents are roles, not separate programs. Each runs Codex, Claude Code
  or another program you installed, with the model chosen for it in Settings; the Review
  agent uses the Add agent's choice unless you pick another. Neither has a shell, file tools
  or write access. They get a prompt, files and read-only lookups, and answer in a fixed
  format.
  - The **Add agent** works on what you put in Queue. Its lookups find accounts and past
    entries.
  - The **Review agent** checks saved entries and rules against their evidence once a week,
    or when you ask. Its lookups also open receipts and the audit log, for the records it
    was given. Its findings and suggested fixes wait in Queue and Review until you decide. See
    [the weekly review](../review-dashboard/server/WEEKLY-REVIEW.md).

  The direct API adapters have
  no agent program: the server calls the provider and runs the lookups itself. OpenCode
  can't be fully isolated, so it needs the operator's permission for Add and can't be the
  Review agent. See
  [ADAPTERS.md](ADAPTERS.md).
- **Ledger.** SQLite holds the records and the audit log, and `Bills/` the evidence.
  Queue items in `drafts/` are temporary and are not expenses. Your own rules
  (`AGENTS.md`), statement readers and checks live here too. See [STORE.md](STORE.md).
- **Snapshots.** Back up a snapshot, not the live folder. See
  [snapshots](deploy/snapshots.md).

## What an agent can reach

```mermaid
flowchart TB
    server["<b>Server</b>"]
    subgraph program["Agent program, in an empty folder with its own sign-in"]
        model["<b>Model session</b><br/>no shell, files, web<br/>or other apps"]
    end
    lookups["<b>Lookup program</b><br/>fixed questions, read only"]
    ledger[("Ledger")]
    provider["Model provider"]
    checks["<b>Checks</b><br/>format, balance,<br/>accounts, evidence"]
    you["You"]

    server -->|"prompt and this item's files"| model
    model -->|"asks"| lookups
    lookups -->|"reads"| ledger
    model <-->|"everything it reads"| provider
    model -->|"answer"| checks
    checks -->|"refused: one more try"| model
    checks -->|"saves"| ledger
    checks -->|"question, new account<br/>or suggested fix"| you
```

- **Before a run**, the server checks that the program offers the model only the lookups and
  a few harmless built-in tools. A new program version must pass the same check.
- **The answer** is only a proposal. It must pass the [format and bookkeeping
  checks](#how-an-answer-is-checked), and the agent can't save anything itself.
- **A file with text written to an AI agent** waits in Queue until you decide.
- **What isn't limited:** the program runs as the server's user, and the application doesn't
  limit its network or what it can read on the computer. What the model reads goes to its provider.

See [ADAPTERS.md](ADAPTERS.md) for each program's limits and the
[security notes](deploy/README.md#security-notes) for who can reach the app.

## One expense, from Add to saved

```mermaid
sequenceDiagram
    actor You
    participant Page
    participant Server
    participant Agent as Add agent
    participant Ledger as Ledger (SQLite)

    You->>Page: words, receipts
    Page->>Server: save as a Queue item
    Server-->>Page: queued, Add is free again
    Note over Server: A PDF with text written to an AI agent waits for you first.
    Server->>Agent: policy, your rules, words, files and the answer form
    Agent->>Ledger: look up accounts and past entries (read only)
    Agent-->>Server: the filled form: an entry or a question
    Server->>Server: check the format
    opt A question, or a new account to approve
        Server-->>Page: shown in Queue
        You->>Page: answer
        Page->>Server: answer
        Server->>Agent: run again with your answer, if needed
        Agent-->>Server: the form again, checked the same way
    end
    Server->>Server: check the balance, accounts, currencies and whole ledger
    Note over Server,Agent: If a check fails, the agent usually gets one chance to correct it.<br/>Then the item waits in Queue as Failed.
    Server->>Ledger: one transaction: entry, evidence, audit line, save receipt
    Server-->>Page: saved
    Server->>Server: rebuild the page's data, run the hledger check
    Page->>Server: load the new data
```

The save receipt is what makes a retry safe: if the server stops during a save, the next start
finds it and finishes the item, or finds none and knows nothing was saved.

Other changes end in the same transaction but start elsewhere:

| Change | What comes before the save |
| --- | --- |
| Usual payment, **Finish it yourself**, **Edit entry** | Your form. No agent runs. |
| **Fix in words** | The agent proposes changes, and you approve them. |
| Statement | [Reading, checks and your choices](#a-statement-from-file-to-filed). |
| **Review** and weekly review | Your decision. The weekly reviewer reports findings and can suggest a fix, but never saves it. |
| Price update | A scheduled job, outside the page. |
| Hand edit | `make hand-edit` and `make commit`, in a terminal. |

[SAVES.md](SAVES.md) has the details of a save: staleness, replays, lock order and how the
new data is published.

## How an answer is checked

```mermaid
flowchart TB
    form["<b>Answer form</b><br/>made from the ledger's<br/>own fields"] -->|"sent with each run"| agent["<b>Add agent</b>"]
    agent -->|"filled form"| format{"<b>Format</b><br/>known fields, real dates,<br/>exact amounts"}
    format -->|"a question"| you["You answer in Queue"]
    format -->|"an entry"| books{"<b>Bookkeeping</b><br/>balance, accounts,<br/>currencies, whole ledger"}
    books -->|"new account"| approve["You approve it"]
    approve --> save
    books -->|"passes"| save["<b>Save</b><br/>final check, then<br/>one transaction"]
    format -.->|"refused"| again{"First refusal?"}
    books -.->|"refused"| again
    again -.->|"yes: the agent<br/>is told why"| agent
    again -.->|"no"| failed["<b>Failed</b> in Queue,<br/>nothing saved"]
```

1. **The form.** Each run gets a JSON schema made from the ledger's own models: the status
   (an entry, a question or not an expense), the entry's fields and its postings. Codex and
   Claude Code are given it as the required output format. OpenCode and Pi only read it in the
   prompt, so the next step matters most for them.
2. **Format.** The server never relies on the program for this. It refuses an unknown or missing
   field, an impossible date, an amount without a decimal point and hidden characters.
3. **Bookkeeping.** The postings must balance exactly. Each account must exist, or be new with
   your approval, and use its own currency. The server then adds the entry to a copy of the
   ledger in memory and checks the whole.
4. **Save.** Files, accounts and the ledger are checked again under the lock, because something
   else may have been saved meanwhile.

An answer that isn't usable at all, such as broken JSON, also gets one more try. Two refusals
skip it: an account problem becomes a question for you, and an entry that would change a balance
you confirmed fails at once.

Every other answer has its own form and checks:

| Answer | Checked besides its form | If it fails |
| --- | --- | --- |
| **Fix in words** | The changes fit the saved records | One more try, then Failed. You approve every change. |
| Statement the agent read | Each value is at the place in the file that the agent named, and the totals agree | Reading stops, and nothing is matched |
| Receipt details | The values are compared with the saved entry | The entry stays as it is, or you choose |
| Weekly review | Every change has a verdict, the evidence was opened, and a suggested fix would pass a save | Up to three tries. A fix that fails becomes a question. |
| Weekly review reply | The same checks on a suggested fix | One more try |

These checks can't tell that a well-formed entry has the wrong facts, such as a misread date.
The agent's questions, statement matching and the weekly review are there for that.
[STORE.md](STORE.md#the-agents-answer) lists the form's fields.

## A statement, from file to filed

```mermaid
sequenceDiagram
    actor You
    participant Page
    participant Server
    participant Agent as Add agent
    participant Ledger as Ledger (SQLite)

    You->>Page: statement file (PDF or spreadsheet)
    Page->>Server: save as a Queue item
    opt Locked PDF, or the account isn't clear
        Server-->>Page: ask
        You->>Page: password, or choose the account
        Page->>Server: answer
    end
    alt A reader knows the format
        Server->>Server: the reader takes out rows and totals, no agent
    else Unknown format
        Server->>Agent: the file's text and pages
        Agent-->>Server: rows and totals, each with its place in the file
        Server->>Server: check the format, and every value against the file
    end
    Server->>Server: check the printed totals and the last filed balance
    Note over Server,Page: If something doesn't add up, reading<br/>stops and nothing is matched.
    Server->>Ledger: find the saved entry for each row
    Server-->>Page: checklist: matched, new and unclear rows
    You->>Page: settle the unclear rows, then Apply
    Page->>Server: apply
    Server->>Server: check that the ledger hasn't changed since the checklist
    Server->>Ledger: one transaction: file, new entries, rows, balance, audit line
    Server-->>Page: filed
```

A row matches by amount and date, so a different name never blocks it. A password is used only
in memory. If the ledger changed after the checklist was made, the server makes the checklist
again, and no row is applied from the old one. [READERS.md](READERS.md) describes the readers and the agent's
reading, and the [card statement pipeline](../scripts/statements/README.md#pipeline-and-checks)
the matching rules.

## A recurring rule, from due date to paid

```mermaid
flowchart TB
    made["You make a rule, or two<br/>regular payments start one"] --> rule["<b>Rule</b><br/>payee, accounts, amount,<br/>next due date"]
    rule --> forecast["<b>Forecast</b><br/>coming dates and amounts"]
    bill["A bill arrives"] -->|"amount and pay-by date"| rule
    rule --> due{"Due date"}
    due -->|"Add as usual"| payment["<b>Payment saved</b>"]
    due -->|"Add, or a statement row"| payment
    due -->|"already recorded"| match["Link the saved payment"]
    due -->|"not paid this time"| skip["Skip this due date"]
    payment -->|"clears a saved bill"| next["The rule moves<br/>to its next date"]
    match --> next
    skip -->|"nothing recorded as paid"| next
    next --> rule
```

A rule is a plan and never counts as spending. Neither does a saved bill until you pay it. A
rule whose amount varies uses the median of its last three payments. If you delete a linked
payment, its due date is usually due again. [RULES.md](RULES.md) has the details.

## The weekly review

```mermaid
sequenceDiagram
    actor You
    participant Page
    participant Server
    participant Agent as Review agent
    participant Ledger as Ledger (SQLite)

    Note over Server: Starts on your chosen weekday, or with Review now.<br/>Add and other work go first.
    Server->>Ledger: list changes no review has covered
    loop each batch
        Server->>Agent: policy, your rules, this batch
        Agent->>Ledger: read entries, receipts, statements and rules (read only)
        Agent-->>Server: a verdict for each change, and findings
        Server->>Server: check the format, that nothing was skipped,<br/>and any suggested fix
        Server->>Ledger: save verdicts and findings in the audit log
    end
    Server->>Agent: the verdicts and open findings
    Agent-->>Server: a summary of the run
    Server-->>Page: findings in Queue and Review
    loop each finding
        alt Confirm it, or edit the entry yourself
            You->>Page: confirm or edit
        else Reply
            You->>Page: reply, with a file if needed
            Page->>Server: reply
            Server->>Agent: your reply and the evidence
            Agent-->>Server: an answer, sometimes with a suggested fix
            Server-->>Page: answer and a preview of the fix
            You->>Page: approve the fix, or reply again
        end
        Page->>Server: your decision
        Server->>Ledger: save your decision and any change you approved
    end
```

The review itself changes no expense: it adds only verdicts, findings and answers to the audit
log. An approved fix is checked and saved like any other change. A large batch is read in
several passes, and a run that stops continues from the last saved batch or pass.
[WEEKLY-REVIEW.md](../review-dashboard/server/WEEKLY-REVIEW.md) describes the schedule, the
findings and what you can do with each one.

## An update, and the way back

```mermaid
flowchart TB
    start["Settings or <code>make update</code>"] --> release["Find the newest release<br/>and show what changed"]
    release --> stop["Stop the server and seal<br/>a copy of the ledger"]
    stop --> switch
    subgraph steps["The update"]
        switch["Switch to the release and<br/>install its checked parts"]
        switch --> upgrade["Upgrade the database<br/>if the release needs it"]
        upgrade --> verify["Check the versions,<br/>page and ledger"]
        verify --> restart["Restart and wait<br/>for an answer"]
    end
    restart --> done["Updated"]
    steps -.->|"any step fails"| back["<b>Roll back</b><br/>old release, page<br/>and ledger copy"]
```

The ledger copy goes back only if nothing was saved after it was made. A release is a Git tag,
with its Rust core and page attached on GitHub. [RELEASING.md](RELEASING.md) covers updates,
releases and the automatic tests.

## Also in the app

| Part | In short | Guide |
| --- | --- | --- |
| First setup | A coding agent or the page makes the ledger, accounts and starting balances | [SETUP.md](../SETUP.md) |
| Agent sign-in | Once for each program, on the page or in a terminal. The app never copies another sign-in | [ADAPTERS.md](ADAPTERS.md#gate-and-owner-login) |
| Access | Allowed hosts and sign-ins for changes; the page runs only its own scripts | [deploy](deploy/README.md#access-settings) |
| Receipt details | After a save, the agent can read a receipt's payment time and references in the background | [server guide](../review-dashboard/server/README.md) |
| Duplicates and repayments | **Review** lists likely duplicates; a repayment can be matched to what it pays back | [WEEKLY-REVIEW.md](../review-dashboard/server/WEEKLY-REVIEW.md) |
| Trash | A deleted entry and its own files stay there for a limited time, and can be restored | [server guide](../review-dashboard/server/README.md) |
| Currencies | Each account keeps its currency, and totals stay separate | [CURRENCIES.md](CURRENCIES.md) |
| Investments, fuel and your own fields | Optional parts, chosen in the ledger | [MODULES.md](MODULES.md), [EXTENSIONS.md](EXTENSIONS.md) |
| Tests | Fictional ledgers, an offline fake agent and headless browsers | [browser tests](../review-dashboard/tests/browser/README.md) |

## Where things are

| Folder | Holds |
| --- | --- |
| `review-dashboard/app/` | The page |
| `review-dashboard/server/` | The API, worker, agent adapters and weekly review |
| `core/` | The Rust core |
| `scripts/` | Ledger commands, setup, updates and statement, price and receipt tools |
| `readers/`, `extensions/` | Built-in statement readers and entry fields |
| `policy/` | What the agents are told |
| `schema/`, `migrations/` | Document schemas and database upgrades |
| `templates/`, `fixtures/` | The files of a new ledger, and fictional ledgers for tests |
| `review-dashboard/tests/`, `review-dashboard/scripts/` | The page's tests, and its build and data helpers |
| `tools/` | Development tools: browser test containers, PDF unlocking, lint settings |
| `docs/` | The guides; [docs/README.md](README.md) lists them |
| `.github/` | The automatic tests, releases and dependency updates |
