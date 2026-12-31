import { MatchButton } from "./payment-match";
import { CHANGE_LIMIT, ChangeDialog } from "./change-set";
import { FixInWordsButton } from "./fix-in-words";
import { showEntryChangedNotice } from "../scripts/edit-navigation.mjs";
import { calendarDayAverage } from "../scripts/daily-average.mjs";
import { lockModalPage, setPageNotice } from "./ui";
import { api as liveApi } from "./live/api";
import { refreshUpdateStatus } from "./live/update-notice";
import { hasExtension, moduleSettings } from "../scripts/ledger-modules.mjs";
import { ExtensionFacts } from "./extensions";
import { money as amountMoney, axisMoney } from "../scripts/formatting.mjs";
import { today, calendarMonths, formatTimestamp } from "./date-time";
import {
  lazy,
  memo,
  Suspense,
  useCallback,
  useContext,
  useDeferredValue,
  useEffect,
  useMemo,
  useLayoutEffect,
  useRef,
  useState,
  useSyncExternalStore,
  Fragment,
} from "react";
import { createPortal } from "react-dom";
import { dashboard as data, reloadData, type DashboardData } from "./data";
import { useReview } from "./review/api";
import { setFirstRunDone } from "./first-run-state";
import { useAnswerGuard } from "./live/answers";
import { useLiveFocus } from "./live/focus";
import { LedgerCheckBanner, type LedgerCheckStatus } from "./live/ledger-check-banner";
import { RetentionNotice } from "./live/retention-notice";
setPageNotice(RetentionNotice);
import { useDrafts } from "./live/use-drafts";
import { ruleQuestionText } from "./live/plain-text";
import { LiveDraftsContext } from "./live/context";
import {
  subscribeData,
  dataVersion,
  dataStatus,
  savedViewsNote,
  retryDataRefresh as retryData,
} from "./data";
/** The published data snapshot's number; a view that memoizes ledger data depends on it. */
const ignoreDataUpdates = () => () => {};
const initialDataVersion = () => 0;
const useDataVersion = (ready = true) => {
  const snapshot = ready ? dataVersion : initialDataVersion;
  return useSyncExternalStore(ready ? subscribeData : ignoreDataUpdates, snapshot, snapshot);
};
const getDashboard = () => data;
const useDashboard = () => useSyncExternalStore(subscribeData, getDashboard, getDashboard);
import { displayAccountLabel, summarizeAccounts } from "./account-labels";
import { paymentSide } from "./payment-side";
import { commodityAmount } from "../scripts/formatting.mjs";
import { niceScale, trendMonths } from "./chart-scale";
import { EntryTableScroll } from "./entry-text-tooltip";
import { sortTransactions, type SortKey, type SortDirection } from "./transaction-sort";

const AccountSummary = lazy(() => import("./account-summary"));
const Forecast = lazy(() => import("./forecast"));
const Review = lazy(() => import("./review/page"));
const ReviewHistory = lazy(() =>
  import("./review/weekly-history").then((module) => ({ default: module.ReviewHistory })),
);
const Add = lazy(() => import("./live/add"));
const Drafts = lazy(() => import("./live/drafts"));
const Trash = lazy(() => import("./live/retention"));
const DeleteEntry = lazy(() =>
  import("./live/retention").then((module) => ({ default: module.DeleteEntry })),
);
const ReceiptReading = lazy(() => import("./live/receipt-reading"));
const SettingsPage = lazy(() => import("./settings-page"));
const isCorrectionId = (id: string) => /^[a-f0-9]{16}$/.test(id);
import { findEntries } from "./explorer-search";
import {
  MatchingTotal,
  MoreResults,
  NothingFound,
  readResultsPlace,
  ResultsPlace,
  SearchLimits,
  type ExplorerSearch,
} from "./explorer-results";
import {
  ALL_MONTHS,
  EntryLink,
  EntryRow,
  EntryRowLink,
  navigationRow,
  type EntryRowProps,
  useLatest,
  useWideOpen,
  viewAddress,
  entryUrl,
  useSlidingPane,
  useDocumentScrollLock,
  Delta,
  Dialog,
  Icon,
  MonthStepper,
  EvidenceName,
  evidenceKind,
  rowTitle,
  evidenceAction,
  hasSelectedText,
  breakable,
  isTyping,
  modalOpen,
  trapModalTab,
  useScrollMemory,
  AppearanceButton,
  monthKeysOn,
  useAppearance,
  evidenceHref,
  isFileReference,
  announce,
  copyAndAnnounce,
  useColumnWidths,
  usePaneWidth,
  useContextMenu,
  useWindowActivity,
  type MenuItem,
  PageHeader,
  PanelHeader,
  SearchField,
  compactMoney,
  copyText,
  dayLabel,
  dayShort,
  daysInMonth,
  currencySymbol,
  moneyTotal,
  sumCurrencies,
  currencyOrder,
  money,
  monthLong,
  monthName,
  monthShort,
  plural,
  useEscape,
  useQueryState,
  useRowNavigation,
  type IconName,
} from "./ui";

export type View =
  | "explorer"
  | "atlas"
  | "journal"
  | "forecast"
  | "review"
  | "accounts"
  | "add"
  | "queue"
  | "trash";
type Transaction = DashboardData["transactions"][number];
type Month = DashboardData["months"][number];

export const VIEWS: {
  id: View;
  label: string;
  href: string;
  icon: IconName;
  carriesMonth: boolean;
}[] = [
  { id: "add", label: "Add", href: "add/", icon: "pencil", carriesMonth: false },
  { id: "queue", label: "Queue", href: "queue/", icon: "stack", carriesMonth: false },
  { id: "review", label: "Review", href: "review/", icon: "review", carriesMonth: false },
  { id: "explorer", label: "Explorer", href: "explorer/", icon: "explorer", carriesMonth: true },
  { id: "atlas", label: "Atlas", href: "atlas/", icon: "atlas", carriesMonth: true },
  { id: "journal", label: "Journal", href: "journal/", icon: "journal", carriesMonth: true },
  { id: "forecast", label: "Forecast", href: "forecast/", icon: "forecast", carriesMonth: false },
  {
    id: "accounts",
    label: "Accounts",
    href: "account-summary/",
    icon: "accounts",
    carriesMonth: false,
  },
];

const MemoMonthStepper = memo(MonthStepper);
const journalCollator = new Intl.Collator();
const isValidExplorerSort = (value: string) =>
  /^(date|description|category|paymentLabel|status|amount)-(asc|desc)$/.test(value);
const isEveryMonth = (value: string) => value === ALL_MONTHS;
const isCalendarDay = (value: string) => /^\d{4}-\d{2}-\d{2}$/.test(value);
const isOpening = (item: Transaction) =>
  item.postings.some((posting) => posting.account === "Equity:Opening Balances");
const RESULTS_PAGE = 100;
const isValidDayParam = (value: string) => /^\d{1,2}$/.test(value);
const isValidJournalOrder = (value: string) => value === "newest" || value === "oldest";
const isValidJournalSort = (value: string) =>
  value === "ledger" || /^(description|type|amount)-(asc|desc)$/.test(value);

const MONEY_IN = new Set(["Income", "Refund", "Reimbursement"]);
/** Expenses show plain; money coming in shows "+"; transfers and reimbursable purchases move money without spending it. */
function signedAmount(transaction: Pick<Transaction, "kind" | "amount" | "currency">) {
  return `${MONEY_IN.has(transaction.kind) ? "+" : ""}${commodityAmount(transaction.amount, transaction.currency)}`;
}
const amountClass = (transaction: Pick<Transaction, "kind">) =>
  MONEY_IN.has(transaction.kind)
    ? "credit"
    : transaction.kind === "Transfer" || transaction.kind === "Reimbursable purchase"
      ? "neutral-amount"
      : "";
const defaultMonth = () => today().slice(0, 7);

type CachedMonthLookups = {
  monthKeys: string[];
  journalMonthKeys: string[];
  spendingMonths: Month[];
};
const monthLookupCache = new WeakMap<DashboardData, CachedMonthLookups>();
function getMonthLookups(snapshot: DashboardData = data): CachedMonthLookups {
  let cached = monthLookupCache.get(snapshot);
  if (cached) return cached;
  const keys = calendarMonths(snapshot.months.map((month) => month.month));
  const pointsMonths: string[] = [];
  for (const row of snapshot.transactions) {
    if (row.kind === "Points") pointsMonths.push(row.month);
  }
  const jKeys = pointsMonths.length ? calendarMonths([...keys, ...pointsMonths]) : keys;
  const hasCount = new Set<string>();
  const defaultMonthRow = new Map<string, Month>();
  const firstMonthRow = new Map<string, Month>();
  const defaultCurrency = snapshot.meta.ledger.defaultCurrency;
  for (const row of snapshot.months) {
    if (row.count > 0) hasCount.add(row.month);
    if (!firstMonthRow.has(row.month)) firstMonthRow.set(row.month, row);
    if (row.currency === defaultCurrency && !defaultMonthRow.has(row.month)) {
      defaultMonthRow.set(row.month, row);
    }
  }
  // An opening-only foreign account affects balances, not spending charts.
  const spending = snapshot.months.filter(
    (item) =>
      item.currency &&
      (item.count > 0 ||
        (!hasCount.has(item.month) &&
          item === (defaultMonthRow.get(item.month) || firstMonthRow.get(item.month)))),
  );
  cached = { monthKeys: keys, journalMonthKeys: jKeys, spendingMonths: spending };
  monthLookupCache.set(snapshot, cached);
  return cached;
}
const monthKeys = (snapshot: DashboardData = data) => getMonthLookups(snapshot).monthKeys;
const journalMonthKeys = (snapshot: DashboardData = data) =>
  getMonthLookups(snapshot).journalMonthKeys;
const spendingMonths = (snapshot: DashboardData = data) => getMonthLookups(snapshot).spendingMonths;
const describe = (item: { description: string }) => item.description;
const formatEntryText = (item: Transaction, amount: string, paymentFull: string) =>
  `${item.description}. ${item.category}. ${item.displayType}. ${amount}. Payment account: ${paymentFull}. From ${routeSide(item, -1).full}. To ${routeSide(item, 1).full}. ${item.status === "Pending" ? "Unclassified" : "Cleared"}`;
/** The ledger's own ID. An entry in two currencies shows as two rows. */
const storeEntryId = (item: Transaction) => item.storeId || item.id.split("-")[0];
const searchText = (item: Transaction) =>
  `${item.description} ${item.ledgerAccount} ${item.paymentAccount} ${item.paymentLabel} ${item.postings.map((p) => `${p.account} ${p.label} ${displayAccountLabel(p.account)}`).join(" ")} ${item.amount.toFixed(2)}`;
/** What ⌘C copies for a selected entry: one tab-separated line. */
const formatCopyLine = (item: Transaction, amount: string) =>
  [dayLabel(item.date), item.description, amount, item.ledgerAccount].join("\t");
/** Opens another view through the app's own link handling, so the page doesn't reload. */
export function navigate(path: string) {
  const link = document.createElement("a");
  link.href = `${import.meta.env.BASE_URL}${path}`;
  document.body.append(link);
  link.click();
  link.remove();
}
/** Context menu commands for a ledger entry. */
export function entryMenu(
  item: Transaction,
  showDetails: () => void,
  other: "explorer" | "journal",
  month: string,
): MenuItem[] {
  const evidence = item.sources.find(isFileReference);
  const href = item.sources.map(evidenceHref).find(Boolean);
  return [
    { label: "Show Details", action: showDetails },
    {
      label: "Open in New Tab",
      action: () => window.open(entryUrl(item.id), "_blank", "noopener"),
    },
    {
      label: "Open Evidence",
      action: () => window.open(href!, "_blank", "noopener"),
      disabled: !href,
    },
    {
      label: other === "journal" ? "Show in Journal" : "Show in Explorer",
      action: () => navigate(`${other}/?month=${month}&entry=${item.id}`),
    },
    "separator",
    { label: "Copy Entry Link", action: () => copyAndAnnounce(entryUrl(item.id), "entry link") },
    { label: "Copy Description", action: () => copyAndAnnounce(item.description, "description") },
    {
      label: "Copy Amount",
      action: () => copyAndAnnounce(item.amount.toFixed(item.kind === "Points" ? 0 : 2), "amount"),
    },
    {
      label: "Copy Ledger Account",
      action: () => copyAndAnnounce(item.ledgerAccount, "ledger account"),
    },
    {
      label: "Copy Evidence Path",
      action: () => copyAndAnnounce(evidence || "", "evidence path"),
      disabled: !evidence,
    },
  ];
}
const isMonthShape = (value: string) => /^\d{4}-(0[1-9]|1[0-2])$/.test(value);
const isMonth = (value: string) => monthKeys().includes(value);
const isJournalMonth = (value: string) => journalMonthKeys().includes(value);

const SHORTCUTS: [string, [string, string][]][] = [
  [
    "Everywhere",
    [
      ["⌥⌘F", "Search this view"],
      ["Esc", "Close details, a menu or a dialog; clear a search field"],
      [
        "Tab",
        "Move between controls (turn on Keyboard navigation in System Settings to reach every control)",
      ],
    ],
  ],
  [
    "Explorer and Journal",
    [["[  ]", "Previous or next month (turn these off in Settings › Ledger & display)"]],
  ],
  [
    "Entry links in Explorer, Journal and Accounts",
    [["⌘/Ctrl-click", "Open the entry in a new tab (middle-click also works)"]],
  ],
  [
    "Lists of entries and accounts",
    [
      ["↑  ↓", "Previous or next entry; open details follow"],
      ["Home  End", "First or last entry"],
      ["A–Z", "Jump to an entry by its first letters"],
      ["Return  Space", "Show the entry’s details"],
      ["⇧F10", "Show the entry’s commands (or Control-click it)"],
    ],
  ],
  ["Calendar, Atlas and month buttons", [["←  →  ↑  ↓", "Move between days or months"]]],
  [
    "Forecast chart",
    [
      ["←  →", "Move between days (click, tap or Tab to the chart first)"],
      ["Home  End", "First or last day"],
      ["Esc", "Hide the tooltip; focus and the selected day stay on the chart"],
    ],
  ],
  [
    "Investment value charts",
    [
      ["←  →", "Move between NAV dates (click, tap or Tab to the chart first)"],
      ["Home  End", "First or last NAV date"],
      ["Esc", "Hide the tooltip; focus and the selected date stay on the chart"],
    ],
  ],
];
const VIEW_GUIDE: [string, string][] = [
  [
    "Add",
    "Type what happened, or attach a receipt or statement, then choose Continue. When the words match a usual payment, you can add it straight away.",
  ],
  [
    "Queue",
    "Everything sent from Add until it is saved. Needs you lists questions, items that failed and weekly review findings.",
  ],
  [
    "Explorer",
    "One month: what was spent, by day and by category, and every ledger entry with its postings and evidence. Search looks through every month. On phones, More month figures expands the average, expense count and largest expense below Spent.",
  ],
  [
    "Atlas",
    "Twelve months of daily spending side by side; choose a month for its busiest days and latest entries. Up/Down follows the visible card rows as the grid changes width.",
  ],
  [
    "Journal",
    "Every entry of a month by day, with the day’s net expenses and where each payment came from and went.",
  ],
  [
    "Forecast",
    "This month so far, then recurring commitments and the usual variable spending to month end, against earlier months.",
  ],
  [
    "Accounts",
    "Balances on any date, each account’s history, and the entries that moved it. Investments opens the portfolio: mutual funds at the latest NAV on or before that date, with cost and unrealised gain; other investments at contributions. Click, tap or use the value chart’s arrow keys to inspect NAV dates. On phones, Choose account switches accounts and More account context expands the totals and full account list.",
  ],
  [
    "Review",
    "Entries that need a second look, with a button for each answer. Change history shows past decisions. If you marked two entries as separate, Check these again brings the question back.",
  ],
  [
    "Trash",
    "Deleted entries and Queue items. Restore puts one back. Each is removed for good when its time limit ends; Settings › Time limits sets how long that is.",
  ],
  [
    "Appearance",
    "The appearance toggle in the sidebar, or Views on phones, switches between Light and Dark. Your first visit starts with the system appearance; your choice is remembered across reloads and tabs.",
  ],
];
function HelpDialog({ onClose }: { onClose: () => void }) {
  return (
    <Dialog
      title="Help"
      subtitle="What each view is for, and its keyboard shortcuts"
      labelId="help-title"
      onClose={onClose}
    >
      <div className="help" tabIndex={0} aria-label="Help">
        <section>
          <h3>Views</h3>
          <dl className="help-views">
            {VIEW_GUIDE.map(([view, text]) => (
              <div key={view}>
                <dt>{view}</dt>
                <dd>
                  {view === "Accounts" && moduleSettings(data.meta.ledger).investments === false
                    ? "Balances on any date, each account’s history, and the entries that moved it."
                    : view === "Accounts" && !data.prices.length
                      ? "Balances on any date, each account’s history, and investments at recorded cost. Add recorded prices for market values."
                      : text}
                </dd>
              </div>
            ))}
          </dl>
        </section>
        <section className="help-review">
          <h3>Review</h3>
          <details>
            <summary>Backup and moving browsers</summary>
            <p>
              Export decisions saves a version-2 backup. Import previews its valid, changed and
              unknown entries before saving valid decisions to the ledger.
            </p>
          </details>
          <details>
            <summary>Multiple tabs</summary>
            <p>
              Every device reads the same ledger queue and count. If another device changes an
              entry, reload and check it before applying your decision.
            </p>
          </details>
          <details>
            <summary>Recovery</summary>
            <p>
              Unsent edits and failed requests remain in this browser. Resume or discard edits, or
              retry the saved request. Changes are recorded in Change history.
            </p>
          </details>
          {hasExtension(data.meta.ledger, "fuel") && (
            <details>
              <summary>Fuel Log</summary>
              <p>
                Open Fuel Log while reviewing an entry to compare its payment and readings. Numbered
                Entry links open the confirmed ledger entries in a new tab.
              </p>
            </details>
          )}
        </section>
        <section>
          <h3>Keyboard shortcuts</h3>
          <div className="shortcuts">
            {SHORTCUTS.filter(
              ([group]) =>
                group !== "Investment value charts" ||
                (moduleSettings(data.meta.ledger).investments !== false && data.prices.length > 0),
            ).map(([group, items]) => (
              <section key={group}>
                <h4>{group}</h4>
                <dl>
                  {items.map(([keys, action]) => (
                    <div key={keys}>
                      <dt>
                        <kbd>{keys}</kbd>
                      </dt>
                      <dd>{action}</dd>
                    </div>
                  ))}
                </dl>
              </section>
            ))}
          </div>
          <p className="help-note">
            In entry details, ↑/↓ or Previous/Next steps through the list. The title, amount and
            tools stay visible above the scrolling detail body. Esc, Close, or the dimmed page
            exits. Tab stays inside until you close it. The page behind stays still and returns to
            its exact scroll position on close.
          </p>
          <p className="help-note">
            Entry titles are links: click for details or ⌘/Ctrl-click or middle-click for a new tab.
            Drag the title to copy the entry to another app; title links include its URL. Select
            text in other cells to copy just that part. Right-click anywhere on a row for its
            commands; Shift+right-click opens the browser’s menu.
          </p>
          <p className="help-note">
            Explorer’s search looks through every month. Every word must match a description, note,
            account, category or reference, or be an exact amount such as 1299.50. Limit it by
            account, dates or category, or choose a month above to search only that month.
          </p>
          <p className="help-note">
            Show All, or Clear Search, returns Explorer to the whole month. Clear Search in Journal
            and Accounts keeps other filters. Explorer’s matching total excludes transfers and keeps
            each currency separate; the month summary shows the whole month.
          </p>
          <p className="help-note">
            Right-click a column heading for Reset Column Widths. Browser shortcuts still work,
            including ⌘F. If data cannot load, use Retry; Details explains the problem. A successful
            Retry focuses the loaded view’s heading.
          </p>
        </section>
      </div>
    </Dialog>
  );
}

function DataBuilt({ ready }: { ready: boolean }) {
  // The time never breaks inside itself ("AM" alone on a line); it moves whole to the next line.
  return (
    <p className="data-built" aria-hidden={!ready}>
      Data built{" "}
      <span className="data-built-time">
        {ready ? formatTimestamp(data.meta.generatedAt) : " "}
      </span>
    </p>
  );
}

function Identity({ ready }: { ready: boolean }) {
  const name = ready ? data.meta.ledger.name : "\u00a0";
  const initials = name
    .trim()
    .split(/\s+/)
    .slice(0, 2)
    .map((part) => Array.from(part)[0])
    .join("")
    .toUpperCase();
  return (
    <div className="identity" aria-hidden={!ready}>
      <span className="avatar" aria-hidden="true">
        {initials}
      </span>
      <span className="identity-name" title={name}>
        {name}
      </span>
    </div>
  );
}

function SettingsButton({ ready, onSettings }: { ready: boolean; onSettings: () => void }) {
  return (
    <button
      type="button"
      className="sidebar-button"
      title="Settings"
      aria-label="Settings"
      aria-haspopup="dialog"
      disabled={!ready}
      onClick={(event) => {
        event.currentTarget.focus();
        onSettings();
      }}
    >
      <Icon name="settings" />
      <span className="sidebar-label">Settings</span>
    </button>
  );
}

function EmptyMonth({
  title,
  month,
  setMonth,
}: {
  title: string;
  month: string;
  setMonth: (month: string) => void;
}) {
  return (
    <section className={`page ${title.toLowerCase()}`}>
      <PageHeader title={title} subtitle={monthLong(month)}>
        <MonthStepper months={monthKeys()} value={month} onChange={setMonth} />
      </PageHeader>
      <NothingRecorded title={title} month={month} />
    </section>
  );
}

function NothingRecorded({ title, month }: { title: string; month: string }) {
  const fresh = !data.months.some((row) => row.count > 0);
  return (
    <div className="panel empty viewing-empty">
      <Icon name={title === "Atlas" ? "atlas" : title === "Journal" ? "journal" : "explorer"} />
      <strong>
        {month === defaultMonth()
          ? "Nothing recorded this month yet"
          : `Nothing recorded in ${monthLong(month)} yet`}
      </strong>
      {fresh ? (
        <>
          <p>
            Your spending starts here. Once you add an expense, you’ll see{" "}
            {title === "Atlas"
              ? "each category month by month"
              : title === "Journal"
                ? "every entry and the accounts it moved between"
                : "totals, categories and transactions"}{" "}
            here. Your opening balances are in Accounts.
          </p>
          <a className="button primary" href={`${import.meta.env.BASE_URL}add/`}>
            Add your first expense
          </a>
          <a className="button plain" href={`${import.meta.env.BASE_URL}account-summary/`}>
            See opening balances
          </a>
        </>
      ) : (
        <>
          <p>Add an expense, or go back a month to see earlier entries.</p>
          <a className="button primary" href={`${import.meta.env.BASE_URL}add/`}>
            Add an expense
          </a>
        </>
      )}
    </div>
  );
}

const Sidebar = memo(function Sidebar({
  active,
  ready,
  month,
  attention,
  unreviewed,
  important,
  onHelp,
  onSettings,
  trashCount,
  ledgerCheck,
}: {
  trashCount: number;
  ledgerCheck: LedgerCheckStatus | null;
  active: View;
  ready: boolean;
  month: string;
  attention: number;
  unreviewed: number;
  important: boolean;
  onHelp: () => void;
  onSettings: () => void;
}) {
  useDataVersion(ready);
  const [appearance, setAppearance] = useAppearance();
  const nextAppearance = appearance === "light" ? "dark" : "light";
  const appearanceLabel = `Switch to ${nextAppearance === "light" ? "Light" : "Dark"} appearance`;
  const query = month !== defaultMonth() ? `?month=${month}` : "";
  return (
    <aside className="sidebar">
      <a className="wordmark" href={`${import.meta.env.BASE_URL}explorer/${query}`} title="Ledger">
        <span className="wordmark-badge" aria-hidden="true">
          A
        </span>
        <span className="sidebar-label">AgentExpense</span>
      </a>
      <Identity ready={ready} />
      <nav aria-label="Views">
        {VIEWS.map((view, index) => (
          <Fragment key={view.id}>
            {index === 3 && <hr />}
            <a
              href={`${import.meta.env.BASE_URL}${view.href}${view.carriesMonth ? query : ""}`}
              aria-current={view.id === active ? "page" : undefined}
              title={view.label}
            >
              <Icon name={view.icon} />
              <span className="sidebar-label">{view.label}</span>
              {view.id === "review" && unreviewed > 0 && (
                <span className={`nav-count ${important ? "important" : ""}`}>
                  <span className="sr-only">, </span>
                  {unreviewed}
                  <span className="sr-only"> to review</span>
                </span>
              )}
              {view.id === "queue" && attention > 0 && (
                <span className="nav-count">
                  <span className="sr-only">, </span>
                  {attention}
                  <span className="sr-only"> {attention === 1 ? "needs" : "need"} attention</span>
                </span>
              )}
            </a>
          </Fragment>
        ))}
      </nav>
      <LedgerCheckBanner status={ledgerCheck} />
      <div className="sidebar-footer">
        <a
          href={`${import.meta.env.BASE_URL}trash/`}
          aria-current={active === "trash" ? "page" : undefined}
          className="sidebar-button"
          title="Trash"
        >
          <Icon name="trash" />
          <span className="sidebar-label">Trash</span>
          {trashCount > 0 && (
            <span className="sidebar-button-value">
              <span className="sr-only">, </span>
              {trashCount}
              <span className="sr-only"> {trashCount === 1 ? "item" : "items"}</span>
            </span>
          )}
        </a>
        <button
          type="button"
          className="sidebar-button"
          aria-label={appearanceLabel}
          title={appearanceLabel}
          onClick={() => setAppearance(nextAppearance)}
        >
          <Icon name={nextAppearance === "light" ? "sun" : "moon"} />
          <span className="sidebar-label">
            {nextAppearance === "light" ? "Light" : "Dark"} appearance
          </span>
        </button>
        <button
          type="button"
          className="sidebar-button"
          title="Help & Shortcuts"
          disabled={!ready}
          onClick={(event) => {
            event.currentTarget.focus();
            onHelp();
          }}
        >
          <Icon name="help" />
          <span className="sidebar-label">Help &amp; Shortcuts</span>
        </button>
        <SettingsButton ready={ready} onSettings={onSettings} />
        <DataBuilt ready={ready} />
      </div>
    </aside>
  );
});

/** One piece of evidence: a file opens in a new tab and its path can be copied; a note is shown as written. */
function SourceItem({ path, onCopied }: { path: string; onCopied: (ok: boolean) => void }) {
  if (!isFileReference(path))
    return <li className="source-note">{path.charAt(0).toUpperCase() + path.slice(1)}</li>;
  const href = evidenceHref(path);
  return (
    <li>
      <span className="path">
        <EvidenceName path={path} />
        <span className="row-sub">{evidenceKind(path)}</span>
      </span>
      <span className="source-actions">
        {href && (
          <a
            className="button plain"
            href={href}
            target="_blank"
            rel="noopener"
            aria-label={`${evidenceAction(path)}: ${path}`}
            title="Open in a new tab"
          >
            {evidenceAction(path)}
          </a>
        )}
        <button
          type="button"
          className="icon-button"
          aria-label={`Copy ${path}`}
          title="Copy path"
          onClick={async () => onCopied(await copyText(path))}
        >
          <Icon name="copy" />
        </button>
      </span>
    </li>
  );
}

type EntryPanelProps = {
  transaction: Transaction | null;
  onClose: () => void;
  entries?: Transaction[];
  onStep?: (id: string) => void;
};
export function TransactionDetails({
  transaction,
  onClose,
  entries = [],
  onStep,
}: EntryPanelProps) {
  const pane = useSlidingPane(transaction);
  return pane.value ? (
    <EntryDetails
      transaction={pane.value}
      onClose={onClose}
      closing={pane.closing}
      entries={entries}
      onStep={onStep}
    />
  ) : null;
}

function EntryDetails({
  transaction,
  onClose,
  closing,
  entries = [],
  onStep,
}: Omit<EntryPanelProps, "transaction"> & { transaction: Transaction; closing: boolean }) {
  useDocumentScrollLock();
  const live = useContext(LiveDraftsContext);
  const receiptDraft = live?.drafts.find(
    (d) =>
      d.result?.entry_id === storeEntryId(transaction) &&
      d.receipt_reading &&
      d.receipt_reading.state !== "cancelled",
  );
  const dialog = useRef<HTMLElement>(null);
  const body = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    body.current?.scrollTo({ top: 0, left: 0, behavior: "instant" });
    dialog.current?.querySelector<HTMLElement>("#entry-title")?.focus({ preventScroll: true });
  }, [transaction.id]);
  const [correctionOnline, setCorrectionOnline] = useState(false);
  useEffect(() => {
    let alive = true;
    void liveApi.health().then(
      (r) => {
        if (alive) setCorrectionOnline(r.ok);
      },
      () => {},
    );
    return () => {
      alive = false;
    };
  }, []);
  const lastId = useRef(transaction.id);
  lastId.current = transaction.id;
  useEffect(() => {
    const unlock = lockModalPage();
    dialog.current?.querySelector<HTMLElement>("#entry-title")?.focus({ preventScroll: true });
    return () => {
      unlock();
      const row = document.querySelector<HTMLElement>(
        `[data-row-id="${CSS.escape(lastId.current)}"]`,
      );
      row?.focus({ preventScroll: true });
    };
  }, []);
  const index = entries.findIndex((entry) => entry.id === transaction.id);
  const step = (delta: number) => {
    const next = entries[index + delta];
    if (next && index >= 0) onStep?.(next.id);
  };
  const pane = usePaneWidth("ledger-inspector-width", 360, 300, "Entry inspector");
  useEffect(() => {
    document.documentElement.style.setProperty("--inspector-width", `${pane.width}px`);
  }, [pane.width]);
  const group = data.reimbursementGroups.find(
    (item) => item.id === transaction.reimbursementGroup && item.currency === transaction.currency,
  );
  const reimbursable = transaction.kind === "Reimbursable purchase";
  const [copied, setCopied] = useState<boolean | null>(null);
  const [linkCopied, setLinkCopied] = useState<boolean | null>(null);
  useEffect(() => {
    setCopied(null);
    setLinkCopied(null);
  }, [transaction.id]);
  const linked = transaction.source.startsWith("Bills/");
  const content = (
    <div
      className="entry-layer"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget && !closing) onClose();
      }}
    >
      <aside
        ref={dialog}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-labelledby="entry-title"
        onKeyDown={(event) => {
          if (event.key === "Escape") {
            event.preventDefault();
            event.stopPropagation();
            onClose();
          } else if (
            (event.key === "ArrowUp" || event.key === "ArrowDown") &&
            !isTyping(event.target)
          ) {
            event.preventDefault();
            step(event.key === "ArrowUp" ? -1 : 1);
          } else trapModalTab(event, dialog.current);
        }}
        className={`inspector ${closing ? "closing" : ""}`}
        inert={closing}
        id="transaction-inspector"
        aria-label="Entry details"
      >
        {pane.grip}
        <div className="inspector-header">
          <div>
            <h2 id="entry-title" tabIndex={-1}>
              {transaction.description}
            </h2>
            <p>
              {dayLabel(transaction.date)} · {transaction.displayType}
              {transaction.status === "Pending" ? " · unclassified" : ""}
            </p>
            <p className={`amount-hero ${amountClass(transaction)}`}>{signedAmount(transaction)}</p>
            {correctionOnline && transaction.kind === "Reimbursement" && !group && (
              <MatchButton key={transaction.id} target={storeEntryId(transaction)} />
            )}
            {reimbursable && (
              <p>
                Purchase amount
                {transaction.originalAmount ? ` · ${transaction.originalAmount} billed` : ""}
              </p>
            )}
          </div>
          <div className="entry-header-tools">
            {correctionOnline && (
              <button
                className="button"
                onClick={() =>
                  navigate(
                    `queue/?correct=${encodeURIComponent(storeEntryId(transaction))}&back=${encodeURIComponent(location.pathname + location.search)}`,
                  )
                }
              >
                Edit
              </button>
            )}
            {correctionOnline && (
              <FixInWordsButton
                key={transaction.id}
                records={[storeEntryId(transaction)]}
                subject={`“${transaction.description}”, ${dayLabel(transaction.date)}`}
              />
            )}
            <button
              type="button"
              className="button plain"
              onClick={async () => setLinkCopied(await copyText(entryUrl(transaction.id)))}
            >
              <Icon name="copy" />
              Copy Link
            </button>
            <span
              className={`entry-copy-status ${linkCopied === false ? "error" : ""}`}
              role="status"
            >
              {linkCopied === null ? "" : linkCopied ? "Link copied" : "Copy blocked"}
            </span>
            <div className="entry-navigation">
              <button
                type="button"
                className="icon-button"
                aria-label="Previous entry"
                title="Previous entry (↑)"
                disabled={index <= 0}
                onClick={() => step(-1)}
              >
                ↑
              </button>
              <button
                type="button"
                className="icon-button"
                aria-label="Next entry"
                title="Next entry (↓)"
                disabled={index < 0 || index >= entries.length - 1}
                onClick={() => step(1)}
              >
                ↓
              </button>
              <button
                type="button"
                className="icon-button"
                onClick={onClose}
                aria-label="Close details"
                title="Close (Esc)"
              >
                <Icon name="close" />
              </button>
            </div>
          </div>
        </div>
        <div className="inspector-body" ref={body}>
          {!correctionOnline && <p className="live-hint">Editing needs the live server.</p>}
          <dl className="facts">
            <dt>Category</dt>
            <dd>{transaction.category}</dd>
            {transaction.kind === "Transfer" ? (
              <>
                <dt>From</dt>
                <dd>
                  {transaction.postings
                    .filter((posting) => posting.amount < 0)
                    .map((posting) => posting.label)
                    .join(" + ")}
                </dd>
                <dt>To</dt>
                <dd>
                  {transaction.postings
                    .filter((posting) => posting.amount > 0)
                    .map((posting) => posting.label)
                    .join(" + ")}
                </dd>
                <dt>Personal expense impact</dt>
                <dd>{money(transaction.signedExpense, transaction.currency)}</dd>
              </>
            ) : (
              <>
                <dt>
                  {transaction.kind === "Points"
                    ? "Programme"
                    : transaction.kind === "Reimbursement"
                      ? "Received in"
                      : "Paid using"}
                </dt>
                <dd>{transaction.paymentLabel}</dd>
              </>
            )}
            {transaction.reimbursementParty && (
              <>
                <dt>{reimbursable ? "Reimbursable from" : "Reimbursement from"}</dt>
                <dd>{transaction.reimbursementParty}</dd>
                <dt>Personal expense impact</dt>
                <dd>{money(transaction.signedExpense, transaction.currency)}</dd>
              </>
            )}
            <dt>Classification</dt>
            <dd>{transaction.classification || "Not supplied"}</dd>
            {transaction.references.length > 0 && (
              <>
                <dt>Payment or order number</dt>
                <dd>{transaction.references.join(", ")}</dd>
              </>
            )}
            {transaction.notes.length > 0 && (
              <>
                <dt>{transaction.notes.length > 1 ? "Notes" : "Note"}</dt>
                <dd className="entry-notes">{transaction.notes.join("\n")}</dd>
              </>
            )}
          </dl>
          <ExtensionFacts transaction={transaction} />
          {group && (
            <section className="inspector-section" aria-label={group.label}>
              <h3>{group.label}</h3>
              <dl className="facts">
                <dt>Matched purchases</dt>
                <dd>{money(group.purchases, group.currency)}</dd>
                <dt>Received{group.paymentDate ? ` ${dayShort(group.paymentDate)}` : ""}</dt>
                <dd>{money(group.received, group.currency)}</dd>
                <dt>{group.outstanding >= 0 ? "Still owed" : "Credit remaining"}</dt>
                <dd>
                  {money(Math.abs(group.outstanding), group.currency)}
                  <span className="row-sub">Across this group</span>
                </dd>
              </dl>
            </section>
          )}
          <section className="inspector-section" aria-label="Double-entry postings">
            <h3>
              <Icon name="postings" />
              Postings
            </h3>
            <div className="postings">
              {transaction.postings.map((posting, index) => (
                <div className="posting" key={`${posting.account}-${index}`}>
                  <span className="posting-side" title={posting.amount >= 0 ? "Debit" : "Credit"}>
                    {posting.amount >= 0 ? "Dr" : "Cr"}
                  </span>
                  <span>
                    <span className="posting-name">{posting.label}</span>
                    <span className="posting-path">{breakable(posting.account)}</span>
                  </span>
                  <span className="posting-amount">
                    {commodityAmount(Math.abs(posting.amount), posting.currency)}
                    {"cost" in posting && posting.cost !== undefined && (
                      <span className="row-sub" title={`Cost in ${posting.costCurrency}`}>
                        Cost {money(Math.abs(posting.cost), posting.costCurrency)}
                      </span>
                    )}
                  </span>
                </div>
              ))}
            </div>
          </section>
          {receiptDraft && live && (
            <section className="inspector-section">
              <Suspense fallback={null}>
                <ReceiptReading
                  draft={receiptDraft}
                  onAction={async () => {
                    await reloadData();
                    await live.refresh();
                  }}
                />
              </Suspense>
            </section>
          )}
          {correctionOnline && (
            <Suspense fallback={null}>
              <ReviewHistory
                key={transaction.id}
                entry={storeEntryId(transaction)}
                revision={live?.review?.revision}
              />
            </Suspense>
          )}
          {transaction.provenance && (
            <section className="inspector-section" aria-label="Added from the live page">
              <h3>Added from the live page</h3>
              {transaction.provenance.text.length > 240 ? (
                <details className="provenance-original">
                  <summary>
                    <span className="provenance-preview">{transaction.provenance.text}</span>
                    <span className="provenance-disclose">Show full typed words</span>
                  </summary>
                  <p className="provenance-words">{transaction.provenance.text}</p>
                </details>
              ) : (
                <p className="provenance-words">
                  {transaction.provenance.text || "Files only — no typed words."}
                </p>
              )}
              <p className="live-hint">
                {formatTimestamp(transaction.provenance.savedAt || transaction.provenance.time)}
                <br />
                {transaction.provenance.models.join(", ") || "No agent run"}
              </p>
              {transaction.provenance.questions.map((q, i) => (
                <div className="earlier-answer" key={i}>
                  <p>{ruleQuestionText(q.question)}</p>
                  <p>
                    <strong>You:</strong> {q.answer || "Unanswered"}
                  </p>
                </div>
              ))}
              <p>
                <strong>Doubts:</strong>{" "}
                {transaction.provenance.doubts.join("; ") || "None reported"}
              </p>
            </section>
          )}
          <section className="inspector-section" aria-label="Source evidence">
            <h3>
              <Icon name="source" />
              Evidence
            </h3>
            <ul className="source-list">
              {transaction.sources.map((source) => (
                <SourceItem key={source} path={source} onCopied={setCopied} />
              ))}
            </ul>
            {transaction.sourceReference && (
              <dl className="facts">
                <dt>Reference</dt>
                <dd>{transaction.sourceReference}</dd>
              </dl>
            )}
            <p className="message">
              {linked ? (
                <>
                  <Icon name="check" />
                  Filed under Bills/
                </>
              ) : (
                <>
                  <Icon name="pending" />
                  Recorded source, not filed under Bills/
                </>
              )}
            </p>
            {copied !== null && (
              <p className={`message ${copied ? "success" : "error"}`} role="status">
                {copied ? (
                  <>
                    <Icon name="check" />
                    Path copied
                  </>
                ) : (
                  "The browser blocked copying. Select the path and press ⌘C."
                )}
              </p>
            )}
          </section>
          {correctionOnline && (
            <Suspense fallback={null}>
              <DeleteEntry
                key={transaction.id}
                id={storeEntryId(transaction)}
                onDeleted={onClose}
              />
            </Suspense>
          )}
        </div>
      </aside>
    </div>
  );
  return typeof document === "undefined" ? content : createPortal(content, document.body);
}

/** One calendar, beside wide lists and disclosed above narrower lists. */
const ExplorerDayFilter = memo(function ExplorerDayFilter({
  month,
  current,
  day,
  onDay,
  mixed = false,
}: Parameters<typeof SpendingCalendar>[0] & { mixed?: boolean }) {
  const disclosure = useWideOpen("(min-width: 1281px)");
  return (
    <details className="explorer-day-filter" {...disclosure}>
      <summary>
        Filter by day{mixed ? ` · ${current.currency}` : ""}
        {day ? ` · ${dayShort(`${month}-${String(day).padStart(2, "0")}`)}` : ""}
      </summary>
      <PanelHeader
        title={`Daily spending${mixed ? ` · ${current.currency}` : ""}`}
        meta={
          day
            ? `Listing ${dayShort(`${month}-${String(day).padStart(2, "0")}`)} only`
            : "Select a day to list only its entries"
        }
      />
      <SpendingCalendar month={month} current={current} day={day} onDay={onDay} />
    </details>
  );
});

/** Mon-first calendar of the month's spending; a day filters the entries below. */
const SpendingCalendar = memo(function SpendingCalendar({
  month,
  current,
  day,
  onDay,
}: {
  month: string;
  current: Month;
  day: number | null;
  onDay: (day: number | null) => void;
}) {
  const money = (value: number) => amountMoney(value, current.currency);
  const days = daysInMonth(month);
  const amounts = new Map(current.daily.map((item) => [item.day, item.amount]));
  const max = Math.max(1, ...current.daily.map((item) => item.amount));
  const lead =
    (new Date(Number(month.slice(0, 4)), Number(month.slice(5, 7)) - 1, 1).getDay() + 6) % 7;
  const level = (amount: number) => (amount <= 0 ? 0 : Math.min(4, Math.ceil((amount / max) * 4)));
  const dates = useMemo(() => Array.from({ length: days }, (_, index) => index + 1), [days]);
  const idOf = useCallback((date: number) => String(date), []);
  const nav = useRowNavigation(
    dates,
    idOf,
    day ? String(day) : null,
    useCallback(() => undefined, []),
    7,
  );
  return (
    <div className="calendar">
      <div
        className="calendar-grid"
        role="group"
        aria-label={`Spending by day, ${monthLong(month)}. Use the arrow keys to move between days.`}
        onKeyDown={nav.onKeyDown}
      >
        {["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].map((name) => (
          <span key={name} className="calendar-weekday" aria-hidden="true">
            {name}
          </span>
        ))}
        {Array.from({ length: lead }, (_, index) => (
          <span key={`lead-${index}`} />
        ))}
        {dates.map((date) => {
          const amount = amounts.get(date) || 0;
          return (
            <button
              key={date}
              type="button"
              className={`calendar-day level-${level(amount)}`}
              aria-pressed={day === date}
              {...nav.rowProps(date)}
              aria-label={`${date} ${monthName(month)}: ${amount < 0 ? `net refund ${money(amount)}` : amount !== 0 ? money(amount) : "no spending"}`}
              title={
                amount !== 0
                  ? `${dayShort(`${month}-${String(date).padStart(2, "0")}`)}: ${money(amount)}${amount < 0 ? " net refund" : ""}`
                  : undefined
              }
              onClick={() => onDay(day === date ? null : date)}
            >
              <span className="calendar-date">{date}</span>
              <span className={`calendar-amount${amount < 0 ? " credit" : ""}`}>
                {amount !== 0
                  ? compactMoney(amount, current.currency).replace(
                      currencySymbol(current.currency),
                      "",
                    )
                  : ""}
              </span>
            </button>
          );
        })}
      </div>
      <div className="calendar-legend" aria-hidden="true">
        <span>Amounts in {current.currency} · Less</span>
        {[1, 2, 3, 4].map((step) => (
          <i key={step} className={`level-${step}`} />
        ))}
        <span>More</span>
      </div>
    </div>
  );
});

const CategoryComparison = memo(function CategoryComparison({
  current,
  previous,
}: {
  current: Month;
  previous?: Month["comparison"];
}) {
  const money = (value: number) => amountMoney(value, current.currency);
  const before = new Map(previous?.categories.map((item) => [item.category, item.amount]) || []);
  const rows = current.categories.slice(0, 8);
  const max = Math.max(
    1,
    ...rows.map((item) =>
      Math.max(Math.abs(item.amount), Math.abs(before.get(item.category) || 0)),
    ),
  );
  return (
    <div className="category-list">
      {rows.map((item) => {
        const old = before.get(item.category) || 0;
        return (
          <div key={item.category} className="category-row">
            <span className="category-name">{item.category}</span>
            <CategoryBars amount={item.amount} previous={previous ? old : null} max={max} />
            <span className={`category-amount${item.amount < 0 ? " credit" : ""}`}>
              {money(item.amount)}
            </span>
            <span className="category-change">
              {!previous ? (
                ""
              ) : old ? (
                <Delta value={item.amount} base={old} />
              ) : (
                <span className="delta flat">New</span>
              )}
            </span>
          </div>
        );
      })}
    </div>
  );
});

function CategoryBars({
  amount,
  previous,
  max,
}: {
  amount: number;
  previous: number | null;
  max: number;
}) {
  const width = (value: number) => `${value ? Math.max(1, (Math.abs(value) / max) * 100) : 0}%`;
  return (
    <span className="category-bars" aria-hidden="true">
      <i
        className={`bar-current${amount < 0 ? " net-refund" : ""}`}
        style={{ width: width(amount) }}
      />
      {previous !== null && (
        <i
          className={`bar-previous${previous < 0 ? " net-refund" : ""}`}
          style={{ width: width(previous) }}
        />
      )}
    </span>
  );
}

/** Compare categories within each native currency; never rank amounts across currencies. */
const MixedCategories = memo(function MixedCategories({ currents }: { currents: Month[] }) {
  const categories = [
    ...new Set(currents.flatMap((month) => month.categories.map((row) => row.category))),
  ].sort();
  const maxima = new Map(
    currents.map((month) => [
      month.currency,
      Math.max(
        1,
        ...month.categories.map((row) => Math.abs(row.amount)),
        ...(month.comparison?.categories.map((row) => Math.abs(row.amount)) || []),
      ),
    ]),
  );
  return (
    <div className="mixed-categories">
      {categories.map((category) => (
        <section className="mixed-category" key={category}>
          <h4>{category}</h4>
          {currents.map((month) => {
            const row = month.categories.find((row) => row.category === category);
            const old =
              month.comparison?.categories.find((row) => row.category === category)?.amount || 0;
            return (
              row && (
                <div
                  className="category-currency currency-series"
                  data-currency={month.currency}
                  key={month.currency}
                >
                  <span>{month.currency}</span>
                  <CategoryBars
                    amount={row.amount}
                    previous={month.comparison ? old : null}
                    max={maxima.get(month.currency)!}
                  />
                  <span>{money(row.amount, month.currency)}</span>
                  {month.comparison && (
                    <span className="category-change">
                      {old ? <Delta value={row.amount} base={old} /> : "New"}
                    </span>
                  )}
                </div>
              )
            );
          })}
        </section>
      ))}
    </div>
  );
});

const ExplorerRow = memo(function ExplorerRow({
  item,
  showYear,
  selecting,
  ...state
}: EntryRowProps & { item: Transaction; showYear: boolean; selecting: boolean }) {
  const { selected, tabbable, register, actions } = state;
  const payment = paymentSide(item);
  const amount = signedAmount(item);
  const entryText = formatEntryText(item, amount, payment.full);
  const text = (
    <>
      <span className="row-title" title={item.description}>
        {rowTitle(item.description)}
      </span>
      <span className="phone-entry-meta">
        {item.category} · {payment.short}
      </span>
      <span className="row-sub-line">
        {item.status === "Pending" && (
          <span className="status pending">
            <Icon name="pending" />
            Unclassified
          </span>
        )}
      </span>
    </>
  );
  return (
    <EntryRow entryId={item.id} selected={selected} actions={actions}>
      <td className={showYear ? "date with-year" : "date"}>
        {showYear ? dayLabel(item.date) : dayShort(item.date)}
      </td>
      <td className="col-description">
        {selecting ? (
          <label className="row-open row-pick" onClick={(event) => event.stopPropagation()}>
            <input
              type="checkbox"
              {...navigationRow(item.id, tabbable, register)}
              aria-label={entryText}
              checked={selected}
              onChange={() => actions.current.open(item.id)}
            />
            <span>{text}</span>
          </label>
        ) : (
          <EntryRowLink
            {...state}
            entryId={item.id}
            aria-label={entryText}
            title={item.description}
            data-copy={formatCopyLine(item, amount)}
          >
            {text}
          </EntryRowLink>
        )}
      </td>
      <td className="col-category" title={item.category}>
        {item.category}
      </td>
      <td className="col-payment" title={payment.full} aria-label={payment.full}>
        <span className="payment-name">{payment.short}</span>
      </td>
      <td className={`num ${amountClass(item)}`}>{amount}</td>
    </EntryRow>
  );
});

export const Explorer = memo(function Explorer({
  month,
  setMonth,
}: {
  month: string;
  setMonth: (month: string, mode?: "push" | "replace") => void;
}) {
  const snapshot = useDashboard();
  const [summaryExpanded, setSummaryExpanded] = useState(false);
  const [query, setQuery] = useQueryState("q", "");
  const [scope, setScope] = useQueryState("in", "", isEveryMonth);
  const [account, setAccount] = useQueryState("account", "");
  const [from, setFrom] = useQueryState("from", "", isCalendarDay);
  const [to, setTo] = useQueryState("to", "", isCalendarDay);
  // Typing never waits: the list, and the page around it, follow the search as soon as they can.
  const search = useMemo<ExplorerSearch>(
    () => ({ text: query, ...(scope && { everywhere: true, account, from, to }) }),
    [query, scope, account, from, to],
  );
  const shown = useDeferredValue(search);
  const everywhere = !!shown.everywhere;
  const [sort, setSort] = useQueryState("sort", "date-desc", isValidExplorerSort);
  const [sortKey, sortDirection] = sort.split("-") as [SortKey, SortDirection];
  const [category, setCategory] = useQueryState("category", "");
  const [dayParam, setDayParam] = useQueryState("day", "", isValidDayParam);
  const day = dayParam ? Number(dayParam) : null;
  const setDay = useCallback(
    (value: number | null) => setDayParam(value ? String(value) : ""),
    [setDayParam],
  );
  const [selectedId, setSelectedId] = useQueryState("entry", "");
  const menu = useContextMenu();
  useScrollMemory(everywhere ? "" : `explorer:${month}`, 'tbody tr[data-selected="true"]');
  const { widths, resizer } = useColumnWidths("ledger-explorer-columns", {
    date: 84,
    category: 120,
    payment: 152,
    amount: 112,
  });
  // Entries chosen for one change. The choice survives filters and months.
  const [selecting, setSelecting] = useState(false),
    [picked, setPicked] = useState<ReadonlySet<string>>(new Set()),
    [changing, setChanging] = useState(false),
    [changed, setChanged] = useState(0);
  const selectButton = useRef<HTMLButtonElement>(null);
  const { allMonthKeys, hasAnyExpenses } = useMemo(
    () => ({
      allMonthKeys: monthKeys(snapshot),
      hasAnyExpenses: snapshot.months.some((row) => row.count > 0),
    }),
    [snapshot],
  );
  const { currents, totals, count, pending, averagePeriod, averages } = useMemo(() => {
    const cur = spendingMonths(snapshot).filter((item) => item.month === month);
    const tots = Object.fromEntries(cur.map((item) => [item.currency, item.total]));
    const cnt = cur.reduce((sum, item) => sum + item.count, 0);
    const pend = cur.reduce((sum, item) => sum + item.pending, 0);
    const avgPeriod = calendarDayAverage(month, []);
    const avgs = Object.fromEntries(
      cur.map((item) => [item.currency, calendarDayAverage(month, item.daily).average ?? 0]),
    );
    return {
      currents: cur,
      totals: tots,
      count: cnt,
      pending: pend,
      averagePeriod: avgPeriod,
      averages: avgs,
    };
  }, [snapshot, month]);
  const current = currents[0];
  const previous = current?.comparison;
  const inProgress = month === snapshot.meta.today.slice(0, 7);
  const comparisonPeriod = inProgress
    ? `by day ${Number(snapshot.meta.today.slice(8, 10))}`
    : "whole month";
  const monthTransactions = useMemo(
    () => snapshot.transactions.filter((item) => item.month === month && !isOpening(item)),
    [month, snapshot],
  );
  const entries = useMemo(
    () =>
      everywhere ? snapshot.transactions.filter((item) => !isOpening(item)) : monthTransactions,
    [everywhere, monthTransactions, snapshot],
  );
  const selected = useMemo(
    () => (selectedId ? entries.find((item) => item.id === selectedId) || null : null),
    [entries, selectedId],
  );
  const categories = useMemo(
    () => [...new Set(entries.map((item) => item.category))].sort(),
    [entries],
  );
  const largestRows = useMemo(() => {
    const expenses = monthTransactions.filter((item) => item.kind === "Expense");
    const byCurrency = new Map<string, Transaction>();
    for (const item of expenses) {
      const best = byCurrency.get(item.currency);
      if (!best || item.amount > best.amount) byCurrency.set(item.currency, item);
    }
    return currencyOrder([...byCurrency.keys()]).map((currency) => byCurrency.get(currency)!);
  }, [monthTransactions]);
  const filtered = useMemo(() => {
    const onDay = everywhere || !day ? "" : `${month}-${String(day).padStart(2, "0")}`;
    const limits = onDay ? { from: onDay, to: onDay } : shown;
    return sortTransactions(
      findEntries(entries, { ...limits, text: shown.text, category }, snapshot.meta.accounts),
      sortKey,
      sortDirection,
      sortKey === "paymentLabel" ? (item) => paymentSide(item).short : undefined,
    );
  }, [snapshot, entries, shown, everywhere, month, category, day, sortKey, sortDirection]);
  const largest = largestRows[0];
  const filtersActive = everywhere || !!(category || day || shown.text.trim());
  const leaveSearch = useCallback(
    (mode?: "replace") => {
      setScope("", mode);
      setAccount("", mode);
      setFrom("", mode);
      setTo("", mode);
    },
    [setScope, setAccount, setFrom, setTo],
  );
  const focusSearch = () =>
    requestAnimationFrame(() =>
      document.getElementById("explorer-search")?.focus({ preventScroll: true }),
    );
  const showAll = () => {
    leaveSearch();
    setQuery("");
    setCategory("");
    setDay(null);
    focusSearch();
  };
  const setLimit = (name: "account" | "from" | "to", value: string) => {
    ({ account: setAccount, from: setFrom, to: setTo })[name](value);
    setSelectedId("");
  };
  const removeLimits = () => {
    setAccount("");
    setFrom("");
    setTo("");
    setCategory("");
    focusSearch();
  };
  /** Typing looks through every month, unless the person has already chosen this month or a day. */
  const searchFor = (value: string) => {
    if (value && !query && !scope && !day) setScope(ALL_MONTHS);
    else if (!value && scope && !account && !from && !to) leaveSearch("replace");
    setQuery(value);
  };
  const searchEverywhere = () => {
    setScope(ALL_MONTHS);
    setDay(null);
    setSelectedId("");
    focusSearch();
  };
  const changeMonth = useCallback(
    (value: string) => {
      if (value === ALL_MONTHS) setScope(ALL_MONTHS);
      else {
        setMonth(value);
        leaveSearch();
      }
      setCategory("");
      setDay(null);
      setSelectedId("");
    },
    [setMonth, setScope, leaveSearch, setCategory, setDay, setSelectedId],
  );
  const idOf = useCallback((item: Transaction) => item.id, []);
  const follow = useCallback(
    (item: Transaction) => {
      if (selectedId) setSelectedId(item.id, "replace");
    },
    [selectedId, setSelectedId],
  );
  // Every month together can hold thousands of entries, so more rows follow as the list scrolls.
  const place = JSON.stringify([shown, category, sort]);
  const [reached, setReached] = useState(() => ({
    place,
    count: readResultsPlace(place)?.count ?? RESULTS_PAGE,
  }));
  const reachedCount = Math.max(
    reached.place === place ? reached.count : RESULTS_PAGE,
    selectedId ? filtered.findIndex((item) => item.id === selectedId) + 1 : 0,
  );
  const drawn = useMemo(
    () => (everywhere ? filtered.slice(0, reachedCount) : filtered),
    [everywhere, filtered, reachedCount],
  );
  const drawMore = useCallback(
    () => setReached({ place, count: reachedCount + RESULTS_PAGE }),
    [place, reachedCount],
  );
  const rows = useRowNavigation(drawn, idOf, selectedId || null, follow, 0, describe);
  const select = (id: string) => {
    setSelectedId(id);
    rows.setCursor(id);
  };
  const close = useCallback(() => {
    const id = selectedId;
    setSelectedId("");
    if (id) requestAnimationFrame(() => rows.focusRow(id, true));
  }, [selectedId, setSelectedId, rows]);
  useEscape(!!selected, close);
  const shownIds = useMemo(() => new Set(filtered.map(storeEntryId)), [filtered]);
  const pick = (ids: string[], on: boolean) =>
    setPicked((old) => {
      const next = new Set(old);
      for (const id of ids)
        if (on) next.add(id);
        else next.delete(id);
      return next;
    });
  const stopSelecting = useCallback(() => {
    setSelecting(false);
    setPicked(new Set());
    requestAnimationFrame(() => selectButton.current?.focus());
  }, []);
  useEscape(selecting && !changing, stopSelecting);
  const rowActions = useLatest<EntryRowProps["actions"]["current"]>({
    open(id) {
      const item = entries.find((entry) => entry.id === id)!;
      if (selecting) pick([storeEntryId(item)], !picked.has(storeEntryId(item)));
      else select(id);
      rows.focusRow(id);
    },
    menu(event, id, row) {
      const item = entries.find((entry) => entry.id === id)!;
      menu.open(
        event,
        entryMenu(item, () => select(id), "journal", item.month),
        row,
      );
    },
  });
  const address = viewAddress();
  function sortBy(key: SortKey) {
    setSort(
      `${key}-${key === sortKey ? (sortDirection === "asc" ? "desc" : "asc") : key === "amount" || key === "date" ? "desc" : "asc"}`,
    );
  }
  // Where the next typed letter looks.
  const searchesMonth = !scope && !!(query || day);
  const nothingRecorded =
    !everywhere && (!current || (!hasAnyExpenses && !monthTransactions.length));
  const columns: {
    key: SortKey;
    label: string;
    numeric?: boolean;
    className?: string;
    width?: string;
  }[] = [
    { key: "date", label: "Date", width: "date" },
    { key: "description", label: "Description" },
    { key: "category", label: "Category", className: "col-category", width: "category" },
    { key: "paymentLabel", label: "Payment account", className: "col-payment", width: "payment" },
    { key: "amount", label: "Amount", numeric: true, width: "amount" },
  ];
  const hidden = [...picked].filter((id) => !shownIds.has(id)).length;

  return (
    <div className="split">
      {changing && (
        <ChangeDialog
          entries={[...picked]}
          close={() => setChanging(false)}
          onSaved={(total) => {
            setChanged(total);
            stopSelecting();
          }}
        />
      )}
      <section className="page explorer">
        {typeof location !== "undefined" && showEntryChangedNotice(location.search, month) && (
          <p className="live-notice" role="status">
            The saved entry changed since these edits were kept. This is the current entry. Your old
            edits and proposal remain in Queue for comparison.
          </p>
        )}
        <PageHeader
          title="Explorer"
          subtitle={
            everywhere
              ? `All months · ${monthLong(allMonthKeys[0])} to ${monthLong(allMonthKeys.at(-1)!)}`
              : nothingRecorded
                ? monthLong(month)
                : `${monthLong(month)} · ${inProgress ? `recorded through ${dayShort(data.meta.today)}` : "complete month"}`
          }
        >
          <MemoMonthStepper
            months={allMonthKeys}
            value={scope || month}
            onChange={changeMonth}
            everyMonth={hasAnyExpenses}
          />
          {(hasAnyExpenses || monthTransactions.length > 0) && (
            <SearchField
              id="explorer-search"
              value={query}
              onChange={searchFor}
              label={
                searchesMonth ? "Search this month's entries" : "Search entries in every month"
              }
              placeholder="Search entries"
              scope={searchesMonth ? monthShort(month) : "All months"}
            />
          )}
        </PageHeader>
        {nothingRecorded && <NothingRecorded title="Explorer" month={month} />}
        {!everywhere && !nothingRecorded && (
          <section
            className="metrics"
            data-expanded={summaryExpanded}
            aria-label={filtersActive ? "Whole month summary" : "Month summary"}
          >
            <div className="metric">
              <p className="metric-label">{filtersActive ? "Spent · whole month" : "Spent"}</p>
              <p className="metric-value">{moneyTotal(totals)}</p>
              <p className="metric-note">
                {currents.map((item) => (
                  <span className="currency-comparison" key={item.currency}>
                    {currents.length > 1 && `${item.currency}: `}
                    {item.comparison ? (
                      <Delta
                        value={item.total}
                        base={item.comparison.total}
                        suffix={`vs ${monthName(item.comparison.month)}${inProgress ? " " : " · "}${comparisonPeriod}`}
                      />
                    ) : (
                      "No previous month in this currency"
                    )}
                  </span>
                ))}
              </p>
            </div>
            <div className="metric" id="explorer-summary-average">
              <p className="metric-label">Average per calendar day</p>
              <p className="metric-value">{averagePeriod.days ? moneyTotal(averages) : "—"}</p>
              <p className="metric-note">
                {averagePeriod.days
                  ? `${averagePeriod.toDate ? "Total to date" : "Total"} ÷ ${plural(averagePeriod.days, "day")}`
                  : "No average for a future month"}
              </p>
            </div>
            <div className="metric" id="explorer-summary-count">
              <p className="metric-label">Expenses</p>
              <p className="metric-value">{count}</p>
              <p className="metric-note">
                {pending ? (
                  <a href={`${import.meta.env.BASE_URL}review/`}>{pending} unclassified</a>
                ) : (
                  "All classified"
                )}{" "}
                · {plural(monthTransactions.length, "ledger entry", "ledger entries")}
              </p>
            </div>
            <div className="metric" id="explorer-summary-largest">
              <p className="metric-label">
                Largest expense{currents.length > 1 ? " · per currency" : ""}
              </p>
              <p className="metric-value">
                {largest
                  ? moneyTotal(
                      Object.fromEntries(largestRows.map((item) => [item.currency, item.amount])),
                    )
                  : "—"}
              </p>
              <p className="metric-note" title={largest?.description}>
                {largestRows.map((item) => item.description).join(" + ") || "No expenses"}
              </p>
            </div>
            <button
              type="button"
              className="button plain summary-toggle"
              aria-expanded={summaryExpanded}
              aria-controls="explorer-summary-average explorer-summary-count explorer-summary-largest"
              onClick={() => setSummaryExpanded((value) => !value)}
            >
              {summaryExpanded ? "Fewer month figures" : "More month figures"}
              <Icon name="chevron-up-down" />
            </button>
          </section>
        )}
        {/* A month with nothing recorded still shows what is selected, and how to finish. */}
        {(!nothingRecorded || selecting) && (
          <div
            className={
              nothingRecorded ? "explorer-picked" : everywhere ? undefined : "explorer-body"
            }
          >
            <section className="panel entries-panel">
              <PanelHeader
                title="Ledger entries"
                meta={
                  filtersActive
                    ? `${plural(filtered.length, "entry", "entries")} of ${entries.length} shown`
                    : undefined
                }
              >
                {filtersActive && filtered.length > 0 && (
                  <button type="button" className="button plain" onClick={showAll}>
                    {everywhere ? "Clear Search" : "Show All"}
                  </button>
                )}
                <button
                  type="button"
                  className="button"
                  ref={selectButton}
                  disabled={!selecting && !filtered.length}
                  onClick={() => {
                    if (selecting) return stopSelecting();
                    setChanged(0);
                    setSelectedId("");
                    setSelecting(true);
                  }}
                >
                  {selecting ? "Done" : "Select"}
                </button>
                <label className="sr-only" htmlFor="explorer-category">
                  Category
                </label>
                <select
                  id="explorer-category"
                  className="field"
                  value={category}
                  onChange={(event) => setCategory(event.target.value)}
                >
                  <option value="">All categories</option>
                  {categories.map((item) => (
                    <option key={item} value={item}>
                      {item}
                    </option>
                  ))}
                </select>
              </PanelHeader>
              {everywhere && (
                <SearchLimits account={account} from={from} to={to} onChange={setLimit} />
              )}
              {filtersActive && filtered.length > 0 && <MatchingTotal entries={filtered} />}
              {changed > 0 && (
                <p className="matching-total" role="status">
                  {plural(changed, "record")} changed.
                </p>
              )}
              {selecting && (
                <div
                  className="review-action-row review-bulk entries-bulk"
                  role="group"
                  aria-label="Selected entries"
                >
                  <label>
                    <input
                      type="checkbox"
                      checked={shownIds.size > 0 && [...shownIds].every((id) => picked.has(id))}
                      disabled={!shownIds.size}
                      onChange={(event) => pick([...shownIds], event.target.checked)}
                    />
                    {drawn.length < filtered.length
                      ? `Select all ${filtered.length}`
                      : "Select all shown"}
                  </label>
                  <span className="live-hint" role="status">
                    {picked.size > CHANGE_LIMIT
                      ? `${picked.size} selected. Choose up to ${CHANGE_LIMIT}.`
                      : `${picked.size} selected${hidden ? ` · ${hidden} not shown` : ""}`}
                  </span>
                  <button
                    type="button"
                    className="button primary"
                    disabled={!picked.size || picked.size > CHANGE_LIMIT}
                    onClick={() => setChanging(true)}
                  >
                    Change…
                  </button>
                </div>
              )}
              {!nothingRecorded && (
                <EntryTableScroll setCursor={rows.setCursor}>
                  <table className="data-table entries-table" role="table">
                    <colgroup>
                      <col
                        className="col-date"
                        style={{ width: everywhere ? Math.max(108, widths.date) : widths.date }}
                      />
                      <col />
                      <col className="col-category" style={{ width: widths.category }} />
                      <col className="col-payment" style={{ width: widths.payment }} />
                      <col className="col-amount" style={{ width: widths.amount }} />
                    </colgroup>
                    <thead>
                      <tr>
                        {columns.map(({ key, label, numeric, className, width }) => (
                          <th
                            key={key}
                            className={`${numeric ? "th-num" : ""} ${className || ""}`}
                            aria-label={label}
                            aria-sort={
                              sortKey === key
                                ? sortDirection === "asc"
                                  ? "ascending"
                                  : "descending"
                                : "none"
                            }
                          >
                            <button
                              type="button"
                              className="sort-button"
                              title={`Sort by ${label.toLowerCase()}`}
                              onClick={() => sortBy(key)}
                            >
                              {label}
                              <span className="sort-indicator" aria-hidden="true">
                                {sortKey === key ? (sortDirection === "asc" ? "▲" : "▼") : ""}
                              </span>
                            </button>
                            {width
                              ? resizer(width, label)
                              : key === "description" && resizer("description", label, "category")}
                          </th>
                        ))}
                      </tr>
                    </thead>
                    <tbody onKeyDown={rows.onKeyDown}>
                      {drawn.map((item) => (
                        <ExplorerRow
                          key={item.id}
                          item={item}
                          showYear={everywhere}
                          selecting={selecting}
                          selected={
                            selecting ? picked.has(storeEntryId(item)) : item.id === selectedId
                          }
                          tabbable={item.id === rows.tabStop}
                          register={rows.register}
                          address={address}
                          actions={rowActions}
                        />
                      ))}
                    </tbody>
                  </table>
                  {filtered.length === 0 && (
                    <NothingFound
                      search={shown}
                      month={month}
                      category={category}
                      onEverywhere={searchEverywhere}
                      onRemoveLimits={removeLimits}
                      onShowAll={showAll}
                    />
                  )}
                </EntryTableScroll>
              )}
              {drawn.length < filtered.length && (
                <MoreResults left={filtered.length - drawn.length} onMore={drawMore} />
              )}
            </section>
            {!everywhere && !nothingRecorded && (
              <aside className="explorer-aside panel" aria-label="The month at a glance">
                <div className="explorer-day-filters">
                  {currents.map((item) => (
                    <ExplorerDayFilter
                      key={item.currency}
                      mixed={currents.length > 1}
                      month={month}
                      current={item}
                      day={day}
                      onDay={setDay}
                    />
                  ))}
                </div>
                <section className="aside-section">
                  <div className="aside-section-head">
                    <h3>Categories</h3>
                    <p>
                      <span className="key key-current" />
                      {monthName(month)}
                      {(previous || currents.some((item) => item.comparison)) && (
                        <>
                          {" "}
                          <span className="key key-previous" />
                          {monthName(currents.find((item) => item.comparison)!.comparison!.month)}
                        </>
                      )}{" "}
                      · {comparisonPeriod}
                      {currents.length > 1 &&
                        ` · ${currents.map((item) => item.currency).join(" and ")} shown separately.`}
                    </p>
                  </div>
                  {currents.length > 1 ? (
                    <MixedCategories currents={currents} />
                  ) : (
                    <CategoryComparison current={current} previous={previous} />
                  )}
                </section>
              </aside>
            )}
          </div>
        )}
        {!everywhere && !nothingRecorded && <SpendingTrend />}
      </section>
      {everywhere && <ResultsPlace search={place} count={reachedCount} />}
      <TransactionDetails
        transaction={selected}
        onClose={close}
        entries={filtered}
        onStep={(id) => setSelectedId(id, "replace")}
      />
      {menu.element}
    </div>
  );
});

const SpendingTrend = memo(function SpendingTrend() {
  const snapshot = useDashboard();
  // Only recorded months can end the range. Navigation also offers empty months.
  const { keys, currencies } = useMemo(() => {
    const trendKeys = trendMonths(
      snapshot.months.map((row) => row.month),
      snapshot.meta.today,
    );
    const keySet = new Set(trendKeys);
    const trendCurrencies = currencyOrder(
      snapshot.months
        .filter((row) => keySet.has(row.month) && row.count > 0)
        .map((row) => row.currency),
    );
    return { keys: trendKeys, currencies: trendCurrencies };
  }, [snapshot]);
  if (!currencies.length) return null;
  return (
    <section className="panel spending-trend">
      <PanelHeader
        title="Spending · twelve months"
        meta={`${monthLong(keys[0])} – ${monthLong(keys.at(-1)!)}`}
      />
      <div className="trend-charts">
        {currencies.map((currency) => (
          <TrendChart
            key={currency}
            currency={currency}
            keys={keys}
            mixed={currencies.length > 1}
          />
        ))}
      </div>
      <p className="panel-note">
        {currencies.length > 1
          ? "Each currency has its own total and chart. Amounts are never converted."
          : "Months without recorded spending have no point."}
      </p>
    </section>
  );
});

/** One currency's twelve months, drawn at the width it is shown so its text stays on the type scale. */
function TrendChart({
  currency,
  keys,
  mixed,
}: {
  currency: string;
  keys: string[];
  mixed: boolean;
}) {
  const [width, setWidth] = useState(560);
  const frame = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const element = frame.current;
    if (!element) return;
    const observer = new ResizeObserver(([entry]) =>
      setWidth(Math.max(240, Math.round(entry.contentRect.width))),
    );
    observer.observe(element);
    return () => observer.disconnect();
  }, []);
  const rows = keys.map((key) =>
    data.months.find((row) => row.month === key && row.currency === currency && row.count > 0),
  );
  const values = rows.map((row) => row?.total || 0);
  const { low, top, ticks } = niceScale(Math.min(...values), Math.max(...values), 4);
  const [H, left, right, topPad, bottom] = [180, 52, 12, 12, 28];
  const step = (width - left - right) / keys.length;
  const x = (index: number) => left + step * (index + 0.5);
  const y = (value: number) => topPad + ((top - value) / (top - low)) * (H - topPad - bottom);
  const segments: string[][] = [];
  let segment: string[] = [];
  rows.forEach((row, i) => {
    if (row) segment.push(`${x(i).toFixed(1)},${y(row.total).toFixed(1)}`);
    else if (segment.length) {
      segments.push(segment);
      segment = [];
    }
  });
  if (segment.length) segments.push(segment);
  // Every month is labelled when there is room; otherwise every other one, always keeping the last.
  const every = step < 34 ? 2 : 1;
  return (
    <figure className="trend-currency currency-series" data-currency={currency}>
      <figcaption>
        {mixed ? (
          <>
            <i className="currency-key" aria-hidden="true" />
            {currency} spending
          </>
        ) : (
          "Spending"
        )}
      </figcaption>
      <div className="trend-frame" ref={frame}>
        <svg
          width={width}
          height={H}
          viewBox={`0 0 ${width} ${H}`}
          role="img"
          aria-label={`Twelve-month spending in ${currency}, ${monthLong(keys[0])} to ${monthLong(keys.at(-1)!)}. Each currency has its own axis; missing months have no point.`}
        >
          {ticks.map((value) => (
            <g key={value}>
              <path className="trend-grid" d={`M${left} ${y(value)}H${width - right}`} />
              <text x={left - 8} y={y(value) + 4} textAnchor="end">
                {axisMoney(value, top, currency)}
              </text>
            </g>
          ))}
          {segments.map((points, i) => (
            <polyline key={i} className="trend-line" points={points.join(" ")} />
          ))}
          {rows.map(
            (row, i) =>
              row && (
                <circle key={row.month} className="trend-dot" cx={x(i)} cy={y(row.total)} r="3">
                  <title>{`${monthLong(row.month)}: ${money(row.total, currency)}`}</title>
                </circle>
              ),
          )}
          {keys.map(
            (key, i) =>
              i % every === (keys.length - 1) % every && (
                <text key={key} x={x(i)} y={H - 8} textAnchor="middle">
                  {monthName(key).slice(0, 3)}
                </text>
              ),
          )}
        </svg>
      </div>
      <details>
        <summary>Monthly amounts in {currency}</summary>
        <dl>
          {rows
            .filter((row): row is Month => !!row)
            .map((row) => (
              <div key={row.month}>
                <dt>{monthLong(row.month)}</dt>
                <dd>{money(row.total, currency)}</dd>
              </div>
            ))}
        </dl>
      </details>
    </figure>
  );
}

export const Atlas = memo(function Atlas(props: {
  month: string;
  setMonth: (month: string, mode?: "push" | "replace") => void;
}) {
  const snapshot = useDashboard();
  const months = spendingMonths(snapshot);
  const currencies = useMemo(() => currencyOrder(months.map((item) => item.currency)), [months]);
  if (!snapshot.months.some((row) => row.month === props.month && row.currency))
    return <EmptyMonth title="Atlas" {...props} />;
  const sections = currencies.map((currency) => {
    let currencyMonth = props.month;
    if (!months.some((item) => item.currency === currency && item.month === props.month)) {
      for (const item of months) if (item.currency === currency) currencyMonth = item.month;
    }
    return (
      <CurrencyAtlas
        mixed={currencies.length > 1}
        key={currency}
        {...props}
        month={currencyMonth}
        currency={currency}
      />
    );
  });
  // Two currencies share one page title; each has its own section heading and month window.
  return (
    <section className="page atlas">
      {currencies.length > 1 && <PageHeader title="Atlas" subtitle={ATLAS_SUBTITLE} />}
      {sections}
    </section>
  );
});
const ATLAS_SUBTITLE =
  "Daily spending across twelve months. Bars are scaled within each month. Choose a month to see its detail.";

const CurrencyAtlas = memo(function CurrencyAtlas({
  month,
  setMonth,
  currency,
  mixed,
}: {
  mixed: boolean;
  currency: string;
  month: string;
  setMonth: (month: string, mode?: "push" | "replace") => void;
}) {
  const snapshot = useDashboard();
  const money = (value: number) => amountMoney(value, currency);
  const { currencyMonths, keys } = useMemo(() => {
    const cm = spendingMonths(snapshot).filter((item) => item.currency === currency);
    return { currencyMonths: cm, keys: cm.map((item) => item.month) };
  }, [snapshot, currency]);
  const selectedIndex = keys.indexOf(month);
  const [windowEnd, setWindowEnd] = useState(() =>
    Math.max(Math.min(11, keys.length - 1), selectedIndex),
  );
  const windowStart = Math.max(0, windowEnd - 11);
  const months = useMemo(
    () => currencyMonths.slice(windowStart, windowEnd + 1),
    [currencyMonths, windowStart, windowEnd],
  );
  const current = currencyMonths[selectedIndex] || currencyMonths.at(-1)!;
  const days = daysInMonth(month);
  const barStyle = (amount: number, low: number, high: number, minimum: number) => ({
    height: `${amount ? Math.max(minimum, (Math.abs(amount) / (high - low)) * 100) : 0}%`,
    bottom: `${((Math.min(0, amount) - low) / (high - low)) * 100}%`,
  });
  const { daily, maxDay, minDay, averagePeriod, average, monthEntries, topDays, recent } =
    useMemo(() => {
      const dailyByDay = new Map(current.daily.map((item) => [item.day, item.amount]));
      const dailyList = Array.from({ length: days }, (_, index) => dailyByDay.get(index + 1) || 0);
      const maxD = Math.max(1, ...dailyList);
      const minD = Math.min(0, ...dailyList);
      const avgPeriod = calendarDayAverage(month, current.daily);
      const entriesForMonth = snapshot.transactions.filter(
        (item) => item.month === month && item.currency === currency,
      );
      const top = dailyList
        .map((amount, index) => ({ day: index + 1, amount }))
        .filter((item) => item.amount > 0)
        .sort((a, b) => b.amount - a.amount)
        .slice(0, 5)
        .map((item) => {
          const key = `${month}-${String(item.day).padStart(2, "0")}`;
          const entries = entriesForMonth
            .filter((entry) => entry.date === key && entry.kind === "Expense")
            .sort((a, b) => b.amount - a.amount);
          return { day: item.day, amount: item.amount, key, entries };
        });
      const rec = entriesForMonth
        .filter((item) => item.kind !== "Transfer")
        .sort((a, b) => (a.date === b.date ? b.sequence - a.sequence : b.date < a.date ? -1 : 1))
        .slice(0, 6);
      return {
        daily: dailyList,
        maxDay: maxD,
        minDay: minD,
        averagePeriod: avgPeriod,
        average: avgPeriod.average,
        monthEntries: entriesForMonth,
        topDays: top,
        recent: rec,
      };
    }, [snapshot, current, days, month, currency]);
  const monthId = useCallback((item: Month) => item.month, []);
  const pick = useCallback(
    (item: Month, mode: "push" | "replace" = "push") => setMonth(item.month, mode),
    [setMonth],
  );
  const cards = useRowNavigation(months, monthId, month, pick, "grid");
  const shift = (direction: -1 | 1) => {
    const end = Math.min(
      keys.length - 1,
      Math.max(Math.min(11, keys.length - 1), windowEnd + direction),
    );
    const start = Math.max(0, end - 11);
    setWindowEnd(end);
    if (selectedIndex < start) setMonth(keys[start]);
    if (selectedIndex > end) setMonth(keys[end]);
  };
  const windowControl = (
    <div
      className="segmented"
      role="group"
      aria-label={`Twelve-month window${mixed ? ` for ${currency}` : ""}`}
    >
      <button
        type="button"
        className="icon-button"
        aria-label="Earlier months"
        title="Earlier months"
        disabled={windowEnd <= Math.min(11, keys.length - 1)}
        onClick={() => shift(-1)}
      >
        <Icon name="chevron-left" />
      </button>
      <span className="segmented-label">
        {monthShort(months[0].month)} – {monthShort(months.at(-1)!.month)}
      </span>
      <button
        type="button"
        className="icon-button"
        aria-label="Later months"
        title="Later months"
        disabled={windowEnd >= keys.length - 1}
        onClick={() => shift(1)}
      >
        <Icon name="chevron-right" />
      </button>
    </div>
  );
  const Section = mixed ? "section" : Fragment;
  return (
    <Section
      {...(mixed
        ? {
            className: "atlas-currency currency-series",
            "data-currency": currency,
            "aria-labelledby": `atlas-${currency}`,
          }
        : {})}
    >
      {mixed ? (
        <header className="atlas-currency-header">
          <h2 id={`atlas-${currency}`}>
            <i className="currency-key" aria-hidden="true" />
            {currency} spending
          </h2>
          {windowControl}
        </header>
      ) : (
        <PageHeader title="Atlas" subtitle={ATLAS_SUBTITLE}>
          {windowControl}
        </PageHeader>
      )}
      <div
        className="atlas-grid"
        role="group"
        aria-label="Months. Use the arrow keys to move between months."
        onKeyDown={cards.onKeyDown}
      >
        {months.map((item) => {
          const itemDaily = new Map(item.daily.map((entry) => [entry.day, entry.amount]));
          const localMax = Math.max(1, ...item.daily.map((entry) => entry.amount));
          const localMin = Math.min(0, ...item.daily.map((entry) => entry.amount));
          return (
            <button
              key={item.month}
              type="button"
              className="atlas-card"
              aria-label={`${monthLong(item.month)} · ${money(item.total)} · ${plural(item.count, "expense")}`}
              title={`${monthLong(item.month)} · ${money(item.total)}`}
              aria-pressed={item.month === month}
              {...cards.rowProps(item)}
              onClick={() => setMonth(item.month)}
            >
              <span className="atlas-card-head">
                <span>{monthLong(item.month)}</span>
                <span>{compactMoney(item.total, currency)}</span>
              </span>
              <span className="mini-bars" aria-hidden="true">
                {Array.from({ length: daysInMonth(item.month) }, (_, index) => {
                  const amount = itemDaily.get(index + 1) || 0;
                  return (
                    <i
                      key={index}
                      className={amount < 0 ? "net-refund" : undefined}
                      style={barStyle(amount, localMin, localMax, 4)}
                    />
                  );
                })}
                {localMin < 0 && (
                  <b
                    className="net-zero"
                    style={{ bottom: `${(-localMin / (localMax - localMin)) * 100}%` }}
                  />
                )}
              </span>
              <span className="atlas-card-foot">{plural(item.count, "expense")}</span>
            </button>
          );
        })}
      </div>
      <section className="panel atlas-detail">
        <PanelHeader
          title={monthLong(month)}
          meta={`${plural(current.count, "expense")} · ${plural(days, "day")} · ${average === null ? "No average for a future month" : `${money(average)} per calendar day (${averagePeriod.toDate ? "total to date" : "total"} ÷ ${averagePeriod.days})`}`}
        >
          <span className="atlas-total">{money(current.total)}</span>
        </PanelHeader>
        <div className="atlas-detail-grid">
          <section>
            <h3>Daily spending</h3>
            <div
              className="day-chart"
              role="img"
              aria-label={`Daily spending in ${monthLong(month)}; highest ${money(maxDay)}${average === null ? "" : `, average ${money(average)}`}${minDay < 0 ? `; net refunds below zero, lowest ${money(minDay)}` : ""}`}
            >
              <span className="day-chart-max">{compactMoney(maxDay, currency)}</span>
              <div className="day-chart-bars">
                {daily.map((amount, index) => (
                  <i
                    key={index}
                    className={amount < 0 ? "net-refund" : undefined}
                    title={`${index + 1} ${monthName(month)}: ${money(amount)}${amount < 0 ? " net refund" : ""}`}
                    style={barStyle(amount, minDay, maxDay, 2)}
                  />
                ))}
                {minDay < 0 && (
                  <b
                    className="net-zero"
                    style={{ bottom: `${(-minDay / (maxDay - minDay)) * 100}%` }}
                  >
                    <span>0</span>
                  </b>
                )}
                {average !== null && (
                  <b
                    className="day-chart-average"
                    style={{ bottom: `${((average - minDay) / (maxDay - minDay)) * 100}%` }}
                  >
                    <span>Average</span>
                  </b>
                )}
              </div>
              <div className="day-chart-axis">
                <span>1</span>
                <span>8</span>
                <span>15</span>
                <span>22</span>
                <span>{days}</span>
              </div>
            </div>
          </section>
          <section>
            <h3>Highest-spending days</h3>
            <ol className="ranked-list">
              {topDays.map((item) => (
                <li key={item.day}>
                  <a
                    className="ranked-link"
                    href={`${import.meta.env.BASE_URL}explorer/?month=${month}&day=${item.day}`}
                    title={`List ${dayShort(item.key)} in Explorer`}
                  >
                    <span className="date">{dayShort(item.key)}</span>
                    <span>
                      <span className="row-title">{plural(item.entries.length, "expense")}</span>
                      <span className="row-sub" title={item.entries[0]?.description}>
                        {item.entries.length > 1 ? "Largest: " : ""}
                        {item.entries[0]?.description}
                      </span>
                    </span>
                    <span className="num">{money(item.amount)}</span>
                  </a>
                </li>
              ))}
            </ol>
          </section>
          <section>
            <h3>Latest entries</h3>
            <ol className="ranked-list">
              {recent.map((item) => (
                <li key={item.id}>
                  <a
                    className="ranked-link"
                    href={`${import.meta.env.BASE_URL}explorer/?month=${month}&entry=${item.id}`}
                    title="Show in Explorer"
                  >
                    <span className="date">{dayShort(item.date)}</span>
                    <span>
                      <span className="row-title" title={item.description}>
                        {item.description}
                      </span>
                      <span className="row-sub">{item.category}</span>
                    </span>
                    <span className={`num ${amountClass(item)}`}>{signedAmount(item)}</span>
                  </a>
                </li>
              ))}
            </ol>
            <a
              className="more-link"
              href={`${import.meta.env.BASE_URL}explorer/${month !== defaultMonth() ? `?month=${month}` : ""}`}
            >
              All {plural(monthEntries.length, "entry", "entries")} in Explorer
            </a>
          </section>
        </div>
      </section>
    </Section>
  );
});

const CurrencyJournalSummary = memo(function CurrencyJournalSummary({
  month,
  rows,
  current,
  mixed,
}: {
  mixed: boolean;
  month: string;
  rows: Transaction[];
  current: Month;
}) {
  const snapshot = useDashboard();
  const money = (value: number) => amountMoney(value, current.currency);
  const { days, cumulative, recordedDays, points, maxCategory, allLength, withSource } =
    useMemo(() => {
      const monthDays = daysInMonth(month);
      const dailyMap = new Map(current.daily.map((item) => [item.day, item.amount]));
      const cum: number[] = [];
      for (let day = 1; day <= monthDays; day += 1)
        cum.push((cum.at(-1) || 0) + (dailyMap.get(day) || 0));
      const lineMax = Math.max(1, ...cum);
      const lineMin = Math.min(0, ...cum);
      const recDays = snapshot.meta.today.startsWith(month)
        ? Number(snapshot.meta.today.slice(8, 10))
        : monthDays;
      const pts = cum
        .slice(0, recDays)
        .map(
          (value, index) =>
            `${(index / (monthDays - 1)) * 300},${96 - ((value - lineMin) / (lineMax - lineMin)) * 88}`,
        )
        .join(" ");
      const maxCat = Math.max(1, ...current.categories.map((item) => Math.abs(item.amount)));
      let countAll = 0;
      let countWithSource = 0;
      for (const item of snapshot.transactions) {
        if (item.month === month && item.currency === current.currency) {
          countAll++;
          if (item.sources.length > 0) countWithSource++;
        }
      }
      return {
        days: monthDays,
        cumulative: cum,
        recordedDays: recDays,
        points: pts,
        maxCategory: maxCat,
        allLength: countAll,
        withSource: countWithSource,
      };
    }, [snapshot, month, current]);
  return (
    <aside className="journal-summary panel" aria-label="Month summary">
      <section>
        <PanelHeader
          title={`${monthLong(month)}${mixed ? ` · ${current.currency}` : ""}`}
          meta="Spent this month"
        >
          <span className="summary-total">{money(current.total)}</span>
        </PanelHeader>
        <div className="panel-body">
          <svg
            className="sparkline"
            viewBox="0 0 300 100"
            preserveAspectRatio="none"
            role="img"
            aria-label={`Cumulative spending reached ${money(cumulative[recordedDays - 1] || 0)} by day ${recordedDays}`}
          >
            <polyline points={points} fill="none" vectorEffect="non-scaling-stroke" />
          </svg>
          <div className="sparkline-axis">
            <span>1 {monthName(month).slice(0, 3)}</span>
            <span>Cumulative</span>
            <span>
              {days} {monthName(month).slice(0, 3)}
            </span>
          </div>
        </div>
      </section>
      <section className="summary-section">
        <h3>
          {current.categories.length > 8
            ? `Top 8 of ${current.categories.length} categories`
            : "By category"}
        </h3>
        <div className="summary-categories">
          {current.categories.slice(0, 8).map((item) => (
            <div key={item.category}>
              <span>{item.category}</span>
              <span className={`num${item.amount < 0 ? " credit" : ""}`}>{money(item.amount)}</span>
              <i
                className={item.amount < 0 ? "net-refund" : undefined}
                style={{ width: `${(Math.abs(item.amount) / maxCategory) * 100}%` }}
              />
            </div>
          ))}
        </div>
      </section>
      <section className="summary-section">
        <h3>Ledger integrity</h3>
        <p>Every entry keeps its postings and its source.</p>
        <dl className="facts">
          <dt>Entries</dt>
          <dd className="num">{allLength}</dd>
          <dt>Unclassified</dt>
          <dd className="num">{current.pending}</dd>
          <dt>With source evidence</dt>
          <dd className="num">
            {withSource} of {allLength}
          </dd>
          {rows.length !== allLength && (
            <>
              <dt>Shown by search</dt>
              <dd className="num">{rows.length}</dd>
            </>
          )}
        </dl>
      </section>
    </aside>
  );
});

const JournalSummary = memo(function JournalSummary({
  month,
  rows,
}: {
  month: string;
  rows: Transaction[];
}) {
  const snapshot = useDashboard();
  const currents = useMemo(
    () => spendingMonths(snapshot).filter((item) => item.month === month),
    [snapshot, month],
  );
  return (
    <div>
      {currents.map((current) => (
        <CurrencyJournalSummary
          mixed={currents.length > 1}
          key={current.currency}
          month={month}
          rows={rows.filter((item) => item.currency === current.currency)}
          current={current}
        />
      ))}
    </div>
  );
});

/** One side of an entry's movement: its accounts, summarized when an order has many item postings. */
function routeSide(item: Transaction, sign: 1 | -1) {
  return summarizeAccounts(
    item.postings.filter((posting) => (sign > 0 ? posting.amount > 0 : posting.amount < 0)),
  );
}

type JournalKey = "description" | "type" | "amount";
export const Journal = memo(function Journal({
  month,
  setMonth,
}: {
  month: string;
  setMonth: (month: string, mode?: "push" | "replace") => void;
}) {
  const snapshot = useDashboard();
  const [query, setQuery] = useQueryState("q", "");
  const [order, setOrder] = useQueryState("order", "newest", isValidJournalOrder);
  const [sort, setSort] = useQueryState("sort", "ledger", isValidJournalSort);
  const [sortKey, sortDirection] = (sort === "ledger" ? [null, "asc"] : sort.split("-")) as [
    JournalKey | null,
    "asc" | "desc",
  ];
  const [selectedId, setSelectedId] = useQueryState("entry", "");
  const { widths, resizer } = useColumnWidths("ledger-journal-columns", {
    type: 120,
    route: 260,
    amount: 128,
  });
  const allJournalMonthKeys = useMemo(() => journalMonthKeys(snapshot), [snapshot]);
  const changeJournalMonth = useCallback(
    (value: string) => {
      setMonth(value);
      setSelectedId("");
    },
    [setMonth, setSelectedId],
  );
  const needle = query.trim().toLowerCase();
  // Days follow the chosen order; within a day, entries keep the ledger's sequence unless a column is sorted.
  const grouped = useMemo(() => {
    const byDate = new Map<string, Transaction[]>();
    for (const item of snapshot.transactions) {
      if (item.month !== month) continue;
      if (
        needle &&
        !`${searchText(item)} ${item.source} ${item.sources.join(" ")}`
          .toLowerCase()
          .includes(needle)
      )
        continue;
      let list = byDate.get(item.date);
      if (!list) {
        list = [];
        byDate.set(item.date, list);
      }
      list.push(item);
    }
    const days = [...byDate.keys()].sort();
    if (order === "newest") days.reverse();
    const factor = sortDirection === "asc" ? 1 : -1;
    return days.map((date) => {
      const entries = byDate
        .get(date)!
        .sort((a, b) =>
          !sortKey
            ? order === "newest"
              ? b.sequence - a.sequence
              : a.sequence - b.sequence
            : factor *
              (sortKey === "amount"
                ? (a.currency === b.currency ? 0 : a.currency < b.currency ? -1 : 1) ||
                  a.amount - b.amount
                : journalCollator.compare(
                    String(sortKey === "type" ? a.displayType : a.description),
                    String(sortKey === "type" ? b.displayType : b.description),
                  )),
        );
      const net = sumCurrencies(
        entries.filter((item) => item.kind === "Expense" || item.kind === "Refund"),
        (item: Transaction) => item.signedExpense,
      );
      return [date, entries, net] as [string, Transaction[], Record<string, number>];
    });
  }, [snapshot, month, needle, order, sortKey, sortDirection]);
  const rows = useMemo(() => grouped.flatMap(([, entries]) => entries), [grouped]);
  const selected = useMemo(
    () => (selectedId ? rows.find((item) => item.id === selectedId) || null : null),
    [rows, selectedId],
  );
  const idOf = useCallback((item: Transaction) => item.id, []);
  const follow = useCallback(
    (item: Transaction) => {
      if (selectedId) setSelectedId(item.id, "replace");
    },
    [selectedId, setSelectedId],
  );
  const nav = useRowNavigation(rows, idOf, selectedId || null, follow, 0, describe);
  const close = useCallback(() => {
    const id = selectedId;
    setSelectedId("");
    if (id) requestAnimationFrame(() => nav.focusRow(id, true));
  }, [selectedId, setSelectedId, nav]);
  useEscape(!!selected, close);
  const menu = useContextMenu();
  useScrollMemory(`journal:${month}`, '.journal-table tbody tr[data-selected="true"]');
  const openMenu = (
    event: Parameters<typeof menu.open>[0],
    item: Transaction,
    row: HTMLElement | null,
  ) =>
    menu.open(
      event,
      entryMenu(
        item,
        () => {
          setSelectedId(item.id);
          nav.setCursor(item.id);
        },
        "explorer",
        month,
      ),
      row,
    );
  const choose = (item: Transaction) => {
    setSelectedId(item.id);
    nav.setCursor(item.id);
    nav.focusRow(item.id);
  };
  const heading = (key: JournalKey, label: string, width?: string, numeric = false) => (
    <th
      className={numeric ? "th-num" : ""}
      aria-label={label}
      aria-sort={sortKey === key ? (sortDirection === "asc" ? "ascending" : "descending") : "none"}
    >
      <button
        type="button"
        className="sort-button"
        title={`Sort each day by ${label.toLowerCase()}`}
        onClick={() =>
          setSort(
            sortKey === key
              ? sortDirection === (key === "amount" ? "desc" : "asc")
                ? `${key}-${key === "amount" ? "asc" : "desc"}`
                : "ledger"
              : `${key}-${key === "amount" ? "desc" : "asc"}`,
          )
        }
      >
        {label}
        <span className="sort-indicator" aria-hidden="true">
          {sortKey === key ? (sortDirection === "asc" ? "▲" : "▼") : ""}
        </span>
      </button>
      {width && resizer(width, label)}
    </th>
  );
  return (
    <div className="split">
      {menu.element}
      <section className="page journal">
        <PageHeader title="Journal" subtitle={`Every ledger entry in ${monthLong(month)}, by day`}>
          <MemoMonthStepper
            months={allJournalMonthKeys}
            value={month}
            onChange={changeJournalMonth}
          />
          <label className="compact-field">
            <span className="sr-only">Day order</span>
            <select
              className="field"
              value={order}
              onChange={(event) => setOrder(event.target.value)}
            >
              <option value="newest">Newest day first</option>
              <option value="oldest">Oldest day first</option>
            </select>
          </label>
          <SearchField
            id="journal-search"
            value={query}
            onChange={setQuery}
            label="Search this month's entries and evidence"
            placeholder="Search entries"
            scope={monthShort(month)}
          />
        </PageHeader>
        <div className="journal-layout">
          <section className="panel journal-book" aria-label={`Journal for ${monthLong(month)}`}>
            <EntryTableScroll setCursor={nav.setCursor}>
              <table className="data-table journal-table" role="table">
                <colgroup>
                  <col />
                  <col style={{ width: widths.type }} />
                  <col style={{ width: widths.route }} />
                  <col style={{ width: widths.amount }} />
                </colgroup>
                <thead>
                  <tr>
                    {heading("description", "Description")}
                    {heading("type", "Type", "type")}
                    <th aria-label="From → To">From → To{resizer("route", "From → To")}</th>
                    {heading("amount", "Amount", "amount", true)}
                  </tr>
                </thead>
                {grouped.map(([date, entries, net]) => (
                  <tbody key={date} onKeyDown={nav.onKeyDown}>
                    <tr className="journal-day-row">
                      <th colSpan={4} scope="rowgroup">
                        <span className="journal-day-name">{dayLabel(date)}</span>
                        <span className="journal-day-total">
                          {plural(entries.length, "entry", "entries")} · Net expenses for the day{" "}
                          <strong>{moneyTotal(net)}</strong>
                        </span>
                      </th>
                    </tr>
                    {entries.map((item) => {
                      const from = routeSide(item, -1);
                      const to = routeSide(item, 1);
                      const payment = paymentSide(item);
                      const amount = signedAmount(item);
                      const entryText = formatEntryText(item, amount, payment.full);
                      return (
                        <tr
                          key={item.id}
                          className="interactive"
                          data-selected={item.id === selectedId}
                          onClick={(event) => {
                            if (!hasSelectedText(event)) choose(item);
                          }}
                          onContextMenu={(event) => openMenu(event, item, event.currentTarget)}
                        >
                          <td>
                            <EntryLink
                              entryId={item.id}
                              className="row-open"
                              {...nav.rowProps(item)}
                              aria-label={entryText}
                              title={item.description}
                              aria-current={item.id === selectedId ? "true" : undefined}
                              aria-controls="transaction-inspector"
                              data-copy={formatCopyLine(item, amount)}
                              onOpen={() => choose(item)}
                              onKeyDown={(event) => {
                                if (menu.keyOpens(event))
                                  openMenu(event, item, event.currentTarget.closest("tr"));
                              }}
                            >
                              <span className="row-title" title={item.description}>
                                {rowTitle(item.description)}
                              </span>
                              <span className="row-sub" title={item.category}>
                                {item.category}
                                {item.status === "Pending" && (
                                  <>
                                    {" · "}
                                    <span className="status pending">
                                      <Icon name="pending" />
                                      Unclassified
                                    </span>
                                  </>
                                )}
                              </span>
                            </EntryLink>
                          </td>
                          <td className="journal-type" title={item.displayType}>
                            {item.displayType}
                          </td>
                          <td className="journal-route" title={`${from.full} → ${to.full}`}>
                            <span className="route-line">{from.short}</span>
                            <span className="route-line">
                              <span className="journal-arrow" aria-hidden="true">
                                →{" "}
                              </span>
                              <span className="sr-only">to </span>
                              {to.short}
                            </span>
                          </td>
                          <td className={`num ${amountClass(item)}`}>{amount}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                ))}
              </table>
              {rows.length === 0 && (
                <div className="empty">
                  <strong>No matching entries</strong>
                  <span>Try another search, or clear it to see the whole month.</span>
                  <button
                    type="button"
                    className="button"
                    onClick={() => {
                      setQuery("");
                      requestAnimationFrame(() =>
                        document.getElementById("journal-search")?.focus({ preventScroll: true }),
                      );
                    }}
                  >
                    Clear Search
                  </button>
                </div>
              )}
            </EntryTableScroll>
          </section>
          <JournalSummary month={month} rows={rows} />
        </div>
      </section>
      <TransactionDetails
        transaction={selected}
        onClose={close}
        entries={rows}
        onStep={(id) => setSelectedId(id, "replace")}
      />
    </div>
  );
});

/** The view an Edit entry page was opened from, from its back address; Queue otherwise. */
export function editOrigin(
  view: View,
  search = typeof location === "undefined" ? "" : location.search,
): View {
  const params = new URLSearchParams(search);
  if (view !== "queue" || !params.get("correct")) return view;
  const back = params.get("back") || "";
  const path = back.startsWith(import.meta.env.BASE_URL)
    ? back.slice(import.meta.env.BASE_URL.length)
    : "";
  return VIEWS.find((item) => path.split(/[/?]/)[0] === item.href.replace(/\/$/, ""))?.id ?? view;
}

const TITLES: Record<View, string> = {
  explorer: "Explorer",
  atlas: "Atlas",
  journal: "Journal",
  forecast: "Forecast",
  accounts: "Accounts",
  review: "Review",
  add: "Add",
  queue: "Queue",
  trash: "Trash",
};

function loadingPage(view: View, message: string, title = TITLES[view]) {
  const classes =
    view === "add" ? "live-page add-page" : view === "queue" ? "live-page drafts-page" : view;
  if (view === "queue" && isCorrectionId(new URLSearchParams(location.search).get("correct") || ""))
    title = "Edit entry";
  const subtitles: Partial<Record<string, string>> = {
    Add: "Expenses, receipts and statements. Start with what you have.",
    Queue: "Expenses and statements the agent is helping with.",
    Atlas: ATLAS_SUBTITLE,
  };
  const subtitle =
    subtitles[title] ??
    (["Review", "Edit entry", "Accounts"].includes(title) ? undefined : "\u00a0");
  return (
    <section className={`page loading-state ${classes}`}>
      <PageHeader title={title} subtitle={subtitle} />
      <div className="panel panel-body load-skeleton">
        <p role="status">{message}</p>
      </div>
    </section>
  );
}

function LazyViewFallback({ view, message = "Loading view…" }: { view: View; message?: string }) {
  useEffect(() => {
    return () => {
      requestAnimationFrame(() => {
        if (
          document.activeElement === document.body &&
          !document.querySelector('[aria-modal="true"], [data-navigation-focus]')
        )
          document.querySelector<HTMLElement>(".content h1")?.focus({ preventScroll: true });
      });
    };
  }, []);
  return loadingPage(view, message);
}

export default function Dashboard({ view, loading }: { view: View; loading?: string }) {
  const ready = !loading;
  const [addMounted, setAddMounted] = useState(view === "add");
  if (view === "add" && !addMounted) setAddMounted(true);
  const [month, setMonth] = useQueryState(
    "month",
    defaultMonth(),
    !ready ? isMonthShape : view === "journal" ? isJournalMonth : isMonth,
  );
  // A data reload re-renders the open view in place; remounting it would drop focus, open dialogs and typing.
  useDataVersion(ready);
  const live = useDrafts(ready);
  // Settings shows the update notice, when the server turns it on, from this earlier read.
  useEffect(() => {
    if (live.online) void refreshUpdateStatus();
  }, [live.online]);
  useAnswerGuard();
  useLiveFocus(view);
  const [shortcutsOpen, setShortcutsOpen] = useState(false);
  const [settingsQuery, setSettingsQuery] = useQueryState("settings", "");
  const [settingsOpen, setSettingsOpen] = useState(!!settingsQuery);
  useEffect(() => {
    if (settingsQuery) setSettingsOpen(true);
  }, [settingsQuery]);
  const [status, setStatus] = useState("");
  const [reviewSection, setReviewSection] = useQueryState("section", "entries");
  const reviewLive = useReview(view === "review" && reviewSection !== "weekly", ready);
  const unreviewed = reviewLive.counts.count;
  const important = !!reviewLive.counts.important;
  useEffect(() => {
    const listener = (event: Event) => setStatus((event as CustomEvent<string>).detail);
    window.addEventListener("ledger-status", listener);
    return () => window.removeEventListener("ledger-status", listener);
  }, []);
  // Edit entry lives at queue/?correct=…&back=<origin>; the navigation keeps that origin selected.
  const navView = editOrigin(view);
  const [more, setMore] = useState(false);
  const viewsButton = useRef<HTMLButtonElement>(null);
  const closeViews = () => {
    setMore(false);
    viewsButton.current?.focus();
  };
  useEffect(() => {
    if (!more) return;
    const key = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        closeViews();
      }
    };
    const outside = (e: PointerEvent) => {
      if (!(e.target as Element).closest("#phone-more-views,.phone-live-nav button")) {
        e.preventDefault();
        closeViews();
      }
    };
    document.addEventListener("keydown", key);
    document.addEventListener("pointerdown", outside);
    return () => {
      document.removeEventListener("keydown", key);
      document.removeEventListener("pointerdown", outside);
    };
  }, [more]);
  useEffect(() => setMore(false), [view]);
  // The first-run confirmation belongs to the first visit to Add only.
  useEffect(() => {
    if (view !== "add") setFirstRunDone(null);
  }, [view]);
  useWindowActivity();
  useEffect(() => {
    if (!ready || view !== "accounts") document.title = `${TITLES[view]} — Ledger`;
  }, [ready, view]);
  useEffect(() => {
    // ⌥⌘F is the Mac shortcut for focusing a window's search field; ⌘F stays the browser's Find.
    const onKey = (event: KeyboardEvent) => {
      const findKey = event.code === "KeyF" || event.key.toLowerCase() === "f" || event.key === "ƒ";
      if (
        !(event.metaKey && event.altKey && findKey) ||
        modalOpen() ||
        (isTyping(event.target) && (event.target as HTMLElement).closest(".search-field"))
      )
        return;
      const field = document.querySelector<HTMLInputElement>(".page .search-field input");
      if (field) {
        event.preventDefault();
        field.focus();
        field.select();
      }
    };
    // [ and ] step the month in views that have a month, unless a text field has focus.
    const onStep = (event: KeyboardEvent) => {
      if (
        (event.key !== "[" && event.key !== "]") ||
        !monthKeysOn() ||
        event.metaKey ||
        event.ctrlKey ||
        isTyping(event.target) ||
        modalOpen() ||
        document.querySelector('[role="menu"]')
      )
        return;
      const button = document.querySelector<HTMLButtonElement>(
        `.page .month-stepper .icon-button[aria-label="${event.key === "[" ? "Previous" : "Next"} month"]`,
      );
      if (button && !button.disabled) {
        event.preventDefault();
        button.click();
      }
    };
    const onCopy = (event: ClipboardEvent) => {
      const row = (document.activeElement as HTMLElement | null)?.closest<HTMLElement>(
        "[data-copy]",
      );
      const selection = window.getSelection();
      if (
        !row ||
        (selection && !selection.isCollapsed && selection.toString().trim()) ||
        !event.clipboardData
      )
        return;
      event.clipboardData.setData("text/plain", row.dataset.copy || "");
      event.preventDefault();
      announce("Copied the selected entry");
    };
    window.addEventListener("keydown", onKey);
    window.addEventListener("keydown", onStep);
    document.addEventListener("copy", onCopy);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("keydown", onStep);
      document.removeEventListener("copy", onCopy);
    };
  }, []);
  const openHelp = useCallback(() => setShortcutsOpen(true), []);
  const openSettings = useCallback(() => setSettingsOpen(true), []);
  const placeholder = useMemo(
    () => (loading ? (title?: string) => loadingPage(view, loading, title) : undefined),
    [view, loading],
  );
  return (
    <LiveDraftsContext.Provider value={live}>
      <main className={`app ${view === "add" || view === "queue" ? "live-view" : ""}`}>
        <a
          className="skip-link"
          href="#main-content"
          onClick={(event) => {
            event.preventDefault();
            document
              .querySelector<HTMLElement>(ready ? ".content h1" : ".content")
              ?.focus({ preventScroll: true });
          }}
        >
          Skip to content
        </a>
        <Sidebar
          active={navView}
          ready={ready}
          month={month}
          attention={live.attention}
          unreviewed={unreviewed}
          important={important}
          onHelp={openHelp}
          onSettings={openSettings}
          trashCount={live.trashCount}
          ledgerCheck={live.ledgerCheck}
        />
        <p
          className="sr-only navigation-status"
          role="status"
          aria-live="polite"
          aria-atomic="true"
        >
          {status}
        </p>
        <div className="content" id="main-content" tabIndex={-1}>
          <header className="phone-top">
            <span className="wordmark">
              <span className="wordmark-badge" aria-hidden="true">
                A
              </span>
              AgentExpense
            </span>
            <LedgerCheckBanner status={live.ledgerCheck} />
            <Identity ready={ready} />
            <SettingsButton ready={ready} onSettings={openSettings} />
          </header>
          {ready && addMounted && (
            <Suspense fallback={view === "add" ? <LazyViewFallback view="add" /> : null}>
              <Add live={live} active={view === "add"} />
            </Suspense>
          )}
          {view === "forecast" ? (
            <Suspense
              fallback={
                placeholder ? (
                  placeholder(
                    new URLSearchParams(location.search).get("section") === "rules"
                      ? "Rules"
                      : "Forecast",
                  )
                ) : (
                  <LazyViewFallback view="forecast" />
                )
              }
            >
              <Forecast online={live.online} loading={placeholder} />
            </Suspense>
          ) : placeholder ? (
            placeholder()
          ) : view === "add" ? null : view === "queue" ? (
            <Suspense fallback={<LazyViewFallback view="queue" />}>
              <Drafts live={live} />
            </Suspense>
          ) : view === "trash" ? (
            <Suspense fallback={<LazyViewFallback view="trash" />}>
              <Trash />
            </Suspense>
          ) : (
            <div key={view}>
              {view === "explorer" ? (
                <Explorer month={month} setMonth={setMonth} />
              ) : view === "atlas" ? (
                <Atlas month={month} setMonth={setMonth} />
              ) : view === "journal" ? (
                data.transactions.some((row) => row.month === month) ? (
                  <Journal month={month} setMonth={setMonth} />
                ) : (
                  <EmptyMonth title="Journal" month={month} setMonth={setMonth} />
                )
              ) : view === "accounts" ? (
                <Suspense fallback={<LazyViewFallback view="accounts" />}>
                  <AccountSummary />
                </Suspense>
              ) : (
                <Suspense fallback={<LazyViewFallback view="review" />}>
                  <Review
                    live={reviewLive}
                    section={reviewSection}
                    setSection={setReviewSection}
                    agent={live.agent}
                    foreground={live.drafts.some((d) => d.state === "queued")}
                  />
                </Suspense>
              )}
            </div>
          )}
        </div>
        {ready && dataStatus?.data_stale && (
          <aside className="data-refresh-notice" role="status" aria-label="Dashboard data status">
            {savedViewsNote && `${savedViewsNote} `}
            {dataStatus.refresh_error ? (
              <>
                Views could not refresh.{" "}
                <button className="text-button" onClick={() => void retryData()}>
                  Retry refresh
                </button>
              </>
            ) : (
              <>Updating views… Totals show the previous saved version.</>
            )}
          </aside>
        )}
        <nav className="phone-live-nav" aria-label="Quick navigation">
          {VIEWS.slice(0, 3).map((v) => (
            <a
              key={v.id}
              href={`${import.meta.env.BASE_URL}${v.href}`}
              aria-current={navView === v.id ? "page" : undefined}
            >
              <Icon name={v.icon} />
              {v.label}
              {(v.id === "queue" ? live.attention : v.id === "review" ? unreviewed : 0) > 0 && (
                <span
                  className={`nav-count ${v.id === "review" && important ? "important" : ""}`}
                  aria-label={
                    v.id === "queue"
                      ? `${live.attention} ${live.attention === 1 ? "needs" : "need"} attention`
                      : `${unreviewed} to review`
                  }
                >
                  {v.id === "queue" ? live.attention : unreviewed}
                </span>
              )}
            </a>
          ))}
          <button
            ref={viewsButton}
            type="button"
            aria-current={
              navView === "trash" || VIEWS.slice(3).some((v) => v.id === navView)
                ? "page"
                : undefined
            }
            aria-expanded={more}
            aria-controls="phone-more-views"
            onClick={() => {
              setMore(!more);
              if (more) return;
              const focused = document.activeElement;
              requestAnimationFrame(() => {
                if (document.activeElement === focused)
                  document.querySelector<HTMLElement>("#phone-more-views a")?.focus();
              });
            }}
          >
            <Icon name="explorer" />
            Views
          </button>
        </nav>
        {more && (
          <div className="phone-more-views panel" id="phone-more-views">
            <nav aria-label="Other views">
              {VIEWS.slice(3).map((v) => (
                <a
                  key={v.id}
                  href={`${import.meta.env.BASE_URL}${v.href}`}
                  aria-current={v.id === navView ? "page" : undefined}
                >
                  <Icon name={v.icon} />
                  {v.label}
                </a>
              ))}
            </nav>
            {/* Quiet rows in the links' style; Settings and Close views stay the sheet's two buttons. */}
            <div className="phone-more-rows">
              <AppearanceButton className="appearance" type="button" />
              <a
                className="sheet-row"
                aria-current={view === "trash" ? "page" : undefined}
                href={`${import.meta.env.BASE_URL}trash/`}
              >
                <Icon name="trash" />
                Trash
                {live.trashCount > 0 && (
                  <span className="sheet-count">
                    <span className="sr-only">, </span>
                    {live.trashCount}
                    <span className="sr-only"> {live.trashCount === 1 ? "item" : "items"}</span>
                  </span>
                )}
              </a>
              <button
                type="button"
                className="sheet-row"
                disabled={!ready}
                onClick={() => {
                  closeViews();
                  setShortcutsOpen(true);
                }}
              >
                <Icon name="help" />
                Help &amp; Shortcuts
              </button>
            </div>
            <button
              className="button"
              disabled={!ready}
              onClick={() => {
                closeViews();
                setSettingsOpen(true);
              }}
            >
              Settings
            </button>
            <button className="button" onClick={closeViews}>
              Close views
            </button>
          </div>
        )}
        {ready && settingsOpen && (
          <Suspense fallback={null}>
            <SettingsPage
              origin={TITLES[view]}
              initial={settingsQuery}
              agent={live.agent}
              onClose={() => {
                setSettingsOpen(false);
                setSettingsQuery("", "replace");
              }}
            />
          </Suspense>
        )}
        {shortcutsOpen && <HelpDialog onClose={() => setShortcutsOpen(false)} />}
      </main>
    </LiveDraftsContext.Provider>
  );
}
