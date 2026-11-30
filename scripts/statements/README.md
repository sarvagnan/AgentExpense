# Example card statement reader

This reader handles an invented card statement, with no bank or network branding.
The built-in `example-card-pdf` adapter lives in `readers/example_card_pdf.py`;
`statement_pdf.py` remains its parser. New built-in or personal readers follow
[the version-1 interface](../../docs/READERS.md), which also documents generic
CSV, XLSX and XLS mapping, signed bank summaries, overlap and start-date handling. The reconciler selects accounts with kind `card` and
`statement.reader: "example-card-pdf"` in `data/accounts.json`. The printed identifier
selects a matching `statement.identifier`; without a match, only one account
without an identifier can be selected. Ambiguous choices stop with a metadata hint.

## Layout

The first page starts with `Example Card Statement`, followed by the nine labeled
header lines below, each exactly once. Header labels and Debit/Credit are case
insensitive. Dates are `YYYY-MM-DD`; the period start must precede or equal its
end. The card identifier contains exactly four digits. Amounts are nonnegative
with two decimal places; optional thousands separators use groups of three.
Amounts charged to the card and all summary values use the selected account’s currency. An optional `Statement currency: USD` header explicitly identifies the printed unit; a mismatch stops the import before any agent fallback. Foreign row amounts always require their own explicit currency.

The table starts with the exact column names below, separated by `|`. Each row
has seven cells: date, unique serial (letters, digits or hyphens), description,
amount, Debit or Credit, foreign amount, currency. Descriptions cannot contain
`|` or wrap across lines. A domestic row leaves both final cells empty but keeps
the separators. Foreign amounts require an explicit uppercase three-letter
currency; the reader never supplies a currency by default. No reward-points
column is used. Blank lines and padding around cells are ignored.

Continuation pages may repeat the table heading or continue rows directly;
PDFium joins pages with form feed, and each row keeps its one-based page number.
The layout has no table footer. Malformed rows fail parsing rather than being
silently skipped.

```text
Example Card Statement
Statement period: 2026-01-01 to 2026-01-28
Card last four digits: 5678
Previous balance: 0.00
Purchases: 120.00
Cash advances: 0.00
Credits: 30.00
Total due: 90.00
Minimum due: 9.00
Due date: 2026-02-15
Date | Serial | Description | Amount | Direction | Foreign amount | Currency
2026-01-02 | EX-001 | Fable Shop | 120.00 | Debit | 2.00 | USD
2026-01-03 | EX-002 | Payment received | 30.00 | Credit | |
```

Every value above is invented. `CardStatement-2026-01-28.pdf` is the generic
filename convention recognized by evidence labels; parsing reads the contents.
The upload pipeline preserves the supplied basename when filing the PDF.
Reconciliation JSON filenames use the account label and an account-identity suffix;
legacy month-card filenames remain readable.

## Pipeline and checks

1. The server opens the PDF, using a locked PDF's password only in memory.
   `extract_text` uses PDFium character positions; `parse_text` reads the layout.
   Decimal strings are retained, including the printed minimum due and due date.
   The selected account’s `statement.identifier` checks identity. Accounts without
   an identifier skip that comparison.
2. `checks` requires debit rows to equal purchases, credit rows to equal credits,
   and previous balance + purchases + cash advances − credits to equal total due.
   Cash advances retain the pipeline's existing separate summary-adjustment
   semantics. The previous balance must match the last filed statement when one
   exists. Minimum due and due date are extracted, without a payment rule.
   Purchase dates may precede the period start by up to 31 days, but cannot follow
   its end. A refused date names its source citation. These purchases count in
   this statement's printed totals and membership, even when dated inside the
   previous statement's period; they are not overlap. The row's own date still
   determines whether the ledger's opening balances cover it before `startDate`.
3. Only after all checks pass does `statement_rules.py` propose matches and
   classifications. After serials, an entry with the same signed amount in the
   same account and currency settles when the dates make it clear: it is within
   two days and every other candidate, and every other row that could use it, is
   at least three days farther away. Close rows and entries with as many rows as
   entries pair up when exactly one pairing has the smallest total day difference
   (date order breaks a tie). A foreign charge whose original amount matches one
   clear entry converts to the billed amount the same way. Checklists ask only
   when the dates do not decide, and ask for an account for a new row that has
   neither a candidate nor a known classification.
   A restricted second reading may recover extraction failures and must pass
   the same totals checks.
4. Apply files the PDF under `Bills/<period-end>/`, writes membership, summary and
   reconciliation rows, appends an audit event and commits under the ledger lock.
   The optional Rust planner builds the whole change from the locked checklist
   before filing anything. The adapter checks the original clean revision and
   upload again before staging the change. Schema and membership checks still run.
   A failed Apply rolls back until its result is saved. If journal cleanup fails
   after that point, the worker retries cleanup and then removes the upload.
   First-run import uses the same Apply for each statement in order.

`parse_pdf(path, expected_last4='')` combines PDFium extraction and parsing.
`parse_text(text, expected_last4='')` is useful for adapting and testing a reader
without a PDF. Run the offline tests with `make test-server`; the tests create
fictional text PDFs in memory, including encrypted and multipage examples.

To rehearse a pending statement on a private ledger copy, use its session ID
from Queue. The command reads the saved rows and prints only counts of settled
rows, match questions and new-entry questions. Saved choices count as settled.
It does not change the copy or start the server.

```sh
PYTHONPATH=scripts:scripts/ledger:review-dashboard/server \
  uv run --locked --offline --project review-dashboard/server python -m statement_rules \
  --root /path/to/ledger-copy --session SESSION_ID
```

For batch text extraction, the stable Node entry point delegates to the same
Python reader and validates totals before writing any export:

```sh
node scripts/statements/extract_statements.mjs /path/to/example-text /path/to/extracted.json
```

The optional arguments default to `LEDGER_DIR/data/statements` and its
`extracted.json`. Output keeps the reconciliation CLI's `statements` and
`transactions` shape, with decimal-string amounts and explicit foreign currency.
`organize_statement_pdfs.py` can file PDFs named by that export; read the selected
ledger's entry policy before moving evidence. These batch tools prepare files for manual use. With the wheel enabled, Rust
plans the export and the PDF moves through the staged format 2 adapter. PDF moves
are checked as a batch before filing. Use `EXPENSES_CORE=0` for the Python paths.
