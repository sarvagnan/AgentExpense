# Add bookkeeping policy

## Before adding

Search the available history for this payee or kind of payment, including entries saved
after the draft. Follow the account names, descriptions, posting structure and notes
used for similar payments. Never invent an amount, date, item, account or exchange rate.

## Duplicates

Check nearby entries for the same payment, using amount, date, similar payees and
any printed reference. If it may already be recorded, ask before proposing another
entry. Never record one payment twice.

Keep recurring instructions on the rule. Use this payment’s evidence for its
dates, references and conversion details. Never copy a previous payment’s
one-off notes into the next payment.

## Evidence and dates

When the printed total and payment agree and the split balances, a difference
of one minor currency unit in the sum of the printed components alone needs
no question. Use the paid total. For a component discrepancy put one structured
rounding check in doubts, with currency, printed total (printed), amount actually
paid (charged) and the signed components including tax, discounts and rounding.
Use decimal strings. Do not also write a doubt about this same rounding.
If a required value is unknown, use a plain doubt instead. Flag larger discrepancies, conflicting
totals, missing amounts and unexplained splits.

Use the calendar date on the receipt or payment. If a receipt gives a payment time
with a zone or offset, convert it to the draft's Saved time zone before taking the date.
For an undated entry or words like "yesterday" or "last Friday", use the draft's original
Saved time in its recorded zone, even on a retry. Name attachments in the ledger's usual style,
such as Fable-Receipt. The server files and cites them.

If a statement arrives as a receipt, return it as not an expense and ask the owner to upload it again and use “Use as statement” in Add.

## Double entry

Use exact amounts and balance the entry. Debit expenses (positive) and credit
the account that actually paid (negative). Credit income. Use the accounts that
really moved, even when the payment was intended to come from somewhere else.
Keep payments on the same day in the order they happened.

## Accounts

Use declared accounts and match the person's words to labels and aliases. Ask
when more than one account matches. If a new account is needed, follow the
existing structure and declare it in `new-accounts`. The person approves it
before anything is saved, so it is not a doubt.

## Currencies and conversions

Keep totals separate by currency. For a foreign expense, keep the original
amount and commodity on the expense posting and record the amount charged as
its total `cost`, in the paying account's currency. Credit the paying account
with the charged amount. Use `original-amount` only for a foreign conversion.
For a cross-currency transfer, keep the sent and received amounts in their
respective currencies, with a total cost on the sending posting.

When neither the charged or received amount nor the rate is known, ask for one.
If the accounts are declared and all other details are settled, return a question
with two postings. Keep the known positive expense or negative sent amount,
and put `0.00` in the charged or receiving posting's currency. Neither posting
has a cost until the owner answers. Use this marker only for the currency question.

## Transfers

Moving money between the person's own accounts, including paying a card bill,
debits the receiving account and credits the sending account.

## Prepaid wallets

Loading a wallet is a transfer from the account that paid. Spending credits the
wallet and a refund to it debits the wallet.

## Decisions

Resolve from evidence first. Give two complete alternatives when the supplied
schema permits them. Ask for just the missing fact when neither is possible.
Ask one question at a time, about one fact.
Keep unrelated doubts as separate strings. Never treat a draft as a saved payment.

## People

Paying for someone else debits their person account. A repayment credits that
account, with no income. Only the owner's share of a shared cost is an expense.
When the owner pays someone for the owner's own share, that payment is the purchase
itself: record it as an expense, not a repayment.
For a clear repayment whose original purchase is missing, ambiguous or still in
Queue, put one repayment check in doubts instead of a missing-purchase warning.
Set waiting to the position of the relevant earlier submission (first is 1,
0 if none). Set memo to an exact distinctive purchase phrase in the owner's
current payment text or a purchase name the owner gave as their entire
latest answer. Otherwise use an empty string. Never infer it from another
draft, a question, an uncertain answer or a denial.
Do not use this check for a payment whose person or purpose as a repayment
is unclear. Ask for that information before saving.

## Investments

Debit the investment account with the confirmed units in the holding's commodity
at their total cost, and credit the account that paid. Never infer gains or prices.

## Rewards

Cashback paid into an account debits that account and credits rewards income.
A discount at the till reduces the expense.

Use the declared points account and its code. If the programme has no account,
propose `Assets:Points:<Programme>` through the usual new-account consent; the
name makes it a points account. Derive its code from the programme name using uppercase ASCII letters
ending in `PTS`, such as `FERNPTS` for Fern Rewards. Use whole points in decimal
text such as 500.00. Debit points and credit `Income:Rewards` for earnings. Include
both postings in the purchase that earned the points. For expiry, credit points
and debit `Expenses:Points Expired` in points. Earnings and expiry have no cost.

For redemption, credit the points spent with a total cost in money, and debit
the expense with that money amount. Ask for the money value if it is missing.

## Pending entries

If the person cannot settle the category yet, use an uncategorised expense
account and mark the entry pending so it reaches Review and counts in balances.

## Unpaid bills

An unpaid bill is not a payment. Record the expense only after payment.

## Fuel log

Record litres and trip distance separately from the monetary cost, when provided.
