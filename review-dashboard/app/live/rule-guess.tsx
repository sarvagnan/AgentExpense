import { canUseForPayment } from "./add-intake";
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { dashboard } from "../data";
import { localDate } from "../date-time";
import { dayLabel, money, monthLong } from "../ui";
import { minorUnits } from "../../scripts/formatting.mjs";
import {
  changedPaymentDay,
  matchRules,
  payer,
  paymentInPeriod,
  periodFor,
  ruleAmounts,
  nextDueForPayment,
  varyingAmountCheck,
} from "../../scripts/recurring-ui.mjs";
import { RuleSummary, entryHref } from "../rules";
import { ApiError } from "./api";
import type { Composer } from "./composer";
import { mentionsPoints, typedRuleAmount } from "./builder";
import { type MatchResult, type Rule, rulesApi, useRules } from "./rules-api";
/** What a usual payment still needs: a title, a hint and the `data-need` control that gives it. */
type Need = [title: string, hint: string, control: string];
/** Add's save bar, where a usual payment puts its one main action and says what it needs. */
export type UsualBar = {
  slot: HTMLElement | null;
  report: (state: { ready: boolean; text: [string, string]; control?: string }) => void;
  /** The bar's own button, shown on the card meanwhile. */
  instead: ReactNode;
};
/** The card's actions. Its main one goes in the save bar, when there is one. */
function UsualActions({
  bar,
  need,
  done,
  disabled,
  waiting,
  describedBy,
  onAdd,
  onDecline,
  children,
}: {
  bar?: UsualBar;
  need: Need | null;
  /** What the bar says when nothing is missing. */
  done: [string, string];
  disabled: boolean;
  /** The card says why the action stays off for now. Typing never changes this. */
  waiting: boolean;
  describedBy?: string;
  onAdd: () => void;
  onDecline: () => void;
  children: ReactNode;
}) {
  const ready = !disabled && !need,
    [title, hint] =
      need || (disabled && waiting ? [done[0], "Not ready yet. The card says why."] : done),
    control = need?.[2],
    report = bar?.report;
  useEffect(
    () => report?.({ ready, text: [title, hint], control }),
    [report, ready, title, hint, control],
  );
  const action = (
    <button
      type="button"
      className="button primary"
      aria-describedby={describedBy}
      disabled={!ready}
      onClick={onAdd}
    >
      {children}
    </button>
  );
  return (
    <div className="rule-actions">
      {bar ? bar.instead : action}
      {bar?.slot && createPortal(action, bar.slot)}
      <button className="button" onClick={onDecline}>
        Not this
      </button>
    </div>
  );
}
const alreadyAdded = (month: string): Need => [
  `Already added for ${month}`,
  "Tick Add another anyway to add it again.",
  "another",
];
const CHOOSE_DATE: Need = ["Choose the payment date", "Then add it as usual.", "date"],
  CHOOSE_CHANGE: Need = [
    "Choose one option first",
    "This payment only, or Update the rule too.",
    "change",
  ];
/** The date the words give, or today, until another is chosen. New words with another date win again. */
function usePaymentDate(typed: string | undefined) {
  const [chosen, setChosen] = useState<{ typed?: string; date: string }>();
  // Compared while rendering: an effect would run after the card appears, and undo a date just chosen.
  const date = chosen && chosen.typed === typed ? chosen.date : (typed ?? localDate());
  return [date, (next: string) => setChosen({ typed, date: next })] as const;
}
function PaymentDate({
  label,
  date,
  onDate,
}: {
  label: string;
  date: string;
  onDate: (date: string) => void;
}) {
  // A live render during native input propagation can write the old value back.
  const captured = useRef<string | null>(null);
  return (
    <label data-need="date">
      <span className="field-label">{label}</span>
      <input
        type="date"
        className="field"
        value={date}
        required
        onInputCapture={(e) => {
          captured.current = e.currentTarget.value;
        }}
        onInput={(e) => {
          onDate(captured.current ?? e.currentTarget.value);
          captured.current = null;
        }}
      />
    </label>
  );
}
/** Self-contained so the guess can move with the composer into a future layout. */
export function RuleGuess({
  composer: c,
  bar,
  online,
  hidden = false,
  checkingFiles = false,
}: {
  composer: Composer;
  bar?: UsualBar;
  online: boolean | null;
  hidden?: boolean;
  checkingFiles?: boolean;
}) {
  const source = useRules(online),
    rules = source.data.rules,
    stamp = source.data.stamp,
    hasRules = rules.length > 0,
    refresh = source.refresh,
    metadata = dashboard.meta.accounts,
    locale = dashboard.meta.ledger.locale || navigator.language;
  const currency =
    c.form.edits?.currency || source.data.defaultCurrency || dashboard.meta.ledger.defaultCurrency;
  const day = localDate(),
    refusals = c.ruleSaveRefusals;
  const instant = useMemo(
    () => matchRules(rules, c.previewText, metadata, day, currency, locale),
    [rules, c.previewText, metadata, day, currency, locale],
  );
  const [live, setLive] = useState<{
      text: string;
      currency: string;
      day: string;
      refusals: number;
      result: MatchResult;
    } | null>(null),
    [matchError, setMatchError] = useState("");
  const choiceKey = JSON.stringify([c.form.text, day, refusals]);
  const [selection, setSelection] = useState({ key: choiceKey, id: "" });
  if (selection.key !== choiceKey) setSelection({ key: choiceKey, id: "" });
  const selected = selection.key === choiceKey ? selection.id : "";
  const setSelected = (id: string) => setSelection({ key: choiceKey, id });
  useEffect(() => {
    if (checkingFiles) return;
    if (!hasRules || !stamp || !c.form.text.trim() || online !== true) {
      setLive(null);
      return;
    }
    const controller = new AbortController();
    let retries = 0;
    let reconciled = false;
    let waitingForFresh = false;
    let timer = setTimeout(ask, 180);
    const retry = () => (timer = setTimeout(ask, retries++ < 5 ? 400 : 3000));
    function ask() {
      void rulesApi.match(c.form.text, currency, day, controller.signal).then(
        (result) => {
          if (!controller.signal.aborted) {
            setLive({ text: c.form.text, currency, day, refusals, result });
            setMatchError(result.retry_error || "");
            waitingForFresh = result.fresh === false;
            if (waitingForFresh) retry();
            else if (result.stamp !== stamp && !reconciled) {
              reconciled = true;
              void refresh().then((updated) => {
                if (!controller.signal.aborted && (!updated?.stamp || updated.stamp === stamp))
                  ask();
              });
            }
          }
        },
        (e) => {
          if (!controller.signal.aborted) {
            setMatchError((e as Error).message);
            // Words the server cannot read stay unreadable; anything else may pass.
            if (waitingForFresh || !(e instanceof ApiError && e.status === 422)) retry();
          }
        },
      );
    }
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [c.form.text, currency, day, refusals, online, hasRules, stamp, checkingFiles, refresh]);
  const authoritative = live?.text === c.form.text;
  const current =
    authoritative && live.currency === currency && live.day === day && live.refusals === refusals;
  const fresh = current && !!stamp && live.result.stamp === stamp && live.result.fresh !== false;
  const catchingUp = current && live.result.fresh === false;
  const matchStatus = (
    <p className="live-hint rule-match-status" role="status">
      {matchError || source.error || (catchingUp && "Suggestions are catching up.")}
    </p>
  );
  const attached = c.draft?.files.length || 0,
    interpreted = c.interpretation.value?.files;
  // Recognition can insert file details above this action. Wait for the
  // settled preview before letting a payment claim any unresolved PDFs.
  const filesReady =
    attached === 0 ||
    (!!interpreted &&
      interpreted.length === attached &&
      interpreted.filter((file) => file.kind === "ambiguous").length <= 1 &&
      interpreted.every(
        (file) => canUseForPayment(file) && c.form.fileChoices?.[file.id]?.kind !== "statement",
      ));
  const result = authoritative ? live!.result : instant;
  const matches = result.matches.filter((m) => !c.form.declined_rules?.includes(m.id));
  // One shared word is only a suggestion: it opens the card when chosen, never on its own.
  const suggestions = (result.suggestions || [])
    .filter((m) => !c.form.declined_rules?.includes(m.id) && rules.some((r) => r.id === m.id))
    .slice(0, 3);
  const match =
      matches.find((m) => m.id === selected) ||
      suggestions.find((m) => m.id === selected) ||
      (!result.pick_list || matches.length === 1 ? matches[0] : undefined),
    rule = rules.find((r) => r.id === match?.id);
  const shown =
    !!c.form.text.trim() &&
    !mentionsPoints(c.form.text) &&
    !c.form.declined_rules?.includes(selected || result.rule_id || "");
  const card = shown && !hidden && rule ? (rule.amount === "varies" ? "varies" : "fixed") : "";
  useEffect(() => {
    c.setUsualCard?.(card);
    return () => c.setUsualCard?.("");
  }, [card]);
  if (!shown) return null;
  if (!matches.length && !suggestions.length) return catchingUp || matchError ? matchStatus : null;
  // Varying radio state follows the current words even while the match preview is deferred.
  const choiceText = rule?.amount === "varies" ? c.form.text : c.previewText;
  const decline = (ids: string[]) =>
    c.update((form) => ({
      ...form,
      declined_rules: [...new Set([...(form.declined_rules || []), ...ids])],
    }));
  if (!rule && !matches.length)
    return (
      <aside className="rule-guess rule-suggestion" aria-label="Usual payment">
        <p className="rule-suggestion-question">
          {suggestions.length === 1 ? (
            <>
              Is this your <strong>{suggestions[0].description}</strong>?
            </>
          ) : (
            "Is this one of your usual payments?"
          )}
        </p>
        <p className="rule-match-reason">
          Only{" "}
          {[...new Set(suggestions.flatMap((m) => m.matched_words))]
            .map((w) => `‘${w}’`)
            .join(", ")}{" "}
          matched.
        </p>
        <div className="rule-actions">
          {suggestions.map((m) => (
            <button key={m.id} type="button" className="button" onClick={() => setSelected(m.id)}>
              {suggestions.length === 1 ? "Show usual payment" : m.description}
            </button>
          ))}
          <button
            type="button"
            className="text-button"
            onClick={() => decline(suggestions.map((m) => m.id))}
          >
            Not this
          </button>
        </div>
        {matchStatus}
      </aside>
    );
  return (
    <aside className="rule-guess" aria-label="Usual payment">
      <p className="eyebrow">A usual payment?</p>
      {!rule ? (
        <>
          <label>
            <span className="field-label">Which rule did you mean?</span>
            <select className="field" value="" onChange={(e) => setSelected(e.target.value)}>
              <option value="">Choose a rule</option>
              {matches.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.description}
                  {(() => {
                    const candidate = rules.find((r) => r.id === m.id);
                    if (!candidate) return "";
                    const p = payer(candidate, metadata);
                    return (
                      " · " +
                      Object.entries(ruleAmounts(candidate, metadata))
                        .map(([code, value]) => money(Number(value), code))
                        .join(" + ") +
                      (p ? " · " + (metadata[p.account]?.label || p.account) : "")
                    );
                  })()}
                </option>
              ))}
            </select>
          </label>
          <p className="live-hint">Several rules match these words.</p>
          <button className="button" onClick={() => decline(matches.map((m) => m.id))}>
            Not this
          </button>
        </>
      ) : (
        <RuleGuessChoice
          key={`${rule.id}:${refusals}`}
          rule={rule}
          match={match!}
          text={choiceText}
          currency={currency}
          initialDate={
            c.built.fields.date?.source === "usual" ? undefined : c.built.fields.date?.value
          }
          bar={bar}
          waiting={!!matchError || !!source.error || live?.result.fresh === false}
          disabled={
            c.previewText !== c.form.text ||
            !fresh ||
            online !== true ||
            !source.ready ||
            c.saving ||
            c.recovering ||
            c.interpretation.busy ||
            !!c.interpretation.error ||
            !filesReady ||
            c.pending.some((p) => p.busy || !!p.error)
          }
          onAdd={async (body) => {
            if (day !== localDate()) setLive(null);
            else if (fresh) return c.save({ ...body, stamp });
          }}
          onDecline={() => decline([rule.id])}
        />
      )}
      {matchStatus}
    </aside>
  );
}
export function RuleGuessChoice(props: Parameters<typeof FixedRuleChoice>[0]) {
  return props.rule.amount === "varies" ? (
    <VaryingRuleChoice {...props} />
  ) : (
    <FixedRuleChoice {...props} />
  );
}

function useTypedAmount(text: string, code: string, currency: string) {
  const { locale = navigator.language } = dashboard.meta.ledger;
  const accounts = dashboard.meta.accounts;
  return useMemo(
    () => typedRuleAmount(text, code, currency, locale, accounts),
    [text, code, currency, locale, accounts],
  );
}

function useRuleChoice(rule: Rule, date: string, amountChange = "") {
  const period = changedPaymentDay(rule, date, !!amountChange);
  const difference = [amountChange, period && `Date from ${dayLabel(period)} to ${dayLabel(date)}`]
    .filter(Boolean)
    .join(" · ");
  // The choice answers this question: it resets only when the difference shown changes. Not the
  // version: live rules replace the page's built-in copies (no version) and must not clear the
  // choice; the server rechecks the version the save sends.
  const key = JSON.stringify([rule.id, difference]);
  const [selection, setSelection] = useState<{ key: string; update: boolean }>();
  const update = selection?.key === key ? selection.update : undefined;
  const control = difference && (
    <fieldset className="rule-amount-choice" data-need="change">
      <legend>{difference}</legend>
      <label>
        <input
          type="radio"
          name={`rule-change-${rule.id}`}
          checked={update === false}
          onChange={() => setSelection({ key, update: false })}
        />
        This payment only
      </label>
      <label>
        <input
          type="radio"
          name={`rule-change-${rule.id}`}
          checked={update === true}
          onChange={() => setSelection({ key, update: true })}
        />
        Update the rule too
      </label>
    </fieldset>
  );
  return {
    control,
    update,
    awaiting: !!difference && update === undefined,
    reanchor: !!period && update === true,
  };
}

function FixedRuleChoice({
  rule,
  match,
  text,
  currency,
  initialDate,
  disabled,
  waiting,
  bar,
  onAdd,
  onDecline,
}: {
  rule: Rule;
  match: MatchResult["matches"][number];
  text: string;
  currency: string;
  initialDate?: string;
  disabled: boolean;
  waiting: boolean;
  bar?: UsualBar;
  onAdd: (body: NonNullable<Parameters<Composer["save"]>[0]>) => ReturnType<Composer["save"]>;
  onDecline: () => void;
}) {
  const accounts = dashboard.meta.accounts,
    amounts = ruleAmounts(rule, dashboard.meta.accounts),
    code = Object.keys(amounts)[0],
    pay = payer(rule, accounts),
    value = pay?.commodity === code && !pay.cost ? -Number(pay.amount) : amounts[code];
  const typed = useTypedAmount(text, code, currency);
  const different =
    Object.keys(amounts).length === 1 &&
    typed !== undefined &&
    typed > 0 &&
    Math.abs(typed - value) > 1e-9;
  const extraDecimals =
    different &&
    pay?.commodity === code &&
    !pay.cost &&
    (String(typed).split(".")[1]?.length ?? 0) > minorUnits(code);
  const [date, setDate] = usePaymentDate(initialDate),
    [account, setAccount] = useState(""),
    [remember, setRemember] = useState(false),
    [anotherOn, setAnotherOn] = useState<string | null>(null);
  const another = anotherOn === date;
  // A live render during native input propagation can write the old value back.
  const capturedAccount = useRef<string | null>(null);
  const relative =
    date === localDate()
      ? "today"
      : date === new Date(Date.parse(localDate()) - 86400000).toISOString().slice(0, 10)
        ? "yesterday"
        : "";
  const paid = paymentInPeriod(rule, date),
    available = Object.entries(accounts).filter(
      ([, m]) =>
        ["bank", "card", "cash", "wallet"].includes(m.kind || "") &&
        m.currency ===
          (pay?.commodity || rule.postings.find((p) => Number(p.amount) < 0)?.commodity),
    );
  const { control, update, awaiting, reanchor } = useRuleChoice(
    rule,
    paid || another ? "" : date,
    different && !extraDecimals
      ? `Amount from ${money(value, code)} to ${money(typed!, code)}`
      : "",
  );
  const conversions = rule.postings.filter((p) => p.cost && p.cost.commodity !== p.commodity);
  const need: Need | null = !date
    ? CHOOSE_DATE
    : paid && !another
      ? alreadyAdded(monthLong(periodFor(rule, date)))
      : extraDecimals
        ? ["Check the amount", `${code} has at most ${minorUnits(code)} decimal places.`, "words"]
        : awaiting
          ? CHOOSE_CHANGE
          : !pay && !account
            ? ["Choose the paying account", "Then add it as usual.", "account"]
            : null;
  return (
    <>
      <h3>{rule.description}</h3>
      <p className="rule-match-reason">
        Matched {match.matched_words.map((w) => `‘${w}’`).join(", ")}
        {match.matched_amounts.length > 0 && (
          <>
            {" "}
            and {match.matched_amounts.map((a) => money(Number(a.amount), a.currency)).join(", ")}
          </>
        )}
        {match.matched_alias && <> · {match.matched_alias}</>}
      </p>
      <div className="rule-summary">
        <RuleSummary rule={rule} />
      </div>
      <p className="live-hint">
        Next due{" "}
        {dayLabel(another ? rule.next_due || rule.date : nextDueForPayment(rule, date, reanchor))}
      </p>
      <p className="live-hint">
        Adds {date ? dayLabel(date) : "on the chosen payment date"}
        {relative ? ` (${relative})` : ""}
      </p>
      <PaymentDate label="Payment date" date={date} onDate={setDate} />
      {extraDecimals && (
        <p role="alert">
          {code} amounts have at most {minorUnits(code)} decimal places.
        </p>
      )}
      {control}
      {!pay && (
        <>
          <label data-need="account">
            <span className="field-label">Paying account</span>
            <select
              aria-label="Paying account"
              className="field"
              value={account}
              onInputCapture={(e) => {
                capturedAccount.current = e.currentTarget.value;
              }}
              onInput={(e) => {
                setAccount(capturedAccount.current ?? e.currentTarget.value);
                capturedAccount.current = null;
              }}
            >
              <option value="">Choose an account</option>
              {available.map(([a, m]) => (
                <option key={a} value={a}>
                  {m.label || a} · {m.currency}
                </option>
              ))}
            </select>
          </label>
          <label className="rule-check">
            <input
              type="checkbox"
              checked={remember}
              onChange={(e) => setRemember(e.target.checked)}
            />
            Use this account from now on
          </label>
        </>
      )}
      {conversions.length > 0 && (
        <p className="rule-conversion">
          Planned conversion:{" "}
          {conversions
            .map(
              (p) =>
                `${money(Number(p.amount), p.commodity)} at ${money(Number(p.cost!.amount), p.cost!.commodity)} ${p.cost!.per === "total" ? "total" : "per unit"}`,
            )
            .join("; ")}
          . Statement reconciliation will correct it.
        </p>
      )}
      <UsualActions
        bar={bar}
        need={need}
        done={[rule.description, "Added at once, without the agent."]}
        disabled={disabled}
        waiting={waiting}
        describedBy={paid ? `rule-paid-${rule.id}` : undefined}
        onAdd={() =>
          void onAdd({
            rule_id: rule.id,
            version: rule.version,
            date,
            update_rule: update,
            ...(different ? { amount: String(typed) } : {}),
            ...(!pay ? { account, remember_account: remember } : {}),
            another_anyway: another,
          })
        }
        onDecline={onDecline}
      >
        Add as usual
      </UsualActions>
      {paid && (
        <div className="rule-already" data-need="another" id={`rule-paid-${rule.id}`}>
          <p>
            {paid.id
              ? `Already added for ${monthLong(periodFor(rule, date))} on ${dayLabel(paid.date)}.`
              : `Already added for ${monthLong(periodFor(rule, date))}.`}
          </p>
          {paid.id && (
            <a className="button" href={entryHref(paid.id)}>
              View entry
            </a>
          )}
          <label className="rule-check">
            <input
              type="checkbox"
              checked={another}
              onChange={(e) => setAnotherOn(e.target.checked ? date : null)}
            />
            Add another anyway
          </label>
        </div>
      )}
    </>
  );
}

function VaryingRuleChoice({
  rule,
  match,
  text,
  currency,
  initialDate,
  disabled,
  waiting,
  bar,
  onAdd,
  onDecline,
}: Parameters<typeof FixedRuleChoice>[0]) {
  const amounts = ruleAmounts(rule, dashboard.meta.accounts),
    code = Object.keys(amounts)[0],
    estimate = amounts[code],
    bill = rule.bill;
  const typed = useTypedAmount(text, code, currency);
  const key = JSON.stringify([text, bill?.amount ?? null]),
    empty = { choice: null as "paid" | "bill" | null, anyway: false, another: false };
  const [selection, setSelection] = useState({ ...empty, key }),
    [date, setDate] = usePaymentDate(initialDate),
    [payBy, setPayBy] = useState("");
  const { choice, anyway, another } = selection.key === key ? selection : empty;
  const choose = (change: Partial<typeof empty>) =>
    setSelection((old) => ({ ...empty, ...(old.key === key ? old : {}), key, ...change }));
  const amount = bill ? Number(bill.amount) : typed,
    valid = amount !== undefined && amount > 0,
    check = valid ? varyingAmountCheck(rule, amount) : null,
    paid = paymentInPeriod(rule, bill?.occurrence || date);
  const label = valid ? money(amount!, code) : "",
    billOnly = choice === "bill" && !bill,
    paying = bill || choice === "paid";
  const { control, update, awaiting } = useRuleChoice(
    rule,
    paying && !paid && !another ? date : "",
  );
  const add = () =>
    onAdd({
      rule_id: rule.id,
      version: rule.version,
      date,
      amount: String(amount),
      ...(billOnly ? { bill_only: true, ...(payBy ? { pay_by: payBy } : {}) } : {}),
      ...(check ? { amount_anyway: anyway } : {}),
      ...(paying ? { update_rule: update, another_anyway: another } : {}),
    });
  const need: Need | null = !valid
    ? ["Type the amount", "Put it in the text box with your words.", "words"]
    : !bill && !choice
      ? ["Choose Paid or Bill only", "A bill is saved as not paid yet.", "choice"]
      : !date
        ? billOnly
          ? ["Choose the date received", "Then save the bill.", "date"]
          : CHOOSE_DATE
        : paying && paid && !another
          ? alreadyAdded(monthLong(bill?.occurrence || periodFor(rule, date)))
          : check && !anyway
            ? ["Check the amount", `If it is right, tick Add ${label} anyway.`, "anyway"]
            : awaiting
              ? CHOOSE_CHANGE
              : null;
  return (
    <>
      <h3>{rule.description}</h3>
      <p className="rule-match-reason">
        Matched {match.matched_words.map((w) => `‘${w}’`).join(", ")}
      </p>
      <div className="rule-summary">
        <span>
          {bill ? (
            <>
              <strong>{label}</strong>{" "}
              <span className="bill-badge">{monthLong(bill.occurrence)} bill</span>
            </>
          ) : valid ? (
            <>about {money(estimate, code)}</>
          ) : (
            <>≈ {money(estimate, code)} estimate</>
          )}
        </span>
        <span>
          {payer(rule, dashboard.meta.accounts)?.account &&
            dashboard.meta.accounts[payer(rule, dashboard.meta.accounts)!.account]?.label}
        </span>
      </div>
      {bill ? (
        <p>Pay by {dayLabel(bill["pay-by"] || bill.occurrence)}</p>
      ) : valid ? (
        <fieldset className="rule-amount-choice" data-need="choice">
          <legend>Have you paid it?</legend>
          <label>
            <input
              type="radio"
              name={`paid-${rule.id}`}
              checked={choice === "paid"}
              onChange={() => choose({ choice: "paid" })}
            />
            Paid {label}
          </label>
          <label>
            <input
              type="radio"
              name={`paid-${rule.id}`}
              checked={choice === "bill"}
              onChange={() => choose({ choice: "bill" })}
            />
            Bill only. Not paid yet
          </label>
        </fieldset>
      ) : (
        <p className="live-hint">Needs an amount</p>
      )}
      {(bill || choice) && (
        <PaymentDate
          label={billOnly ? "Received" : "Payment date"}
          date={date}
          onDate={(day) => {
            setDate(day);
            choose({ another: false });
          }}
        />
      )}
      {!bill && valid && (
        <label>
          <span className="field-label">Pay by (optional)</span>
          <input
            type="date"
            className="field"
            value={payBy}
            onChange={(e) => setPayBy(e.target.value)}
          />
        </label>
      )}
      {check && (
        <aside className="rule-amount-notice" data-need="anyway" role="status">
          <p>
            {label} is{" "}
            {amount! > 2 * check.max ? "more than twice the highest" : "less than half the lowest"}{" "}
            of the last 6 payments ({money(check.min, code)}–{money(check.max, code)}).
          </p>
          <label>
            <input
              type="checkbox"
              checked={anyway}
              onChange={(e) => choose({ anyway: e.target.checked })}
            />
            Add {label} anyway
          </label>
        </aside>
      )}
      {control}
      <UsualActions
        bar={bar}
        need={need}
        done={[
          rule.description,
          billOnly ? "Saved as a bill, not paid yet." : "Added at once, without the agent.",
        ]}
        disabled={disabled}
        waiting={waiting}
        describedBy={paying && paid ? `rule-paid-${rule.id}` : undefined}
        onAdd={() => void add()}
        onDecline={onDecline}
      >
        {billOnly ? "Save bill" : bill ? `Add ${label}` : choice ? `Paid ${label}` : "Add"}
      </UsualActions>
      {paying && paid && (
        <div className="rule-already" data-need="another" id={`rule-paid-${rule.id}`}>
          <p>Already added for {monthLong(bill?.occurrence || periodFor(rule, date))}.</p>
          {paid.id && (
            <a className="button" href={entryHref(paid.id)}>
              View entry
            </a>
          )}
          <label className="rule-check">
            <input
              type="checkbox"
              checked={another}
              onChange={(e) => choose({ another: e.target.checked })}
            />
            Add another anyway
          </label>
        </div>
      )}
    </>
  );
}
