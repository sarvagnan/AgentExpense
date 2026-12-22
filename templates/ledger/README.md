# Personal expense ledger

This folder is a personal ledger for AgentExpense, made by `make new-ledger`. The
application never stores anything personal, and an application update never changes
this folder except through a checked ledger migration.

Select it from the application root with `export LEDGER_DIR=/absolute/path/to/this/folder`.

| Path | What it holds |
| --- | --- |
| `ledger.sqlite3` | Accounts, entries, recurring rules, statements, settings and the history of every save |
| `ledger.json` | The ledger's id. Settings are in the database |
| `AGENTS.md` | Your own bookkeeping rules; the general policy is the application's `policy/BOOKKEEPING.md` |
| `Bills/` | Evidence: receipts, invoices and statements (created by the first save that files one) |
| `readers/` | Your own statement readers; see `readers/README.md` |
| `checks/` | Your own checks, run by `make private-checks`; see `checks/README.md` |
| `.format3/`, `drafts/`, `.lock` | Exports, unfinished work and the lock, managed by the application |

Change records in the dashboard. For anything it doesn't offer, `make hand-edit` opens
an editable copy as JSON files and `make commit m="…" by=user` checks and saves it. That
copy is also where your own entry fields go (`extensions/`, described in the
application's `docs/EXTENSIONS.md`). Never edit the database directly.

**Back it up** with `make snapshot DEST=/absolute/folder`, which writes a checked copy.
Copying this folder during a save can catch the database between two states.

## Private checks

From the application root, `make private-checks` runs whatever this ledger keeps in
`checks/` and prints PASS or FAIL for each, with the output of any failure:

- `test*.py` files run with Python's `unittest`, one file at a time;
- any other executable file runs as a program and passes when it exits with 0;
- other files (this README, helper modules) are ignored.

Use checks for facts about your own history that the application cannot know, such
as "the savings account closed last year at this balance" or "rent is always paid
from checking". See `checks/README.md` for an example.
