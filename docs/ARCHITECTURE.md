# How AgentExpense fits together

One server on your computer serves the page, runs the agent and writes the ledger.
The ledger is a folder of its own, apart from the application. Only the page, in a browser,
and the model provider are elsewhere.

## The parts

```mermaid
flowchart TB
    page["<b>Page</b><br/>in your browser"]
    server["<b>Server</b><br/>checks, Queue and worker"]
    agent["<b>Agent program</b><br/>Codex, Claude Code, Pi or OpenCode"]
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
    server <-->|"prompt and files,<br/>proposed entry"| agent
    agent <--> provider
    server <--> drafts
    server <--> core
    core --> store
    core --> bills
    agent -.->|"read-only lookups"| store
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
- **Agent.** It has no shell, file tools or write access. It gets the prompt, the item's
  files and read-only lookups, and answers in a fixed format. The direct API adapters have
  no agent program: the server calls the provider and runs the lookups itself. OpenCode
  can't be fully isolated, so it needs the operator's permission. See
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
    participant Agent
    participant Ledger as Ledger (SQLite)

    You->>Page: words, receipts
    Page->>Server: save as a Queue item
    Server-->>Page: queued, Add is free again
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
| Statement | A [reader](READERS.md) reads the file; the agent reads unknown formats. Totals must agree, then you settle the rows that did not match. |
| **Review** and weekly review | Your decision. The weekly reviewer reports findings and can suggest a fix, but never saves it. |
| Price update | A scheduled job, outside the page. |
| Hand edit | `make hand-edit` and `make commit`, in a terminal. |

[SAVES.md](SAVES.md) has the details of a save: staleness, replays, lock order and how the
new data is published.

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
