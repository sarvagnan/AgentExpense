import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type Ref,
} from "react";
import { nextOccurrence, ruleAmounts, ruleStatus } from "../scripts/recurring-ui.mjs";
import { dashboard, subscribeData, type DashboardData } from "./data";
import { formatCalendarDate, localDate } from "./date-time";
import { rulesApi, useRuleOperation, type Rule } from "./live/rules-api";
import { dayShort, ErrorText } from "./ui";
import "./styles/skip-due-date.css";

type Action = "skipped" | "unskipped";

/** Both dates in words, with their years once the dates are a year or more apart. */
function dates(due: string, next: string) {
  const months = (day: string) => Number(day.slice(0, 4)) * 12 + Number(day.slice(5, 7));
  const year = months(next) - months(due) < 12 ? {} : ({ year: "numeric" } as const);
  return [due, next].map((day) =>
    formatCalendarDate(day, { day: "numeric", month: "long", ...year }),
  );
}

/** A stale rule already has a payment for its due date; it moves past that payment instead. */
export const canSkip = (rule: Rule) =>
  (rule.lifecycle || "active") === "active" &&
  !rule.bill &&
  rule.rule_status !== "stale" &&
  ruleStatus(rule, localDate()) !== "stale";

export function SkipOffer({
  rule,
  disabled,
  quiet,
  act,
  buttonRef,
}: {
  rule: Rule;
  disabled: boolean;
  quiet: boolean;
  buttonRef?: Ref<HTMLButtonElement>;
  act: (action: Action) => void;
}) {
  const words = useId();
  const [due, next] = dates(rule.date, nextOccurrence(rule));
  return (
    <span className="skip-due">
      <button
        type="button"
        className={quiet ? "text-button" : "button"}
        ref={buttonRef}
        aria-describedby={words}
        disabled={disabled}
        onClick={() => act("skipped")}
      >
        Skip this due date
      </button>
      <span id={words}>
        {rule.date <= localDate() ? "Not paid" : "Not paying"} on {due}? Skip it and wait for {next}
        .
      </span>
    </span>
  );
}

export function SkipUndo({
  rule,
  disabled,
  act,
  buttonRef,
}: {
  rule: Rule;
  disabled: boolean;
  act: (action: Action) => void;
  buttonRef?: Ref<HTMLButtonElement>;
}) {
  const [due, next] = dates(rule.skipped!, rule.date);
  return (
    <span className="skip-due">
      <span role="status">
        Skipped {due}. Next due {next}.
      </span>
      <button
        type="button"
        className="text-button"
        ref={buttonRef}
        disabled={disabled}
        onClick={() => act("unskipped")}
      >
        Undo
      </button>
    </span>
  );
}

type Skips = {
  rules: Map<string, Rule>;
  touched: string[];
  busy: boolean;
  error: string;
  act: (rule: Rule, action: Action) => Promise<void>;
};
const Context = createContext<Skips | null>(null);

/** The live rules behind the Forecast list: a skip needs the rule as it stands now. */
export function ForecastSkips({
  online,
  children,
}: {
  online: boolean | null;
  children: ReactNode;
}) {
  const live = online === true;
  const [rules, setRules] = useState<Map<string, Rule>>(new Map());
  const [touched, setTouched] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const reading = useRef<AbortController>(undefined);
  const read = useCallback(() => {
    reading.current?.abort();
    const controller = new AbortController();
    reading.current = controller;
    return rulesApi.list(controller.signal).then(
      (value) => {
        if (!controller.signal.aborted && value.fresh !== false)
          setRules(new Map(value.rules.map((rule) => [rule.id, rule])));
      },
      // Without the live rules the list only offers no skips.
      () => {},
    );
  }, []);
  const { operate, error } = useRuleOperation(read, "forecast");
  useEffect(() => {
    if (!live) return;
    const refresh = () => void read();
    refresh();
    const stop = subscribeData(refresh);
    window.addEventListener("drafts-changed", refresh);
    return () => {
      stop();
      window.removeEventListener("drafts-changed", refresh);
      reading.current?.abort();
    };
  }, [live, read]);
  const skips = useMemo(
    () => ({
      rules,
      touched,
      busy,
      error,
      act: async (rule: Rule, action: Action) => {
        setBusy(true);
        setTouched((ids) => [...ids.filter((id) => id !== rule.id), rule.id]);
        const saved = await operate({ action, rule_id: rule.id, version: rule.version });
        if (!saved) await read();
        setBusy(false);
      },
    }),
    [rules, touched, busy, error, operate, read],
  );
  return <Context.Provider value={live ? skips : null}>{children}</Context.Provider>;
}

/** The rule's due date, skipped from this page, for the card that offered a payment for it. */
export function useSkippedHere() {
  const skips = useContext(Context);
  return (target: string) => {
    const rule = skips?.rules.get(target);
    return skips && rule?.skipped && skips.touched.includes(target)
      ? {
          rule,
          disabled: skips.busy,
          act: (action: Action) => void skips.act(rule, action),
          error: skips.touched.at(-1) === target ? skips.error : "",
        }
      : undefined;
  };
}

/** On a possible payment: none of them is it, because the due date was not paid. */
export function MatchSkip({
  target,
  due,
  onSkip,
  buttonRef,
}: {
  target: string;
  due: string;
  onSkip: () => void;
  buttonRef: Ref<HTMLButtonElement>;
}) {
  const skips = useContext(Context);
  const rule = skips?.rules.get(target);
  if (!skips || !rule || rule.date !== due || due > localDate() || !canSkip(rule)) return null;
  return (
    <>
      <SkipOffer
        rule={rule}
        quiet
        disabled={skips.busy}
        buttonRef={buttonRef}
        act={(action) => {
          onSkip();
          void skips.act(rule, action);
        }}
      />
      {skips.touched.at(-1) === rule.id && <ErrorText>{skips.error}</ErrorText>}
    </>
  );
}

/** The action under a rule's first payment in the list, once that payment is due. */
export function ForecastSkip({
  item,
  forecast,
}: {
  item: DashboardData["forecast"]["items"][number];
  forecast: DashboardData["forecast"];
}) {
  const skips = useContext(Context);
  const rule = skips?.rules.get(item.ruleId);
  if (
    !skips ||
    !rule ||
    item.date > localDate() ||
    forecast.items.find((other) => other.ruleId === item.ruleId) !== item
  )
    return null;
  // The list still shows the payment for a moment after its skip is saved.
  if (rule.skipped === item.date) return <SkipUndo rule={rule} disabled act={() => {}} />;
  if (rule.date > item.date || !canSkip(rule)) return null;
  return (
    <>
      <SkipOffer
        rule={rule}
        quiet
        disabled={skips.busy}
        act={(action) => void skips.act(rule, action)}
      />
      {skips.touched.at(-1) === rule.id && <ErrorText>{skips.error}</ErrorText>}
    </>
  );
}

/** What was skipped this month, where the payments were, each with its Undo. */
export function ForecastSkipped({ forecast }: { forecast: DashboardData["forecast"] }) {
  const skips = useContext(Context);
  if (!skips) return null;
  return [...skips.rules.values()]
    .filter(
      (rule) =>
        rule.skipped &&
        (rule.skipped.startsWith(forecast.currentMonth) || skips.touched.includes(rule.id)) &&
        forecast.currency in ruleAmounts(rule, dashboard.meta.accounts) &&
        !forecast.items.some((item) => item.ruleId === rule.id && item.date === rule.skipped),
    )
    .sort((a, b) => a.skipped!.localeCompare(b.skipped!))
    .map((rule) => (
      <li key={rule.id}>
        <span className="date">{dayShort(rule.skipped!)}</span>
        <span>
          <span className="row-title">{rule.description}</span>
          <SkipUndo
            rule={rule}
            disabled={skips.busy}
            act={(action) => void skips.act(rule, action)}
          />
          {skips.touched.at(-1) === rule.id && <ErrorText>{skips.error}</ErrorText>}
        </span>
      </li>
    ));
}
