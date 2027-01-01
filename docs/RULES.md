# Recurring rules

Rules live in the selected ledger's `data/forecast.json`; they are commitments,
not recorded expenses. Only lifecycle `active` rules forecast or match typed words.
Missing lifecycle means active. `status` still means confirmed/pending and is
independent of lifecycle. Paused rules have no resume date.
Use the rule’s date and schedule for the next occurrence. **Add as usual**
keeps planning notes on the rule. A payment with an estimated conversion
still gets its own note about that estimate.

If an edit would unlink a recurring payment or move its next due date earlier,
**Edit entry** shows the rule and the resulting due date. Check the forecast
before choosing **Save anyway**. Changing the form resets this confirmation.

Add uses the rule planner in `core/agentexpense-core/src/commands/rules/payments.rs`.
The rules view uses `scripts/ledger/recurring.py` for read-only history detection.
A whole payment is identified by its main expense or investment destinations
and one paying account with bank/card/cash/wallet metadata.
Fees, taxes, discounts and rounding do not supply main expense destinations. Amounts
can vary. Detection additionally requires shared payee words and same-commodity
amounts within 10% of the earlier payment. A costed investment compares its money
cost (unit price times units, or total cost). The 10% tolerance allows small price
changes while requiring plausible repeat amounts. Two consecutive calendar months,
25–35 days apart, with the latest payment within 40 days qualify. The gap allows
for month length, weekends and small billing shifts. The recency limit keeps
inactive patterns from creating rules. Older or irregular patterns are suggestions.
Subscription/membership/renewal words qualify directly;
cancellation words do not. For a subscription, an explicit billing cadence read
from attached evidence takes precedence over typed words. Yearly, monthly and
quarterly cadences use the existing calendar schedules. Without a stated cadence,
the rule starts monthly. The saved payment card shows the cadence beside Edit rule.

`data/recurring-settings.json` is optional:

```json
{"never-automatic": ["Expenses:Groceries", "Expenses:Transport:Fuel", "Expenses:Food"]}
```

Prefixes match whole account segments. Rules already covering the main payment
prevent automatic creation. Removed rules retain their removal date and evidence;
two qualifying payments dated strictly after removal are required to return, with
`origin.came-back: true`. Paused and ended patterns are not recreated automatically.
A confirmed hand or agent addition uses this same detector and links/advances its
unique whole-payment rule in the same checked commit. A paused match offers a
resume choice in the saved result without changing the lifecycle.

Calendar advancement skips every unrecorded period through the payment's date.
An early payment settles the next due occurrence when it falls within three days
of that date or is closer to it than to the previous occurrence.
Automatically detected rules start after any later matching payments that settle
their occurrences.
The schedule retains `anchor-day`, so January 31 → February 28 → March 31.
The generator emits a bounded set of yearly phases for anchors 29–31; February
uses `4 / gcd(year_step, 4)` leap phases. The dashboard forecast uses the same anchor.

## Match an existing payment

If the date, amount, paying account or categories changed, check **Possible
payments already recorded** on Forecast or **Match saved payment** on a rule.
Add also offers a check after a matching expense has been saved. Compare
the due date, planned amount and account with the actual charge. Choose
**Link payment** only if this was a payment for that rule.

An active rule without a saved bill can match a confirmed payment in the same
currency that no other rule uses. Forecast and Add suggest payments nearest to
the current due date and within 14 days of it. They ignore words from the paying
account when comparing payees. A shared payee needs a matching category or amount.
Otherwise the categories and amount must match within three days of the due
date. A lone word found in several other payees ranks below more distinctive
evidence. Varying rules also need a shared payee and a simple payment.
Unresolved duplicates are excluded. The full dialog can list broader matches
and ranks stronger evidence first.

Choose **Not this payment** to dismiss a suggestion for that rule across all
due dates. Forecast shows the next match when there is one. **Undo** restores
the suggestion. A change to the payment’s payee, amount or category lets it be
suggested again. Editing notes keeps the dismissal. Dismissed payments remain
at the end of **Match saved payment**. Linking one clears the dismissal.
A dismissed payment counts nowhere for that rule: not in its amounts, its estimate,
**Move past last payment**, or whether a period is already paid.

The payment-match summary includes the suggested `candidate` and its version.
Send that version and `selection: {payment, action: "dismiss"}` to
`POST /api/payment-matches` with the rule as `target`, an empty `issue` and
a new operation ID. Undo uses `action: "undo"` and the version returned by the
dismissal, which stays valid until that dismissal is undone, cleared or replaced.

### Choose which due date a payment covered

**Match saved payment** also offers earlier and later due dates: the one nearest
to the payment, and others up to two months before or after it. Payments and due
dates stay within a year of the current due date. A due date that already has a
payment is not offered, including one covered by a matching payment without a
link. The dialog shows the next due date before you save.

- An earlier due date records which period was paid. The next due date stays.
- The current due date moves the rule to the next unpaid one.
- A later due date also moves past the unpaid ones before it. The dialog lists
  them as skipped.

A payment already linked to the rule within two months of the current due date can
be moved to another due date. The date it covered is unpaid again. A payment that
settled a saved bill, or two rules at once, keeps its due date.

A linked payment counts for the due date it names, however late it was paid. It
does not make the rule stale, or hold back the next payment. Editing the payment's
date keeps a due date you chose. Delete, or an edit that removes the link, returns
the rule to where it was before the match.

The same holds for a payment linked when it was added: the rule returns to the due
date and day it had just before the payment. `released_schedule`
(`server/rules_service.py`) reads them from the audit. If the schedule has changed
since, or the audit does not have them, the payment's own due date becomes due again.

A rule never returns to a due date that later payments have passed. Those are the
payments linked to it, and confirmed payments without a link that have its accounts and
payee, except those turned down with **Not this payment**. Each counts for its nearest
due date; one without a link for the removed payment's own due date does not hold the
rule there. The rule returns to the first due date after them at the earliest, and never
moves forward. A date that nothing paid after them is still due. `settle` in the core
(`rules/payments.rs`) decides this for corrections, Delete and changes to several entries.

- A change of category alone keeps the link when the rule has the new category too, even if
  the amount differs from a fixed rule. A changed amount, payee or paying account is
  checked against the rule.
- When a change to several entries takes payments away from their rule, the rule returns to
  the earliest of their due dates that is after the last payment still counting. The order
  in which they were selected makes no difference.

### Skip a due date that was not paid

**Skip this due date** says a payment never happened: a missed month, a waived
charge. It is offered on an active rule without a saved bill, and under a payment
in the Forecast list once that payment is due. A rule with a payment for its due
date offers **Move past last payment** instead.

- The rule moves to the next date of its schedule, one at a time. A rule two
  dates behind then shows the next overdue date with the same button.
- Nothing is recorded as paid. Last paid, the estimate, the amount range and
  `origin` stay the same, and the amount leaves the forecast for that date.
- A skip stands until it is undone, until the date becomes due again in another way
  than by removing a payment (for example an edit of the rule), or until a payment is
  linked to the date. `skipped_dates` (`server/rules_service.py`) decides this for
  Undo, corrections and new payments.
- **Undo** makes the skipped date due again. It is offered, also after a reload,
  while the skip stands and the rule still has the date and schedule it left.
  Several skips undo newest first.
- A late payment can still be matched to the skipped date with **Match saved
  payment**. The next due date stays.
- Correcting, deleting, adding or matching another payment, and **Move past last
  payment**, do not make a date due again while its skip stands. Restore from Trash
  does not either, in whatever order payments come back. A payment linked to the date
  ends the skip, so removing that payment does not bring Undo back.

If two eligible fixed rules have the same due date and the amounts add up
exactly, choose whether the charge covered both or just the selected rule.
**Link both rules** advances both schedules in one save. This is offered only for
the current due date. The actual entry
keeps one primary rule link. The checked change records both schedule changes
and identifies the second link for history, Delete and Restore.

A match records no new charge. A schedule advances from its planned date.
A fixed rule keeps its usual payment details. A varying rule recalculates its
estimate. Editing a note or reference keeps the link. The server rechecks
the current payments and rules under the ledger lock before saving.

## API

Paths are relative to the configured base path. Existing write access checks
apply. Rule operations use the same per-ledger FIFO as additions and Review,
re-read policy under the ledger lock, validate, audit and save through the
[one save path](SAVES.md).

Rust plans rule operations, saved bills and Usual saves. Add, Edit and
statement Apply share the Rust payment effects in
[the recurring payment module](../core/agentexpense-core/src/commands/rules/payments.rs).
The server prepares editable forms, resolves upload paths, and applies the
plans under the ledger lock.

| Method/path | Contract |
| --- | --- |
| GET `/api/rules` | `rules`, `suggestions`, `history`, the `projection` generation for ledger data, audit and local day, the matching-input `stamp` and pinned `defaultCurrency`. Each rule includes lifecycle, `version`, `last_payment`, `next_due`, `rule_status`, latest outstanding `review`. Status is on-track, due, overdue, stale, paused, ended or removed. API clients must wait for `fresh: true` (also implied when `fresh` is omitted) before sending a rule's `version`, and the server refuses a stale version with HTTP 409. |
| GET `/api/rules/match?text=…&today=YYYY-MM-DD&currency=EUR` | Ranked `matches`, `pick_list`, unambiguous `rule_id` or null, and the matching-input `stamp`. Fallbacks carry `fresh: false` and can include `retry_error` while the server retries a failed build. Matching requires a description or category word and excludes date words from amount ranking. The page supplies local today and currency. Browserless defaults use the server date and ledger default currency. |
| GET `/api/rules/from-entry/{entry-id}` | Complete owner-rule proposal and `entry_id`; no write. |
| POST `/api/drafts/{draft-id}/usual` | Requires `rule_id`, `version` and `stamp`. Also accepts `date`, positive decimal-string `amount`, `update_rule`, `account`, `remember_account`, `another_anyway`, `client_time`, `client_zone`. Returns the queued draft. Poll the existing draft endpoint for completion. |
| POST `/api/drafts/{draft-id}/answer` | For a rule question, sends the displayed choice as `answer` and `rule_question.id` as `rule_choice`. An identical retry returns the draft. |
| POST `/api/rules/operations/{32-hex-operation-id}` | Operation body below. Identical retry returns `replayed: true`; a changed payload with the same ID is refused. |

Add as usual and Save bill send the matching-input `stamp` and rule `version`
from the card. Both checked routes refuse missing or stale values with HTTP 409
and keep the draft. An identical accepted request can still replay.

A usual payment keeps the original draft FIFO position. New drafts use the local
save date unless `date` is supplied. The rule is frozen by hash and rechecked under
the lock; an intervening edit requires another explicit choice. A known payment
for the occurrence is refused unless `another_anyway` is true, which leaves the next due date in place. `amount`
scales the balanced posting set; rounding must pass the ordinary strict checks.
`update_rule: false` keeps the rule's planned amount and day. `true` uses the
payment's changed fixed amount or day for future occurrences, keeping the cadence.
The card requires a choice for those changes. Payments within three days of
the assigned occurrence keep the existing day. For a fixed rule on a month or
year schedule without a saved bill, a changed amount paid more than three days
before its next due occurrence also offers a different day of the month.
Accepting that day sets the next due date one interval after the payment date.
When an agent proposal matches one rule, Queue asks the same question before
saving. The server rechecks the answer against the proposal, rule and occurrence
under the ledger lock. A missing payer asks for `account`. `remember_account: true` changes
the rule's payer. The account must use the planned payment currency. Complex
conversion changes require editing the rule's postings first.

Costs are retained as planned conversions. Foreign usual payments do not ask for
a rate; the entry note, saved result and audit mark the estimate and explain that
statement reconciliation will correct it. Attachments use the ordinary upload,
filing and compression path. With uploads, both Usual and Bill require
`file_kinds`, a map from every attachment ID to `"receipt"`. Both routes
refuse recognized statements. Pickup and Retry check the accepted attachment
IDs and contents before saving. No agent runs for Add as usual.

The added result includes `rule`, `next_due`, `made_rules`, `rule_changes`,
`resume_rules`, `weekly_review_note`, `audit_id`, optional `usual_payment`.. An automatically made rule may be edited with `edited`
or suppressed with `removed` (the payment remains). Paused matches return
`resume_rules`; the owner chooses `resumed` or leaves the rule paused.

Operation bodies:

- `{"action":"made","rule":{…}}`, or `entry_id` to use an owner proposal.
  A missing rule ID is allocated. Owner creation is explicit.
- `{"action":"edited","rule_id":"…","version":"…","rule":{…}}` patches
  description, postings, schedule, date, status, amount, notes or `evidence` (its
  sources, in order). A schedule sets date to `from`; date alone updates
  `schedule.from`. A new `Bills/` source must be a file already in the ledger.
- `paused`, `resumed`, `ended`, `restored`, `removed`, `kept`: `rule_id` and
  `version`. Paused resumes; ended/removed restores. Removing retains all actuals
  and records every covered payment as suppression evidence. Keep records the
  owner's separate answer and settles the latest review proposal.
- `skipped` and `unskipped`: `rule_id` and `version`. `skipped` moves an active rule
  without a bill one due date on. `unskipped` undoes the last skip that stands; the
  snapshot's `skipped` names its date while that is possible. Both are refused for a
  rule with a saved bill or one that is not active.
- `{"action":"catch-up","rule_id":"…","version":"…"}` moves one stale rule past its latest
  payment. Omit `rule_id` (and `version`) to catch up all rules in one commit.
- `{"action":"backfill"}` makes all qualifying historical rules in one commit
  with `origin.kind: history-pass`. Suggestions remain proposals. A no-op writes
  and commits nothing.

Every operation with a `rule_id` except `made` (bills included) requires the
`version` the owner saw: a missing one is refused with HTTP 409 "The rule version
is missing; reload it" and a stale one with "The rule changed; reload it", before
anything changes.

Page operations may carry `client_time` and `client_zone`; their local calendar
date supplies creation/removal dates. Browserless commands use the date in the
ledger's home time zone (`timeZone` in `ledger.json`, else the server's).

## CLI

The installed server Python environment supplies the shared dependencies. Select
the ledger before changing directories; `--root` is also supported before the
subcommand. Read commands take the lock too. Examples:

```sh
make rules ARGS='list'
make rules ARGS='match "Willow membership 20 EUR" --today 2026-11-01 --currency EUR'
make rules ARGS='operations /tmp/rule-operation.json --op-id 0123456789abcdef0123456789abcdef'
make rules-backfill
make rules-catch-up
```

The underlying entry point is `scripts/ledger/rules.py`, with `list`, `match`,
`operations`, `backfill`, `catch-up`. All return JSON. Write commands accept
`--op-id` for durable retry. They never invoke an adapter or model. The 0 → 1
upgrade prints the stale-rule count and catch-up command but changes no rule.
`backfill` and `catch-up` take no rule ID or version: they act on the current rules under the ledger lock.
An `operations` file is a raw body and needs `version` like the API.

## Audit and format

In ledger format 2 ([STORE.md](STORE.md)) every rule holds `lifecycle`, `amount`,
`origin` (`kind`, `words`, `entry-ids`, `came-back`) or null, `created`, `removal`
(`date`, `entry-ids`) or null, `bill` or null and `schedule` with `interval` and
`anchor-day`. Each actual entry holds `rule: {id, occurrence}` or null. Origin/removal IDs and actual links are checked
against the store. Preferences have a closed schema.

Version-1 draft audit events optionally add `usual_payment` (rule_id, occurrence,
request_hash, estimated, update_rule, another_anyway, remember_account) and
`rule_changes` (id, before, after). Queue saves also record the owner's rule answer
in `questions`. This captures the addition and rule changes in
one line and one commit. Standalone `kind: rule` events require `rule_action`,
`request_id`, `request_hash`, `rule_changes`; they may include `rule_id`, `undoes`,
`reversal_id` and local save context. Actions are made, edited, paused, resumed,
ended, restored, removed, kept, catch-up, backfill, skipped, unskipped. A skip's
`rule_changes` keep the skipped date; Undo is derived from them, not stored on the rule.

`kind: rule-review` events require `rule_id`, `rule_verdict` (confirm or
propose-removal), `reason` and `reviewer`. They never authorize an edit. The owner's
Remove/Keep is a distinct rule event. Existing audit lines are untouched. Draft
recovery and operation receipts live under ignored `drafts/`, outside the store.

## Dashboard

Forecast has Overview and Rules views (`forecast/?section=rules`). Rules shows
native amounts, full payment/category, cadence, next due, last paid, lifecycle and
weekly-review state. Live Rules keeps the previous list visible and retries while it
refreshes after commits or at midnight. The built host snapshot is read-only.
Simple two-posting rules have amount/account/destination fields. **Split or convert**
opens the full postings, and rules with several postings or a conversion open there:
accounts, signed amounts, currencies and total or per-unit costs. The amounts must
balance before saving. **Sources** lists where the rule's amount and dates come from:
a file filed with one of its payments, or a short description. Attach a new file to a
payment first. A file cited by a rule stays filed when its payment is deleted.
Lifecycle actions and new rules use the same checked
operation API. Dismissing a suggestion uses `removed` with its proposed `rule`
and no `rule_id`; the server recomputes the current suggestion and retains a
removed rule with suppression evidence, so a reload does not bring it back.

Add guesses a rule under the words. A rule's name is its description and its
destination's last name. A word is distinctive when no more than two rules' names use
it and it names no category group (an `Expenses` segment with accounts under it),
account kind or paying account. A guess needs two shared distinctive words, or one
with the rule's amount (within 10%). The paying account only ranks guesses; most
payments share it. One distinctive word alone is only a quiet suggestion ("Is this
your …?", `suggestions` in `/api/rules/match`) that opens the card when chosen;
shared words alone suggest nothing. A rule whose name has no distinctive word but two
or more shared ones is a guess when its whole name is typed. While a card shows, its one primary action
takes Continue's place in the save bar. The bar names the payment or says what is
still missing; pressing that text goes to the missing control. On a fixed-amount card
Continue moves to the card as "Send to the agent instead"; a varying card needs Not
this first. Not this only records `declined_rules` on the editing draft and hides that
guess. It never submits a payment or invokes an agent. Live matching owns the choice;
the built snapshot mirrors matching for instant display. Add as usual supports a
payment date, changed amount with either scope, missing payer, remembering that payer,
duplicate-period override, receipts and planned conversion. Completed draft receipts
supply next due, automatic-rule removal/editing and paused-match choices. These cards
are independent of Add's current two-panel layout.

Weekly review shows rule-removal proposals under **Queue › Needs you**. Open the
linked rule and choose **Remove** or **Keep**. See [weekly review help](../review-dashboard/server/WEEKLY-REVIEW.md#needs-you).

A weekly review batch holds outcome verdicts
`{line, verdict: ok|issue, note}` and rule verdicts
`{rule, verdict: confirm|propose-removal, reason}`. Every rule verdict
names an existing rule and needs a concrete reason. The save
appends verdicts only. It never changes rules or entries. Owner Remove/Keep
is a separate rule-operation line. Both review kinds are excluded from
`list --unreviewed`; rule-operation outcomes remain included until reviewed.

The built snapshot also derives review state and paid periods from the append-only
audit: undone payments/reversals cannot appear as paid, and an owner's Keep/Remove
answer survives offline viewing. A completed payment's paused-match prompt is
settled by its subsequent audited Resume/Keep answer, including after a reload.

## Varying recurring rules and saved bills (6f B)

A rule may have `"amount": "varies"`; absence means fixed. Only balanced simple
two-posting payments in one currency with one paying account can vary. Costs,
split postings and assertions are refused. Automatic detection and matching
rank/tolerance remain unchanged. Existing rule notes remain untouched.

A past purchase in another currency qualifies when the expense records its
conversion to the currency of the single paying account. Use the amount actually
debited from that account. A split, a balance assertion, an investment conversion
or a debit in another currency stays outside this calculation. This does not
change which payments can be linked automatically.

The estimate is stored in the postings. The payment effects compute
the exact decimal median of the latest three payments (or all available payments;
none keeps the existing amount). Two payments can give a midpoint with an
extra decimal place. This is valid for an estimate. The reviewer sees the
calculated amount and the sample size. A proposed variable amount that saving
would overwrite is refused. Explicit links count; older unlinked history
requires the same main category, payer, commodity and shared payee words. Entries
linked to another rule and explicitly undone payments are excluded. No amount
tolerance excludes an outlier. Link, correction and switching to Varies call the
same service in the checked transaction. Part C can call it with its final actual
set for Delete and Restore; those operations are not added here.

A rule's `bill` is `{amount, received, pay-by, occurrence, evidence}` or null.
Amount is a positive decimal string in the rule's currency; dates are calendar dates
and `pay-by` may be null. Occurrence must be the rule's current occurrence.
`evidence` lists the filed bill paths.
Saving a bill leaves actual entries, totals and the schedule unchanged. The
hledger generator emits one bounded daily periodic rule at `pay-by` (otherwise
`occurrence`) and continues the main estimate from the following occurrence.
The dashboard forecast expands the same dates. A clamped multi-month cadence uses
unbounded calendar phases when needed to keep all main dates after the bill. Even a pay-by date after the following
occurrence does not consume that following estimate.

`POST /api/drafts/{id}/bill` requires `rule_id`, `version`, `stamp` and `amount`.
It accepts an optional `date` (received),
`pay_by`, `amount_anyway`, `client_time` and `client_zone`. The draft ID is the
operation ID. Its files use ordinary evidence filing/compression. The FIFO runs
`operate` under the ledger lock, with the strict checks, as one save.
Identical retries recover the same bill result even after it is paid; changed
payloads are refused. Completed bill items expire like
other completed drafts, without expiring the stored bill.

The CLI uses the same `operations` command with `action: bill-saved`, `rule_id`,
`version`, `bill`, optional `text`, `amount_anyway` and local context; sources must already
exist in the ledger. `action: bill-removed` removes a saved bill and retains its
filed evidence. `edited` accepts `amount: varies` or `amount: null` (fixed);
remove an existing bill before switching to fixed or changing its occurrence.

The usual-payment endpoint requires an explicit amount for Varies unless a bill
is saved. With a bill, its exact amount and occurrence own the payment; paying it
clears the bill, retains sources on the entry, advances exactly its recorded
occurrence and recomputes the median. An early or late payment date does not
repeat that occurrence or skip the following estimate. Corrections retain the
saved bill’s occurrence, including when the payment date crosses a month. Delete restores the saved bill and recomputes the estimate; Restore pays it again and recomputes the estimate.
Varying payments keep their exact typed or billed decimal amount. Their
`update_rule` choice applies only to the day, and the estimate is still the
median. For fixed rules, a changed amount in the paying currency sets the payer to
that amount exactly. The server scales and rounds the other postings in their
currency's minor units. The largest share in each settlement currency takes
the rounding remainder, with ties going to the first such posting in rule
order. If that would reverse a posting's sign, the remainder carries to the
next largest share. An amount too small to leave something for every posting is
refused.

An amount above twice the highest or below half the lowest of the last six
payments returns structured HTTP 409 `{kind: amount_check, amount, min, max,
currency}` until `amount_anyway: true`. Equality at either boundary is allowed.
Six payments reflect recent variation. The wide range accommodates normal
swings and asks for confirmation only when the new amount is far outside it.
Acceptance records the doubt in the audit and commit. It does not change the
matching tolerance or permanently block saving. With no history there is no check.

Version-1 `kind: rule` adds `bill-saved`, `bill-removed`, `bill-paid` actions,
optional `bill` and `amount_check`. Bill events retain typed words, evidence and
doubts. Paying appends its bill event in the same save as the existing
addition audit. Rule changes retain complete before/after snapshots. Existing
audit lines remain valid.

Add shows about/estimate values and requires Paid or Bill only, neither selected
by default; no-amount estimates cannot be added. That choice names the one action:
Save bill, or Paid with the amount. Saved bills offer one payment
action. Rules shows bill status/pay-by or the estimate and recent range. Its
editor switches fixed/varying mode and charts up to 12 payments, highlighting the
three used for the estimate with existing chart tokens. Forecast badges exact
bills and marks varying estimates/ranges separately from variable spending.

## Delete and Restore

A filed card statement covers its members, including purchases dated before its
period, so Delete is refused for them. Restore is refused while a card statement
covers the payment date, from its earliest member through its end, or a bank
statement covers it with its period or confirmed balance. A card's billed total is
not a confirmed balance on its closing date; see [statement readers](READERS.md).

Payment removal uses the shared retention service (`make retention`), with the
ordinary FIFO, ledger lock and strict checks.
A deleted linked payment returns the rule to the due date it had before the payment, unless
later payments have passed it ([details](#choose-which-due-date-a-payment-covered)). A paid
saved bill returns with its evidence, unless the rule stays past its due date. Restore pays
the same occurrence and clears that bill. If another payment is linked to that due date by
then, Restore brings the payment back without its link; the Trash page, the result
(`covered_dates`) and the saved message say so.
Both call `recurring.recompute_estimate` on the final actual entries, excluding
entries in Trash. Historical reversal audit records remain valid and continue to
exclude their original/reversing entries from payment history. There is no current
reversal operation or reversing-entry command.

Above 1100 px Rules is a table with resizable columns, and its headings sort it. Below
that each rule is a card, and two selects sort them. Rules can be sorted by Next due
(default), Name, Amount, Paying account, Schedule or Last paid, in ascending or
descending order. `sort=due|name|amount|account|schedule|paid` and
`direction=asc|desc` preserve the choice in the URL. Changing the order
replaces the current history entry, so keyboard selection does not add Back steps. Schedule
orders by how often a rule repeats, then its day of the month. Rules with no payment come
last under Last paid. Amount orders currency groups
first, then native amounts within each group; saved bills use their exact amount
and varying rules use the stored median. Multi-currency rules compare their sorted
currency lists before their respective amounts. Suggested rules retain their own
order. A `#rule-<id>` link scrolls to and focuses the rule independently of sorting.

## Regular investment contributions

A rule's destination is its positive main `Expenses:` postings or positive postings
into accounts declared with `kind: investment`. Expense fees, taxes, discounts and
rounding remain ancillary; investment account names do not use that exclusion.
The payer is still exactly one bank, card, cash or wallet account. Transfers
between those paying accounts are not candidates, even with subscription words.
Investment account metadata is required: an account's path alone does not make it
an investment.

Contributions use the same conservative detection, suggestions, suppression,
removal memory, payment linking and calendar advancement as expenses. Ordinary
Add, hand finish, statement Apply (card and balance-style), and Add as usual link
the unique matching investment rule in their checked transaction. Statement Apply
only links entries it creates. Every existing entry retains its link or absence of
a link, including a declined guess or a correction that removed a link. Apply
never creates rules; ordinary additions and explicit history detection still do.
Statement audit lines retain the rule changes; paying a saved bill also records
its bill-paid event with the filed statement and doubts.

A statement payment consumes a unique saved bill only when its payee, simple
payment signature, currency and exact amount fit. The bill's recorded occurrence
owns the payment, including an early or late payment date. It clears the bill,
retains its evidence, advances that occurrence and recomputes a varying estimate.
Ambiguous bills or a payment that does not fit remain unlinked with the rules
unchanged; they never prevent filing the statement.
The agent answer and prompt are unchanged: the server owns the rule link.

The Rules editor offers expense categories and investment destinations; the field
reads “Invest in” once an investment is chosen. Simple contributions in the paying currency support fixed amounts,
Varies, the median estimate and unpaid bills. An investment in units or another
currency is edited as full postings with a cost. Rules displays and sorts costed unit contributions
by their money cost; Add as usual scales from that same money amount. Investments in another currency are
not offered as a simple destination.

Rules labels contributions as money set aside. Rules and Forecast keep showing
contributions when the optional holdings view is disabled: cash still leaves the
paying account. The setting controls the holdings view, not those commitments.
Forecast's Money set aside figure is the sum of the
upcoming contributions in the selected currency and month; Cash still needed
(or Cash needed for a future month) adds those contributions to upcoming spending
commitments and the selected variable estimate. This is a payment budget, not a
bank balance projection. Recorded spending, the spending chart and comparisons,
category totals and the variable-spending estimate exclude contributions.

Every forecast item publishes its contribution amount explicitly, including zero
for withdrawals and other non-contributions. A salary split retains its income
label and full salary headline; only its investment portion counts as set aside.
A withdrawal adds nothing to set-aside or cash needed. Costed destinations consume
funding before foreign fees are allocated, so principal is never spending or
counted twice in cash needed.

Within Forecast's current month and twelve following months, each active rule
expands from its own stored next date. An unrelated later recorded entry cannot
hide an unpaid occurrence. Recorded-through dates and remaining variable estimates
still follow the existing per-currency calendar rules; recorded spending is unchanged.

The format 2 rule shape is unchanged; existing investment rules work without a
migration or upgrade command.
