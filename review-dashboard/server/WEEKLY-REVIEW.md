# Weekly review

In **Settings › Weekly review**, turn on **Run a review every week** and choose a
weekday. The default is Monday. The server uses its own local calendar and starts
when the worker is idle. If it misses a week, it catches up on the latest due week.
Add and other work take priority between review steps. You can select **Review now**
in **Review › Weekly review** even with the schedule off. If a run stops, use its
**Retry** or **Retry summary** button to continue from saved progress.
You can save edits and change review settings while the reviewer is thinking.

**Settings › Agents & models** shows the reviewer’s adapter, model and effort.
By default it uses the same profile as Add. Choose an [approved alternative](../../docs/WEB-SETTINGS.md#agents-and-models)
and use **Preview → Save and apply**. The next reviewer call uses the new
selection. Calls already running can finish and completed batches remain
recorded. If the operator edits `reviewAgent` in the server’s `local.json`,
restart the service to apply that file change. For setup and sign-in, see the [adapter guide](../../docs/ADAPTERS.md#weekly-reviewer-profile).

## Waiting for a usage limit

Your answers stay in Queue. You do not need to send them again. If you
[set up fallbacks](../../docs/WEB-SETTINGS.md#when-a-model-runs-out-of-usage),
Review tries them in order when the provider reports exhausted usage.
A different reviewer rechecks the unfinished batch's evidence and stays
with that batch while available. Completed batches stay complete. The
next batch can return to the primary.

If there is no available alternative, Queue shows the earliest retry.
When the provider gives a reset time, the reviewer waits until then to check again.
Otherwise it waits 15 minutes, then 30 minutes, then an hour between checks.
If the check itself hits the limit, Queue shows the next retry time.
A retry checks whether work can resume. It does not guarantee a reply.

## Resuming a large review

Large batches, including linked changes without a statement, are checked in
passes of up to six evidence pages. Each pass has its own normal
review deadline. A pass is saved only after its required sources and cursor pages
have been read and its concise findings have passed validation. Add and other
queued work can run between passes. The final reviewer reads the ledger history
once, compares it with the saved findings and writes one batch verdict.
Evidence passes alone do not mark any audit line reviewed or change any expense.

If a run reaches its deadline, use the ordinary **Retry** button. Completed
batches and validated evidence passes survive Retry and a server restart. This
also works for a statement batch that failed before upgrading to this version;
there is no need to close the run or start another review. A changed source,
committed snapshot or reviewer profile invalidates its saved evidence passes and
checks that batch again. Concerns, unavailable sources and omitted evidence must
remain issues in the final decision. Keep the run's ignored ledger-local
`drafts/weekly-review/` folder until recovery finishes.

For spreadsheet evidence, the reviewer checks filed statement rows when
available. Other XLS and XLSX files are read as cells with sheet names and
addresses. Large workbooks can span several evidence passes. Unreadable files
still need attention.

## Checks on newly saved entries

Review checks the receipt's printed components separately from the amount paid.
If the split balances and the printed total matches the payment, a one-unit
difference in the smallest currency denomination goes into history. A different
total or another doubt still needs attention.

When an earlier purchase is waiting in Queue, Review can defer a repayment
question for up to one day. Saving, discarding or failing the purchase prompts
another check. Only saved entries count toward balances. An automatic match
requires a unique share for the person, amount and currency, the same date
and a distinctive phrase in both submissions and the saved purchase description.
Review reconstructs this history from the saved inputs. It leaves both entries intact.

If you recorded the other person's share when you paid, select that purchase
to confirm the repayment. You do not need to split it again.

If you recorded the whole cost as your own, open **Match repayment** from the
saved repayment, Explorer, Review or its Queue finding. Choose one or more
confirmed purchases on or before the repayment date in the same currency.
For each item enter the amount the person repaid. For example, for a repayment
of 35 you could select 30 of a 50 ticket and a 5 fee. Your spending falls by
35 on the original purchase dates. The remaining 20 stays yours. The payment
amounts, accounts and evidence stay in place.

You can save once the shares exactly cover the repayment. The app moves the
selected amounts to the person's account and groups the entries. Review checks
that the group balances. In Queue, confirm which finding this resolves and
use **Apply and resolve** to close just that finding in the same save.

Already linked entries, possible duplicates and complex purchases such as
currency conversions need a separate check. If none fits, use **Add details**
or **It was for something else** to send an explanation for the next weekly
review. You can run it immediately with **Review now**.

## Needs you

Open an expense in **Queue › Needs you** to see what the reviewer is asking you
to decide. The heading links to the ledger entry and shows its date, amount and
payment account. Reviews of rules link to the rule by name.

A confirmation shows the exact fact you are accepting. Confirming closes the
finding immediately, records your decision and leaves the payment unchanged.
The app checks the affected records again when you click. To give a different
explanation, choose **It was for something else** and send an answer.

If only an invoice number needs moving, **Move to invoice numbers and close**
preserves existing numbers and clears the payment reference. Choose **This is
a payment reference** to confirm the existing number, or **Edit entry**
to check both fields. Each action is independent of another reviewer call.

While a preview is being repaired or refreshed, the saved record stays unchanged.
The reviewer can refresh a proposed edit after an unrelated note or description
changes. The new preview still needs approval. If a reply fails repeatedly, find
it under **Couldn’t finish**. Retry reuses the saved answer and files.

When a run includes a save and later changes to the same expense, the reviewer
checks them together, records a verdict for each change and combines concerns
into one finding.
If earlier runs left several findings for the same expense or rule, they share
a card. This includes a separate confirmation for one expense. Each finding
keeps its own question, evidence, conversation and actions.

Queue counts review cards and findings separately. One card can hold a date
question, a receipt correction and a decision about the next renewal. The
attention count includes other Queue work and counts each card at most once.

A finding shows the latest answer, what still needs deciding and whether a
checked change is available. Sending a message retires the previous proposal.
If an edit fails validation, the reviewer gets one repair attempt. If the edit
still fails, **Retry edit** asks for a new proposal with the prior answer and
evidence. **Edit entry** opens the normal editor with the finding for context.
A finding about an earlier review decision can show a payment for context.
The reviewer can explain that decision but cannot use it to change the payment.
Choose **Edit entry** if the payment needs correcting. After a manual edit,
check the result and close the finding separately.

**Why this change** shows the reviewer's explanation next to a proposed edit.
Use **Show full reply** for a longer explanation. Conversation retains the
original messages.

Use **Wait for evidence** when a document is missing. The finding stays open.
The reviewer skips it in subsequent carry-overs. When every finding on a card
is waiting, the card moves to **Waiting for evidence**. Send a file with
**Answer** or choose **Resume review**. A newly linked statement or updated
evidence can also bring the finding back. Verify the source before closing it.
Waiting is saved with the weekly review state in the ledger’s drafts folder.

**Review saved numbers** opens the entry editor when an older receipt reading
supplied the reference. Check the printed label. If it identifies an order or
invoice, move it under **Payment and order numbers**. You can restore the saved
numbers before saving. This manual edit leaves the finding open.

Each finding shows up to three actions, the recommended one first, with a line
saying what each does. The rest are under **Other ways to settle this**.

- **Approve and save** saves the displayed changes and closes that finding.
  Review a date, account or payment split in the editor. A note or reference
  change on a recurring payment can be approved here when the renewal stays
  unchanged. **Approve rule change** changes the forecast separately.
- **Choose a change** shows two checked alternatives for one finding. Compare the actual changes and save one, or keep the
  current record. This closes the finding without an agent call. An option
  that needs more checks opens in the editor. After a new answer or a change
  to the evidence, check the latest proposal before saving.
- **Approve and save both**, or all, saves a change that covers several records, such as a
  payment and the balance check recorded with it. The card shows each record
  before and after. All of them are saved together or none are.
- **Change together** appears when the reviewer could not prepare an edit. Choose
  one detail for the records of the finding, check the preview and save. For a
  date it can also move the balance check recorded on the same day.
- **Approve and close both** is optional when two findings propose the same
  checked change on the same version using the same evidence. The app saves
  once, then verifies the match before closing the second finding. If this
  last step fails, the saved correction stands and the other finding stays open.
- **Refresh proposal** asks for an updated preview if the record changed.
- **Edit first** opens the normal editor with the suggestion filled in. Save to
  apply your edits and close the finding. Leaving the editor keeps it open.
- **Keep as is** or **Keep and close** closes just this finding and preserves
  the saved values. **Keep all as is** records a separate verdict for each
  finding. It is hidden if any finding is waiting for evidence or a reply.
- **Answer** sends text, a supporting file or both. The finding moves to
  **In progress** while the reviewer checks your answer. If it confirms that
  the existing entry already matches your answer after reading the entry and
  its evidence, the finding closes. The conversation stays in the audit
  history and the saved payment stays unchanged. Requests for explanation
  cannot close a finding. Otherwise the reply identifies the missing fact
  or file, offers a change for approval, or leaves the decision with you.
  Buttons marked as replies send the suggested text to the reviewer.
  A question without suggested answers still accepts a written reply.
- **Explain more** asks what the reviewer is unsure about, what evidence it
  checked, what each choice would change and what it recommends. Add an
  optional question about a specific point, or ask for a fresh suggestion.
  If the reply couldn't be used, choose **Retry**.

A reviewer can send ten replies per finding in the server's local week. Ten
rounds should be enough to clarify an expense. At that point, choose **Keep as
is**, edit the entry, or wait until next week to continue. The reviewer can open
evidence linked to an entry in the reviewed revision, including filed statements and files attached
after the original save. Each source can be up to 25 MiB. Up to 20 prepared
visuals totalling 16 MiB keep each batch's model request bounded.

For a proposed rule removal, open **Rules** from the item and choose **Remove**
or **Keep**. A review verdict by itself makes no financial change.

## Reports

**Review › Weekly review** shows progress, the period checked, the reviewer and
past runs. A completed report groups what checked out, decisions still needed
and patterns the reviewer noticed. Use the numbered links to open the relevant
items. Questions from earlier weeks keep their original Queue items and history.
Share a pattern from the report with whoever maintains your app or bookkeeping
policy if you want to follow up on it.

## Hand changes

**Who made this change?** in **Queue › Needs you** asks about a terminal change
whose author was never recorded. Open the change and choose **You** or **An agent**
based on who made it. The dashboard records your answer in Change history and
includes the change in the next review. If history needs checking, the Queue item
shows the problem it found.
