import { AccountDialog } from "./settings-dialog";
import { isCurrency } from "../scripts/formatting.mjs";
import { moduleSettings } from "../scripts/ledger-modules.mjs";
import { money as formatMoney, moneyCode } from "./formatting";
import { commodityAmount as money } from "../scripts/formatting.mjs";
import { fromMinor, groupSign, groupView, toMinor, type GroupRow } from "./account-groups";
import { displayAccountLabel } from "./account-labels";
import { defaultAccount } from "../scripts/account-metadata.mjs";
import {
  memo,
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
  type KeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from "react";
import { dashboard as data, subscribeData, type DashboardData } from "./data";
const getDashboard = () => data;
const useDashboard = () => useSyncExternalStore(subscribeData, getDashboard, getDashboard);

const dayTimeCache = new Map<string, number>();
function dayTime(day: string): number {
  let ms = dayTimeCache.get(day);
  if (ms === undefined) {
    if (day.length >= 10 && day.charCodeAt(4) === 45 && day.charCodeAt(7) === 45) {
      ms = Date.UTC(
        Number(day.slice(0, 4)),
        Number(day.slice(5, 7)) - 1,
        Number(day.slice(8, 10)),
        12,
      );
    } else {
      ms = new Date(`${day}T12:00:00Z`).getTime();
    }
    if (dayTimeCache.size > 4096) dayTimeCache.clear();
    dayTimeCache.set(day, ms);
  }
  return ms;
}
const descriptionCollator = new Intl.Collator();
const isValidPeriod = (value: string) => value in PERIODS;
const isShownTransfers = (value: string) => value === "shown";
const isValidActivitySort = (value: string) =>
  /^(date|description|in|out|balance)-(asc|desc)$/.test(value);
import {
  accountActivity,
  balanceAccounts,
  groups,
  isFund,
  marketValue,
  priceOn,
  valueSeries,
} from "./account-balances";
import { TransactionDetails, entryMenu, navigate } from "./dashboard";
import {
  EntryLink,
  Icon,
  PageHeader,
  announce,
  hasSelectedText,
  breakable,
  copyAndAnnounce,
  useColumnWidths,
  type MenuItem,
  PanelHeader,
  SearchField,
  dayLabel,
  dayShort,
  moneyTotal,
  sumCurrencies,
  currencyOrder,
  plural,
  units,
  useContextMenu,
  useEscape,
  useQueryState,
  useRowNavigation,
} from "./ui";

type Transaction = DashboardData["transactions"][number];
const short = displayAccountLabel;
const GROUP_LABEL: Record<string, { total: string; note: string }> = {
  Banks: { total: "In bank accounts", note: "In each account’s currency" },
  Prepaid: { total: "In prepaid balances", note: "In each account’s currency" },
  "Credit cards": { total: "Owed on cards", note: "Ledger balance, not the statement amount due" },
  Investments: {
    total: "In investments",
    note: "Mutual funds at market value, others at contributions",
  },
};
const PERIODS: Record<string, string> = {
  month: "This month to date",
  "30": "Last 30 days",
  all: "All recorded history",
};
// The Investments heading in the account list opens every holding together.
const PORTFOLIO = "Investments";
const nav = (value: number, currency?: string) => money(value, currency, 4);
const gain = (value: number, currency?: string) =>
  `${value >= 0.005 ? "+" : ""}${money(value, currency)}`;
const percent = (value: number, base: number) =>
  base ? `${value >= 0 ? "+" : "−"}${Math.abs((value / base) * 100).toFixed(2)}%` : "";

type ValuePoint = { day: string; value: number; cost: number; navNote?: string };

/** Market value against cost, with a crosshair and tooltip for the nearest NAV date. */
const ValueChart = memo(function ValueChart({
  points,
  label,
  caption,
  currency,
  showCost = true,
}: {
  points: ValuePoint[];
  label: string;
  caption: string;
  currency: string;
  showCost?: boolean;
}) {
  const money = (value: number) => formatMoney(value, currency);
  const moneyWhole = (value: number) => formatMoney(value, currency, 0);
  const gain = (value: number) => `${value >= 0.005 ? "+" : ""}${formatMoney(value, currency)}`;
  const [keyboard, setKeyboard] = useState(false);
  const [hover, setHover] = useState<number | null>(null);
  const selectedPoint = useRef(points.length - 1);
  const plot = useRef<HTMLDivElement>(null);
  const tooltip = useRef<HTMLDivElement>(null);
  const control = useRef<SVGRectElement>(null);
  const instructionsId = useId();
  const revealPending = useRef(false);
  const pointerFocus = useRef(false);
  const pointerScroll = useRef<number | null>(null);
  const [revealRequest, setRevealRequest] = useState(0);
  const reveal = () => {
    revealPending.current = true;
    setRevealRequest((value) => value + 1);
  };
  const [tooltipLeft, setTooltipLeft] = useState(0);
  useEscape(hover !== null, () => setHover(null));
  const geometry = useMemo(() => {
    const first = points[0].day;
    const last = points.at(-1)!.day;
    const firstTime = dayTime(first);
    const span = Math.max(1, dayTime(last) - firstTime);
    let low = Infinity;
    let high = -Infinity;
    for (const point of points) {
      if (point.value < low) low = point.value;
      if (point.value > high) high = point.value;
      if (showCost) {
        if (point.cost < low) low = point.cost;
        if (point.cost > high) high = point.cost;
      }
    }
    const ySpan = Math.max(1, high - low);
    const x = (day: string) => 8 + ((dayTime(day) - firstTime) / span) * 984;
    const y = (value: number) => 150 - ((value - low) / ySpan) * 136;
    const pointXs = points.map((point) => x(point.day));
    const valuePolyline = points
      .map((item, index) => `${pointXs[index]},${y(item.value)}`)
      .join(" ");
    let costPolyline = "";
    if (showCost) {
      const costCoords: string[] = [];
      for (let index = 0; index < points.length; index++) {
        const item = points[index];
        const px = pointXs[index];
        if (index && item.cost !== points[index - 1].cost) {
          costCoords.push(`${px},${y(points[index - 1].cost)}`);
        }
        costCoords.push(`${px},${y(item.cost)}`);
      }
      costPolyline = costCoords.join(" ");
    }
    return { first, last, low, high, x, y, pointXs, valuePolyline, costPolyline };
  }, [points, showCost]);
  const { first, last, low, high, x, y, pointXs, valuePolyline, costPolyline } = geometry;
  // Measure both boxes: text, zoom and a resized panel can all change the available width.
  useLayoutEffect(() => {
    if (hover === null || !plot.current || !tooltip.current || revealRequest < 0) return;
    const place = () => {
      const width = plot.current!.getBoundingClientRect().width;
      const tipWidth = tooltip.current!.getBoundingClientRect().width;
      const crosshair = (pointXs[hover] / 1000) * width;
      const preferred = crosshair > width / 2 ? crosshair - tipWidth - 12 : crosshair + 12;
      setTooltipLeft(Math.max(0, Math.min(preferred, width - tipWidth)));
    };
    place();
    let revealFrame = 0;
    if (pointerScroll.current !== null) {
      // WebKit can adjust document scroll when an in-flow readout grows.
      // Preserve the pointer's viewport coordinates as well as the plot's layout.
      const top = pointerScroll.current;
      pointerScroll.current = null;
      const restore = () => {
        if (window.scrollY !== top) window.scrollTo({ top, behavior: "instant" });
      };
      restore();
      revealFrame = requestAnimationFrame(restore);
    }
    if (revealPending.current) {
      revealPending.current = false;
      const revealReadout = () => {
        if (!tooltip.current) return;
        tooltip.current.scrollIntoView({ block: "nearest", inline: "nearest" });
        // WebKit can reveal only the containing SVG's box after a native tap.
        // Correct against the actual readout and the visible viewport.
        const box = tooltip.current.getBoundingClientRect();
        const top = (window.visualViewport?.offsetTop ?? 0) + 8;
        const bottom = top + (window.visualViewport?.height ?? window.innerHeight) - 16;
        const delta = box.bottom > bottom ? box.bottom - bottom : box.top < top ? box.top - top : 0;
        if (delta) window.scrollBy({ top: delta, behavior: "instant" });
      };
      revealReadout();
      // Native touch focus can settle after layout; reveal the final box as well.
      revealFrame = requestAnimationFrame(revealReadout);
    }
    const observer = new ResizeObserver(place);
    observer.observe(plot.current);
    observer.observe(tooltip.current);
    return () => {
      observer.disconnect();
      cancelAnimationFrame(revealFrame);
    };
  }, [hover, pointXs, revealRequest]);
  const move = (event: ReactPointerEvent<SVGRectElement>) => {
    const box = event.currentTarget.getBoundingClientRect();
    const target = ((event.clientX - box.left) / box.width) * 1000;
    let nearest = 0;
    let bestDist = Math.abs(pointXs[0] - target);
    for (let index = 1; index < pointXs.length; index++) {
      const dist = Math.abs(pointXs[index] - target);
      if (dist < bestDist) {
        bestDist = dist;
        nearest = index;
      }
    }
    if (matchMedia("(max-width: 760px)").matches) pointerScroll.current = window.scrollY;
    selectedPoint.current = nearest;
    setHover(nearest);
  };
  const keyPoint = (event: KeyboardEvent<SVGRectElement>) => {
    pointerScroll.current = null;
    setKeyboard(true);
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      setHover(null);
      return;
    }
    const moves: Record<string, number> = {
      ArrowLeft: selectedPoint.current - 1,
      ArrowRight: selectedPoint.current + 1,
      ArrowUp: selectedPoint.current - 1,
      ArrowDown: selectedPoint.current + 1,
      Home: 0,
      End: points.length - 1,
    };
    if (!(event.key in moves)) return;
    event.preventDefault();
    selectedPoint.current = Math.max(0, Math.min(points.length - 1, moves[event.key]));
    setHover(selectedPoint.current);
    reveal();
  };
  const readout = (point: (typeof points)[number]) =>
    `${dayLabel(point.day)}. Market value ${money(point.value)}. ${showCost ? `Cost ${money(point.cost)}. Unrealised gain ${gain(point.value - point.cost)}.` : "Cost is recorded in another currency."}${point.navNote ? ` ${point.navNote}.` : ""}`;
  const point = hover === null ? null : points[hover];
  const readoutContent = (item: ValuePoint) => (
    <>
      <p className="chart-tooltip-title">{dayLabel(item.day)}</p>
      {item.navNote && <p className="chart-tooltip-nav">{item.navNote}</p>}
      <p>
        <svg width="30" height="8" aria-hidden="true">
          <path
            d="M1 4H29"
            style={{ stroke: "var(--series-focus)" }}
            strokeWidth="2"
            strokeLinecap="round"
          />
        </svg>
        <strong>{money(item.value)}</strong>
        <span>Market value</span>
      </p>
      {showCost && (
        <p>
          <svg width="30" height="8" aria-hidden="true">
            <path
              d="M1 4H29"
              style={{ stroke: "var(--series-compare)" }}
              strokeWidth="2"
              strokeDasharray="5 4"
            />
          </svg>
          <strong>{money(item.cost)}</strong>
          <span>Cost</span>
        </p>
      )}
      {showCost && (
        <p>
          <span />
          <strong>{gain(item.value - item.cost)}</strong>
          <span>Unrealised</span>
        </p>
      )}
    </>
  );
  return (
    <>
      <div className="account-chart-plot value-chart-plot">
        <p id={instructionsId} className="sr-only">
          Use Left and Right to move between NAV dates (Up and Down also work), Home and End for the
          first and last date. Click or tap to select the nearest date. Escape hides the tooltip and
          keeps focus and the selected date.
        </p>
        <div className="account-chart-scale">
          <span>{moneyWhole(high)}</span>
          <span>{moneyWhole(low)}</span>
        </div>
        <div
          className="value-chart"
          data-keyboard={keyboard}
          ref={plot}
          onPointerUp={(event) => {
            if (event.pointerType !== "mouse" && !matchMedia("(max-width: 760px)").matches)
              reveal();
          }}
          onPointerCancel={() => setHover(null)}
          onPointerLeave={(event) => {
            if (event.pointerType === "mouse" && document.activeElement !== control.current)
              setHover(null);
          }}
        >
          <svg viewBox="0 0 1000 160" preserveAspectRatio="none" role="group" aria-label={label}>
            <path
              d="M0 14H1000 M0 82H1000 M0 150H1000"
              className="chart-grid"
              vectorEffect="non-scaling-stroke"
            />
            {showCost && (
              <polyline
                points={costPolyline}
                fill="none"
                style={{ stroke: "var(--series-compare)" }}
                strokeWidth="2"
                strokeDasharray="5 4"
                vectorEffect="non-scaling-stroke"
              />
            )}
            <polyline
              points={valuePolyline}
              fill="none"
              style={{ stroke: "var(--series-focus)" }}
              strokeWidth="2"
              strokeLinejoin="round"
              vectorEffect="non-scaling-stroke"
            />
            {point && (
              <path
                d={`M${x(point.day)},4V156`}
                className="chart-crosshair"
                vectorEffect="non-scaling-stroke"
              />
            )}
            <rect
              ref={control}
              x="0"
              y="0"
              width="1000"
              height="160"
              fill="transparent"
              vectorEffect="non-scaling-stroke"
              tabIndex={0}
              className="chart-focus"
              role="slider"
              aria-label="Mutual fund values by NAV date"
              aria-describedby={instructionsId}
              aria-valuemin={1}
              aria-valuemax={points.length}
              aria-valuenow={selectedPoint.current + 1}
              aria-valuetext={readout(points[selectedPoint.current])}
              onPointerMove={(event) => {
                if (event.pointerType === "mouse") move(event);
              }}
              onPointerDown={(event) => {
                // Suppress compatibility mouse focus after a tap scrolls the readout.
                if (event.pointerType !== "mouse") event.preventDefault();
                setKeyboard(false);
                pointerFocus.current = true;
                event.currentTarget.focus({ preventScroll: true });
                pointerFocus.current = false;
                move(event);
              }}
              onFocus={() => {
                setHover(selectedPoint.current);
                if (!pointerFocus.current) {
                  setKeyboard(true);
                  reveal();
                }
              }}
              onBlur={() => {
                setHover(null);
                setKeyboard(false);
              }}
              onKeyDown={keyPoint}
            />
          </svg>
          {points.length === 1 && (
            <>
              {showCost && (
                <span
                  className="value-chart-dot value-chart-single cost-point"
                  style={{ left: `${x(first) / 10}%`, top: `${y(points[0].cost)}px` }}
                  aria-hidden="true"
                />
              )}
              <span
                className="value-chart-dot value-chart-single"
                style={{ left: `${x(first) / 10}%`, top: `${y(points[0].value)}px` }}
                aria-hidden="true"
              />
            </>
          )}
          <p className="sr-only" role="status" aria-live="polite" aria-atomic="true">
            {point ? readout(point) : ""}
          </p>
          {point && (
            <>
              <span
                className="value-chart-dot"
                style={{ left: `${x(point.day) / 10}%`, top: `${y(point.value)}px` }}
                aria-hidden="true"
              />
            </>
          )}
          <div className="account-chart-dates">
            <span>{dayLabel(first)}</span>
            <span>{caption}</span>
            <span>{dayLabel(last)}</span>
          </div>
          <p className="chart-key-hint" aria-hidden="true">
            ← / ↑ Previous · → / ↓ Next · Home / End First / last · Esc Hide
          </p>
          <div className="value-chart-readout">
            {!point && <p className="chart-tap-prompt">Tap the chart to inspect a date</p>}
            {point && (
              <div
                ref={tooltip}
                className="chart-tooltip"
                style={{ left: tooltipLeft }}
                aria-hidden="true"
                onPointerDown={(event) => event.preventDefault()}
              >
                {readoutContent(point)}
              </div>
            )}
          </div>
        </div>
      </div>
    </>
  );
});

type GroupColumns = {
  balance: string;
  inflow: string;
  outflow: string;
  last: string;
  owed?: boolean;
};
/** Group view columns by kind. Cards and loans list what was added to the debt before what paid it. */
const GROUP_COLUMNS: Record<string, GroupColumns> = {
  Banks: {
    balance: "Balance",
    inflow: "Money in",
    outflow: "Money out",
    last: "Last confirmed balance",
  },
  "Credit cards": {
    balance: "Owed",
    inflow: "Paid",
    outflow: "Charged",
    last: "Last statement",
    owed: true,
  },
  Prepaid: { balance: "Balance", inflow: "Added", outflow: "Spent", last: "Last used" },
  Loans: {
    balance: "Owed",
    inflow: "Repaid",
    outflow: "Borrowed",
    last: "Last settled",
    owed: true,
  },
  Cash: { balance: "Balance", inflow: "Added", outflow: "Spent", last: "Last used" },
  Points: { balance: "Balance", inflow: "Added", outflow: "Used or expired", last: "Last used" },
};
function groupBalance(group: string, row: GroupRow) {
  if (GROUP_COLUMNS[group]?.owed)
    return row.balance < 0
      ? `${money(-row.balance, row.currency)} in credit`
      : money(row.balance, row.currency);
  return money(row.balance, row.currency);
}
function groupLast(group: string, row: GroupRow) {
  if (group === "Banks")
    return row.lastConfirmed
      ? `${money(row.lastConfirmed.amount, row.currency)} on ${dayLabel(row.lastConfirmed.date)}`
      : "None";
  if (group === "Credit cards")
    return row.lastStatement
      ? `${money(row.lastStatement.totalDue, row.currency)} due, to ${dayLabel(row.lastStatement.end)}`
      : "None";
  const date = ["Prepaid", "Cash", "Points"].includes(group) ? row.lastUsed : row.lastSettled;
  return date ? dayLabel(date) : "None";
}
const signedMoney = (value: number, currency: string) =>
  `${value > 0 ? "+" : ""}${money(value, currency)}`;
/** A running total that changes only on entry dates, drawn as steps. */
const StepChart = memo(function StepChart({
  points,
  currency,
  label,
  caption,
  start,
  end,
}: {
  points: { date: string; total: number }[];
  currency: string;
  label: string;
  caption: string;
  start: string;
  end: string;
}) {
  const { low, high, flat, coords } = useMemo(() => {
    let min = Infinity;
    let max = -Infinity;
    for (const point of points) {
      if (point.total < min) min = point.total;
      if (point.total > max) max = point.total;
    }
    const isFlat = max === min;
    const startTime = dayTime(start);
    const span = Math.max(1, dayTime(end) - startTime);
    const ySpan = max - min;
    const out: string[] = [];
    for (let index = 0; index < points.length; index++) {
      const point = points[index];
      const px = 8 + ((dayTime(point.date) - startTime) / span) * 984;
      if (index) {
        const prevTotal = points[index - 1].total;
        out.push(`${px},${isFlat ? 82 : 150 - ((prevTotal - min) / ySpan) * 136}`);
      }
      out.push(`${px},${isFlat ? 82 : 150 - ((point.total - min) / ySpan) * 136}`);
    }
    return { low: min, high: max, flat: isFlat, coords: out.join(" ") };
  }, [points, start, end]);
  return (
    <>
      <div className={`account-chart-plot${flat ? " account-chart-flat" : ""}`}>
        <div className="account-chart-scale">
          <span>{money(high, currency)}</span>
          {!flat && <span>{money(low, currency)}</span>}
        </div>
        <svg viewBox="0 0 1000 160" preserveAspectRatio="none" role="img" aria-label={label}>
          <path
            d={flat ? "M0 82H1000" : "M0 14H1000 M0 82H1000 M0 150H1000"}
            className="chart-grid"
            vectorEffect="non-scaling-stroke"
          />
          <polyline
            points={coords}
            fill="none"
            style={{ stroke: "var(--series-focus)" }}
            strokeWidth="2"
            vectorEffect="non-scaling-stroke"
          />
        </svg>
      </div>
      {flat && <p className="chart-flat-note">No change in this period</p>}
      <div className="account-chart-dates">
        <span>{dayLabel(start)}</span>
        <span>{caption}</span>
        <span>{dayLabel(end)}</span>
      </div>
    </>
  );
});
/** List amounts: the main currency needs no code; others show it after the amount (`120.00 USD`). */
const listAmount = (value: number, currency: string) =>
  currency === data.meta.ledger.defaultCurrency || !isCurrency(currency)
    ? money(value, currency)
    : moneyCode(value, currency);
const openingOnly = (snapshot: DashboardData) =>
  snapshot.transactions.every((entry) =>
    entry.postings.some((posting) => posting.account === "Equity:Opening Balances"),
  );
const visibleAccountGroup = (group: string, investmentsEnabled: boolean) =>
  group !== "People" &&
  group !== "Other accounts" &&
  (investmentsEnabled || group !== "Investments");
const AccountSummary = memo(function AccountSummary() {
  const snapshot = useDashboard();
  const showOpening = useMemo(() => {
    const unitHoldings =
      moduleSettings(snapshot.meta.ledger).investments !== false &&
      snapshot.transactions.some((entry) =>
        entry.postings.some(
          (posting) =>
            isFund(posting.currency) &&
            snapshot.meta.accounts[posting.account]?.kind === "investment",
        ),
      );
    return !unitHoldings && openingOnly(snapshot);
  }, [snapshot]);
  return showOpening ? <OpeningAccounts /> : <DetailedAccounts />;
});
export default AccountSummary;
/** Each currency's own total and its groups, never its accounts: the list beside it names each account once. */
function CurrencySummary({
  accounts,
  onOpenGroup,
}: {
  accounts: ReturnType<typeof balanceAccounts>;
  onOpenGroup: (group: string) => void;
}) {
  const currencies = currencyOrder(accounts.map((account) => account.currency));
  return (
    <div className="currency-groups currency-summary">
      {currencies.map((currency) => {
        const members = accounts.filter((account) => account.currency === currency);
        const present = groups.filter((group) =>
          members.some((account) => account.group === group),
        );
        return (
          <section className="panel" key={currency} aria-label={`${currency} accounts`}>
            <PanelHeader title={`${currency} accounts`}>
              <strong>
                {money(
                  members.reduce((sum, account) => sum + account.balance, 0),
                  currency,
                )}
              </strong>
            </PanelHeader>
            <ul className="currency-group-rows">
              {present.map((group) => {
                const inGroup = members.filter((account) => account.group === group);
                const total = fromMinor(
                  inGroup.reduce(
                    (sum, account) =>
                      sum + groupSign(group, account.account) * toMinor(account.balance, currency),
                    0,
                  ),
                  currency,
                );
                const owed = GROUP_COLUMNS[group]?.owed && total > 0;
                return (
                  <li key={group}>
                    <button
                      type="button"
                      className="currency-group-row"
                      title={`Show ${group}: all accounts`}
                      onClick={() => onOpenGroup(group)}
                    >
                      <span className="account-group-name">{group}</span>
                      <span className="num">
                        {money(total, currency)}
                        {owed ? " owed" : ""}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          </section>
        );
      })}
    </div>
  );
}
function CurrencyGroups({
  accounts,
  onDetails,
  children,
}: {
  children?: ReactNode;
  accounts: ReturnType<typeof balanceAccounts>;
  onDetails: (account: string) => void;
}) {
  const currencies = currencyOrder(accounts.map((account) => account.currency));
  return (
    <div className={`currency-groups${currencies.length === 1 ? " single-currency" : ""}`}>
      {currencies.map((currency) => {
        const members = accounts.filter((account) => account.currency === currency);
        return (
          <section
            className="panel"
            key={currency}
            aria-label={currencies.length > 1 ? `${currency} accounts` : "Net balance"}
          >
            <PanelHeader title={currencies.length > 1 ? `${currency} accounts` : "Net balance"}>
              <strong>
                {money(
                  members.reduce((sum, account) => sum + account.balance, 0),
                  currency,
                )}
              </strong>
            </PanelHeader>
            {members.map((account) => (
              <div className="currency-account-row" key={account.key}>
                <div>
                  <button
                    type="button"
                    className="account-link"
                    onClick={(e) => {
                      e.currentTarget.focus();
                      onDetails(account.account);
                    }}
                  >
                    {short(account.account)}
                  </button>
                  <small>
                    {account.group === "Credit cards"
                      ? "Card · " +
                        (account.balance === 0 ? "paid off" : "owed, including unbilled charges")
                      : ((kind) => (kind ? kind[0].toUpperCase() + kind.slice(1) : account.group))(
                          data.meta.accounts[account.account]?.kind,
                        )}
                  </small>
                </div>
                <span>
                  {money(
                    account.group === "Credit cards" ? Math.abs(account.balance) : account.balance,
                    currency,
                  )}
                  {account.group === "Credit cards" && account.balance < 0 ? " owed" : ""}
                </span>
              </div>
            ))}
            {currencies.length === 1 && children}
          </section>
        );
      })}
    </div>
  );
}
function OpeningAccounts() {
  const snapshot = useDashboard();
  const [detailsAccount, setDetailsAccount] = useState<string | null>(null);
  const { date, points, monetary, mixed } = useMemo(() => {
    let last = "";
    for (const entry of snapshot.transactions) if (entry.date > last) last = entry.date;
    const openingDate = last || snapshot.meta.ledger.startDate;
    const investmentsEnabled = moduleSettings(snapshot.meta.ledger).investments !== false;
    const accounts = balanceAccounts(snapshot.transactions, openingDate || "9999-12-31").filter(
      (account) => visibleAccountGroup(account.group, investmentsEnabled),
    );
    const pointsAccounts = accounts.filter((account) => account.group === "Points");
    const monetaryAccounts = accounts.filter((account) => account.group !== "Points");
    return {
      date: openingDate,
      points: pointsAccounts,
      monetary: monetaryAccounts,
      mixed: currencyOrder(monetaryAccounts.map((account) => account.currency)).length > 1,
    };
  }, [snapshot]);
  const invitation = (
    <section className="empty viewing-empty opening-invitation">
      <Icon name="accounts" />
      <strong>{date ? "Only opening balances so far." : "No opening balances yet."}</strong>
      <p>
        {date
          ? "Your account activity will appear as you add expenses and check statements."
          : "Enter what each account holds today, or add your first expense."}
      </p>
      <div className="empty-actions">
        <a className="button primary" href={`${import.meta.env.BASE_URL}add/`}>
          Add your first expense
        </a>
        {!monetary.length && !data.transactions.length && (
          <a className="button" href={`${import.meta.env.BASE_URL}add/?setup=today`}>
            Set up opening balances
          </a>
        )}
      </div>
    </section>
  );
  return (
    <section className="page accounts opening-accounts">
      <PageHeader
        title="Accounts"
        subtitle={
          date ? `Opening balances · ${dayLabel(date)}` : "Balances in each account’s own currency."
        }
      />
      {monetary.length ? (
        <>
          {mixed && (
            <section className="panel net-worth">
              <PanelHeader title="Net balance">
                <strong>{moneyTotal(sumCurrencies(monetary, (account) => account.balance))}</strong>
              </PanelHeader>
            </section>
          )}
          <CurrencyGroups accounts={monetary} onDetails={setDetailsAccount}>
            {!mixed && invitation}
          </CurrencyGroups>
          {mixed && (
            <>
              <p className="panel-note">Card debt is subtracted within its currency.</p>
              <div className="panel">{invitation}</div>
            </>
          )}
        </>
      ) : (
        <div className="panel">{invitation}</div>
      )}
      {points.length > 0 && (
        <section className="panel" aria-label="Points">
          <PanelHeader title="Points" />
          {points.map((account) => (
            <div className="currency-account-row" key={account.key}>
              <button
                type="button"
                className="account-link"
                onClick={() => setDetailsAccount(account.account)}
              >
                {short(account.account)}
              </button>
              <span>{money(account.balance, account.currency)}</span>
            </div>
          ))}
        </section>
      )}
      {detailsAccount && (
        <AccountDialog account={detailsAccount} onClose={() => setDetailsAccount(null)} />
      )}
    </section>
  );
}

type BalanceAccount = ReturnType<typeof balanceAccounts>[number];
type Holding = {
  account: BalanceAccount;
  activity: ReturnType<typeof accountActivity<Transaction>>;
  prices: DashboardData["prices"][number] | undefined;
  price: ReturnType<typeof priceOn>;
  currency: string;
  costCurrency: string;
  costs: Record<string, number>;
  value: number;
  cost: number;
};

function buildValueSeries(
  items: Holding[],
  start: string,
  earliest: string,
  asOf: string,
): ValuePoint[] {
  return valueSeries(
    items.map((item) => ({
      ...item,
      activity: item.activity.map((row) => ({ ...row, cost: row.costs[item.currency] || 0 })),
    })),
    start < earliest ? earliest : start,
    asOf,
  ).map((point) => {
    const carriedDates = [
      ...new Set(
        items
          .filter((item) => item.activity.some((row) => row.date <= point.day && row.balance !== 0))
          .map((item) => priceOn(item.prices, point.day)?.date)
          .filter((date): date is string => !!date && date !== point.day),
      ),
    ];
    return {
      day: point.day,
      value: point.value,
      cost: point.cost,
      navNote: carriedDates.length
        ? `NAV of ${carriedDates.map(dayLabel).join(" and ")} (carried forward)`
        : undefined,
    };
  });
}

function combinedCurrencyMaps(...maps: Record<string, number>[]) {
  const sum: Record<string, number> = {};
  for (const map of maps) {
    for (const [code, value] of Object.entries(map)) sum[code] = (sum[code] || 0) + value;
  }
  return sum;
}

const isContextMenuKey = (event: KeyboardEvent<HTMLElement>) =>
  event.key === "ContextMenu" || (event.shiftKey && event.key === "F10");

/** Left-hand account search and list; owns "find" query state so typing never re-renders the activity table. */
const AccountListNav = memo(function AccountListNav({
  accounts,
  visibleGroups,
  holdingsByKey,
  priced,
  portfolio,
  openGroup,
  selectedKey,
  chooseAccount,
  openGroupView,
  buildAccountMenu,
  openContextMenu,
}: {
  accounts: BalanceAccount[];
  visibleGroups: string[];
  holdingsByKey: Map<string, Holding>;
  priced: boolean;
  portfolio: boolean;
  openGroup: string;
  selectedKey: string | undefined;
  chooseAccount: (
    account: { account: string; currency: string },
    mode?: "push" | "replace",
  ) => void;
  openGroupView: (group: string, mode?: "push" | "replace") => void;
  buildAccountMenu: (account: BalanceAccount, onShowActivity: () => void) => MenuItem[];
  openContextMenu: ReturnType<typeof useContextMenu>["open"];
}) {
  const [query, setQuery] = useQueryState("find", "");
  const needle = query.trim().toLowerCase();
  const { listed, listItems, groupedMembers } = useMemo(() => {
    const membersByGroup = new Map<string, BalanceAccount[]>();
    const allListed: BalanceAccount[] = [];
    const items: { key: string; group: string; account?: BalanceAccount }[] = [];
    for (const group of visibleGroups) {
      const members = accounts.filter(
        (account) => account.group === group && account.account.toLowerCase().includes(needle),
      );
      if (members.length) {
        membersByGroup.set(group, members);
        allListed.push(...members);
        items.push({ key: `group:${group}`, group });
        for (const account of members) items.push({ key: account.key, group, account });
      }
    }
    return { listed: allListed, listItems: items, groupedMembers: membersByGroup };
  }, [visibleGroups, accounts, needle]);
  const accountId = useCallback((account: { key: string }) => account.key, []);
  const moveInList = useCallback(
    (
      item: { key: string; group: string; account?: BalanceAccount },
      mode: "push" | "replace" = "push",
    ) => (item.account ? chooseAccount(item.account, mode) : openGroupView(item.group, mode)),
    [chooseAccount, openGroupView],
  );
  const itemText = useCallback(
    (item: { key: string; group: string; account?: BalanceAccount }) =>
      item.account ? short(item.account.account) : item.group,
    [],
  );
  const activeItem = portfolio
    ? `group:${PORTFOLIO}`
    : openGroup
      ? `group:${openGroup}`
      : selectedKey || null;
  const accountNav = useRowNavigation(listItems, accountId, activeItem, moveInList, 0, itemText);
  return (
    <nav className="panel account-list" id="account-context" aria-label="Accounts">
      <div className="account-list-search">
        <SearchField
          id="account-search"
          value={query}
          onChange={setQuery}
          label="Find an account"
          placeholder="Find"
          scope="Accounts"
        />
      </div>
      <div onKeyDown={accountNav.onKeyDown}>
        {visibleGroups.map((group) => {
          const members = groupedMembers.get(group);
          if (!members || !members.length) return null;
          // Totals per currency, never converted; cards and loans read as the amount owed.
          const minor: Record<string, number> = {};
          const fundTotals: Record<string, number> = {};
          for (const account of group === "Points" ? [] : members) {
            const fund = holdingsByKey.get(account.key);
            if (fund) {
              if (priced) fundTotals[fund.currency] = (fundTotals[fund.currency] || 0) + fund.value;
              else
                for (const [code, value] of Object.entries(fund.costs))
                  fundTotals[code] = (fundTotals[code] || 0) + Number(value);
            } else
              minor[account.currency] =
                (minor[account.currency] || 0) +
                groupSign(group, account.account) * toMinor(account.balance, account.currency);
          }
          const totals = { ...fundTotals };
          for (const [code, value] of Object.entries(minor))
            totals[code] = (totals[code] || 0) + fromMinor(value, code);
          const open = group === PORTFOLIO ? portfolio : openGroup === group;
          const heading = { key: `group:${group}`, group };
          return (
            <section key={group} aria-label={group}>
              <h3>
                <button
                  type="button"
                  className="account-group-open"
                  {...accountNav.rowProps(heading)}
                  aria-current={open ? "true" : undefined}
                  title={
                    group === PORTFOLIO
                      ? "Show every investment together"
                      : `Show ${group}: all accounts`
                  }
                  onClick={() => openGroupView(group)}
                >
                  <span className="account-group-name">
                    <strong>{group}</strong>
                    <Icon name="chevron-right" />
                  </span>
                  {group !== "Points" && (
                    <span className="account-group-total">
                      {currencyOrder(Object.keys(totals))
                        .map((code) => listAmount(totals[code], code))
                        .join(" · ")}
                    </span>
                  )}
                </button>
              </h3>
              {members.map((account) => {
                const fund = holdingsByKey.get(account.key);
                const amount = fund
                  ? priced
                    ? listAmount(fund.value, fund.currency)
                    : moneyTotal(fund.costs)
                  : listAmount(
                      groupSign(group, account.account) * account.balance,
                      account.currency,
                    );
                const name = short(account.account);
                const openMenuItems = () =>
                  buildAccountMenu(account, () => {
                    chooseAccount(account);
                    accountNav.focusRow(account.key);
                  });
                return (
                  <button
                    key={account.key}
                    type="button"
                    className="account-row"
                    {...accountNav.rowProps({ key: account.key, group, account })}
                    aria-current={account.key === selectedKey ? "true" : undefined}
                    onClick={() => chooseAccount(account)}
                    data-copy={`${name}\t${amount}`}
                    onContextMenu={(event) =>
                      openContextMenu(event, openMenuItems(), event.currentTarget)
                    }
                    onKeyDownCapture={(event) => {
                      if (isContextMenuKey(event))
                        openContextMenu(event, openMenuItems(), event.currentTarget);
                    }}
                  >
                    <span className="account-row-name" title={name}>
                      {name}
                    </span>
                    <span className="num">{amount}</span>
                  </button>
                );
              })}
            </section>
          );
        })}
        {!listed.length && (
          <div className="empty">
            <strong>No accounts match</strong>
            <span>Check the spelling, or clear the search.</span>
            <button
              type="button"
              className="button"
              onClick={() => {
                setQuery("");
                requestAnimationFrame(() =>
                  document.getElementById("account-search")?.focus({ preventScroll: true }),
                );
              }}
            >
              Clear Search
            </button>
          </div>
        )}
      </div>
    </nav>
  );
});

function DetailedAccounts() {
  const snapshot = useDashboard();
  const [detailsAccount, setDetailsAccount] = useState<string | null>(null);
  const { investmentsEnabled, priced, visibleGroups, latest, earliest, defaultAcct } =
    useMemo(() => {
      const invEnabled = moduleSettings(snapshot.meta.ledger).investments !== false;
      const selectable = Object.fromEntries(
        Object.entries(snapshot.meta.accounts).filter(
          ([, meta]) => meta.kind !== "person" && (invEnabled || meta.kind !== "investment"),
        ),
      );
      const hasPrices = invEnabled && snapshot.prices.length > 0;
      const visGroups = groups.filter((group) => visibleAccountGroup(group, invEnabled));
      let maxDate = "";
      let minDate = "";
      for (const entry of snapshot.transactions) {
        if (entry.date > maxDate) maxDate = entry.date;
        if (!minDate || entry.date < minDate) minDate = entry.date;
      }
      // A NAV published after the last recorded entry still moves fund values, so the date can reach it.
      let latestDate = maxDate;
      for (const series of snapshot.prices) {
        const endDate = series.dates.at(-1);
        if (endDate && endDate > latestDate) latestDate = endDate;
      }
      const earliestDate = minDate && minDate < latestDate ? minDate : latestDate;
      return {
        investmentsEnabled: invEnabled,
        priced: hasPrices,
        visibleGroups: visGroups,
        latest: latestDate,
        earliest: earliestDate,
        defaultAcct: defaultAccount(selectable),
      };
    }, [snapshot]);
  const isValidAsOf = useCallback(
    (value: string) => /^\d{4}-\d{2}-\d{2}$/.test(value) && value >= earliest && value <= latest,
    [earliest, latest],
  );
  const [asOf, setAsOf] = useQueryState("asOf", latest, isValidAsOf);
  // The address names the account, adding its currency when it differs from the default.
  const [accountParam, setAccountParam] = useQueryState("account", defaultAcct);
  // A group view starts with the last 30 days; an account keeps this month to date.
  const groupNamed =
    accountParam !== PORTFOLIO && (visibleGroups as string[]).includes(accountParam);
  const [period, setPeriod] = useQueryState("period", groupNamed ? "30" : "month", isValidPeriod);
  const [transfersParam, setTransfers] = useQueryState("transfers", "", isShownTransfers);
  const [selectedId, setSelectedId] = useQueryState("entry", "");
  const { accounts, monetary, currencyAccounts } = useMemo(() => {
    const all = balanceAccounts(snapshot.transactions, asOf).filter((account) =>
      visibleAccountGroup(account.group, investmentsEnabled),
    );
    const mon = all.filter((account) => account.group !== "Points");
    const cur = mon.filter((account) => !isFund(account.currency));
    return { accounts: all, monetary: mon, currencyAccounts: cur };
  }, [snapshot, asOf, investmentsEnabled]);
  const portfolio = investmentsEnabled && accountParam === PORTFOLIO;
  const openGroup =
    groupNamed && accounts.some((account) => account.group === accountParam) ? accountParam : "";
  const showTransfers = transfersParam === "shown";
  const [paramAccount, paramCurrency] = accountParam.split("|");
  const matches = useMemo(
    () =>
      accounts.filter(
        (account) =>
          account.account === paramAccount &&
          (!paramCurrency || account.currency === paramCurrency),
      ),
    [accounts, paramAccount, paramCurrency],
  );
  const selected = !portfolio && matches.length === 1 ? matches[0] : undefined;
  useEffect(() => {
    if (selected && !paramCurrency && selected.currency !== data.meta.ledger.defaultCurrency)
      setAccountParam(`${selected.account}|${selected.currency}`, "replace");
  }, [selected?.account, selected?.currency, paramCurrency, setAccountParam]);
  const [contextExpanded, setContextExpanded] = useState(false);
  const holdingsScroll = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const scroller = holdingsScroll.current;
    if (!scroller) return;
    const measure = () => {
      const cells = scroller.querySelectorAll("thead th");
      const sticky = cells[0].getBoundingClientRect().width;
      const last = cells[cells.length - 1].getBoundingClientRect().width;
      scroller.style.setProperty("--sticky-width", `${sticky}px`);
      scroller.style.setProperty(
        "--numeric-width",
        `${Math.max(1, scroller.clientWidth - sticky)}px`,
      );
      const overflow =
        scroller.querySelector("table")!.getBoundingClientRect().width > scroller.clientWidth + 1;
      scroller.style.setProperty(
        "--scroll-tail",
        `${overflow && !matchMedia("(max-width: 760px)").matches ? Math.max(0, scroller.clientWidth - sticky - last) : 0}px`,
      );
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(scroller);
    return () => observer.disconnect();
  }, [portfolio]);
  // Fund units at the latest NAV on or before the date, against the cost of the units held.
  const { holdings, holdingsByKey } = useMemo(() => {
    const items: Holding[] = accounts
      .filter((account) => isFund(account.currency))
      .map((account) => {
        const fundActivity = accountActivity(
          snapshot.transactions,
          account.account,
          account.currency,
          asOf,
        );
        const series =
          snapshot.prices.find(
            (item) =>
              item.commodity === account.currency &&
              item.currency === snapshot.meta.accounts[account.account]?.currency,
          ) || snapshot.prices.find((item) => item.commodity === account.currency);
        const price = priceOn(series, asOf);
        const costs = fundActivity.at(-1)?.costs || {};
        const declaredCurrency = snapshot.meta.accounts[account.account]?.currency;
        const costCurrency =
          declaredCurrency && isCurrency(declaredCurrency)
            ? declaredCurrency
            : Object.keys(costs)[0] || snapshot.meta.ledger.defaultCurrency;
        const currency = series?.currency || costCurrency;
        return {
          account,
          activity: fundActivity,
          prices: series,
          price,
          currency,
          costCurrency,
          costs,
          value: price ? marketValue(account.balance, price.nav) : costs[currency] || 0,
          cost: costs[currency] || 0,
        };
      });
    return {
      holdings: items,
      holdingsByKey: new Map(items.map((item) => [item.account.key, item])),
    };
  }, [snapshot, accounts, asOf]);
  const holding = selected ? holdingsByKey.get(selected.key) : undefined;
  const activity = useMemo(
    () =>
      holding
        ? holding.activity
        : selected
          ? accountActivity(snapshot.transactions, selected.account, selected.currency, asOf)
          : [],
    [snapshot, holding, selected, asOf],
  );
  const start = useMemo(() => {
    if (period === "all") return earliest;
    if (period === "month") return `${asOf.slice(0, 7)}-01`;
    const date = new Date(dayTime(asOf));
    date.setUTCDate(date.getUTCDate() - 29);
    return date.toISOString().slice(0, 10);
  }, [period, earliest, asOf]);
  const { visible, showActivityYear, opening } = useMemo(() => {
    const asOfYear = asOf.slice(0, 4);
    const vis: typeof activity = [];
    let openBal = 0;
    let hasOtherYear = false;
    for (const row of activity) {
      if (row.date < start) {
        openBal = row.balance;
      } else {
        vis.push(row);
        if (!hasOtherYear && row.date.slice(0, 4) !== asOfYear) hasOtherYear = true;
      }
    }
    return { visible: vis, showActivityYear: hasOtherYear, opening: openBal };
  }, [activity, start, asOf]);
  const grouped = useMemo(
    () =>
      openGroup
        ? groupView({
            entries: snapshot.transactions,
            group: openGroup,
            start,
            asOf,
            metadata: snapshot.meta.accounts,
            confirmedBalances: snapshot.confirmedBalances ?? [],
            cardStatements: snapshot.cardStatements ?? [],
          })
        : null,
    [snapshot, openGroup, start, asOf],
  );
  const { transfers, groupRows } = useMemo(() => {
    if (!grouped)
      return {
        transfers: 0,
        groupRows: [] as typeof grouped extends null
          ? never
          : NonNullable<typeof grouped>["activity"],
      };
    let internalCount = 0;
    for (const row of grouped.activity) if (row.internal) internalCount++;
    const filtered = showTransfers
      ? grouped.activity
      : grouped.activity.filter((row) => !row.internal);
    return { transfers: internalCount, groupRows: filtered };
  }, [grouped, showTransfers]);
  const card = selected?.group === "Credit cards";
  // A card's ledger balance is negative while money is owed; show what's owed as a positive amount.
  const shown = (balance: number) => (card ? -balance : balance);
  const { low, high, flat, coords } = useMemo(() => {
    if (!selected || holding) return { low: 0, high: 0, flat: true, coords: "" };
    const sign = card ? -1 : 1;
    const pts: { date: string; balance: number }[] = [{ date: start, balance: sign * opening }];
    for (const row of visible) pts.push({ date: row.date, balance: sign * row.balance });
    pts.push({ date: asOf, balance: sign * selected.balance });
    let min = Infinity;
    let max = -Infinity;
    for (const pt of pts) {
      if (pt.balance < min) min = pt.balance;
      if (pt.balance > max) max = pt.balance;
    }
    const isFlat = max === min;
    const startTime = dayTime(start);
    const span = Math.max(1, dayTime(asOf) - startTime);
    const ySpan = max - min;
    const out: string[] = [];
    for (let index = 0; index < pts.length; index++) {
      const pt = pts[index];
      const px = 8 + ((dayTime(pt.date) - startTime) / span) * 984;
      if (index) {
        const prevBal = pts[index - 1].balance;
        out.push(`${px},${isFlat ? 82 : 150 - ((prevBal - min) / ySpan) * 136}`);
      }
      out.push(`${px},${isFlat ? 82 : 150 - ((pt.balance - min) / ySpan) * 136}`);
    }
    return { low: min, high: max, flat: isFlat, coords: out.join(" ") };
  }, [selected, holding, card, start, opening, visible, asOf]);
  type ActivityKey = "date" | "description" | "in" | "out" | "balance";
  const [sort, setSort] = useQueryState("sort", "date-desc", isValidActivitySort);
  const [sortKey, sortDirection] = sort.split("-") as [ActivityKey, "asc" | "desc"];
  const cashColumns = useColumnWidths("ledger-activity-columns-v2", {
    date: 76,
    in: 104,
    out: 104,
    balance: 120,
  });
  // A fund's activity counts units: Units and Cost take In and Out's places, Units held the balance's.
  const fundColumns = useColumnWidths("fund-activity-columns", {
    date: 76,
    in: 104,
    price: 120,
    out: 120,
    balance: 112,
  });
  const { widths, resizer } = holding ? fundColumns : cashColumns;
  // Date order keeps the ledger's own sequence; the running balance always follows that order.
  const rows = useMemo(() => {
    const factor = sortDirection === "asc" ? 1 : -1;
    if (sortKey === "date") return sortDirection === "desc" ? [...visible].reverse() : visible;
    return [...visible].sort(
      (a, b) =>
        factor *
        (sortKey === "description"
          ? descriptionCollator.compare(a.entry.description, b.entry.description)
          : holding
            ? sortKey === "in"
              ? a.change - b.change
              : sortKey === "out"
                ? a.costChange - b.costChange
                : a.balance - b.balance
            : sortKey === "in"
              ? Math.max(0, a.change) - Math.max(0, b.change)
              : sortKey === "out"
                ? Math.max(0, -a.change) - Math.max(0, -b.change)
                : a.balance - b.balance),
    );
  }, [visible, sortKey, sortDirection, holding]);
  const heading = (key: ActivityKey, label: string, numeric = false) => (
    <th
      scope="col"
      className={numeric ? "th-num" : ""}
      aria-label={label}
      aria-sort={sortKey === key ? (sortDirection === "asc" ? "ascending" : "descending") : "none"}
    >
      <button
        type="button"
        className="sort-button"
        title={`Sort by ${label.toLowerCase()}`}
        onClick={() =>
          setSort(
            `${key}-${sortKey === key ? (sortDirection === "asc" ? "desc" : "asc") : key === "description" ? "asc" : "desc"}`,
          )
        }
      >
        {label}
        <span className="sort-indicator" aria-hidden="true">
          {sortKey === key ? (sortDirection === "asc" ? "▲" : "▼") : ""}
        </span>
      </button>
      {key === "description" ? resizer("description", label, "in") : resizer(key, label)}
    </th>
  );
  const menu = useContextMenu();
  const datePicker = useRef<HTMLInputElement>(null);
  const selectionHeading = useRef<HTMLHeadingElement>(null);
  const focusDrill = useRef(false);
  const returnHolding = useRef<string | null>(null);
  const previousAccount = useRef(accountParam);
  const announceDate = useRef<string | null>(null);
  const changeDate = (next: string) => {
    if (next === asOf || next < earliest || next > latest) return;
    announceDate.current = next;
    setAsOf(next);
    setSelectedId("");
  };
  const shiftDay = (days: number) => {
    const date = new Date(`${asOf}T12:00:00Z`);
    date.setUTCDate(date.getUTCDate() + days);
    const next = date.toISOString().slice(0, 10);
    if (next >= earliest && next <= latest) {
      changeDate(next);
    }
  };
  const entryRows: { entry: { id: string; description: string } }[] = openGroup ? groupRows : rows;
  const detailEntries = useMemo(
    () => entryRows.map((row) => row.entry as Transaction),
    [entryRows],
  );
  const selectedEntry = useMemo(
    () =>
      selectedId
        ? (entryRows.find((row) => row.entry.id === selectedId)?.entry as Transaction | undefined)
        : undefined,
    [entryRows, selectedId],
  );

  const chooseAccount = useCallback(
    (account: { account: string; currency: string }, mode: "push" | "replace" = "push") => {
      setAccountParam(
        account.currency === data.meta.ledger.defaultCurrency
          ? account.account
          : `${account.account}|${account.currency}`,
        mode,
      );
      setSelectedId("", "replace");
    },
    [setAccountParam, setSelectedId],
  );
  const openGroupView = useCallback(
    (group: string, mode: "push" | "replace" = "push") => {
      setAccountParam(group, mode);
      setSelectedId("", "replace");
    },
    [setAccountParam, setSelectedId],
  );
  const buildAccountMenu = useCallback(
    (account: BalanceAccount, onShowActivity: () => void): MenuItem[] => {
      const fund = holdingsByKey.get(account.key);
      return [
        { label: "Show Activity", action: onShowActivity },
        {
          label: "Find Its Entries in Explorer",
          action: () =>
            navigate(
              `explorer/?q=${encodeURIComponent(short(account.account).split(" · ").at(-1) || "")}`,
            ),
        },
        "separator",
        {
          label: "Copy Account Name",
          action: () => copyAndAnnounce(short(account.account), "account name"),
        },
        {
          label: "Copy Ledger Account",
          action: () => copyAndAnnounce(account.account, "ledger account"),
        },
        ...(isFund(account.currency)
          ? [
              {
                label: priced ? "Copy Market Value" : "Copy Recorded Cost",
                action: () =>
                  copyAndAnnounce(
                    priced
                      ? (fund?.value ?? account.balance).toFixed(2)
                      : moneyTotal(fund?.costs || {}),
                    priced ? "market value" : "recorded cost",
                  ),
              },
              {
                label: "Copy Units",
                action: () => copyAndAnnounce(account.balance.toFixed(3), "units"),
              },
            ]
          : [
              {
                label: "Copy Balance",
                action: () =>
                  copyAndAnnounce(
                    (account.group === "Credit cards"
                      ? Math.abs(account.balance)
                      : account.balance
                    ).toFixed(account.group === "Points" ? 0 : 2),
                    "balance",
                  ),
              },
            ]),
      ];
    },
    [holdingsByKey, priced],
  );
  const rowId = useCallback((row: { entry: { id: string } }) => row.entry.id, []);
  const rowDescription = useCallback(
    (row: { entry: { description: string } }) => row.entry.description,
    [],
  );
  const follow = useCallback(
    (row: { entry: { id: string } }) => {
      if (selectedId) setSelectedId(row.entry.id, "replace");
    },
    [selectedId, setSelectedId],
  );
  const entryNav = useRowNavigation(
    entryRows,
    rowId,
    selectedId || null,
    follow,
    0,
    rowDescription,
  );
  const close = useCallback(() => {
    const id = selectedId;
    setSelectedId("");
    if (id) requestAnimationFrame(() => entryNav.focusRow(id, true));
  }, [selectedId, setSelectedId, entryNav]);
  useEscape(!!selectedEntry, close);

  // Funds first, then the accounts valued at what's been paid in.
  const {
    investments,
    fundValue,
    fundCost,
    contributions,
    gainTotals,
    investmentTotals,
    netWorth,
    groupTotals,
  } = useMemo(() => {
    const valueOf = (account: BalanceAccount) =>
      holdingsByKey.get(account.key)?.value ?? account.balance;
    const valueCurrency = (account: BalanceAccount) =>
      holdingsByKey.get(account.key)?.currency || account.currency;
    const inv = accounts
      .filter((account) => account.group === "Investments")
      .sort((a, b) => Number(isFund(b.currency)) - Number(isFund(a.currency)));
    const fVal = sumCurrencies(holdings, (item: Holding) => item.value);
    const fCost: Record<string, number> = {};
    for (const item of holdings)
      for (const [currency, cost] of Object.entries(item.costs))
        fCost[currency] = (fCost[currency] || 0) + cost;
    const contrib = sumCurrencies(
      inv.filter((account) => !isFund(account.currency)),
      (account: BalanceAccount) => account.balance,
    );
    const gains = sumCurrencies(
      holdings.filter((item) => Object.keys(item.costs).every((code) => code === item.currency)),
      (item: Holding) => item.value - item.cost,
    );
    const invTotals = combinedCurrencyMaps(priced ? fVal : fCost, contrib);
    const nw = combinedCurrencyMaps(
      !priced ? fCost : {},
      sumCurrencies(
        priced ? monetary : currencyAccounts,
        (account: BalanceAccount) => valueOf(account),
        (account: BalanceAccount) => valueCurrency(account),
      ),
    );
    const metricGroups = [
      "Banks",
      "Prepaid",
      "Credit cards",
      ...(investmentsEnabled ? ["Investments"] : []),
    ];
    const gTotals = metricGroups.map((group) => {
      const members = accounts.filter((account) => account.group === group);
      const total =
        group === "Investments" && !priced
          ? invTotals
          : sumCurrencies(
              members,
              (account: BalanceAccount) => valueOf(account) * (group === "Credit cards" ? -1 : 1),
              (account: BalanceAccount) => valueCurrency(account),
            );
      return { group, count: members.length, total };
    });
    return {
      investments: inv,
      fundValue: fVal,
      fundCost: fCost,
      contributions: contrib,
      gainTotals: gains,
      investmentTotals: invTotals,
      netWorth: nw,
      groupTotals: gTotals,
    };
  }, [accounts, holdings, holdingsByKey, priced, monetary, currencyAccounts, investmentsEnabled]);
  useLayoutEffect(() => {
    const changedAccount = previousAccount.current !== accountParam;
    previousAccount.current = accountParam;
    // A history return removes the old heading/link. Stable picker and list
    // controls retain focus; only replace a disappearing drill-down opener.
    const returning = changedAccount && document.activeElement === document.body;
    if (focusDrill.current || (returning && selected?.key === returnHolding.current)) {
      focusDrill.current = false;
      selectionHeading.current?.focus();
      announce(
        `${selected ? short(selected.account) : "Investments"}. Balances as of ${dayLabel(asOf)}.`,
      );
    } else if (returning && portfolio && returnHolding.current) {
      const link = [
        ...document.querySelectorAll<HTMLAnchorElement>(".holdings-table a[data-account]"),
      ].find((link) => link.dataset.account === returnHolding.current);
      link?.focus();
    }
  }, [accountParam, portfolio, selected, asOf]);
  useEffect(() => {
    if (announceDate.current !== asOf) return;
    announceDate.current = null;
    const balance = portfolio
      ? `Investments ${moneyTotal(investmentTotals)}`
      : selected
        ? `${short(selected.account)} ${holding ? (priced ? "market value" : "recorded cost") : "balance"} ${holding ? (priced ? money(holding.value, holding.currency) : moneyTotal(holding.costs)) : money(card ? -selected.balance : selected.balance, selected.currency)}`
        : "Account not found";
    announce(`Balances as of ${dayLabel(asOf)}; ${balance}.`);
  }, [asOf, portfolio, selected, holding, priced, investmentTotals, card]);
  const accountTitle = portfolio
    ? "Investments"
    : openGroup || (selected ? short(selected.account) : "Account not found");
  useEffect(() => {
    document.title = `${accountTitle} — Accounts — Ledger`;
  }, [accountTitle]);
  const drillInto = (account: (typeof accounts)[number]) => {
    returnHolding.current = account.key;
    focusDrill.current = true;
    chooseAccount(account);
  };
  const accountHref = (account: (typeof accounts)[number]) => {
    const params = new URLSearchParams(typeof window === "undefined" ? "" : window.location.search);
    params.set(
      "account",
      account.currency === data.meta.ledger.defaultCurrency
        ? account.account
        : `${account.account}|${account.currency}`,
    );
    params.delete("entry");
    return `?${params}`;
  };
  const periodSelect = (
    <label className="compact-field">
      <span>Period</span>
      <select
        className="field"
        value={period}
        onChange={(event) => {
          setPeriod(event.target.value);
          setSelectedId("");
        }}
      >
        {Object.entries(PERIODS).map(([value, label]) => (
          <option key={value} value={value}>
            {label}
          </option>
        ))}
      </select>
    </label>
  );
  const legend = (
    <span className="value-chart-legend">
      <span>
        <svg width="30" height="8" aria-hidden="true">
          <path d="M1 4H29" className="value-key" />
        </svg>
        Market value
      </span>
      <span>
        <svg width="30" height="8" aria-hidden="true">
          <path d="M1 4H29" className="cost-key" strokeDasharray="5 4" />
        </svg>
        Cost
      </span>
    </span>
  );
  const portfolioSeries = useMemo(() => {
    if (!portfolio || !priced || !holdings.length) return [];
    return currencyOrder(holdings.map((item) => item.currency)).map((currency) => {
      const currencyHoldings = holdings.filter((item) => item.currency === currency);
      const showCost = currencyHoldings.every((item) =>
        Object.keys(item.costs).every((code) => code === currency),
      );
      return {
        currency,
        items: buildValueSeries(currencyHoldings, start, earliest, asOf),
        showCost,
      };
    });
  }, [portfolio, priced, holdings, start, earliest, asOf]);
  const holdingSeries = useMemo(
    () => (holding && priced ? buildValueSeries([holding], start, earliest, asOf) : null),
    [holding, priced, start, earliest, asOf],
  );
  const describe = (
    name: string,
    items: { day: string; value: number; cost: number }[],
    currency: string,
    showCost = true,
  ) =>
    `${name} from ${dayLabel(items[0].day)} to ${dayLabel(items.at(-1)!.day)}: market value ${money(items[0].value, currency)} to ${money(items.at(-1)!.value, currency)}, ${showCost ? `against the cost recorded in ${currency}, ${money(items.at(-1)!.cost, currency)}.` : "Cost remains in its recorded currency."}`;
  const navNote = (price: { date: string } | null) =>
    price ? `NAV of ${dayLabel(price.date)}` : "At recorded cost";

  // The account list is already a column, so entry details float over the page instead of adding a third.
  return (
    <div className="accounts-container">
      {detailsAccount && (
        <AccountDialog account={detailsAccount} onClose={() => setDetailsAccount(null)} />
      )}
      <div className="split">
        <section
          className="page accounts"
          data-context-expanded={contextExpanded}
          data-portfolio={portfolio}
          data-group={openGroup || undefined}
        >
          <PageHeader
            title="Accounts"
            subtitle={`Balances as of ${dayLabel(asOf)}, from every recorded entry including opening balances and pending entries. ${investmentsEnabled ? (priced ? "Mutual funds are valued at the latest NAV on or before that day. " : "Investments show recorded cost; no recorded prices available. ") : ""}Forecasts are left out.`}
          >
            {selected && (
              <button
                type="button"
                className="button"
                onClick={(e) => {
                  e.currentTarget.focus();
                  setDetailsAccount(selected.account);
                }}
              >
                Account details
              </button>
            )}
            <span className="compact-field" id="as-of-label">
              Balances as of
            </span>
            <div className="segmented month-stepper" role="group" aria-labelledby="as-of-label">
              <button
                type="button"
                className="icon-button"
                aria-label="Previous day"
                title="Previous day"
                disabled={asOf <= earliest}
                onClick={() => shiftDay(-1)}
              >
                <Icon name="chevron-left" />
              </button>
              <span className="month-select date-select">
                <Icon name="calendar" />
                <button
                  type="button"
                  className="date-button"
                  aria-label={`Balances as of ${dayLabel(asOf)}. Choose a date`}
                  onClick={() => {
                    try {
                      datePicker.current?.showPicker();
                    } catch {
                      datePicker.current?.focus();
                    }
                  }}
                >
                  {dayLabel(asOf)}
                </button>
                <input
                  ref={datePicker}
                  className="date-input"
                  type="date"
                  tabIndex={-1}
                  aria-hidden="true"
                  min={earliest}
                  max={latest}
                  value={asOf}
                  onChange={(event) => {
                    if (event.target.value) {
                      changeDate(event.target.value);
                    }
                  }}
                />
              </span>
              <button
                type="button"
                className="icon-button"
                aria-label="Next day"
                title="Next day"
                disabled={asOf >= latest}
                onClick={() => shiftDay(1)}
              >
                <Icon name="chevron-right" />
              </button>
            </div>
            {asOf !== latest && (
              <button
                type="button"
                className="button"
                onClick={() => {
                  changeDate(latest);
                }}
              >
                Latest
              </button>
            )}
          </PageHeader>
          <button
            type="button"
            className="button plain accounts-context-toggle"
            aria-expanded={contextExpanded}
            aria-controls="account-totals account-context"
            onClick={() => setContextExpanded((value) => !value)}
          >
            {contextExpanded ? "Less account context" : "More account context"}
            <Icon name="chevron-up-down" />
          </button>
          <section className="panel">
            <PanelHeader title="Net worth">
              <span className="summary-total">{moneyTotal(netWorth)}</span>
            </PanelHeader>
          </section>
          {currencyOrder(currencyAccounts.map((account) => account.currency)).length > 1 && (
            <>
              <CurrencySummary
                accounts={currencyAccounts}
                onOpenGroup={(group) => openGroupView(group)}
              />
              <p className="panel-note">
                Each currency has its own total. Card debt is subtracted within that currency.
              </p>
            </>
          )}
          <section className="metrics" id="account-totals" aria-label="Totals by kind of account">
            {groupTotals.map(({ group, count: memberCount, total }) => {
              const note =
                group === "Investments" && !priced
                  ? "Recorded cost and contributions"
                  : group === "Investments" && !holdings.length
                    ? "Contributions since the ledger began, not market value"
                    : GROUP_LABEL[group].note;
              return (
                <div
                  className="metric"
                  key={group}
                  data-selected={portfolio && group === PORTFOLIO}
                >
                  <p className="metric-label">
                    {group === "Credit cards" &&
                    Object.values(total).every((value) => (value as number) < 0)
                      ? "Credit on cards"
                      : GROUP_LABEL[group].total}
                  </p>
                  <p className="metric-value">{moneyTotal(total)}</p>
                  <p className="metric-note" title={note}>
                    {plural(memberCount, "account")} · {note}
                  </p>
                </div>
              );
            })}
          </section>
          <label className="compact-field accounts-picker">
            <span>Account</span>
            <select
              className="field"
              aria-label="Choose account"
              value={
                portfolio
                  ? PORTFOLIO
                  : openGroup
                    ? openGroup
                    : selected
                      ? selected.currency === data.meta.ledger.defaultCurrency
                        ? selected.account
                        : `${selected.account}|${selected.currency}`
                      : ""
              }
              onChange={(event) => {
                setAccountParam(event.target.value);
                setSelectedId("", "replace");
              }}
            >
              {!portfolio && !openGroup && !selected && (
                <option value="" disabled>
                  Account not found
                </option>
              )}
              {visibleGroups
                .filter(
                  (group) =>
                    (group === PORTFOLIO && investmentsEnabled) ||
                    accounts.some((account) => account.group === group),
                )
                .map((group) => (
                  <option key={`all-${group}`} value={group}>
                    {group} · all accounts
                  </option>
                ))}
              {visibleGroups.map((group) => (
                <optgroup key={group} label={group}>
                  {accounts
                    .filter((account) => account.group === group)
                    .map((account) => (
                      <option
                        key={account.key}
                        value={
                          account.currency === data.meta.ledger.defaultCurrency
                            ? account.account
                            : `${account.account}|${account.currency}`
                        }
                      >
                        {short(account.account)}
                        {account.currency !== data.meta.ledger.defaultCurrency &&
                        !isFund(account.currency)
                          ? ` (${account.currency})`
                          : ""}
                      </option>
                    ))}
                </optgroup>
              ))}
            </select>
          </label>
          <div className="accounts-workspace">
            <AccountListNav
              accounts={accounts}
              visibleGroups={visibleGroups}
              holdingsByKey={holdingsByKey}
              priced={priced}
              portfolio={portfolio}
              openGroup={openGroup}
              selectedKey={selected?.key}
              chooseAccount={chooseAccount}
              openGroupView={openGroupView}
              buildAccountMenu={buildAccountMenu}
              openContextMenu={menu.open}
            />
            {!portfolio && !openGroup && !selected && (
              <section className="panel account-not-found">
                <PanelHeader
                  title={matches.length > 1 ? "Choose an account currency" : "Account not found"}
                />
                <div className="empty">
                  <p>
                    {matches.length > 1 ? (
                      "This account has more than one commodity. Choose the account and currency from the list."
                    ) : (
                      <>
                        No account matches <code>{breakable(accountParam)}</code> on{" "}
                        {dayLabel(asOf)}. Choose another account or a later date.
                      </>
                    )}
                  </p>
                  {investmentsEnabled && (
                    <button
                      type="button"
                      className="button"
                      onClick={() => {
                        focusDrill.current = true;
                        setAccountParam(PORTFOLIO);
                        setSelectedId("", "replace");
                      }}
                    >
                      Back to Investments
                    </button>
                  )}
                </div>
              </section>
            )}
            {portfolio && (
              <div className="stack">
                <section className="panel">
                  <PanelHeader
                    title="Investments"
                    headingRef={selectionHeading}
                    meta={
                      priced
                        ? "Mutual funds at market value; other investments at what's been paid in since the ledger began"
                        : "At recorded cost; no recorded prices available"
                    }
                  >
                    <span className="summary-total">{moneyTotal(investmentTotals)}</span>
                  </PanelHeader>
                  <dl className="fund-stats">
                    <div>
                      <dt>{priced ? "Mutual funds" : "Fund cost"}</dt>
                      <dd>
                        {moneyTotal(fundValue)}
                        <span className="row-sub">
                          {plural(holdings.length, "fund")} {priced ? "at market value" : "at cost"}
                        </span>
                      </dd>
                    </div>
                    <div>
                      <dt>Fund cost</dt>
                      <dd>
                        {moneyTotal(fundCost)}
                        <span className="row-sub">Of the units held</span>
                      </dd>
                    </div>
                    {priced && (
                      <div>
                        <dt>Unrealised gain</dt>
                        <dd>
                          {holdings.every((item) =>
                            Object.keys(item.costs).every((code) => code === item.currency),
                          )
                            ? moneyTotal(gainTotals)
                            : "Different cost currencies"}
                          <span className="row-sub">{"Per currency"} over cost</span>
                        </dd>
                      </div>
                    )}
                    <div>
                      <dt>Other investments</dt>
                      <dd>
                        {moneyTotal(contributions)}
                        <span className="row-sub">Contributions</span>
                      </dd>
                    </div>
                  </dl>
                  {portfolioSeries.length
                    ? portfolioSeries.map(({ currency, items, showCost }) => (
                        <div className="account-chart" key={currency}>
                          <div className="account-chart-head">
                            <h3>Mutual funds over time · {currency}</h3>
                            {legend}
                            {periodSelect}
                          </div>
                          <ValueChart
                            key={`${accountParam}-${start}-${asOf}-${items.length}`}
                            points={items}
                            showCost={showCost}
                            currency={currency}
                            label={describe("All mutual funds", items, currency, showCost)}
                            caption="Units at the latest available NAV on each date, against the cost of the units held"
                          />
                        </div>
                      ))
                    : null}
                </section>
                <section className="panel">
                  <PanelHeader
                    title="Holdings"
                    meta={`As of ${dayLabel(asOf)} · ${priced ? "Latest recorded prices" : "Recorded cost"}`}
                  />
                  <p className="panel-note holdings-scroll-hint">
                    {priced
                      ? "Scroll across to compare units, NAV, cost, value and gain."
                      : "Compare units and recorded cost."}{" "}
                    Account names stay in view.
                  </p>
                  <div
                    ref={holdingsScroll}
                    className="table-scroll holdings-scroll"
                    onScroll={(event) => {
                      event.currentTarget.dataset.scrolled = String(
                        event.currentTarget.scrollLeft > 1,
                      );
                    }}
                    tabIndex={0}
                    role="region"
                    aria-label="Investment holdings"
                  >
                    <table className="data-table holdings-table" role="table">
                      <thead>
                        <tr>
                          <th>Account</th>
                          <th className="th-num">Units</th>
                          {priced && <th className="th-num">NAV</th>}
                          <th className="th-num">Cost</th>
                          <th className="th-num">Value</th>
                          {priced && <th className="th-num">Gain</th>}
                        </tr>
                      </thead>
                      <tbody>
                        {investments.map((account) => {
                          const fund = holdingsByKey.get(account.key);
                          return (
                            <tr
                              key={account.key}
                              className="interactive"
                              onClick={(event) => {
                                if (
                                  !(
                                    event.target instanceof Element &&
                                    event.target.closest("a[href]")
                                  ) &&
                                  event.button === 0 &&
                                  !event.metaKey &&
                                  !event.ctrlKey &&
                                  !event.altKey &&
                                  !event.shiftKey &&
                                  !hasSelectedText(event)
                                )
                                  drillInto(account);
                              }}
                              onContextMenu={(event) =>
                                menu.open(
                                  event,
                                  buildAccountMenu(account, () => drillInto(account)),
                                  event.currentTarget,
                                )
                              }
                              onKeyDownCapture={(event) => {
                                if (menu.keyOpens(event))
                                  menu.open(
                                    event,
                                    buildAccountMenu(account, () => drillInto(account)),
                                    event.currentTarget,
                                  );
                              }}
                            >
                              <td>
                                <a
                                  className="row-open"
                                  href={accountHref(account)}
                                  data-account={account.key}
                                  onAuxClick={(event) => event.stopPropagation()}
                                  onClick={(event) => {
                                    event.stopPropagation();
                                    if (
                                      event.button !== 0 ||
                                      event.metaKey ||
                                      event.ctrlKey ||
                                      event.shiftKey ||
                                      event.altKey
                                    )
                                      return;
                                    event.preventDefault();
                                    if (!hasSelectedText(event)) drillInto(account);
                                  }}
                                >
                                  <span className="row-title">{short(account.account)}</span>
                                  <span className="row-sub">
                                    {fund ? navNote(fund.price) : "At contributions"}
                                  </span>
                                </a>
                              </td>
                              <td className="num" data-label="Units">
                                {fund ? units(account.balance) : ""}
                              </td>
                              {priced && (
                                <td className="num" data-label="NAV">
                                  {fund?.price ? nav(fund.price.nav, fund.currency) : ""}
                                </td>
                              )}
                              <td className="num" data-label="Cost">
                                {fund
                                  ? moneyTotal(fund.costs)
                                  : money(account.balance, account.currency)}
                              </td>
                              <td className="num" data-label="Value">
                                {fund && !priced
                                  ? moneyTotal(fund.costs)
                                  : money(
                                      fund ? fund.value : account.balance,
                                      fund?.currency || account.currency,
                                    )}
                              </td>
                              {priced && (
                                <td className="num" data-label="Gain">
                                  {fund ? (
                                    <>
                                      {Object.keys(fund.costs).every(
                                        (code) => code === fund.currency,
                                      )
                                        ? gain(fund.value - fund.cost, fund.currency)
                                        : "Different cost currency"}
                                      <span className="row-sub">
                                        {Object.keys(fund.costs).every(
                                          (code) => code === fund.currency,
                                        )
                                          ? percent(fund.value - fund.cost, fund.cost)
                                          : ""}
                                      </span>
                                    </>
                                  ) : (
                                    ""
                                  )}
                                </td>
                              )}
                            </tr>
                          );
                        })}
                      </tbody>
                      <tfoot>
                        <tr>
                          <td>Total</td>
                          <td />
                          {priced && <td />}
                          <td className="num">
                            {moneyTotal(combinedCurrencyMaps(fundCost, contributions))}
                          </td>
                          <td className="num">{moneyTotal(investmentTotals)}</td>
                          {priced && (
                            <td className="num">{holdings.length ? moneyTotal(gainTotals) : ""}</td>
                          )}
                        </tr>
                      </tfoot>
                    </table>
                  </div>
                </section>
              </div>
            )}
            {grouped &&
              (() => {
                const columns = GROUP_COLUMNS[openGroup] || GROUP_COLUMNS.Banks;
                const order: ("inflow" | "outflow")[] = columns.owed
                  ? ["outflow", "inflow"]
                  : ["inflow", "outflow"];
                const currencies = currencyOrder(grouped.totals.map((total) => total.currency));
                const showYear = groupRows.some((row) => row.date.slice(0, 4) !== asOf.slice(0, 4));
                const closing = currencies
                  .map((currency) =>
                    money(
                      grouped.totals.find((total) => total.currency === currency)!.closing,
                      currency,
                    ),
                  )
                  .join(" · ");
                return (
                  <div className="stack group-view" data-group={openGroup}>
                    {openGroup !== "Points" && (
                      <section className="panel" aria-label="Total over time">
                        <PanelHeader
                          title={openGroup}
                          headingRef={selectionHeading}
                          meta={`${plural(grouped.accounts.length, "account")} · ${columns.owed ? "amount owed" : "total"} on ${dayLabel(asOf)}`}
                        >
                          <span className="summary-total">{closing}</span>
                        </PanelHeader>
                        {currencies.map((currency, index) => {
                          const total = grouped.totals.find((item) => item.currency === currency)!;
                          const increase = columns.owed ? columns.outflow : columns.inflow,
                            decrease = columns.owed ? columns.inflow : columns.outflow;
                          return (
                            <div
                              className="account-chart group-chart"
                              key={currency}
                              data-currency={currency}
                            >
                              <div className="account-chart-head">
                                <h3>
                                  Total over time{currencies.length > 1 ? ` · ${currency}` : ""}
                                </h3>
                                {index === 0 && periodSelect}
                              </div>
                              <dl className="fund-stats group-stats">
                                <div>
                                  <dt>At the start</dt>
                                  <dd>{money(total.opening, currency)}</dd>
                                </div>
                                <div>
                                  <dt>{increase}</dt>
                                  <dd>{money(total.increase, currency)}</dd>
                                </div>
                                <div>
                                  <dt>{decrease}</dt>
                                  <dd>{money(total.decrease, currency)}</dd>
                                </div>
                                <div>
                                  <dt>On {dayShort(asOf)}</dt>
                                  <dd>{money(total.closing, currency)}</dd>
                                </div>
                              </dl>
                              <StepChart
                                points={total.points}
                                currency={currency}
                                start={start}
                                end={asOf}
                                caption={
                                  columns.owed
                                    ? "Amount owed across the group"
                                    : "Running total across the group"
                                }
                                label={`${openGroup}${currencies.length > 1 ? ` in ${currency}` : ""} from ${dayLabel(start)} to ${dayLabel(asOf)}: ${columns.owed ? "owed" : "total"} ${money(total.opening, currency)} at the start, ${money(total.closing, currency)} at the end.`}
                              />
                            </div>
                          );
                        })}
                        <p className="panel-note">
                          Each currency has its own total; amounts in different currencies are never
                          added. Transfers between {openGroup} leave the total unchanged.
                        </p>
                      </section>
                    )}
                    <section className="panel" aria-label={`${openGroup} accounts`}>
                      <PanelHeader
                        title={openGroup === "Points" ? "Points" : "Accounts"}
                        headingRef={openGroup === "Points" ? selectionHeading : undefined}
                        meta={`${PERIODS[period]} · balances on ${dayLabel(asOf)}`}
                      >
                        {openGroup === "Points" && periodSelect}
                      </PanelHeader>
                      <div className="table-scroll">
                        <table className="data-table group-accounts-table" role="table">
                          <thead>
                            <tr>
                              <th scope="col">Account</th>
                              <th scope="col" className="th-num">
                                {columns.balance}
                              </th>
                              {order.map((key) => (
                                <th scope="col" className="th-num" key={key}>
                                  {columns[key]}
                                </th>
                              ))}
                              <th scope="col">{columns.last}</th>
                            </tr>
                          </thead>
                          <tbody>
                            {grouped.accounts.map((row) => (
                              <tr key={row.key}>
                                <th scope="row" data-label="Account">
                                  <a
                                    className="row-open"
                                    href={accountHref({
                                      account: row.account,
                                      currency: row.currency,
                                    } as (typeof accounts)[number])}
                                    onClick={(event) => {
                                      if (
                                        event.button !== 0 ||
                                        event.metaKey ||
                                        event.ctrlKey ||
                                        event.shiftKey ||
                                        event.altKey
                                      )
                                        return;
                                      event.preventDefault();
                                      focusDrill.current = true;
                                      chooseAccount({
                                        account: row.account,
                                        currency: row.currency,
                                      });
                                    }}
                                  >
                                    <span className="row-title">{short(row.account)}</span>
                                    {row.currency !== data.meta.ledger.defaultCurrency && (
                                      <span className="row-sub">{row.currency}</span>
                                    )}
                                  </a>
                                </th>
                                <td className="num" data-label={columns.balance}>
                                  {groupBalance(openGroup, row)}
                                </td>
                                {order.map((key) => (
                                  <td className="num" data-label={columns[key]} key={key}>
                                    {money(row[key], row.currency)}
                                  </td>
                                ))}
                                <td className="group-last" data-label={columns.last}>
                                  {groupLast(openGroup, row)}
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </section>
                    <section className="panel" aria-label={`${openGroup} activity`}>
                      <PanelHeader
                        title="Activity"
                        meta={`${plural(groupRows.length, "entry", "entries")} · ${PERIODS[period].toLowerCase()}${!showTransfers && transfers ? ` · ${plural(transfers, "transfer")} between ${openGroup} hidden` : ""}`}
                      >
                        <label className="checkbox group-transfers">
                          <input
                            type="checkbox"
                            role="switch"
                            checked={showTransfers}
                            onChange={(event) => {
                              setTransfers(event.target.checked ? "shown" : "", "replace");
                              setSelectedId("", "replace");
                            }}
                          />
                          Show transfers between {openGroup}
                        </label>
                      </PanelHeader>
                      {groupRows.length ? (
                        <div className="table-scroll">
                          <table
                            className="data-table activity-table group-activity-table"
                            role="table"
                          >
                            <colgroup>
                              <col style={{ width: showYear ? 108 : 76 }} />
                              <col />
                              <col style={{ width: 168 }} />
                            </colgroup>
                            <thead>
                              <tr>
                                <th scope="col">Date</th>
                                <th scope="col">Description</th>
                                <th scope="col" className="th-num">
                                  Change
                                </th>
                              </tr>
                            </thead>
                            <tbody onKeyDown={entryNav.onKeyDown}>
                              {groupRows.map((row) => {
                                const dateLabel = dayLabel(row.date);
                                const isSelected = selectedId === row.entry.id;
                                const changeEntries = Object.entries(row.changes);
                                const changeCodes =
                                  changeEntries.length <= 1
                                    ? changeEntries.map(([code]) => code)
                                    : currencyOrder(changeEntries.map(([code]) => code));
                                const copyChanges = changeEntries.map(([code, value]) =>
                                  money(value, code),
                                );
                                return (
                                  <tr
                                    key={row.entry.id}
                                    className="interactive"
                                    data-selected={isSelected}
                                    data-internal={row.internal ? "true" : undefined}
                                    onClick={(event) => {
                                      if (hasSelectedText(event)) return;
                                      setSelectedId(row.entry.id);
                                      entryNav.focusRow(row.entry.id);
                                    }}
                                    onContextMenu={(event) =>
                                      menu.open(
                                        event,
                                        entryMenu(
                                          row.entry as Transaction,
                                          () => setSelectedId(row.entry.id),
                                          "journal",
                                          row.entry.date.slice(0, 7),
                                        ),
                                        event.currentTarget,
                                      )
                                    }
                                  >
                                    <td className="date">
                                      <time dateTime={row.date} aria-label={dateLabel}>
                                        {showYear ? dateLabel : dayShort(row.date)}
                                      </time>
                                    </td>
                                    <td>
                                      <EntryLink
                                        entryId={row.entry.id}
                                        className="row-open"
                                        {...entryNav.rowProps(row)}
                                        aria-current={isSelected ? "true" : undefined}
                                        aria-controls="transaction-inspector"
                                        data-copy={[
                                          dateLabel,
                                          row.entry.description,
                                          ...copyChanges,
                                        ].join("\t")}
                                        onOpen={() => {
                                          setSelectedId(row.entry.id);
                                          entryNav.focusRow(row.entry.id);
                                        }}
                                        onKeyDown={(event) => {
                                          if (menu.keyOpens(event))
                                            menu.open(
                                              event,
                                              entryMenu(
                                                row.entry as Transaction,
                                                () => setSelectedId(row.entry.id),
                                                "journal",
                                                row.entry.date.slice(0, 7),
                                              ),
                                              event.currentTarget.closest("tr"),
                                            );
                                        }}
                                      >
                                        <span className="row-title">{row.entry.description}</span>
                                        <span className="row-sub">
                                          {row.internal
                                            ? `Transfer between ${row.accounts.map((name) => short(name)).join(" and ")}`
                                            : row.accounts.map((name) => short(name)).join(", ")}
                                        </span>
                                      </EntryLink>
                                    </td>
                                    <td className="num group-change" data-label="Change">
                                      {changeCodes.map((code) => (
                                        <span key={code}>
                                          {signedMoney(row.changes[code], code)}
                                        </span>
                                      ))}
                                    </td>
                                  </tr>
                                );
                              })}
                            </tbody>
                          </table>
                        </div>
                      ) : (
                        <div className="empty">
                          <strong>No activity in this period</strong>
                          <span>
                            {transfers && !showTransfers
                              ? `Only transfers between ${openGroup} happened in this period.`
                              : "The totals carry forward from earlier entries."}{" "}
                            Choose a longer period to see more.
                          </span>
                        </div>
                      )}
                    </section>
                  </div>
                );
              })()}
            {selected && (
              <div className="stack">
                <section className="panel">
                  <PanelHeader
                    title={short(selected.account)}
                    headingRef={selectionHeading}
                    meta={
                      <>
                        {holding ? "Mutual fund" : selected.group} ·{" "}
                        <code>{breakable(selected.account)}</code>
                      </>
                    }
                  >
                    <span className={holding || card ? "fund-headline-group" : undefined}>
                      {holding && (
                        <span className="summary-total-label">
                          {priced ? "Market value" : "Recorded cost"}
                        </span>
                      )}
                      {card && (
                        <span className="summary-total-label">
                          {selected.balance <= 0 ? "Owed" : "In credit"}
                        </span>
                      )}
                      <span className={`summary-total${holding ? " fund-headline" : ""}`}>
                        {holding
                          ? priced
                            ? money(holding.value, holding.currency)
                            : moneyTotal(holding.costs)
                          : money(
                              card ? Math.abs(selected.balance) : selected.balance,
                              selected.currency,
                            )}
                      </span>
                    </span>
                  </PanelHeader>
                  {holding && (
                    <dl className="fund-stats">
                      <div>
                        <dt>Units</dt>
                        <dd>{units(selected.balance)}</dd>
                      </div>
                      {priced && (
                        <div>
                          <dt>NAV</dt>
                          <dd>
                            {holding.price ? nav(holding.price.nav, holding.currency) : "—"}
                            <span className="row-sub">
                              {holding.price ? dayLabel(holding.price.date) : "At recorded cost"}
                            </span>
                          </dd>
                        </div>
                      )}
                      <div>
                        <dt>Cost</dt>
                        <dd>
                          {moneyTotal(holding.costs)}
                          <span className="row-sub">
                            {selected.balance
                              ? `${moneyTotal(Object.fromEntries(Object.entries(holding.costs).map(([code, value]) => [code, value / selected.balance])), 4)} a unit`
                              : ""}
                          </span>
                        </dd>
                      </div>
                      {priced && (
                        <div>
                          <dt>Unrealised gain</dt>
                          <dd>
                            {Object.keys(holding.costs).every((code) => code === holding.currency)
                              ? gain(holding.value - holding.cost, holding.currency)
                              : "Different cost currency"}
                            <span className="row-sub">
                              {Object.keys(holding.costs).every((code) => code === holding.currency)
                                ? percent(holding.value - holding.cost, holding.cost)
                                : ""}{" "}
                              over cost
                            </span>
                          </dd>
                        </div>
                      )}
                    </dl>
                  )}
                  {holding && !priced && (
                    <p className="panel-note">
                      Showing recorded cost. No recorded prices available.
                    </p>
                  )}
                  {holding ? (
                    holdingSeries ? (
                      <div className="account-chart">
                        <div className="account-chart-head">
                          <h3>Market value over time</h3>
                          {legend}
                          {periodSelect}
                        </div>
                        <ValueChart
                          key={`${accountParam}-${start}-${asOf}-${holdingSeries.length}`}
                          points={holdingSeries}
                          showCost={Object.keys(holding.costs).every(
                            (code) => code === holding.currency,
                          )}
                          currency={holding.currency}
                          label={describe(
                            short(selected.account),
                            holdingSeries,
                            holding.currency,
                            Object.keys(holding.costs).every((code) => code === holding.currency),
                          )}
                          caption="Units held at the latest available NAV on each date"
                        />
                      </div>
                    ) : null
                  ) : (
                    <div className="account-chart">
                      <div className="account-chart-head">
                        <h3>
                          {card
                            ? selected.balance <= 0
                              ? "Owed"
                              : "In credit"
                            : selected.group === "Investments"
                              ? "Contributions"
                              : "Balance"}{" "}
                          over time
                        </h3>
                        {periodSelect}
                      </div>
                      <div className={`account-chart-plot${flat ? " account-chart-flat" : ""}`}>
                        <div className="account-chart-scale">
                          <span>{money(high, selected.currency)}</span>
                          {!flat && <span>{money(low, selected.currency)}</span>}
                        </div>
                        <svg
                          viewBox="0 0 1000 160"
                          preserveAspectRatio="none"
                          role="img"
                          aria-label={`${short(selected.account)} from ${dayLabel(start)} to ${dayLabel(asOf)}: opening ${money(opening, selected.currency)}, closing ${money(selected.balance, selected.currency)}${card ? "; a card balance is negative while money is owed" : ""}.`}
                        >
                          <path
                            d={flat ? "M0 82H1000" : "M0 14H1000 M0 82H1000 M0 150H1000"}
                            className="chart-grid"
                            vectorEffect="non-scaling-stroke"
                          />
                          <polyline
                            points={coords}
                            fill="none"
                            style={{ stroke: "var(--series-focus)" }}
                            strokeWidth="2"
                            vectorEffect="non-scaling-stroke"
                          />
                        </svg>
                      </div>
                      {flat && <p className="chart-flat-note">No change in this period</p>}
                      <div className="account-chart-dates">
                        <span>{dayLabel(start)}</span>
                        <span>
                          {card
                            ? "Amount owed: charges raise it, payments lower it"
                            : "Running ledger balance"}
                        </span>
                        <span>{dayLabel(asOf)}</span>
                      </div>
                    </div>
                  )}
                </section>
                <section className="panel">
                  <PanelHeader
                    title="Activity"
                    meta={`${plural(visible.length, "entry", "entries")} · ${PERIODS[period].toLowerCase()} · ${holding ? `${units(opening)} units held at the start` : `${card ? "owed at the start" : "opening balance"} ${money(shown(opening), selected.currency)}`}`}
                  />
                  {visible.length ? (
                    <div className="table-scroll">
                      <table
                        className={`data-table activity-table${holding ? " fund-activity-table" : ""}`}
                        role="table"
                      >
                        {holding ? (
                          <colgroup>
                            <col
                              style={{
                                width: showActivityYear ? Math.max(108, widths.date) : widths.date,
                              }}
                            />
                            <col />
                            <col style={{ width: widths.in }} />
                            <col style={{ width: widths.price }} />
                            <col style={{ width: widths.out }} />
                            <col style={{ width: widths.balance }} />
                          </colgroup>
                        ) : (
                          <colgroup>
                            <col
                              style={{
                                width: showActivityYear ? Math.max(108, widths.date) : widths.date,
                              }}
                            />
                            <col />
                            <col style={{ width: widths.in }} />
                            <col style={{ width: widths.out }} />
                            <col style={{ width: widths.balance }} />
                          </colgroup>
                        )}
                        <thead>
                          <tr>
                            {heading("date", "Date")}
                            {heading("description", "Description")}
                            {holding ? (
                              <>
                                {heading("in", "Units", true)}
                                <th
                                  scope="col"
                                  className="th-num"
                                  title="Cost of each unit bought, or the average cost of each unit sold"
                                >
                                  Cost per unit{resizer("price", "Cost per unit")}
                                </th>
                                {heading("out", "Cost", true)}
                                {heading("balance", "Units held", true)}
                              </>
                            ) : (
                              <>
                                {heading("in", card ? "Paid" : "In", true)}
                                {heading("out", card ? "Charged" : "Out", true)}
                                {heading("balance", card ? "Owed" : "Balance", true)}
                              </>
                            )}
                          </tr>
                        </thead>
                        <tbody onKeyDown={entryNav.onKeyDown}>
                          {rows.map((row) => {
                            const dateLabel = dayLabel(row.date);
                            const isSelected = selectedId === row.entry.id;
                            const changeText = money(row.change, selected.currency);
                            return (
                              <tr
                                key={`${row.entry.id}-${row.date}`}
                                className="interactive"
                                data-selected={isSelected}
                                onClick={(event) => {
                                  if (hasSelectedText(event)) return;
                                  setSelectedId(row.entry.id);
                                  entryNav.focusRow(row.entry.id);
                                }}
                                onContextMenu={(event) =>
                                  menu.open(
                                    event,
                                    entryMenu(
                                      row.entry as Transaction,
                                      () => setSelectedId(row.entry.id),
                                      "journal",
                                      row.entry.date.slice(0, 7),
                                    ),
                                    event.currentTarget,
                                  )
                                }
                              >
                                <td className="date">
                                  <time dateTime={row.date} aria-label={dateLabel}>
                                    {showActivityYear ? dateLabel : dayShort(row.date)}
                                  </time>
                                </td>
                                <td>
                                  <EntryLink
                                    entryId={row.entry.id}
                                    className="row-open"
                                    {...entryNav.rowProps(row)}
                                    aria-current={isSelected ? "true" : undefined}
                                    aria-controls="transaction-inspector"
                                    data-copy={`${dateLabel}\t${row.entry.description}\t${changeText}\t${selected.account}`}
                                    onOpen={() => {
                                      setSelectedId(row.entry.id);
                                      entryNav.focusRow(row.entry.id);
                                    }}
                                    onKeyDown={(event) => {
                                      if (menu.keyOpens(event))
                                        menu.open(
                                          event,
                                          entryMenu(
                                            row.entry as Transaction,
                                            () => setSelectedId(row.entry.id),
                                            "journal",
                                            row.entry.date.slice(0, 7),
                                          ),
                                          event.currentTarget.closest("tr"),
                                        );
                                    }}
                                  >
                                    <span className="row-title">{row.entry.description}</span>
                                    <span className="row-sub">
                                      {row.entry.status === "Pending" ? "Unclassified" : "Cleared"}
                                    </span>
                                  </EntryLink>
                                </td>
                                {holding ? (
                                  <>
                                    <td
                                      className={`num${row.change > 0 ? " credit" : ""}`}
                                      data-label="Units"
                                    >
                                      {row.change > 0 ? "+" : ""}
                                      {units(row.change)}
                                    </td>
                                    <td className="num" data-label="Cost per unit">
                                      {row.change
                                        ? moneyTotal(
                                            Object.fromEntries(
                                              Object.entries(row.costChanges).map(
                                                ([code, value]) => [
                                                  code,
                                                  Math.abs(value / row.change),
                                                ],
                                              ),
                                            ),
                                            4,
                                          )
                                        : ""}
                                    </td>
                                    <td className="num" data-label="Cost">
                                      {moneyTotal(row.costChanges)}
                                    </td>
                                    <td className="num activity-balance" data-label="Units held">
                                      {units(row.balance)}
                                    </td>
                                  </>
                                ) : (
                                  <>
                                    <td className="num credit" data-label={card ? "Paid" : "In"}>
                                      {row.change > 0 ? changeText : ""}
                                    </td>
                                    <td className="num" data-label={card ? "Charged" : "Out"}>
                                      {row.change < 0 ? money(-row.change, selected.currency) : ""}
                                    </td>
                                    <td
                                      className="num activity-balance"
                                      data-label={card ? "Owed" : "Balance"}
                                    >
                                      {money(shown(row.balance), selected.currency)}
                                    </td>
                                  </>
                                )}
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <div className="empty">
                      <strong>No activity in this period</strong>
                      <span>
                        {holding
                          ? "The units carry forward from earlier entries; their value still moves with the NAV."
                          : "The balance carries forward from earlier entries."}{" "}
                        Choose a longer period to see them.
                      </span>
                    </div>
                  )}
                </section>
              </div>
            )}
          </div>
        </section>
        <TransactionDetails
          transaction={selectedEntry || null}
          onClose={close}
          entries={detailEntries}
          onStep={(id) => setSelectedId(id, "replace")}
        />
        {menu.element}
      </div>
    </div>
  );
}
