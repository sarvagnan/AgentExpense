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
    agents <--> provider
    server <--> drafts
    server <--> core
    core --> store
    core --> bills
    agents -.->|"read-only lookups"| store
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
    Server->>Agent: policy, your rules, words, files
    Agent->>Ledger: look up accounts and past entries (read only)
    Agent-->>Server: proposed entry, or a question
    opt A question, or a new account to approve
        Server-->>Page: shown in Queue
        You->>Page: answer
        Page->>Server: answer
        Server->>Agent: run again with your answer, if needed
        Agent-->>Server: proposed entry
    end
    Server->>Server: check the format, balances, accounts and evidence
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
        Server->>Server: compare every value with the file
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
        Server->>Server: check the answer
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
