import { ForecastMatches } from "./payment-match";
import { ForecastSkip, ForecastSkipped, ForecastSkips } from "./skip-due-date";
import "./styles/live.css";
import {
  lazy,
  memo,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type KeyboardEvent,
  type PointerEvent,
  type ReactNode,
} from "react";
const Rules = lazy(() => import("./rules"));
import { dashboard as data, subscribeData, type DashboardData } from "./data";
const getDashboard = () => data;
const useDashboard = () => useSyncExternalStore(subscribeData, getDashboard, getDashboard);
const isValidSection = (v: string) => v === "overview" || v === "rules";
const isValidVariable = (value: string) => value === "on" || value === "off";
const isValidTableSort = (value: string) =>
  /^(month|recorded|committed|variable|total)-(asc|desc)$/.test(value);
import {
  moneyWhole as formatWhole,
  axisMoney as formatAxis,
  compactMoney,
} from "../scripts/formatting.mjs";
import { comparisonWindows, defaultComparisonWindow, niceScale, placeLabels } from "./chart-scale";
import {
  cumulative,
  forecastProjection,
  variableAfter as estimateAfter,
  type Point,
} from "./forecast-projection";
import { previousMonth as calendarPreviousMonth } from "../scripts/month-summary.mjs";
import {
  Delta,
  Icon,
  PageHeader,
  money,
  useColumnWidths,
  useQueryState,
  useRowNavigation,
  PanelHeader,
  dayShort,
  daysInMonth,
  monthAbbr,
  monthLong,
  monthShort,
  plural,
} from "./ui";

const mean = (values: number[]) =>
  values.length ? values.reduce((sum, value) => sum + value, 0) / values.length : 0;
// Earlier months take a fixed slot while selected, so adding or removing another month never repaints them.
const SLOTS = [
  "var(--compare-1)",
  "var(--compare-2)",
  "var(--compare-3)",
  "var(--compare-4)",
  "var(--compare-5)",
];
const slotName = (slot: number) => String.fromCharCode(65 + slot);
const FOCUS = "var(--series-focus)";

type Portion = DashboardData["forecast"]["variable"]["portions"][number];
const portionLabel = (portion: Portion) => `${portion.from}–${portion.to}`;

const Forecast = memo(function Forecast({
  online,
  loading,
}: {
  online: boolean | null;
  loading?: (title: string) => ReactNode;
}) {
  const [section, setSection] = useQueryState("section", "overview", isValidSection);
  const sections = (
    <nav className="forecast-sections" aria-label="Forecast views">
      <button
        type="button"
        className="button"
        aria-current={section === "overview" ? "page" : undefined}
        onClick={() => setSection("overview")}
      >
        Overview
      </button>
      <button
        type="button"
        className="button"
        aria-current={section === "rules" ? "page" : undefined}
        onClick={() => setSection("rules")}
      >
        Rules
      </button>
    </nav>
  );
  const content =
    section === "rules" ? (
      <Suspense fallback={null}>
        <Rules online={online} />
      </Suspense>
    ) : (
      <ForecastOverview />
    );
  return (
    <>
      {sections}
      <ForecastSkips online={online === true && section === "overview"}>
        {online && section === "overview" && <ForecastMatches />}
        {loading ? loading(section === "rules" ? "Rules" : "Forecast") : content}
      </ForecastSkips>
    </>
  );
});
export default Forecast;
function ForecastEmpty() {
  return (
    <section className="page forecast-heading">
      <PageHeader title="Forecast" subtitle="Where this month’s spending is heading." />
      <div className="panel empty viewing-empty">
        <Icon name="forecast" />
        <strong>No expenses yet.</strong>
        <p>Your forecast will appear as you add expenses.</p>
        <a className="button primary" href={`${import.meta.env.BASE_URL}add/`}>
          Add your first expense
        </a>
      </div>
    </section>
  );
}
function ForecastOverview() {
  const snapshot = useDashboard();
  const { active, hasAny } = useMemo(() => {
    const activeForecasts = snapshot.forecasts.filter(
      (forecast) =>
        forecast.items.length ||
        snapshot.months.some((month) => month.currency === forecast.currency && month.count),
    );
    return {
      active: activeForecasts,
      hasAny: activeForecasts.length > 0 || snapshot.months.some((month) => month.count > 0),
    };
  }, [snapshot]);
  if (!hasAny) return <ForecastEmpty />;
  return (
    <>
      {active.length > 1 && (
        <div className="page forecast-heading" style={{ paddingBottom: 0 }}>
          <PageHeader title="Forecast" />
        </div>
      )}
      {(active.length ? active : [snapshot.forecast]).map((forecast) => (
        <CurrencyForecast key={forecast.currency} forecast={forecast} mixed={active.length > 1} />
      ))}
    </>
  );
}

type ForecastLine = {
  month: string;
  slot: number | undefined;
  color: string | undefined;
  points: Point[];
};
type VisibleForecastLine = ForecastLine & { slot: number; color: string };
type ForecastTableRow = {
  month: string;
  phase: "actual" | "current" | "forecast";
  recorded: number;
  committed: number;
  variable: number;
  total: number;
  previousTotal: number | null;
};

// Past a shorter month's last day, its month-end total carries forward.
const valueAt = (points: Point[], day: number) =>
  points.find((point) => point.day === day)?.value ??
  (day > points.at(-1)!.day ? points.at(-1)!.value : undefined);
const endNote = (points: Point[], day: number) =>
  day > points.at(-1)!.day ? ` · month end (${points.at(-1)!.day} days)` : "";

/** Interactive forecast chart; isolates hoverDay & highlight state so pointermove never re-renders the table or variable strip. */
const ForecastChart = memo(function ForecastChart({
  currency,
  focus,
  isCurrent,
  asOfDay,
  focusDays,
  focusTotal,
  focusRecordedTotal,
  focusRecorded,
  focusForecast,
  hasHistory,
  includeVariable,
  averageVariable,
  variableMonthsCount,
  lines,
  visibleLines,
  assigned,
  full,
  earlierCount,
  firstEarlierMonth,
  toggle,
  onClearAll,
  onShowLatest,
}: {
  currency: string;
  focus: string;
  isCurrent: boolean;
  asOfDay: number;
  focusDays: number;
  focusTotal: number;
  focusRecordedTotal: number;
  focusRecorded: Point[];
  focusForecast: Point[];
  hasHistory: boolean;
  includeVariable: boolean;
  averageVariable: number;
  variableMonthsCount: number;
  lines: ForecastLine[];
  visibleLines: VisibleForecastLine[];
  assigned: Record<string, number>;
  full: boolean;
  earlierCount: number;
  firstEarlierMonth: string | undefined;
  toggle: (month: string) => void;
  onClearAll: () => void;
  onShowLatest: () => void;
}) {
  const moneyWhole = (value: number) => formatWhole(value, currency);
  const axisMoney = (value: number, max: number) => formatAxis(value, max, currency);
  const [highlight, setHighlight] = useState<string | null>(null);
  const [hoverDay, setHoverDay] = useState<number | null>(null);
  const selectedDay = useRef(asOfDay);
  const [chartWidth, setChartWidth] = useState(1000);
  const chartRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const element = chartRef.current;
    if (!element) return;
    const observer = new ResizeObserver(([entry]) =>
      setChartWidth(Math.max(0, entry.contentRect.width)),
    );
    observer.observe(element);
    return () => observer.disconnect();
  }, [hasHistory]);

  const geometry = useMemo(() => {
    const values = [
      ...visibleLines.flatMap((line) => line.points.map((point) => point.value)),
      ...focusRecorded.map((point) => point.value),
      ...focusForecast.map((point) => point.value),
    ];
    // A nice-number axis from this currency's own data, never a fixed step.
    const { low, top, ticks } = niceScale(Math.min(...values), Math.max(...values), 6);
    const compactChart = chartWidth < 520;
    const W = chartWidth;
    const H = 340;
    const left = compactChart ? 46 : 60;
    const right = compactChart ? 24 : 100;
    const topPad = 14;
    const bottom = 30;
    const dayTicks =
      chartWidth < 360
        ? [1, 15, 31]
        : chartWidth < 600
          ? [1, 8, 15, 22, 31]
          : [1, 8, 15, 22, 29, 31];
    const tooltipWidth = Math.min(300, W);
    // Hidden or transiently narrow containers have no plotting area after the axes.
    const plotW = Math.max(0, W - left - right);
    const plotH = H - topPad - bottom;
    const x = (day: number) => left + (day / 31) * plotW;
    const y = (value: number) => topPad + plotH - ((value - low) / (top - low)) * plotH;
    const buildPath = (points: Point[]) =>
      points
        .map(
          (point, index) =>
            `${index ? "L" : "M"}${x(point.day).toFixed(1)},${y(point.value).toFixed(1)}`,
        )
        .join("");
    const labelX = x(31) + (compactChart ? 9 : 12);
    const PROJECTED = "projected";
    const placed = placeLabels(
      [
        ...visibleLines.map((line) => ({
          id: line.month,
          y: y(line.points.at(-1)!.value),
          height: 19,
        })),
        ...(compactChart ? [] : [{ id: PROJECTED, y: y(focusTotal), height: 38 }]),
      ],
      topPad - 6,
      topPad + plotH + 8,
    );
    const endLabels = visibleLines.map((line) => {
      const end = line.points.at(-1)!;
      return {
        month: line.month,
        from: { x: x(end.day), y: y(end.value) },
        y: placed[line.month],
        text: monthAbbr(line.month),
      };
    });
    const projectedY = placed[PROJECTED] ?? y(focusTotal);
    const linePaths = visibleLines
      .slice()
      .reverse()
      .map((line) => ({ line, d: buildPath(line.points) }));
    const focusRecordedPath = isCurrent ? buildPath(focusRecorded) : "";
    const focusForecastPath = buildPath(focusForecast);
    return {
      top,
      ticks,
      compactChart,
      W,
      H,
      left,
      right,
      topPad,
      dayTicks,
      tooltipWidth,
      plotW,
      plotH,
      x,
      y,
      labelX,
      endLabels,
      projectedY,
      linePaths,
      focusRecordedPath,
      focusForecastPath,
    };
  }, [visibleLines, focusRecorded, focusForecast, focusTotal, isCurrent, chartWidth]);

  const {
    top,
    ticks,
    compactChart,
    W,
    H,
    left,
    right,
    topPad,
    dayTicks,
    tooltipWidth,
    plotW,
    plotH,
    x,
    y,
    labelX,
    endLabels,
    projectedY,
    linePaths,
    focusRecordedPath,
    focusForecastPath,
  } = geometry;

  const lineId = useCallback((line: { month: string }) => line.month, []);
  const noopMove = useCallback(() => undefined, []);
  const toggles = useRowNavigation(visibleLines, lineId, null, noopMove, 1);
  const pointerDay = (event: PointerEvent<SVGRectElement>) => {
    const bounds = event.currentTarget.ownerSVGElement!.getBoundingClientRect();
    if (bounds.width <= 0 || plotW <= 0) return;
    const svgX = ((event.clientX - bounds.left) / bounds.width) * W;
    selectedDay.current = Math.max(1, Math.min(31, Math.round(((svgX - left) / plotW) * 31)));
    setHoverDay(selectedDay.current);
  };
  const keyDay = (event: KeyboardEvent<SVGRectElement>) => {
    if (event.key === "Escape" && hoverDay !== null) {
      event.preventDefault();
      event.stopPropagation();
      setHoverDay(null);
      return;
    }
    const moves: Record<string, (day: number) => number> = {
      ArrowLeft: (day) => day - 1,
      ArrowRight: (day) => day + 1,
      Home: () => 1,
      End: () => 31,
    };
    if (!moves[event.key]) return;
    event.preventDefault();
    selectedDay.current = Math.max(1, Math.min(31, moves[event.key](selectedDay.current)));
    setHoverDay(selectedDay.current);
  };
  const hoverFocus =
    hoverDay === null
      ? undefined
      : hoverDay <= (isCurrent ? asOfDay : 0)
        ? valueAt(focusRecorded, hoverDay)
        : valueAt(focusForecast, hoverDay);

  return (
    <section className="panel forecast-chart-panel">
      <PanelHeader title={`${monthLong(focus)} against earlier months`}>
        {hasHistory && (
          <>
            <span className="legend-item">
              <svg width="22" height="6" aria-hidden="true">
                <path
                  d="M1 3H21"
                  style={{ stroke: FOCUS }}
                  strokeWidth="2.5"
                  strokeLinecap="round"
                />
              </svg>
              Recorded
            </span>
            <span className="legend-item">
              <svg width="22" height="6" aria-hidden="true">
                <path
                  d="M1 3H21"
                  style={{ stroke: FOCUS }}
                  strokeWidth="2.5"
                  strokeLinecap="round"
                  strokeDasharray="0.1 5"
                />
              </svg>
              Forecast
            </span>
          </>
        )}
      </PanelHeader>
      {!hasHistory ? (
        <div className="empty forecast-chart-empty">
          <Icon name="forecast" />
          <strong>No full months yet</strong>
          <p>
            The chart compares {monthLong(focus)} with earlier full months of {currency} spending.
            It appears once a whole month is recorded.
          </p>
        </div>
      ) : (
        <>
          <div className="forecast-compare-row">
            <span className="forecast-compare-label" id="compare-label">
              Compared with
            </span>
            <div
              className="month-chips"
              role="group"
              aria-labelledby="compare-label"
              onKeyDown={toggles.onKeyDown}
            >
              {visibleLines.map((line) => (
                <button
                  key={line.month}
                  type="button"
                  className="month-toggle"
                  aria-pressed="true"
                  {...toggles.rowProps(line)}
                  aria-label={`${monthLong(line.month)}, shown. Remove from the chart`}
                  title="Remove from the chart"
                  onClick={() => toggle(line.month)}
                  onPointerEnter={() => setHighlight(line.month)}
                  onPointerLeave={() => setHighlight(null)}
                  onFocus={() => setHighlight(line.month)}
                  onBlur={() => setHighlight(null)}
                >
                  <svg
                    className="compare-key"
                    data-compare-slot={line.slot}
                    width="30"
                    height="8"
                    aria-hidden="true"
                  >
                    <path d="M1 4H29" style={{ stroke: line.color }} strokeWidth="2" />
                  </svg>
                  <span>
                    {slotName(line.slot)} · {monthShort(line.month)}
                  </span>
                  <Icon name="close" />
                </button>
              ))}
              {!visibleLines.length && (
                <span className="forecast-compare-note">No earlier months</span>
              )}
            </div>
            <label className="compact-field">
              <span className="sr-only">Add a month to the chart</span>
              <select
                className="field add-month"
                value=""
                disabled={full}
                title={
                  full
                    ? `Up to ${SLOTS.length} months at once. Remove one to add another.`
                    : undefined
                }
                onChange={(event) => {
                  if (event.target.value) toggle(event.target.value);
                }}
              >
                <option value="">{full ? `${SLOTS.length} months shown` : "Add a month…"}</option>
                {lines
                  .filter((line) => !line.color)
                  .map((line) => (
                    <option key={line.month} value={line.month}>
                      {monthLong(line.month)}
                    </option>
                  ))}
              </select>
            </label>
            {visibleLines.length > 0 ? (
              <button type="button" className="button plain" onClick={onClearAll}>
                Remove All
              </button>
            ) : (
              <button type="button" className="button plain" onClick={onShowLatest}>
                {earlierCount === 1 && firstEarlierMonth
                  ? `Show ${monthShort(firstEarlierMonth)}`
                  : `Show Latest ${Math.min(3, earlierCount)}`}
              </button>
            )}
          </div>
          {compactChart && (
            <p className="forecast-chart-caption">
              <strong>{moneyWhole(focusTotal)}</strong> · {monthShort(focus)}{" "}
              {isCurrent ? "projected" : "forecast"}
            </p>
          )}
          <div
            className="forecast-chart"
            onPointerLeave={(event) => {
              if (event.pointerType !== "touch") setHoverDay(null);
            }}
          >
            <div className="forecast-chart-inner" ref={chartRef}>
              {plotW > 0 && (
                <svg
                  viewBox={`0 0 ${W} ${H}`}
                  role="img"
                  aria-label={`Cumulative expenses by day for ${monthLong(focus)}, ${isCurrent ? `recorded through day ${asOfDay}, then forecast` : "forecast"} to ${moneyWhole(focusTotal)}, compared with ${visibleLines.length} earlier months. Monthly totals are in the table below. For daily values, Tab to Chart values by day and use the left and right arrow keys; Home and End select the first and last day. Escape hides the tooltip.`}
                >
                  {ticks.map((tick) => (
                    <g key={tick}>
                      <path d={`M${left},${y(tick)}H${W - right}`} className="chart-grid" />
                      <text x={left - 8} y={y(tick) + 4} textAnchor="end" className="chart-axis">
                        {axisMoney(tick, top)}
                      </text>
                    </g>
                  ))}
                  {dayTicks.map((day) => (
                    <text
                      key={day}
                      x={x(day)}
                      y={H - 10}
                      textAnchor="middle"
                      className="chart-axis"
                    >
                      {day}
                    </text>
                  ))}
                  {linePaths.map(({ line, d }) => (
                    <path
                      key={line.month}
                      className="comparison-line"
                      data-compare-slot={line.slot}
                      d={d}
                      fill="none"
                      style={{ stroke: line.color }}
                      strokeWidth={highlight === line.month ? 3 : 2}
                      strokeLinejoin="round"
                      strokeLinecap="round"
                      opacity={highlight && highlight !== line.month ? 0.25 : 1}
                    />
                  ))}
                  {visibleLines.map((line) => {
                    const end = line.points.at(-1)!;
                    return (
                      <circle
                        key={line.month}
                        cx={x(end.day)}
                        cy={y(end.value)}
                        r="4"
                        style={{ fill: line.color, stroke: "var(--surface)" }}
                        strokeWidth="2"
                        opacity={highlight && highlight !== line.month ? 0.25 : 1}
                      />
                    );
                  })}
                  {endLabels.map((label) => (
                    <g key={label.month}>
                      {Math.abs(label.y - label.from.y) > 3 && (
                        <path
                          d={`M${label.from.x + 6},${label.from.y}L${labelX - 3},${label.y}`}
                          className="chart-leader"
                        />
                      )}
                      <text x={labelX} y={label.y + 4} className="chart-label comparison-label">
                        {compactChart
                          ? slotName(assigned[label.month])
                          : `${slotName(assigned[label.month])} · ${label.text}`}
                      </text>
                    </g>
                  ))}
                  {isCurrent && (
                    <path
                      d={focusRecordedPath}
                      fill="none"
                      style={{ stroke: FOCUS }}
                      strokeWidth="2.5"
                      strokeLinejoin="round"
                      strokeLinecap="round"
                    />
                  )}
                  <path
                    d={focusForecastPath}
                    fill="none"
                    style={{ stroke: FOCUS }}
                    strokeWidth="2.5"
                    strokeLinecap="round"
                    strokeDasharray="0.1 6"
                    className="forecast-dotted"
                  />
                  {isCurrent && (
                    <circle
                      cx={x(asOfDay)}
                      cy={y(focusRecordedTotal)}
                      r="4.5"
                      style={{ fill: FOCUS, stroke: "var(--surface)" }}
                      strokeWidth="2"
                    />
                  )}
                  <circle
                    cx={x(focusDays)}
                    cy={y(focusTotal)}
                    r="4.5"
                    style={{ fill: "var(--surface)", stroke: FOCUS }}
                    strokeWidth="2"
                  />
                  {!compactChart && (
                    <g className="projected-label">
                      {Math.abs(projectedY - y(focusTotal)) > 3 && (
                        <path
                          d={`M${x(focusDays) + 6},${y(focusTotal)}L${labelX - 3},${projectedY}`}
                          className="chart-leader"
                        />
                      )}
                      <text x={labelX} y={projectedY - 5} className="chart-label strong">
                        {Math.abs(focusTotal) >= 999.5
                          ? compactMoney(focusTotal, currency)
                          : moneyWhole(focusTotal)}
                      </text>
                      <text x={labelX} y={projectedY + 14} className="chart-axis">
                        {monthAbbr(focus)} {isCurrent ? "projected" : "forecast"}
                      </text>
                    </g>
                  )}
                  {hoverDay !== null && (
                    <path
                      d={`M${x(hoverDay)},${topPad}V${topPad + plotH}`}
                      className="chart-crosshair"
                    />
                  )}
                  <rect
                    x={left}
                    y={topPad}
                    width={plotW}
                    height={plotH}
                    fill="transparent"
                    tabIndex={0}
                    className="chart-focus"
                    aria-label="Chart values by day. Use the left and right arrow keys to move between days, Home and End for the first and last day, and Escape to hide the tooltip."
                    onPointerMove={pointerDay}
                    onPointerDown={(event) => {
                      event.currentTarget.focus({ preventScroll: true });
                      pointerDay(event);
                    }}
                    onFocus={() => setHoverDay((day) => day ?? selectedDay.current)}
                    onBlur={() => setHoverDay(null)}
                    onKeyDown={keyDay}
                  />
                </svg>
              )}
              {plotW > 0 && hoverDay !== null && (
                <div
                  className="chart-tooltip"
                  style={{
                    left: Math.max(0, Math.min(x(hoverDay) + 12, W - tooltipWidth)),
                    width: tooltipWidth,
                  }}
                  role="status"
                >
                  <p className="chart-tooltip-title">Day {hoverDay}, cumulative</p>
                  {hoverFocus !== undefined && (
                    <p>
                      <svg width="14" height="4" aria-hidden="true">
                        <path
                          d="M1 2H13"
                          style={{ stroke: FOCUS }}
                          strokeWidth="2.5"
                          strokeLinecap="round"
                          strokeDasharray={isCurrent && hoverDay <= asOfDay ? undefined : "0.1 4"}
                        />
                      </svg>
                      <strong>{moneyWhole(hoverFocus)}</strong>
                      <span>
                        {monthShort(focus)}{" "}
                        {isCurrent && hoverDay <= asOfDay ? "recorded" : "forecast"}
                        {endNote(focusForecast, hoverDay)}
                      </span>
                    </p>
                  )}
                  {isCurrent &&
                    hoverDay === asOfDay &&
                    focusForecast[0].value !== focusRecordedTotal && (
                      <p>
                        <svg width="14" height="4" aria-hidden="true">
                          <path
                            d="M1 2H13"
                            style={{ stroke: FOCUS }}
                            strokeWidth="2.5"
                            strokeDasharray="0.1 4"
                          />
                        </svg>
                        <strong>{moneyWhole(focusForecast[0].value)}</strong>
                        <span>Expected at today</span>
                      </p>
                    )}
                  {visibleLines.map((line) => {
                    const value = valueAt(line.points, hoverDay);
                    return value === undefined ? null : (
                      <p key={line.month}>
                        <svg
                          className="compare-key"
                          data-compare-slot={line.slot}
                          width="30"
                          height="8"
                          aria-hidden="true"
                        >
                          <path
                            d="M1 4H29"
                            style={{ stroke: line.color }}
                            strokeWidth="2"
                            strokeLinecap="round"
                          />
                        </svg>
                        <strong>{moneyWhole(value)}</strong>
                        <span>
                          {slotName(line.slot)} · {monthShort(line.month)}
                          {endNote(line.points, hoverDay)}
                        </span>
                      </p>
                    );
                  })}
                </div>
              )}
            </div>
          </div>
          <p className="panel-note">
            The solid line is recorded spending. The dotted line adds the recurring commitments the
            ledger schedules (rent, subscriptions, insurance) on their due dates, with
            foreign-currency commitments at their recorded planning cost
            {includeVariable ? (
              <>
                , and estimated variable spending: what earlier months spent outside those
                commitments, week by week ({moneyWhole(averageVariable)} a month on average across{" "}
                {plural(variableMonthsCount, "full month")})
              </>
            ) : (
              ". Variable spending is not included, so the line rises only on commitment dates"
            )}
            . Overdue expected payments are added at today.{" "}
            {includeVariable &&
              "Today’s variable estimate remains until an entry dated today is recorded. "}
            Investments are shown separately as money set aside.
          </p>
        </>
      )}
    </section>
  );
});

type TableKey = "month" | "recorded" | "committed" | "variable" | "total";

const ForecastMonthTable = memo(function ForecastMonthTable({
  tableRows,
  currency,
  focus,
  assigned,
  full,
  hasHistory,
  average,
  toggle,
  setFocus,
}: {
  tableRows: ForecastTableRow[];
  currency: string;
  focus: string;
  assigned: Record<string, number>;
  full: boolean;
  hasHistory: boolean;
  average: number;
  toggle: (month: string) => void;
  setFocus: (month: string) => void;
}) {
  const moneyWhole = (value: number) => formatWhole(value, currency);
  // The table sorts by any figure; "vs previous" always compares with the calendar month before.
  const [tableSort, setTableSort] = useQueryState("table", "month-asc", isValidTableSort);
  const [tableKey, tableDirection] = tableSort.split("-") as [TableKey, "asc" | "desc"];
  const sortedRows = useMemo(
    () =>
      tableKey === "month"
        ? tableDirection === "asc"
          ? tableRows
          : [...tableRows].reverse()
        : [...tableRows].sort(
            (a, b) => (a[tableKey] - b[tableKey]) * (tableDirection === "asc" ? 1 : -1),
          ),
    [tableRows, tableKey, tableDirection],
  );
  // The month column takes the spare width, so no header or month label is ever cut; its grip
  // trades width with Recorded.
  const { widths, resizer } = useColumnWidths(
    "ledger-forecast-columns-v3",
    { recorded: 112, committed: 132, variable: 152, total: 112, previous: 108, average: 108 },
    { recorded: 96, committed: 120, variable: 140, total: 96, previous: 100, average: 100 },
  );
  const tableHeading = (
    key: TableKey | null,
    label: string,
    width: string,
    numeric = true,
    neighbor?: string,
  ) => (
    <th
      className={numeric ? "th-num" : ""}
      aria-label={label}
      aria-sort={
        key && tableKey === key
          ? tableDirection === "asc"
            ? "ascending"
            : "descending"
          : key
            ? "none"
            : undefined
      }
    >
      {key ? (
        <button
          type="button"
          className="sort-button"
          title={`Sort by ${label.toLowerCase()}`}
          onClick={() =>
            setTableSort(
              `${key}-${tableKey === key ? (tableDirection === "asc" ? "desc" : "asc") : key === "month" ? "asc" : "desc"}`,
            )
          }
        >
          {label}
          <span className="sort-indicator" aria-hidden="true">
            {tableKey === key ? (tableDirection === "asc" ? "▲" : "▼") : ""}
          </span>
        </button>
      ) : (
        label
      )}
      {width && resizer(width, label, neighbor)}
    </th>
  );
  return (
    <section className="panel forecast-table-panel">
      <PanelHeader
        title="Month by month"
        meta="Tick a recorded month to draw it on the chart; choose Show to chart a later month’s forecast"
      />
      <div className="table-scroll">
        <table className="data-table forecast-table">
          <colgroup>
            <col />
            <col style={{ width: widths.recorded }} />
            <col style={{ width: widths.committed }} />
            <col style={{ width: widths.variable }} />
            <col style={{ width: widths.total }} />
            <col style={{ width: widths.previous }} />
            <col style={{ width: widths.average }} />
          </colgroup>
          <thead>
            <tr>
              {tableHeading("month", "Month", "month", false, "recorded")}
              {tableHeading("recorded", "Recorded", "recorded")}
              {tableHeading("committed", "Commitments", "committed")}
              {tableHeading("variable", "Variable Estimate", "variable")}
              {tableHeading("total", "Total", "total")}
              {tableHeading(null, "vs Previous", "previous")}
              {tableHeading(null, "vs Average", "average")}
            </tr>
          </thead>
          <tbody>
            {sortedRows.map((row) => (
              <tr
                key={row.month}
                className={row.phase}
                data-selected={row.month === focus || row.month in assigned}
              >
                <td>
                  {row.phase === "actual" ? (
                    <label
                      className="month-check"
                      title={
                        !(row.month in assigned) && full
                          ? `Up to ${SLOTS.length} months at once`
                          : undefined
                      }
                    >
                      <input
                        type="checkbox"
                        checked={row.month in assigned}
                        disabled={!(row.month in assigned) && full}
                        onChange={() => toggle(row.month)}
                      />
                      <span className="row-title">{monthShort(row.month)}</span>
                      {row.month in assigned && (
                        <i className="swatch" style={{ background: SLOTS[assigned[row.month]] }} />
                      )}
                    </label>
                  ) : (
                    <span className="month-forecast">
                      <span>
                        <span className="row-title">{monthShort(row.month)}</span>
                        <span className="row-sub">
                          {row.phase === "current" ? "In progress" : "Forecast"}
                        </span>
                      </span>
                      {row.month === focus ? (
                        hasHistory ? (
                          <span className="row-sub">Charted</span>
                        ) : null
                      ) : (
                        <button
                          type="button"
                          className="button plain"
                          aria-label={`Show the ${monthLong(row.month)} forecast on the chart`}
                          onClick={() => setFocus(row.month)}
                        >
                          Show
                        </button>
                      )}
                    </span>
                  )}
                </td>
                <td className="num">{row.recorded ? moneyWhole(row.recorded) : "—"}</td>
                <td className="num">{row.committed ? moneyWhole(row.committed) : "—"}</td>
                <td className="num">{row.variable ? moneyWhole(row.variable) : "—"}</td>
                <td className="num">
                  <strong>{moneyWhole(row.total)}</strong>
                </td>
                <td className="num">
                  {row.previousTotal !== null ? (
                    <Delta value={row.total} base={row.previousTotal} />
                  ) : (
                    "—"
                  )}
                </td>
                <td className="num">
                  {hasHistory ? <Delta value={row.total} base={average} /> : "—"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
});

const ForecastVariablePanel = memo(function ForecastVariablePanel({
  variable,
  averageVariable,
  currency,
}: {
  variable: DashboardData["forecast"]["variable"];
  averageVariable: number;
  currency: string;
}) {
  const moneyWhole = (value: number) => formatWhole(value, currency);
  const stripTop = Math.max(0, ...variable.portions.map((portion) => portion.max));
  const stripLow = Math.min(0, ...variable.portions.map((portion) => portion.min));
  const stripPosition = (value: number) =>
    `${((value - stripLow) / (stripTop - stripLow || 1)) * 100}%`;
  return (
    <section className="panel forecast-variable">
      <PanelHeader
        title="How the variable estimate is built"
        meta={
          variable.months.length
            ? `Spending outside recurring commitments, by week of the month, ${variable.months.length === 1 ? monthShort(variable.months[0]) : `${monthShort(variable.months[0])} – ${monthShort(variable.months.at(-1)!)}`}`
            : "No full recorded months yet"
        }
      >
        {variable.months.length > 0 && (
          <span className="summary-total">{moneyWhole(averageVariable)} a month</span>
        )}
      </PanelHeader>
      {!variable.months.length ? (
        <p className="panel-note">
          The estimate comes from what full recorded months spent outside recurring commitments,
          week by week. It starts once a whole month is recorded.
        </p>
      ) : (
        <>
          <div className="table-scroll">
            <table className="data-table forecast-variable-table">
              <thead>
                <tr>
                  <th>Days</th>
                  <th>
                    <span className="sr-only">Each month's spending in these days</span>
                    <span aria-hidden="true">
                      Each dot is one month · <i className="forecast-variable-key" /> average
                    </span>
                  </th>
                  <th className="th-num">Average</th>
                  <th className="th-num">Median</th>
                  <th className="th-num">Lowest – Highest</th>
                  <th className="th-num">Share</th>
                </tr>
              </thead>
              <tbody>
                {variable.portions.map((portion) => (
                  <tr key={portion.from}>
                    <td>
                      {portionLabel(portion)}
                      {portion.to === 31 && <span className="row-sub">to month end</span>}
                    </td>
                    <td>
                      <div
                        className="forecast-strip"
                        role="img"
                        aria-label={`Days ${portionLabel(portion)}: ${plural(variable.months.length, "month")} from ${moneyWhole(portion.min)} to ${moneyWhole(portion.max)}, average ${moneyWhole(portion.average)}`}
                      >
                        {portion.byMonth.map((value, index) => (
                          <i
                            key={variable.months[index]}
                            className={value < 0 ? "net-refund" : undefined}
                            style={{ left: stripPosition(value) }}
                            title={`${monthShort(variable.months[index])}: ${moneyWhole(value)}`}
                          />
                        ))}
                        <b style={{ left: stripPosition(portion.average) }} />
                      </div>
                    </td>
                    <td className="num">
                      <strong>{moneyWhole(portion.average)}</strong>
                    </td>
                    <td className="num">{moneyWhole(portion.median)}</td>
                    <td className="num">
                      {moneyWhole(portion.min)} – {moneyWhole(portion.max)}
                    </td>
                    <td className="num">
                      {averageVariable
                        ? `${((portion.average / averageVariable) * 100).toFixed(0)}%`
                        : "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="panel-note">
            Each week’s average comes from{" "}
            {variable.months.length === 1
              ? "the one full month"
              : `all ${plural(variable.months.length, "full month")}`}{" "}
            and is spread evenly over that week’s days in the forecast month; the last portion runs
            to the month’s end. Occasional large purchases raise the average, so most months come in
            below it (compare the median).
          </p>
        </>
      )}
      {variable.excluded.length > 0 && (
        <section className="excluded">
          <h3>Left out of the estimate</h3>
          <p>
            Card instalment plans, and entries the ledger tags{" "}
            <code>variable-estimate: excluded</code>.
          </p>
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Entry</th>
                  <th>Reason</th>
                  <th>Months</th>
                  <th className="th-num">Amount</th>
                </tr>
              </thead>
              <tbody>
                {variable.excluded.map((plan) => (
                  <tr key={plan.description}>
                    <td>{plan.description}</td>
                    <td>{plan.reason.charAt(0).toUpperCase() + plan.reason.slice(1)}</td>
                    <td className="date">
                      {plan.from === plan.to
                        ? monthShort(plan.from)
                        : `${monthShort(plan.from)} – ${monthShort(plan.to)}`}
                    </td>
                    <td className="num">{moneyWhole(plan.amount)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </section>
      )}
    </section>
  );
});

const CurrencyForecast = memo(function CurrencyForecast({
  forecast,
  mixed,
}: {
  forecast: DashboardData["forecast"];
  mixed: boolean;
}) {
  const snapshot = useDashboard();
  const moneyWhole = (value: number) => formatWhole(value, forecast.currency);
  const currentMonth = forecast.currentMonth;
  const asOfDay = Number(snapshot.meta.today.slice(8, 10));
  const {
    months,
    hasCurrentRecords,
    complete,
    earlier,
    earlierSeries,
    forecastMonths,
    windows,
    defaultCompared,
    averageVariable,
  } = useMemo(() => {
    const currencyMonths = snapshot.months.filter((item) => item.currency === forecast.currency);
    const hasCurrent = snapshot.transactions.some(
      (row) =>
        row.currency === forecast.currency &&
        row.month === currentMonth &&
        row.date <= snapshot.meta.today,
    );
    const fullMonths = currencyMonths.filter(
      (item) => item.month >= forecast.firstFullMonth && item.month < currentMonth,
    );
    const recentEarlier = fullMonths.slice(-12).reverse();
    const fMonths = forecast.months.map((item) => item.month);
    const compWindows = comparisonWindows(fullMonths.length);
    const defCompared = recentEarlier
      .slice(0, 3)
      .map((item) => item.month)
      .join(",");
    const series = recentEarlier.map((item) => {
      const dailyMap = new Map(item.daily.map((entry) => [entry.day, entry.amount]));
      return {
        month: item.month,
        points: cumulative(dailyMap, 0, daysInMonth(item.month)),
      };
    });
    const avgVar = forecast.variable.portions.reduce((sum, portion) => sum + portion.average, 0);
    return {
      months: currencyMonths,
      hasCurrentRecords: hasCurrent,
      complete: fullMonths,
      earlier: recentEarlier,
      earlierSeries: series,
      forecastMonths: fMonths,
      windows: compWindows,
      defaultCompared: defCompared,
      averageVariable: avgVar,
    };
  }, [snapshot, forecast, currentMonth]);
  const hasHistory = windows.length > 0;
  const isValidCompare = useCallback(
    (value: string) => windows.some((option) => String(option.value) === value),
    [windows],
  );
  // Every choice is kept in the address, so a reload or a bookmark shows the same chart.
  // The select always lists the window the figures use (Asha's 5 full months read "All 5 full months").
  const [compareParam, setCompareParam] = useQueryState(
    "average",
    String(defaultComparisonWindow(complete.length)),
    isValidCompare,
  );
  const compare = Number(compareParam);
  const setCompare = (value: number) => setCompareParam(String(value));
  const [variableParam, setVariableParam] = useQueryState("variable", "on", isValidVariable);
  const includeVariable = variableParam === "on";
  const setIncludeVariable = (value: boolean) => setVariableParam(value ? "on" : "off");
  const isValidFocus = useCallback(
    (value: string) => forecastMonths.includes(value),
    [forecastMonths],
  );
  const [focus, setFocus] = useQueryState("focus", currentMonth, isValidFocus);
  const isValidCompared = useCallback(
    (value: string) =>
      value === "none" ||
      (value.split(",").length <= 5 &&
        value.split(",").every((month) => !month || earlier.some((item) => item.month === month))),
    [earlier],
  );
  // The address lists months by color slot ("2026-09,,2026-07"), so a month keeps its color while selected.
  const [comparedParam, setComparedParam] = useQueryState(
    "compare",
    defaultCompared,
    isValidCompared,
  );
  const assigned: Record<string, number> = useMemo(
    () =>
      Object.fromEntries(
        (comparedParam === "none" ? "" : comparedParam)
          .split(",")
          .map((month, slot) => [month, slot] as const)
          .filter(([month]) => month),
      ),
    [comparedParam],
  );
  const setAssigned = useCallback(
    (next: Record<string, number>) => {
      const slots = Array.from({ length: 5 }, () => "");
      for (const [month, slot] of Object.entries(next)) slots[slot] = month;
      while (slots.length && !slots.at(-1)) slots.pop();
      setComparedParam(slots.join(",") || "none");
    },
    [setComparedParam],
  );
  const toggle = useCallback(
    (month: string) => {
      const next = { ...assigned };
      if (month in next) delete next[month];
      else {
        const free = SLOTS.findIndex((_, slot) => !Object.values(next).includes(slot));
        if (free >= 0) next[month] = free;
      }
      setAssigned(next);
    },
    [assigned, setAssigned],
  );
  const clearAssigned = useCallback(() => setAssigned({}), [setAssigned]);
  const showLatest = useCallback(
    () =>
      setAssigned(Object.fromEntries(earlier.slice(0, 3).map((item, slot) => [item.month, slot]))),
    [earlier, setAssigned],
  );

  const { window, average } = useMemo(() => {
    const win = complete.slice(-compare);
    return { window: win, average: mean(win.map((item) => item.total)) };
  }, [complete, compare]);
  // Variable spending is estimated per portion of the month from every full recorded month, and spread
  // evenly over that portion's days in the month being forecast (so a 30-day month keeps the full last portion).
  const { variable } = forecast;
  const { projection, focusRows } = useMemo(() => {
    const proj = forecastProjection(forecast, months, snapshot.meta.today, focus, includeVariable);
    const rows = proj.items.slice().sort((a, b) => a.date.localeCompare(b.date));
    return { projection: proj, focusRows: rows };
  }, [forecast, months, snapshot.meta.today, focus, includeVariable]);
  const { focusDays, isCurrent, remainingDays } = projection;
  const focusItems = projection.items;
  const {
    recorded: focusRecorded,
    expected: focusForecast,
    total: focusTotal,
    recordedTotal: focusRecordedTotal,
    committed: focusCommitted,
    variable: focusVariable,
  } = projection;

  const { lines, visibleLines, full, previousMonth, previousAtDay } = useMemo(() => {
    const allLines: ForecastLine[] = earlierSeries.map((item) => {
      const slot = assigned[item.month];
      return {
        month: item.month,
        slot,
        color: slot !== undefined ? SLOTS[slot] : undefined,
        points: item.points,
      };
    });
    const vis = allLines.filter((line): line is VisibleForecastLine => line.color !== undefined);
    const prevKey = calendarPreviousMonth(currentMonth);
    const prev = allLines.find((line) => line.month === prevKey);
    const prevDayVal = prev?.points[Math.min(asOfDay, prev.points.length - 1)]?.value || 0;
    return {
      lines: allLines,
      visibleLines: vis,
      full: Object.keys(assigned).length >= SLOTS.length,
      previousMonth: prev,
      previousAtDay: prevDayVal,
    };
  }, [earlierSeries, assigned, currentMonth, asOfDay]);

  const tableRows: ForecastTableRow[] = useMemo(() => {
    const currentRecorded = months.find((row) => row.month === currentMonth)?.total || 0;
    const rows: ForecastTableRow[] = [];
    let prevTotal: number | null = null;
    for (let i = earlier.length - 1; i >= 0; i--) {
      const item = earlier[i];
      const total = item.total;
      rows.push({
        month: item.month,
        phase: "actual",
        recorded: item.total,
        committed: 0,
        variable: 0,
        total,
        previousTotal: prevTotal,
      });
      prevTotal = total;
    }
    const forecastSlice = forecast.months.slice(0, Math.max(7, forecastMonths.indexOf(focus) + 1));
    for (const item of forecastSlice) {
      const current = item.month === currentMonth;
      const recorded = current ? currentRecorded : 0;
      const committed = item.committed;
      const varEst = includeVariable
        ? estimateAfter(forecast, item.month, current ? forecast.variableAfterDay : 0)
        : 0;
      const total = recorded + committed + varEst;
      rows.push({
        month: item.month,
        phase: current ? "current" : "forecast",
        recorded,
        committed,
        variable: varEst,
        total,
        previousTotal: prevTotal,
      });
      prevTotal = total;
    }
    return rows;
  }, [earlier, forecast, forecastMonths, focus, currentMonth, months, includeVariable]);

  return (
    <section className="page forecast">
      <PageHeader
        title={`Forecast${mixed ? ` · ${forecast.currency}` : ""}`}
        level={mixed ? 2 : 1}
        subtitle="Cumulative expenses by day · amounts rounded to whole currency units."
      >
        <label className="compact-field">
          <span>Month</span>
          <select
            className="field"
            value={focus}
            onChange={(event) => setFocus(event.target.value)}
          >
            {forecastMonths.map((month) => (
              <option key={month} value={month}>
                {monthLong(month)}
                {month === currentMonth ? " (current)" : ""}
              </option>
            ))}
          </select>
        </label>
        {hasHistory && (
          <label className="compact-field">
            <span>Comparison average</span>
            <select
              className="field"
              value={compare}
              onChange={(event) => setCompare(Number(event.target.value))}
            >
              {windows.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>
        )}
        <label className="checkbox">
          <input
            type="checkbox"
            checked={includeVariable}
            onChange={(event) => setIncludeVariable(event.target.checked)}
          />
          Include estimated variable spending
        </label>
      </PageHeader>

      <section className="metrics" aria-label="Forecast summary">
        <div className="metric">
          <p className="metric-label">
            {monthLong(focus)} {isCurrent ? "projected" : "forecast"}
          </p>
          <p className="metric-value">{moneyWhole(focusTotal)}</p>
          <p className="metric-note">
            {hasHistory ? (
              <Delta value={focusTotal} base={average} suffix={`vs ${compare}-month average`} />
            ) : (
              "No full months to compare with yet"
            )}
          </p>
        </div>
        {isCurrent ? (
          <div className="metric">
            <p className="metric-label">Recorded through {dayShort(snapshot.meta.today)}</p>
            <p className="metric-value">{moneyWhole(focusRecordedTotal)}</p>
            <p className="metric-note">
              {!hasCurrentRecords ? (
                "Nothing recorded this month yet"
              ) : previousMonth ? (
                <Delta
                  value={focusRecordedTotal}
                  base={previousAtDay}
                  suffix={`vs ${monthAbbr(previousMonth.month)} by day ${asOfDay}`}
                />
              ) : (
                "No earlier month"
              )}
            </p>
          </div>
        ) : (
          <div className="metric">
            <p className="metric-label">Committed in {monthShort(focus)}</p>
            <p className="metric-value">{moneyWhole(focusCommitted)}</p>
            <p className="metric-note">
              {plural(focusItems.length, "forecast entry", "forecast entries")}
            </p>
          </div>
        )}
        {hasHistory ? (
          <div className="metric">
            <p className="metric-label">{compare}-month average</p>
            <p className="metric-value">{moneyWhole(average)}</p>
            <p className="metric-note">
              {compare === 1
                ? `${monthShort(window[0].month)}, recorded`
                : `${monthShort(window[0].month)} – ${monthShort(window.at(-1)!.month)}, recorded`}
            </p>
          </div>
        ) : (
          <div className="metric">
            <p className="metric-label">Monthly average</p>
            <p className="metric-value">—</p>
            <p className="metric-note">No full months yet</p>
          </div>
        )}
        {isCurrent ? (
          <div className="metric">
            <p className="metric-label">Variable spending so far</p>
            <p className="metric-value">{moneyWhole(forecast.variableSpent)}</p>
            <p className="metric-note">
              {variable.months.length
                ? `Usually ${moneyWhole(averageVariable - estimateAfter(forecast, currentMonth, asOfDay))} by this day · ${moneyWhole(estimateAfter(forecast, currentMonth, forecast.variableAfterDay))} still expected${includeVariable ? "" : ", not included"}`
                : "An estimate will appear after a full month is recorded."}
            </p>
          </div>
        ) : (
          <div className="metric">
            <p className="metric-label">Variable spending still to come</p>
            <p className="metric-value">
              {includeVariable ? moneyWhole(focusVariable) : "Not included"}
            </p>
            <p className="metric-note">
              {variable.months.length ? (
                <>
                  Based on {plural(variable.months.length, "full month")} ·{" "}
                  {moneyWhole(averageVariable)} in a typical month
                </>
              ) : (
                "Estimated once a full month is recorded"
              )}
            </p>
          </div>
        )}
      </section>
      {isCurrent && (
        <p className="live-hint">
          The projection is what’s recorded so far, plus expected payments
          {includeVariable && " and the variable spending estimate for the remaining days"}. It
          updates with every save. The usual amount is worked out from full months.
        </p>
      )}

      <ForecastChart
        currency={forecast.currency}
        focus={focus}
        isCurrent={isCurrent}
        asOfDay={asOfDay}
        focusDays={focusDays}
        focusTotal={focusTotal}
        focusRecordedTotal={focusRecordedTotal}
        focusRecorded={focusRecorded}
        focusForecast={focusForecast}
        hasHistory={hasHistory}
        includeVariable={includeVariable}
        averageVariable={averageVariable}
        variableMonthsCount={variable.months.length}
        lines={lines}
        visibleLines={visibleLines}
        assigned={assigned}
        full={full}
        earlierCount={earlier.length}
        firstEarlierMonth={earlier[0]?.month}
        toggle={toggle}
        onClearAll={clearAssigned}
        onShowLatest={showLatest}
      />

      <div className="forecast-detail-grid">
        <section className="panel forecast-month">
          <PanelHeader
            title={isCurrent ? `Rest of ${monthLong(focus)}` : monthLong(focus)}
            meta={
              isCurrent
                ? "Recorded so far, then what is still expected"
                : "What is expected this month"
            }
          >
            <span className="summary-total">{moneyWhole(focusTotal)}</span>
          </PanelHeader>
          <dl className="facts panel-body forecast-breakdown">
            {isCurrent && (
              <>
                <dt>Recorded so far</dt>
                <dd className="num">{moneyWhole(focusRecordedTotal)}</dd>
              </>
            )}
            <dt>Spending commitments</dt>
            <dd className="num">{moneyWhole(focusCommitted)}</dd>
            {includeVariable && (
              <>
                <dt>Estimated variable</dt>
                <dd className="num">{moneyWhole(focusVariable)}</dd>
              </>
            )}
            {projection.setAside > 0 && (
              <>
                <dt>Money set aside</dt>
                <dd className="num">{moneyWhole(projection.setAside)}</dd>
                <dt>{isCurrent ? "Cash still needed" : "Cash needed"}</dt>
                <dd className="num">{moneyWhole(projection.cashRequired)}</dd>
              </>
            )}
            {hasHistory && (
              <>
                <dt>Against the {compare}-month average</dt>
                <dd className="num">
                  <Delta value={focusTotal} base={average} />
                </dd>
              </>
            )}
          </dl>
          <ol className="ranked-list forecast-items">
            {isCurrent && <ForecastSkipped forecast={forecast} />}
            {focusRows.map((item, index) => {
              const contribution = item.setAside > 0 && item.kind !== "Income";
              const detail = contribution
                ? `Money set aside · ${item.paymentLabel}${item.signedExpense ? ` · ${money(item.signedExpense, forecast.currency)} spending` : ""}`
                : `${item.category} · ${item.paymentLabel}${item.setAside > 0 ? ` · ${money(item.setAside, forecast.currency)} set aside` : ""}`;
              return (
                <li key={`${item.date}-${index}`} className={contribution ? "set-aside" : ""}>
                  <span className="date">{dayShort(item.date)}</span>
                  <span>
                    <span className="row-title">
                      {item.description}
                      {item.varying?.bill && (
                        <>
                          {" "}
                          <span className="bill-badge">bill</span>
                        </>
                      )}
                    </span>
                    <span className="row-sub">{detail} </span>
                    <ForecastSkip item={item} forecast={forecast} />
                  </span>
                  <span className="num">
                    {item.varying && !item.varying.bill ? "≈ " : ""}
                    {item.varying
                      ? money(item.amount, forecast.currency)
                      : moneyWhole(contribution ? item.setAside + item.signedExpense : item.amount)}
                    {item.varying && !item.varying.bill && item.varying.min != null && (
                      <span className="row-sub">
                        {money(Number(item.varying.min), forecast.currency)}–
                        {money(Number(item.varying.max), forecast.currency)} last 3
                      </span>
                    )}
                  </span>
                </li>
              );
            })}
            {includeVariable && (
              <li className="estimate">
                <span className="date">{monthAbbr(focus)}</span>
                <span>
                  <span className="row-title">Estimated variable spending</span>
                  <span className="row-sub">
                    {!isCurrent || remainingDays === focusDays
                      ? "The whole month"
                      : remainingDays === 1
                        ? "The last day"
                        : `The ${remainingDays} days left`}
                    {variable.months.length > 0 &&
                      ` · ${variable.months.length}-month average ${moneyWhole(averageVariable)} a month`}
                  </span>
                </span>
                <span className="num">{moneyWhole(focusVariable)}</span>
              </li>
            )}
          </ol>
          {!focusItems.length && (
            <p className="panel-note">No recurring commitments fall in this month.</p>
          )}
        </section>

        <ForecastMonthTable
          tableRows={tableRows}
          currency={forecast.currency}
          focus={focus}
          assigned={assigned}
          full={full}
          hasHistory={hasHistory}
          average={average}
          toggle={toggle}
          setFocus={setFocus}
        />
      </div>

      <ForecastVariablePanel
        variable={variable}
        averageVariable={averageVariable}
        currency={forecast.currency}
      />
    </section>
  );
});
