import { retryWrite, writeSnapshot, type DirectWrite } from "./live/direct-writes";
import { useActionGuard } from "./live/interaction";
import {
  useRetainedState,
  clearRetained,
  retainedSnapshot,
  hasRetained,
} from "./live/retained-state";
import { ActionFeedback } from "./live/pending-actions";
import { useEffect, useRef, useState } from "react";
import { dashboard } from "./data";
import { localDate } from "./date-time";
import {
  Dialog,
  Icon,
  money,
  dayLabel,
  evidenceHref,
  monthLong,
  useDocumentScrollLock,
} from "./ui";
import { AccountField } from "./live/account-field";
import {
  complexRule,
  mainPostings,
  payer,
  varyingDetails,
  ruleDestinations,
  unbalancedAmounts,
} from "../scripts/recurring-ui.mjs";
import { type Rule, type RulePosting, useRuleOperation } from "./live/rules-api";
import type { ReviewLink } from "./review/weekly-api";
import { SuggestionBanner } from "./review/suggestion-diff";
import { accountFieldLabel } from "./account-labels";
const metadata = () => dashboard.meta.accounts;
// Match the store check's Unicode word boundaries and case folding.
const nextOccurrenceNote =
  /(?<![\p{L}\p{N}_])(?:next (?:forecast )?(?:payment|renewal|contribution|due)|forecast starts)(?![\p{L}\p{N}_])/iu;
const withDecimals = (amount: string) => {
  const text = String(amount).trim();
  return !text || text.includes(".") ? text : text + ".00";
};
const completePosting = (p: RulePosting) => ({
  ...p,
  amount: withDecimals(p.amount),
  commodity: p.commodity.trim(),
  cost: p.cost
    ? { ...p.cost, amount: withDecimals(p.cost.amount), commodity: p.cost.commodity.trim() }
    : null,
});
const isAmount = (text: string) => /^-?[0-9]+(\.[0-9]+)?$/.test(text) && Number(text) !== 0;
export function RuleEditor({
  rule,
  onClose,
  onSaved,
  review,
}: {
  rule?: Rule;
  review?: {
    link: ReviewLink;
    baseline: Rule;
    form: Rule;
    explain: (question: string) => Promise<boolean>;
  };
  onClose: () => void;
  onSaved: (unchanged?: () => boolean) => void | Promise<unknown>;
}) {
  useDocumentScrollLock();
  const guard = useActionGuard();
  const accounts = metadata(),
    payments = Object.keys(accounts).filter((a) =>
      ["bank", "card", "cash", "wallet"].includes(accounts[a].kind || ""),
    ),
    categories = ruleDestinations(accounts);
  const complex = !!rule && complexRule(rule, accounts),
    main = rule ? mainPostings(rule, accounts)[0] : null,
    pay = rule ? payer(rule, accounts) : null;
  const formKey = `rule-${rule?.id || "new"}-${review ? review.link.review_suggestion_id + "-" : ""}`;
  const [description, setDescription] = useRetainedState(
      formKey + "description",
      rule?.description || "",
    ),
    [amount, setAmount] = useRetainedState(formKey + "amount", main?.amount || ""),
    [account, setAccount] = useRetainedState(formKey + "account", pay?.account || ""),
    [category, setCategory] = useRetainedState(formKey + "category", main?.account || ""),
    [every, setEvery] = useRetainedState<"month" | "year">(
      formKey + "every",
      rule?.schedule.every || "month",
    ),
    [interval, setInterval] = useRetainedState(formKey + "interval", rule?.schedule.interval || 1),
    [date, setDate] = useRetainedState(formKey + "date", rule?.date || localDate()),
    [anchor, setAnchor] = useRetainedState(
      formKey + "anchor",
      rule?.schedule["anchor-day"] || Number((rule?.date || localDate()).slice(8)),
    );
  const [mode, setMode] = useRetainedState<"fixed" | "varies">(
    formKey + "mode",
    rule?.amount === "varies" ? "varies" : "fixed",
  );
  const originalNotes = rule?.notes?.join("\n") ?? "";
  const [notes, setNotes] = useRetainedState(formKey + "notes", originalNotes);
  const noteLines = notes === originalNotes ? (rule?.notes ?? []) : notes ? notes.split("\n") : [];
  const invalidNote = nextOccurrenceNote.test(notes.replace(/[İı]/g, "i"));
  // The full postings replace the simple amount, account and category fields when set.
  const [rows, setRows] = useRetainedState<RulePosting[] | null>(
    formKey + "postings",
    complex ? rule!.postings : null,
  );
  const full = !!rows,
    postingRows = rows?.map(completePosting) ?? [];
  const savedSources = rule?.evidence ?? [];
  const [sources, setSources] = useRetainedState<string[]>(formKey + "sources", savedSources);
  const [newSource, setNewSource] = useRetainedState(formKey + "new-source", "");
  const allSources = [...new Set([...sources, newSource.trim()].filter(Boolean))];
  const fields = [
    "description",
    "amount",
    "account",
    "category",
    "every",
    "interval",
    "date",
    "anchor",
    "mode",
    "notes",
    "postings",
    "sources",
    "new-source",
    "version",
  ].map((key) => formKey + key);
  const [baseVersion, setBaseVersion] = useRetainedState<string | null>(
    formKey + "version",
    rule?.version || null,
  );
  const [explanation, setExplanation] = useState("");
  const [question, setQuestion] = useState<string>();
  const [keptOnOpen, setKeptOnOpen] = useState(() => hasRetained(fields));
  const stale = !!rule && !!baseVersion && baseVersion !== rule.version;
  const close = () => {
    clearRetained(fields);
    onClose();
  };
  const discard = () => {
    setKeptOnOpen(false);
    setDescription(rule?.description || "");
    setAmount(main?.amount || "");
    setAccount(pay?.account || "");
    setCategory(main?.account || "");
    setEvery(rule?.schedule.every || "month");
    setInterval(rule?.schedule.interval || 1);
    setDate(rule?.date || localDate());
    setAnchor(rule?.schedule["anchor-day"] || Number((rule?.date || localDate()).slice(8)));
    setMode(rule?.amount === "varies" ? "varies" : "fixed");
    setNotes(originalNotes);
    setRows(complex ? rule!.postings : null);
    setSources(savedSources);
    setNewSource("");
    setBaseVersion(rule?.version || null);
    clearRetained(fields);
  };
  // Buttons change these fields without a change event, so they record the edit themselves.
  const touched =
    <T,>(set: (value: T) => void) =>
    (value: T) => {
      guard.touch();
      setBaseVersion(baseVersion);
      set(value);
    };
  const saveTicket = useRef<number | null>(null);
  const op = useRuleOperation(
    () => onSaved(() => saveTicket.current !== null && guard.unchanged(saveTicket.current)),
    rule?.id || "new",
    !!rule || hasRetained(fields),
  );
  const chartRule: Rule | undefined = rule
    ? {
        ...rule,
        varying:
          rule.varying ||
          varyingDetails(
            rule,
            dashboard.transactions.map((e) => ({
              ...e,
              status: e.status === "Cleared" ? "confirmed" : e.status,
            })),
            accounts,
          ),
      }
    : undefined;
  const recent =
    chartRule?.varying?.history
      .slice(0, 3)
      .map((p) => Number(p.amount))
      .sort((a, b) => a - b) || [];
  const preview =
    mode === "varies" && rule?.amount !== "varies" && recent.length
      ? (recent[Math.floor(recent.length / 2)] + recent[Math.floor((recent.length - 1) / 2)]) / 2
      : Number(amount);
  const compatible =
    accounts[category]?.kind !== "investment" ||
    accounts[category]?.currency ===
      (accounts[account]?.currency || dashboard.meta.ledger.defaultCurrency);
  const priced = postingRows.every(
    (p) =>
      isAmount(p.amount) &&
      !!p.commodity &&
      (!p.cost || (isAmount(p.cost.amount) && !!p.cost.commodity)),
  );
  const leftOver = full && priced ? unbalancedAmounts(postingRows) : [];
  const valid =
    !invalidNote &&
    (full
      ? priced && !leftOver.length && postingRows.length > 1 && postingRows.every((p) => p.account)
      : compatible) &&
    !!description.trim() &&
    !!date &&
    Number.isInteger(interval) &&
    interval > 0 &&
    anchor >= 1 &&
    anchor <= 31 &&
    (full || (Number(amount) > 0 && !!account && !!category));
  const latest = useRef("");
  latest.current = JSON.stringify([
    description,
    amount,
    account,
    category,
    every,
    interval,
    date,
    anchor,
    mode,
    notes,
    postingRows,
    allSources,
  ]);
  async function save() {
    const submitted = latest.current,
      ticket = guard.begin();
    saveTicket.current = ticket;
    if (!valid || stale) return;
    const currency = accounts[account]?.currency || dashboard.meta.ledger.defaultCurrency;
    const quantity = withDecimals(amount);
    const postings = full
      ? postingRows
      : [
          { account: category, amount: quantity, commodity: currency },
          { account, amount: "-" + quantity, commodity: currency },
        ];
    const patch = {
      amount: mode === "varies" ? ("varies" as const) : ("fixed" as const),
      description: description.trim(),
      postings,
      schedule: { every, interval, from: date, "anchor-day": anchor },
      date,
      notes: noteLines,
      ...(JSON.stringify(allSources) === JSON.stringify(savedSources)
        ? {}
        : { evidence: allSources }),
    };
    const reviewed =
      review &&
      rule &&
      JSON.stringify([
        rule.description,
        main?.amount || "",
        pay?.account || "",
        main?.account || "",
        rule.schedule.every,
        rule.schedule.interval || 1,
        rule.date,
        rule.schedule["anchor-day"] || Number(rule.date.slice(8)),
        rule.amount === "varies" ? "varies" : "fixed",
        originalNotes,
        complex ? rule.postings.map(completePosting) : [],
        savedSources,
      ]) === submitted;
    const body = rule
      ? {
          action: "edited",
          rule_id: rule.id,
          version: baseVersion || rule.version,
          rule: reviewed ? review.form : review ? { ...patch, status: rule.status } : patch,
          ...review?.link,
        }
      : { action: "made", rule: { ...patch, status: "confirmed" } };
    if (
      (await op.operate(body, retainedSnapshot(fields))) &&
      guard.unchanged(ticket) &&
      latest.current === submitted
    ) {
      clearRetained(fields);
      onClose();
    }
  }
  async function retry(item: DirectWrite) {
    const body = JSON.parse(item.body),
      savedRule = body.rule;
    const matches = savedRule
      ? description.trim() === savedRule.description &&
        date === savedRule.date &&
        mode === savedRule.amount &&
        every === savedRule.schedule?.every &&
        interval === savedRule.schedule?.interval &&
        anchor === savedRule.schedule?.["anchor-day"] &&
        (full
          ? JSON.stringify(savedRule.postings) === JSON.stringify(postingRows)
          : savedRule.postings?.some(
              (posting: { account: string; amount: string }) =>
                posting.account === category && Number(posting.amount) === Number(amount),
            ) &&
            savedRule.postings?.some(
              (posting: { account: string; amount: string }) =>
                posting.account === account && Number(posting.amount) === -Number(amount),
            ))
      : !hasRetained(fields);
    const matchesNotes =
      JSON.stringify([noteLines, allSources]) ===
      JSON.stringify([savedRule?.notes ?? rule?.notes ?? [], savedRule?.evidence ?? savedSources]);
    const ticket = guard.begin();
    saveTicket.current = ticket;
    await retryWrite(item.id);
    if (writeSnapshot().find((value) => value.id === item.id)?.state === "saved") {
      await onSaved(() => matches && matchesNotes && guard.unchanged(ticket));
      if (matches && matchesNotes && guard.unchanged(ticket)) onClose();
    }
  }
  return (
    <Dialog
      title={rule ? "Edit rule" : "New rule"}
      labelId="rule-editor-title"
      onClose={close}
      initialFocus="#rule-description"
    >
      <form
        onChangeCapture={() => setBaseVersion(baseVersion)}
        {...guard.interaction}
        className="settings-form rule-editor"
        onSubmit={(e) => {
          e.preventDefault();
          void save();
        }}
        aria-busy={op.busy}
      >
        <div className="settings-body">
          {review && <SuggestionBanner before={review.baseline} after={review.form} />}
          {(stale || keptOnOpen) && (
            <div className="live-notice" role="status">
              <div>
                {stale && (
                  <>
                    <strong>The saved rule changed</strong>
                    <p>
                      Your kept edits are still below. Compare or copy them before starting from the
                      current saved rule.
                    </p>
                  </>
                )}
                <button type="button" className="button" onClick={discard}>
                  Discard kept edits
                </button>
              </div>
            </div>
          )}
          <label>
            <span className="field-label">Description</span>
            <input
              data-testid="rule-description"
              id="rule-description"
              className="field"
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              required
            />
          </label>
          <fieldset className="rule-amount-choice">
            <legend className="field-label">Amount</legend>
            <label>
              <input
                type="radio"
                name="rule-amount-mode"
                checked={mode === "fixed"}
                onChange={() => setMode("fixed")}
                disabled={!!rule?.bill}
              />
              Same each time
            </label>
            <label>
              <input
                type="radio"
                name="rule-amount-mode"
                checked={mode === "varies"}
                onChange={() => setMode("varies")}
                disabled={full}
              />
              Varies
            </label>
          </fieldset>
          {mode === "varies" && rule && (
            <section className="rule-estimate-block" aria-label="Estimate">
              <h3>Estimate · {money(preview, main?.commodity)}</h3>
              <p className="live-hint">
                Median of the last 3 payments. With fewer payments, the median of those available.
              </p>
              <PaymentBars rule={chartRule!} />
            </section>
          )}
          {rule?.bill && (
            <section className="rule-bill-block" aria-label="Saved bill">
              <h3>
                {monthLong(rule.bill.occurrence)} bill ·{" "}
                {money(Number(rule.bill.amount), main?.commodity)}
              </h3>
              <p>
                Received {dayLabel(rule.bill.received)} · Pay by{" "}
                {dayLabel(rule.bill["pay-by"] || rule.bill.occurrence)}
              </p>
              <p className="live-hint">
                {rule.bill.evidence.length} filed{" "}
                {rule.bill.evidence.length === 1 ? "file" : "files"}
              </p>
              <button
                type="button"
                className="button destructive"
                disabled={op.busy}
                onClick={() => {
                  const ticket = guard.begin();
                  saveTicket.current = ticket;
                  void op
                    .operate({ action: "bill-removed", rule_id: rule.id, version: rule.version })
                    .then((ok) => {
                      if (ok && guard.unchanged(ticket)) onClose();
                    });
                }}
              >
                Remove {monthLong(rule.bill.occurrence)} bill
              </button>
            </section>
          )}
          {rows ? (
            <PostingRows
              rows={rows}
              leftOver={leftOver}
              onChange={touched(setRows)}
              onSimple={complex ? undefined : () => touched(setRows)(null)}
            />
          ) : (
            <>
              <label>
                <span className="field-label">
                  {mode === "varies" ? "Estimate" : "Amount"}
                  {account && ` (${accounts[account]?.currency})`}
                </span>
                <input
                  className="field"
                  inputMode="decimal"
                  pattern="[0-9]+(\.[0-9]+)?"
                  value={mode === "varies" && rule ? String(preview) : amount}
                  onChange={(e) => setAmount(e.target.value)}
                  required
                  readOnly={mode === "varies" && !!rule}
                />
              </label>
              <label>
                <span className="field-label">Paying account</span>
                <select
                  aria-label="Paying account"
                  className="field"
                  value={account}
                  onChange={(e) => setAccount(e.target.value)}
                  required
                  disabled={!!rule?.bill}
                >
                  <option value="">Choose an account</option>
                  {payments.map((a) => (
                    <option key={a} value={a}>
                      {accounts[a].label || a.split(":").at(-1)} · {accounts[a].currency}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                <span className="field-label">
                  {accounts[category]?.kind === "investment"
                    ? "Invest in"
                    : "Category or investment"}
                </span>
                <select
                  aria-label={
                    accounts[category]?.kind === "investment"
                      ? "Invest in"
                      : "Category or investment"
                  }
                  className="field"
                  value={category}
                  onChange={(e) => setCategory(e.target.value)}
                  required
                  disabled={!!rule?.bill}
                >
                  <option value="">Choose a destination</option>
                  {categories.map((a) => (
                    <option
                      key={a}
                      value={a}
                      disabled={
                        accounts[a]?.kind === "investment" &&
                        accounts[a]?.currency !==
                          (accounts[account]?.currency || dashboard.meta.ledger.defaultCurrency)
                      }
                    >
                      {accounts[a]?.kind === "investment" ? "Invest in · " : ""}
                      {accountFieldLabel(a, accounts)}
                      {accounts[a]?.kind === "investment" ? ` · ${accounts[a].currency}` : ""}
                    </option>
                  ))}
                </select>
              </label>
              {mode === "fixed" && (
                <div className="rule-split">
                  <button
                    type="button"
                    className="button"
                    onClick={() => {
                      const code =
                        accounts[account]?.currency || dashboard.meta.ledger.defaultCurrency;
                      touched(setRows)([
                        { account: category, amount, commodity: code },
                        { account, amount: amount && "-" + amount, commodity: code },
                      ]);
                    }}
                  >
                    Split or convert
                  </button>
                  <span className="live-hint">
                    For several categories, investment units or another currency.
                  </span>
                </div>
              )}
            </>
          )}
          <div className="rule-form-grid">
            <label>
              <span className="field-label">Schedule</span>
              <select
                aria-label="Schedule"
                className="field"
                value={every}
                onChange={(e) => setEvery(e.target.value as "month" | "year")}
                disabled={op.busy}
              >
                <option value="month">Monthly</option>
                <option value="year">Yearly</option>
              </select>
            </label>
            <label>
              <span className="field-label">Every</span>
              <input
                className="field"
                type="number"
                min={1}
                step={1}
                value={interval}
                onChange={(e) => setInterval(Number(e.target.value))}
              />
            </label>
            <label>
              <span className="field-label">Next date</span>
              <input
                className="field"
                type="date"
                value={date}
                required
                disabled={!!rule?.bill}
                onChange={(e) => {
                  setDate(e.target.value);
                  setAnchor(Number(e.target.value.slice(8)));
                }}
              />
            </label>
            <label>
              <span className="field-label">Day of month</span>
              <input
                className="field"
                type="number"
                min={1}
                max={31}
                value={anchor}
                onChange={(e) => setAnchor(Number(e.target.value))}
              />
            </label>
          </div>
          <p className="live-hint">The day clamps to month end in shorter months.</p>
          <label>
            <span className="field-label">Notes</span>
            <textarea
              id="rule-notes"
              className="field"
              value={notes}
              onChange={(e) => {
                guard.touch();
                setNotes(e.target.value);
              }}
              aria-invalid={invalidNote}
              aria-describedby={invalidNote ? "rule-notes-error" : undefined}
            />
          </label>
          <p className="live-hint">
            These notes stay on the rule. Add payment details to the individual entry.
          </p>
          {invalidNote && (
            <p id="rule-notes-error" className="live-error" role="alert">
              Use Next date and Schedule for the next occurrence.
            </p>
          )}
          <Sources
            rule={rule}
            sources={sources}
            typed={newSource}
            onType={touched(setNewSource)}
            onChange={touched(setSources)}
          />
          <div className="action-error-slot">
            {op.error && (
              <p role="alert" className="live-error">
                {op.error}
              </p>
            )}
          </div>
          {review && op.error === "Suggestion is out of date" && (
            <div className="weekly-activity">
              {question === undefined ? (
                <button
                  type="button"
                  className="button"
                  disabled={explanation === "Explanation requested."}
                  onClick={() => setQuestion("")}
                >
                  Explain more
                </button>
              ) : (
                <>
                  <label>
                    What’s unclear? (optional)
                    <textarea
                      autoFocus
                      className="field"
                      rows={2}
                      maxLength={2000}
                      value={question}
                      disabled={explanation === "Requesting…"}
                      onChange={(e) => setQuestion(e.target.value)}
                    />
                  </label>
                  <div className="review-action-row">
                    <button
                      type="button"
                      className="button"
                      disabled={explanation === "Requesting…"}
                      onClick={() => setQuestion(undefined)}
                    >
                      Cancel question
                    </button>
                    <button
                      type="button"
                      className="button"
                      disabled={explanation === "Requesting…"}
                      onClick={async () => {
                        setExplanation("Requesting…");
                        const sent = await review.explain(question);
                        if (sent) setQuestion(undefined);
                        setExplanation(
                          sent
                            ? "Explanation requested."
                            : "Could not request an explanation. Try again.",
                        );
                      }}
                    >
                      Ask reviewer
                    </button>
                  </div>
                </>
              )}
              <p role="status">{explanation}</p>
            </div>
          )}
        </div>
        <ActionFeedback
          owner={op.owner}
          scope="rules"
          resource={rule?.id || "new"}
          onRetry={(item) => void retry(item)}
        />
        <footer className="dialog-footer">
          <button type="button" className="button" onClick={close}>
            Cancel
          </button>
          <button className="button primary" disabled={op.busy || !valid || stale}>
            {op.busy ? "Saving…" : "Save rule"}
          </button>
        </footer>
      </form>
    </Dialog>
  );
}

function PostingRows({
  rows,
  leftOver,
  onChange,
  onSimple,
}: {
  rows: RulePosting[];
  leftOver: [string, number][];
  onChange: (rows: RulePosting[]) => void;
  onSimple?: () => void;
}) {
  const change = (index: number, patch: Partial<RulePosting>) =>
    onChange(rows.map((row, i) => (i === index ? { ...row, ...patch } : row)));
  const section = useRef<HTMLElement>(null);
  const split = useRef(!!onSimple);
  useEffect(() => {
    // Split or convert, which had the focus, has made way for these fields.
    if (split.current) section.current?.querySelector<HTMLElement>("select, input")?.focus();
  }, []);
  return (
    <section className="rule-postings" aria-label="Postings" ref={section}>
      <h3>Postings</h3>
      <p className="live-hint">
        Positive amounts receive money; negative amounts pay. Use a cost for investment units or
        another currency.
      </p>
      {rows.map((p, i) => {
        const name = `Posting ${i + 1}`;
        return (
          <fieldset key={name} className="hand-posting">
            <legend className="sr-only">{name}</legend>
            <p className="hand-posting-title" aria-hidden="true">
              {name}
            </p>
            <AccountField
              existing
              value={p.account}
              onChange={(account) =>
                change(i, {
                  account,
                  commodity: p.commodity || metadata()[account]?.currency || "",
                })
              }
            />
            <label className="hand-amount">
              Amount
              <input
                className="field"
                value={p.amount}
                onChange={(e) => change(i, { amount: e.target.value })}
                pattern="-?[0-9]+(\.[0-9]+)?"
                title="A number such as 25.00, or -25.00 for the paying account"
                required
              />
            </label>
            <label className="hand-commodity">
              Currency
              <input
                className="field"
                value={p.commodity}
                autoCapitalize="characters"
                spellCheck={false}
                onChange={(e) => change(i, { commodity: e.target.value })}
                required
              />
            </label>
            <button
              type="button"
              className="icon-button hand-remove"
              aria-label={`Remove posting ${i + 1}`}
              title="Remove posting"
              disabled={rows.length <= 2}
              onClick={() => onChange(rows.filter((_, n) => n !== i))}
            >
              <Icon name="close" />
            </button>
            <label className="hand-cost-toggle">
              <input
                type="checkbox"
                checked={!!p.cost}
                onChange={(e) =>
                  change(i, {
                    cost: e.target.checked ? { amount: "", commodity: "", per: "total" } : null,
                  })
                }
              />
              Cost
            </label>
            {p.cost && (
              <>
                <label className="hand-cost-per">
                  Cost covers
                  <select
                    aria-label="Cost covers"
                    className="field"
                    value={p.cost.per}
                    onChange={(e) =>
                      change(i, {
                        cost: { ...p.cost!, per: e.target.value as "unit" | "total" },
                      })
                    }
                  >
                    <option value="total">The whole amount</option>
                    <option value="unit">Each unit</option>
                  </select>
                </label>
                <label className="hand-cost-amount">
                  Cost amount
                  <input
                    className="field"
                    inputMode="decimal"
                    pattern="[0-9]+(\.[0-9]+)?"
                    value={p.cost.amount}
                    onChange={(e) => change(i, { cost: { ...p.cost!, amount: e.target.value } })}
                    required
                  />
                </label>
                <label className="hand-cost-commodity">
                  Cost currency
                  <input
                    className="field"
                    value={p.cost.commodity}
                    autoCapitalize="characters"
                    spellCheck={false}
                    onChange={(e) => change(i, { cost: { ...p.cost!, commodity: e.target.value } })}
                    required
                  />
                </label>
              </>
            )}
          </fieldset>
        );
      })}
      <div className="rule-split">
        <button
          type="button"
          className="button plain"
          onClick={() =>
            onChange([
              ...rows,
              { account: "", amount: "", commodity: rows[0]?.commodity || "", cost: null },
            ])
          }
        >
          <Icon name="plus" />
          Add posting
        </button>
        {onSimple && (
          <button type="button" className="button plain" onClick={onSimple}>
            Use one category instead
          </button>
        )}
      </div>
      <p className="rule-balance" role="status">
        {leftOver.map(([currency, total]) => (
          <span key={currency}>
            {total > 0 ? "Paid amounts fall short by " : "Paid amounts are over by "}
            {money(Math.abs(total), currency)}.{" "}
          </span>
        ))}
      </p>
    </section>
  );
}

const fileLabel = (source: string) =>
  source.startsWith("Bills/") ? source.split("/").slice(1).join(" · ") : source;
function Sources({
  rule,
  sources,
  typed,
  onType,
  onChange,
}: {
  rule?: Rule;
  sources: string[];
  typed: string;
  onType: (text: string) => void;
  onChange: (sources: string[]) => void;
}) {
  // Files already filed with this rule's payments; a new file is attached to a payment first.
  const paid = new Set(rule?.payments?.map((p) => p.id));
  const files = [
    ...new Set(
      dashboard.transactions
        .filter((t) => paid.has(t.storeId || t.id))
        .flatMap((t) => t.sources)
        .filter((source) => source.startsWith("Bills/") && !sources.includes(source)),
    ),
  ];
  const add = () => {
    const source = typed.trim();
    if (!source) return;
    if (!sources.includes(source)) onChange([...sources, source]);
    onType("");
  };
  return (
    <section className="rule-sources hand-attachments" aria-label="Sources">
      <h3>Sources</h3>
      <p className="live-hint">Where the amount and dates come from.</p>
      {!!sources.length && (
        <ul className="filed-evidence">
          {sources.map((source) => {
            const href = evidenceHref(source);
            return (
              <li key={source}>
                {href ? (
                  <a href={href} target="_blank" rel="noopener">
                    {fileLabel(source)}
                  </a>
                ) : (
                  <span>{source}</span>
                )}
                <button
                  type="button"
                  className="button plain"
                  aria-label={`Remove ${fileLabel(source)}`}
                  onClick={() => onChange(sources.filter((s) => s !== source))}
                >
                  Remove
                </button>
              </li>
            );
          })}
        </ul>
      )}
      {!!files.length && (
        <label>
          <span className="field-label">Add a file from a payment</span>
          <select
            aria-label="Add a file from a payment"
            className="field"
            value=""
            onChange={(e) => e.target.value && onChange([...sources, e.target.value])}
          >
            <option value="">Choose a file</option>
            {files.map((source) => (
              <option key={source} value={source}>
                {fileLabel(source)}
              </option>
            ))}
          </select>
        </label>
      )}
      <div>
        <label className="field-label" htmlFor="rule-source">
          Describe a source
        </label>
        <div className="rule-source-add">
          <input
            id="rule-source"
            className="field"
            value={typed}
            placeholder="Lease, page 2"
            onChange={(e) => onType(e.target.value)}
            onKeyDown={(e) => {
              if (e.key !== "Enter" || e.nativeEvent.isComposing) return;
              e.preventDefault();
              add();
            }}
          />
          <button type="button" className="button" disabled={!typed.trim()} onClick={add}>
            Add source
          </button>
        </div>
      </div>
    </section>
  );
}

export function PaymentBars({ rule }: { rule: Rule }) {
  const history = (rule.varying?.history || []).slice(0, 12),
    currency = mainPostings(rule, metadata())[0]?.commodity;
  if (!history.length)
    return <p className="live-hint">No payments yet. Keeping the current estimate.</p>;
  const high = Math.max(...history.map((p) => Number(p.amount)), 1),
    rows = [...history].reverse();
  return (
    <>
      <div
        className="rule-payment-bars"
        role="img"
        aria-label="Recent payments; the latest 3 determine the estimate"
      >
        <svg viewBox="0 0 360 110" aria-hidden="true">
          {rows.map((p, i) => {
            const height = (Number(p.amount) / high) * 90;
            return (
              <rect
                key={p.id}
                x={(i * 360) / rows.length + 3}
                y={100 - height}
                width={360 / rows.length - 6}
                height={height}
                className={
                  history.slice(0, 3).some((h) => h.id === p.id)
                    ? "estimate-payment"
                    : "older-payment"
                }
              />
            );
          })}
        </svg>
      </div>
      <p className="live-hint">Latest 3 highlighted · up to 12 recent payments</p>
      <ul className="rule-payment-values">
        {rows.map((p) => (
          <li key={p.id}>
            {dayLabel(p.date)} · {money(Number(p.amount), currency)}
            {history.slice(0, 3).some((h) => h.id === p.id) ? " · in estimate" : ""}
          </li>
        ))}
      </ul>
    </>
  );
}
