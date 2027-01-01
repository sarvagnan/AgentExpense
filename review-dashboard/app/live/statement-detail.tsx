import { AgentProgress } from "./agent-progress";
import { useCommittedError } from "./write-completion";
import { retryWrite, writeSnapshot } from "./direct-writes";
import { ActionFeedback } from "./pending-actions";
import { formatCalendarDate as when, formatTimestamp as time } from "../date-time";
import {
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { LiveDraftsContext } from "./context";
import { entryHref } from "../entry-links";
import { LEDGER_CHECK_HREF, ledgerCheckBlock } from "./ledger-check";
import {
  Dialog,
  Icon,
  PanelHeader,
  announce,
  evidenceHref,
  money,
  plural,
  useQueryState,
} from "../ui";
import { dashboard, reloadData } from "../data";
import { api, ApiError, isRemoved } from "./api";
import { StopAgent } from "./stop-agent";
import { StatementAccount } from "./statement-account";
import {
  isStoppedReading,
  statementsApi as apiS,
  statementHref,
  filedHref,
  type StatementSession,
  type StatementList,
  type StatementItem,
  type Decision,
  type Summary,
  type StatementRow as Row,
} from "./statements-api";

const accountCurrency = (account: string) => dashboard.meta.accounts[account]?.currency;
const amount = (value: string, account: string) => money(Number(value), accountCurrency(account));
const rowPlace = (row: Row) =>
  row.citation?.sheet
    ? `${row.citation.sheet} · row ${row.citation.row}`
    : `page ${row.page}${row.citation?.line ? ` · line ${row.citation.line}` : ""}`;
// The citation, plus the row's serial only when it says something the citation doesn't ("row 3", not "row 3 · row-3").
const rowSource = (row: Row) => {
  const place = rowPlace(row);
  return row.serial && !place.toLowerCase().replace(/\s+/g, "-").includes(row.serial.toLowerCase())
    ? `${place} · ${row.serial}`
    : place;
};
const summaryBalance = (s: Summary) => s["closing-balance"] ?? s["total-due"] ?? "0";
const identity = (s: StatementSession) =>
  s.statement
    ? `${s.statement.accountLabel || "Card"} statement · ${when(s.statement.periodStart)} – ${when(s.statement.periodEnd)}`
    : ["saved", "reading", "agent_waiting", "locked"].includes(s.state)
      ? "Statement · not read yet"
      : "Statement";
const status: Record<StatementSession["state"], string> = {
  saved: "Saved",
  agent_waiting: "Waiting for agent",
  account_needed: "Choose account",
  currency_mismatch: "Currency mismatch",
  locked: "Password needed",
  reading: "Reading",
  wrong_file: "Wrong file",
  couldnt_read: "Couldn’t read",
  already_filed: "Already filed",
  found: "Found",
  review: "Checklist",
  applying: "Applying",
  failed: "Apply failed",
  applied: "Applied",
};
const ruleNames: Record<string, string> = {
  serial: "Serial matched",
  exact: "Exact match",
  foreign_currency: "Currency conversion",
  payment: "Payment received",
  booked_before: "Booked as before",
  reversal: "Reversal",
  familiar_merchant: "Familiar merchant",
  already_in_ledger: "Already in the ledger",
  pre_start: "Covered by opening balances",
  overlap: "Overlapping rows",
  needs_you: "Needs you",
};
function store(key: string, value: string | null) {
  try {
    if (value === null) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
    return true;
  } catch {
    return false;
  }
}
function read(key: string) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}
let cancelFocus: (() => void) | undefined;
function focus(selector: string, fallback?: string) {
  cancelFocus?.();
  let frame: number;
  const cancel = () => {
    cancelAnimationFrame(frame);
    document.removeEventListener("focusin", cancel, true);
    document.removeEventListener("pointerdown", cancel, true);
    document.removeEventListener("keydown", cancel, true);
    if (cancelFocus === cancel) cancelFocus = undefined;
  };
  cancelFocus = cancel;
  // Wait for layout, but never overtake a newer focus or keyboard/pointer action.
  document.addEventListener("focusin", cancel, true);
  document.addEventListener("pointerdown", cancel, true);
  document.addEventListener("keydown", cancel, true);
  frame = requestAnimationFrame(() => {
    frame = requestAnimationFrame(() => {
      cancel();
      const target =
        document.querySelector<HTMLElement>(selector) ||
        (fallback ? document.querySelector<HTMLElement>(fallback) : null);
      target?.focus({ preventScroll: true });
      target?.scrollIntoView({ block: "nearest" });
    });
  });
}
function Fold({
  session,
  name,
  className,
  children,
  title,
}: {
  session: string;
  name: string;
  className: string;
  children: ReactNode;
  title: string;
}) {
  const key = `ledger-statement:${session}:fold:${name}`;
  const [open, setOpen] = useState(() => read(key) === "true");
  return (
    <details
      className={className}
      open={open}
      onToggle={(e) => {
        const value = e.currentTarget.open;
        setOpen(value);
        store(key, String(value));
      }}
    >
      <summary>{title}</summary>
      {children}
    </details>
  );
}
function RowHeading({ row, account }: { row: Row; account: string }) {
  return (
    <>
      <div className="statement-row-heading">
        <strong>{row.description}</strong>
        <span className="statement-amount">
          {amount(row.amount, account)}
          {row.direction === "Credit" ? " CR" : ""}
        </span>
      </div>
      <p className="live-hint">
        {when(row.date)} · {rowSource(row)}
        {row.balance != null ? ` · balance ${amount(row.balance, account)}` : ""}
        {row.foreignAmount ? ` · ${row.foreignAmount} ${row.foreignCurrency}` : ""}
      </p>
    </>
  );
}
function ChecklistRow({
  item,
  session,
  accounts,
  statementAccount,
  onSaved,
  readOnly,
  onPending,
}: {
  item: StatementItem;
  session: string;
  accounts: string[];
  statementAccount: string;
  onSaved: (s: StatementSession) => void;
  readOnly: boolean;
  onPending: (identity: string, pending: boolean) => void;
}) {
  const rowIdentity = `${session}:${item.row.serial}`,
    key = `ledger-statement:${rowIdentity}`,
    editKey = key + ":account",
    domId = `row-${session}-${item.row.serial}`;
  const [account, setAccount] = useState(() => read(editKey) || ""),
    [editing, setEditing] = useState(false),
    [busy, setBusy] = useState(false),
    [error, setError] = useState(""),
    [localOK, setLocalOK] = useState(true);
  const queued = useRef<Decision | null>(null),
    mounted = useRef(true);
  async function send(body: Decision) {
    onPending(rowIdentity, true);
    queued.current = body;
    setLocalOK(store(key, JSON.stringify(body)));
    setBusy(true);
    setError("");
    try {
      const s = await apiS.decide(session, item.row.serial, body);
      queued.current = null;
      store(key, null);
      onPending(rowIdentity, false);
      if (mounted.current) {
        onSaved(s);
        setEditing(false);
        announce("Statement choice saved.");
        focus(
          `#${domId} ${body.action === "reset" ? ".statement-choices button" : ".change-choice"}`,
        );
      }
    } catch (e) {
      if (mounted.current) setError((e as Error).message);
    } finally {
      if (mounted.current) setBusy(false);
    }
  }
  // Effect replay must not start a second request for an already-running retry.
  useEffect(() => {
    mounted.current = true;
    const value = read(key);
    if (value && !queued.current) {
      try {
        void send(JSON.parse(value));
      } catch {
        setError("The saved choice could not be read. Choose again.");
      }
    }
    return () => {
      mounted.current = false;
    };
  }, []);
  useEffect(() => {
    if (!queued.current && localOK) return;
    const guard = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = "";
    };
    window.addEventListener("beforeunload", guard);
    return () => window.removeEventListener("beforeunload", guard);
  }, [busy, error, localOK]);
  const decided = item.decision?.action && item.decision.action !== "reset";
  const match = item.candidates.length === 1 ? item.candidates[0] : null;
  const choice =
    item.decision?.action === "match"
      ? `match:${item.decision.entry_id}`
      : item.decision?.action === "conversion" && !item.conversion
        ? `conversion:${item.decision.entry_id}`
        : item.decision?.action || "";
  return (
    <li className="statement-row" id={domId} data-serial={item.row.serial}>
      <div className="statement-row-heading">
        <strong>{item.row.description}</strong>
        <span className="statement-amount">
          {amount(item.row.amount, statementAccount)}
          {item.row.direction === "Credit" ? " CR" : ""}
        </span>
      </div>
      <p className="live-hint">
        {item.needs_user && match
          ? `Is this the same as ${match.description} on ${when(match.date)}?`
          : item.needs_user && item.candidates.length
            ? "Which existing entry matches this row?"
            : item.needs_user && !item.conversion
              ? "New expense · choose an account"
              : item.why}
      </p>
      {item.conversion && (
        <p className="live-hint">
          Replaces your currency estimate ·{" "}
          <span className="statement-conversion">
            {amount(item.conversion.old, statementAccount)} →{" "}
            {amount(item.conversion.billed, statementAccount)}
          </span>
        </p>
      )}
      <p className="live-hint statement-row-date">
        {when(item.row.date)}
        {item.row.balance != null && (
          <> · Running balance {amount(item.row.balance, statementAccount)}</>
        )}
      </p>
      {(item.needs_user || editing) && (
        <>
          <label className="sr-only" htmlFor={`decision-${rowIdentity}`}>
            Decision for {item.row.description}
          </label>
          <select
            className="field"
            id={`decision-${rowIdentity}`}
            value={choice === "account" ? "account" : choice}
            disabled={busy || readOnly}
            onChange={(e) => {
              const value = e.target.value;
              if (value === "account") {
                setEditing(true);
                return;
              }
              if (value.startsWith("match:"))
                void send({ action: "match", entry_id: value.slice(6) });
              else if (value.startsWith("conversion:"))
                void send({ action: "conversion", entry_id: value.slice(11) });
              else if (value === "conversion" || value === "pending" || value === "reset")
                void send({ action: value });
            }}
          >
            <option value="">Choose a decision</option>
            {item.conversion && (
              <option value="conversion">Same · replace estimate with posted amount</option>
            )}
            {item.candidates
              .filter((c) => !c.conversion || !item.conversion)
              .map((c) => (
                <option
                  key={c.entryId}
                  value={`${c.conversion ? "conversion" : "match"}:${c.entryId}`}
                >
                  Same · {c.description} · {when(c.date)}
                  {c.conversion
                    ? ` · replace ${amount(c.conversion.old, statementAccount)} estimate`
                    : ""}
                </option>
              ))}
            <option value="account">
              {item.candidates.length || item.conversion
                ? "Separate · choose an account"
                : "Add a new entry · choose an account"}
            </option>
            <option value="pending">Leave pending for Review</option>
            {decided && <option value="reset">Reset choice</option>}
          </select>
        </>
      )}
      {decided && (
        <p className="statement-decision">
          <Icon name="check" />
          {item.decision?.action === "conversion"
            ? "Replace estimate with posted amount"
            : choice === "pending"
              ? "Pending for Review"
              : choice === "account"
                ? `New entry · ${(item.decision as { account: string }).account}`
                : "Matched existing entry"}
        </p>
      )}
      {editing && (
        <div className="statement-choices">
          <fieldset disabled={busy || readOnly}>
            <legend className="sr-only">Choose an account for {item.row.description}</legend>
            <label className="field-label" htmlFor={`account-${rowIdentity}`}>
              Choose an account
            </label>
            <input
              className="field"
              id={`account-${rowIdentity}`}
              list={`accounts-${rowIdentity}`}
              placeholder="Search declared accounts"
              value={account}
              onChange={(e) => {
                setAccount(e.target.value);
                setLocalOK(store(editKey, e.target.value));
              }}
            />
            <datalist id={`accounts-${rowIdentity}`}>
              {accounts
                .filter((a) => !a.startsWith("Equity:") && a !== statementAccount)
                .map((a) => (
                  <option value={a} key={a} />
                ))}
            </datalist>
            <button
              className="button"
              disabled={!accounts.includes(account)}
              onClick={() => void send({ action: "account", account })}
            >
              Use account
            </button>
          </fieldset>
        </div>
      )}
      <details className="statement-row-details">
        <summary>Details</summary>
        <p>
          {when(item.row.date)} · {rowSource(item.row)}
          {item.row.balance != null
            ? ` · balance ${amount(item.row.balance, statementAccount)}`
            : ""}
        </p>
        <p>{item.why}</p>
        {item.entry_id && (
          <a
            href={`${import.meta.env.BASE_URL}explorer/?entry=${item.entry_id}&month=${item.row.date.slice(0, 7)}`}
          >
            {item.entry_description}
          </a>
        )}
        {item.postings && (
          <p>
            {item.postings
              .filter((p) => p.account !== statementAccount)
              .map((p) => p.account)
              .join(" + ")}
          </p>
        )}
        {!item.needs_user && !["pre_start", "already_in_ledger"].includes(item.rule) && (
          <button
            className="button change-choice"
            disabled={busy || readOnly}
            onClick={() => setEditing(!editing)}
          >
            {editing ? "Close choices" : "Change choice"}
          </button>
        )}
      </details>
      {busy && <p role="status">Saving choice…</p>}
      {error && (
        <div className="live-error" role="alert">
          Choice not saved to the server. {error}{" "}
          <button className="button" onClick={() => queued.current && void send(queued.current)}>
            Retry saving choice
          </button>
        </div>
      )}
      {!localOK && (
        <p role="alert" className="storage-warning">
          This choice cannot be kept on this device. Keep this page open until it is saved to the
          server.
        </p>
      )}
    </li>
  );
}
function MappingChoice({
  session,
  busy,
  onSaved,
  onBusy,
  onError,
}: {
  session: StatementSession;
  busy: boolean;
  onSaved: (s: StatementSession) => void;
  onBusy: (busy: boolean) => void;
  onError: (error: string) => void;
}) {
  const [enabled, setEnabled] = useState(!!session.learn_mapping);
  useEffect(() => setEnabled(!!session.learn_mapping), [session.learn_mapping]);
  async function choose(next: boolean) {
    const previous = enabled;
    setEnabled(next);
    onBusy(true);
    onError("");
    try {
      onSaved(await apiS.mapping(session.id, next));
    } catch (e) {
      setEnabled(previous);
      onError((e as Error).message);
    } finally {
      onBusy(false);
    }
  }
  return (
    <>
      <label className="field-label">
        <input
          type="checkbox"
          checked={enabled}
          disabled={busy}
          onChange={(e) => void choose(e.target.checked)}
        />{" "}
        Save this column mapping for future statements
      </label>
      <p className="live-hint">
        Saved with Apply. Future files use the generic reader and the same checks.
      </p>
    </>
  );
}
/** "2 rows settled automatically; 1 needs your decision", without zero clauses. */
export function settledSentence(auto: number, needs: number) {
  const decide = `${needs} ${needs === 1 ? "needs" : "need"} your decision`;
  return auto && needs
    ? `${plural(auto, "row")} settled automatically; ${decide}.`
    : auto
      ? `${plural(auto, "row")} settled automatically. Nothing to decide.`
      : needs
        ? `${plural(needs, "row")} ${needs === 1 ? "needs" : "need"} your decision.`
        : "No rows to settle.";
}
/** The ledger changes of an Apply, in words, without zero clauses. */
export function changesSentence(
  matched: number,
  converted: number,
  added: number,
  tense: "present" | "past",
) {
  const past = tense === "past",
    parts = [
      matched &&
        `${past ? "matched" : "match"} ${plural(matched, "existing entry", "existing entries")}`,
      converted && `${past ? "converted" : "convert"} ${plural(converted, "charge")}`,
      added && `${past ? "added" : "add"} ${plural(added, "entry", "entries")}`,
    ].filter((x): x is string => !!x);
  if (!parts.length) return past ? "No entries changed." : "No entries change.";
  const text =
    parts.length === 1 ? parts[0] : `${parts.slice(0, -1).join(", ")} and ${parts.at(-1)}`;
  return text[0].toUpperCase() + text.slice(1) + ".";
}
function StatementSummary({ s }: { s: StatementSession }) {
  const st = s.statement!;
  return (
    <>
      <h3>{st.accountLabel || "Card"} statement</h3>
      {s.opening && (
        <p className="inset">
          This new account will start with an opening balance of{" "}
          {amount(s.opening.postings[0].amount, st.account)} on {when(s.opening.date)} when you
          apply it.
        </p>
      )}
      <p>
        {when(st.periodStart)} – {when(st.periodEnd)}
      </p>
      <dl className="facts">
        <dt>{st.kind === "bank" ? "Closing balance" : "Total due"}</dt>
        <dd className="statement-total">{amount(st.totalDue, st.account)}</dd>
        <dt>{st.kind === "bank" ? "Opening balance" : "Previous balance"}</dt>
        <dd>{amount(st.previousBalance, st.account)}</dd>
        <dt>{st.kind === "bank" ? "Debits" : "Purchases"}</dt>
        <dd>{amount(st.purchasesCharges, st.account)}</dd>
        <dt>Credits</dt>
        <dd>{amount(st.paymentsCredits, st.account)}</dd>
        <dt>Rows</dt>
        <dd>{st.rows.length}</dd>
      </dl>
      <details className="statement-checks">
        <summary>
          {s.checks?.every((c) => c.ok)
            ? "All statement checks hold"
            : "Statement checks need attention"}
        </summary>
        <ul>
          {s.checks?.map((c, i) => (
            <li key={i}>
              {c.ok ? "✓" : "!"} {c.text}
            </li>
          ))}
        </ul>
      </details>
    </>
  );
}
function StoredStatement({ filed, account, row }: { filed: string; account: string; row: string }) {
  const [data, setData] = useState<{ summary: Summary; rows: Row[] } | null>(null),
    [error, setError] = useState("");
  useEffect(() => {
    const c = new AbortController();
    setData(null);
    setError("");
    void apiS.filed(filed, c.signal, account).then(setData, (e) => {
      if (!c.signal.aborted) setError(e.message);
    });
    return () => c.abort();
  }, [filed, account]);
  useLayoutEffect(() => {
    if (
      !row ||
      !data ||
      data.summary.end !== filed ||
      (account && data.summary.account !== account)
    )
      return;
    const active = document.activeElement,
      heading = document.getElementById("filed-heading"),
      target = document.getElementById("filed-row-" + row);
    if (target && (active === document.body || heading?.contains(active)))
      focus(`#${CSS.escape(target.id)}`);
  }, [data, filed, account, row]);
  return (
    <section className="panel stored-statement" data-navigation-focus={row ? "" : undefined}>
      <div tabIndex={-1} id="filed-heading">
        <PanelHeader
          title={`${data ? dashboard.meta.accounts[data.summary.account]?.label || data.summary.account.split(":").at(-1) : "Filed"} statement · ${when(filed)}`}
          meta="Stored reconciliation"
        />
      </div>
      <div className="panel-body">
        {error ? (
          <p role="alert" className="live-error">
            {error}
          </p>
        ) : !data ? (
          <p role="status">Loading stored reconciliation…</p>
        ) : (
          <>
            <p>
              {plural(data.rows.length, "row")} ·{" "}
              {data.summary.kind === "bank" ? "closing balance" : "total due"}{" "}
              {amount(summaryBalance(data.summary), data.summary.account)}
            </p>
            <a href={evidenceHref(data.summary.source) || undefined} target="_blank" rel="noopener">
              Open filed statement
            </a>
            <ol className="statement-rows">
              {data.rows.map((r) => (
                <li
                  key={r.serial}
                  className="statement-row"
                  id={"filed-row-" + r.serial}
                  tabIndex={-1}
                >
                  <RowHeading row={r} account={data.summary.account} />
                  {r.disposition && (
                    <p className="live-hint">
                      {r.disposition === "pre-start"
                        ? "Covered by opening balances"
                        : r.disposition === "already-in-ledger"
                          ? "Already in the ledger"
                          : r.disposition === "overlap-pending"
                            ? "Possible duplicate · waiting in Review"
                            : "Recorded"}
                    </p>
                  )}
                  {r.entry_id && (
                    <a
                      href={`${import.meta.env.BASE_URL}explorer/?entry=${r.entry_id}&month=${r.date.slice(0, 7)}`}
                    >
                      {r.entry_description || "Open ledger entry"}
                    </a>
                  )}
                  {r.conversion_notes?.map((note, i) => (
                    <p key={i}>{note}</p>
                  ))}
                </li>
              ))}
            </ol>
          </>
        )}
      </div>
    </section>
  );
}
/** The file is fine: the ledger has another balance on the day the statement starts. */
export function OpeningGap({ gap }: { gap: NonNullable<StatementSession["opening_gap"]> }) {
  const { entry } = gap,
    shown = (value: string) => money(Number(value), gap.currency);
  return (
    <div className="live-notice failure">
      <Icon name="alert" />
      <div>
        <strong>The balances differ by {shown(gap.difference)}</strong>
        <p>
          The statement opens at {shown(gap.statement)} on {when(gap.start)}. Your ledger has{" "}
          {shown(gap.ledger)} before that day. Nothing was saved.
        </p>
        {entry ? (
          <p>
            <a href={entryHref(entry.id)}>{entry.description}</a> ({shown(entry.amount)},{" "}
            {when(entry.date)}) makes up the difference. The bank counts it{" "}
            {entry.move_to < entry.date ? "before" : "in"} this statement. Change its date to{" "}
            {when(entry.move_to)}, then choose <strong>Retry reading</strong>.
          </p>
        ) : (
          <p>
            Add or correct what is missing before {when(gap.start)}, then choose{" "}
            <strong>Retry reading</strong>.
          </p>
        )}
      </div>
    </div>
  );
}
export default function StatementDetail({
  initialId = "",
  onChange,
}: {
  initialId?: string;
  onChange?: (statement?: StatementSession) => void;
}) {
  const live = useContext(LiveDraftsContext);
  const [id, setId] = useQueryState("session", initialId),
    [filed] = useQueryState("filed", ""),
    [filedAccount] = useQueryState("account", ""),
    [statementRow] = useQueryState("statement_row", "");
  const [data, setData] = useState<StatementList>({ sessions: [], filed: [], accounts: [] }),
    [current, setCurrent] = useState<StatementSession | null>(null),
    [loaded, setLoaded] = useState(false),
    [errorAt, setErrorAt] = useState<"heading" | "step">("step"),
    [error, setError] = useCommittedError(
      (write) =>
        !!selectedId.current &&
        (write.path === `statements/${selectedId.current}` ||
          write.path.startsWith(`statements/${selectedId.current}/`)),
    ),
    [connectionError, setConnectionError] = useState<Error | null>(null),
    [busyFor, setBusyFor] = useState<Record<string, number>>({}),
    [confirm, setConfirm] = useState<string | false>(false),
    [password, setPassword] = useState("");
  const busy = (busyFor[id] || 0) > 0;
  function setBusy(value: boolean, target = id) {
    setBusyFor((items) => ({
      ...items,
      [target]: Math.max(0, (items[target] || 0) + (value ? 1 : -1)),
    }));
  }
  const cancelledNotices = useRef(new Set<string>()),
    confirmedCancellations = useRef(new Set<string>());
  const [discarded, setDiscarded] = useState(""),
    [older, setOlder] = useState(6),
    [sessionCount, setSessionCount] = useState(6);
  const [pendingRows, setPendingRows] = useState<string[]>([]);
  const onChangeRef = useRef(onChange);
  onChangeRef.current = onChange;
  const changed = useCallback((statement?: StatementSession) => {
    if (onChangeRef.current) onChangeRef.current(statement);
    else window.dispatchEvent(new Event("drafts-changed"));
  }, []);
  const onPending = useCallback(
    (identity: string, pending: boolean) =>
      setPendingRows((xs) =>
        pending ? [...new Set([...xs, identity])] : xs.filter((x) => x !== identity),
      ),
    [],
  );
  const active = useRef(true),
    control = useRef<AbortController | null>(null),
    inFlight = useRef<Promise<void> | null>(null),
    didMount = useRef(false),
    reportedFinished = useRef(new Set<string>()),
    selectedId = useRef(id),
    destination = useRef(""),
    restoreOnOpen = useRef(
      !!id &&
        performance
          .getEntriesByType("navigation")
          .some((e) => (e as PerformanceNavigationTiming).type === "reload"),
    );
  selectedId.current = id;
  const refresh = useCallback(async () => {
    if (!active.current || document.hidden) return;
    if (inFlight.current) return inFlight.current;
    const c = new AbortController();
    control.current = c;
    const run = (async () => {
      try {
        const d = await apiS.list(c.signal);
        const target = selectedId.current;
        let selected = d.sessions.find((s) => s.id === target) || null;
        // Reading one statement rebuilds its checklist when the ledger has changed.
        if (
          target &&
          (selected?.checklist_stale || (!selected && !d.recoverable?.some((s) => s.id === target)))
        ) {
          try {
            selected = await apiS.get(target, c.signal);
          } catch (e) {
            if (c.signal.aborted || !(e instanceof ApiError) || e.status !== 404) throw e;
          }
        }
        if (!active.current || c.signal.aborted) return;
        d.sessions = d.sessions
          .filter((s) => !s.trashed_at && !isRemoved(s.id))
          .map((s) => (s.id === selected?.id ? selected : s));
        if (selected?.trashed_at || (selected && isRemoved(selected.id))) selected = null;
        setData(d);
        if (selectedId.current === target)
          setCurrent((old) =>
            old?.id === selected?.id &&
            old?.updated_at &&
            selected?.updated_at &&
            old.updated_at > selected.updated_at
              ? old
              : selected,
          );
        setLoaded(true);
        setConnectionError(null);
        if (
          (selected?.state === "applied" || selected?.state === "already_filed") &&
          !reportedFinished.current.has(selected.id)
        ) {
          if (selected.state === "applied") await reloadData();
          reportedFinished.current.add(selected.id);
          changed(selected);
        }
      } catch (e) {
        if (active.current && !c.signal.aborted) setConnectionError(e as Error);
      } finally {
        inFlight.current = null;
      }
    })();
    inFlight.current = run;
    return run;
  }, []);
  // A shelf, slot or recovered Retry must finish the same local transition as Discard.
  useEffect(() => {
    const complete = (event: Event) => {
      const path = (event as CustomEvent<{ path: string }>).detail?.path,
        match = path?.match(/^statements\/([^/]+)$/);
      if (!match) return;
      const removed = match[1];
      setData((previous) => ({
        ...previous,
        sessions: previous.sessions.filter((session) => session.id !== removed),
      }));
      if (selectedId.current === removed) {
        selectedId.current = "";
        setError("");
        setConnectionError(null);
        setDiscarded(removed);
        setCurrent(null);
        setId("");
      }
      changed();
      void refresh();
    };
    const restored = (event: Event) =>
      setDiscarded((old) => (old === (event as CustomEvent<string>).detail ? "" : old));
    window.addEventListener("item-restored", restored);
    window.addEventListener("direct-write-saved", complete);
    return () => {
      window.removeEventListener("item-restored", restored);
      window.removeEventListener("direct-write-saved", complete);
    };
  }, [changed, refresh, setError, setId]);
  useEffect(() => {
    active.current = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let generation = 0;
    const poll = async () => {
      const run = ++generation;
      clearTimeout(timer);
      if (!active.current || document.hidden) return;
      await refresh();
      if (active.current && run === generation && !document.hidden)
        timer = setTimeout(() => void poll(), 1500);
    };
    const hide = () => {
      active.current = false;
      generation++;
      clearTimeout(timer);
      control.current?.abort();
    };
    const show = () => {
      active.current = true;
      void poll();
    };
    const visibility = () => {
      if (document.hidden) {
        generation++;
        clearTimeout(timer);
        control.current?.abort();
      } else {
        void poll();
      }
    };
    void poll();
    window.addEventListener("pagehide", hide);
    window.addEventListener("pageshow", show);
    window.addEventListener("focus", show);
    document.addEventListener("visibilitychange", visibility);
    return () => {
      hide();
      window.removeEventListener("pagehide", hide);
      window.removeEventListener("pageshow", show);
      window.removeEventListener("focus", show);
      document.removeEventListener("visibilitychange", visibility);
    };
  }, [refresh]);
  useEffect(() => {
    setPassword("");
    setConfirm(false);
    setError("");
    if (!didMount.current) {
      didMount.current = true;
      return;
    }
    void refresh();
  }, [id, filed, refresh]);

  const found = current?.id === id ? current : data.sessions.find((s) => s.id === id);
  const selected = found && !found.trashed_at && !isRemoved(found.id) ? found : null;

  useLayoutEffect(() => {
    const target = filed
      ? `filed:${filed}:${filedAccount}:${statementRow}`
      : selected
        ? `session:${selected.id}`
        : discarded
          ? `discarded:${discarded}`
          : "";
    if (!target || destination.current === target) return;
    destination.current = target;
    if (
      !selected &&
      !filed &&
      discarded &&
      document.activeElement &&
      document.activeElement !== document.body &&
      document.activeElement.isConnected
    )
      return;
    const serial =
      selected && restoreOnOpen.current ? read(`ledger-statement:${selected.id}:context`) : null;
    restoreOnOpen.current = false;
    const row = serial ? document.getElementById(`row-${selected!.id}-${serial}`) : null;
    if (row && row.getClientRects().length) {
      row.tabIndex = -1;
      focus(`#${row.id}`);
    } else if (filed && statementRow) {
      focus(`#${CSS.escape("filed-row-" + statementRow)}`, "#filed-heading");
    } else {
      focus(filed ? "#filed-heading" : selected ? "#statement-heading" : "#statement-discarded");
    }
  }, [selected?.id, filed, filedAccount, statementRow, discarded]);
  // Remember the reading object, not a pixel offset that changes as rules expand.
  useEffect(() => {
    if (!selected) return;
    const key = `ledger-statement:${selected.id}:context`;
    const save = (e: FocusEvent) => {
      const row = (e.target as HTMLElement).closest<HTMLElement>("[data-serial]");
      if (row) store(key, row.dataset.serial || "");
    };
    let timer: ReturnType<typeof setTimeout>;
    const scroll = () => {
      clearTimeout(timer);
      timer = setTimeout(() => {
        const row = [
          ...document.querySelectorAll<HTMLElement>(".statement-current [data-serial]"),
        ].find((e) => {
          const b = e.getBoundingClientRect();
          return b.top >= 0 && b.top < innerHeight / 2;
        });
        if (row) store(key, row.dataset.serial || "");
      }, 100);
    };
    document.addEventListener("focusin", save);
    window.addEventListener("scroll", scroll, { passive: true });
    return () => {
      clearTimeout(timer);
      document.removeEventListener("focusin", save);
      window.removeEventListener("scroll", scroll);
    };
  }, [selected?.id]);
  // An explicit action's result replaces the Queue list held for the pointer.
  function saved(s: StatementSession) {
    if (!active.current) return;
    changed(s);
    if (selectedId.current === s.id)
      setCurrent((old) =>
        old?.id === s.id && old.updated_at && s.updated_at && old.updated_at > s.updated_at
          ? old
          : s,
      );
    setData((d) => ({ ...d, sessions: [s, ...d.sessions.filter((x) => x.id !== s.id)] }));
  }
  function announceCancelled(target: string) {
    if (active.current && selectedId.current === target && !cancelledNotices.current.has(target)) {
      cancelledNotices.current.add(target);
      announce("Apply cancelled. Your checklist is kept.");
    }
  }
  async function act(
    task: () => Promise<unknown>,
    target = selectedId.current,
    kind?: "cancel" | "heading",
  ) {
    setBusy(true, target);
    setErrorAt(kind ? "heading" : "step");
    if (selectedId.current === target) setError("");
    try {
      await task();
    } catch (e) {
      // Confirmation belongs to the job even when its announcement is off screen.
      if ((e as { applyCancelled?: boolean }).applyCancelled)
        confirmedCancellations.current.add(target);
      if (!active.current || selectedId.current !== target) return;
      if ((e as { applyCancelled?: boolean }).applyCancelled) {
        setError("");
        announceCancelled(target);
      } else if (
        (e as { resultUnavailable?: boolean }).resultUnavailable ||
        (kind === "cancel" && confirmedCancellations.current.has(target))
      )
        setError("");
      else setError((e as Error).message);
    } finally {
      setBusy(false, target);
    }
  }
  const items = selected?.plan?.items || [],
    needs = items.filter((i) => i.needs_user),
    auto = items.filter((i) => !i.needs_user),
    left = needs.filter((i) => !i.decision).length;
  const covered = items.length > 0 && items.every((i) => i.rule === "pre_start");
  const pending =
    pendingRows.some((x) => x.startsWith(id + ":")) ||
    items.some((i) => !!read(`ledger-statement:${id}:${i.row.serial}`));
  const matches = items.filter(
      (i) =>
        i.decision?.action === "match" ||
        i.decision?.action === "conversion" ||
        (!i.decision && i.entry_id),
    ).length,
    conversions = items.filter((i) => i.decision?.action === "conversion").length,
    added = items.filter((i) =>
      i.decision
        ? ["pending", "account"].includes(i.decision.action)
        : !i.entry_id && !i.needs_user && i.rule !== "pre_start",
    ).length;
  const unmatched = (selected?.plan?.unmatched || []).filter(
    (e) =>
      !items.some(
        (i) =>
          i.entry_id === e.entry_id ||
          ((i.decision?.action === "match" || i.decision?.action === "conversion") &&
            i.decision.entry_id === e.entry_id) ||
          (i.needs_user && !i.decision && i.candidates.some((c) => c.entryId === e.entry_id)),
      ),
  );
  const [cancellingFor, setCancellingFor] = useState<string[]>([]),
    cancelling = cancellingFor.includes(id);
  const frozen = !!selected && ["applying", "applied"].includes(selected.state),
    stale = selected?.failure_reason === "stale_checklist";
  const wip = data.sessions
    .filter((s) => !["applied", "already_filed"].includes(s.state))
    .sort((a, b) => b.created_at.localeCompare(a.created_at) || b.id.localeCompare(a.id));
  const past = data.filed.slice().sort((a, b) => b.end.localeCompare(a.end));
  const matchingDate = filed && !filedAccount ? past.filter((s) => s.end === filed) : [];
  const viewedAccount = filedAccount || (matchingDate.length === 1 ? matchingDate[0].account : "");
  const row = (item: StatementItem) => (
    <ChecklistRow
      key={`${selected!.id}:${item.row.serial}`}
      item={item}
      session={selected!.id}
      statementAccount={selected?.statement?.account || ""}
      accounts={data.accounts}
      onSaved={saved}
      readOnly={frozen || stale}
      onPending={onPending}
    />
  );
  // While the second ledger check (hledger) has an open problem with this account, Apply (which also confirms a balance) waits.
  const waitReason = ledgerCheckBlock(live?.ledgerCheck, selected?.statement?.account);
  const mappingChoice = selected?.learning && (
    <MappingChoice
      key={selected.id}
      session={selected}
      busy={busy}
      onSaved={saved}
      onBusy={setBusy}
      onError={(message) => {
        if (!active.current || selectedId.current !== selected.id) return;
        setErrorAt("step");
        setError(message);
      }}
    />
  );
  const reviewButton = (
    <button
      className="button primary"
      disabled={
        !!left ||
        busy ||
        frozen ||
        pending ||
        stale ||
        covered ||
        !!waitReason ||
        !selected?.checklist_revision
      }
      aria-describedby={waitReason && !frozen ? "statement-wait-reason" : undefined}
      onClick={() => setConfirm(selected?.checklist_revision || false)}
    >
      Review apply
    </button>
  );
  const stopped = !!selected && isStoppedReading(selected),
    openingGap =
      selected?.state === "couldnt_read" && selected.failure_reason === "opening_differs"
        ? selected.opening_gap
        : undefined,
    // The step with a button of its own shows its error under that button.
    stepShown =
      !!selected &&
      (["locked", "found"].includes(selected.state) ||
        (!!selected.plan && ["review", "failed", "applying"].includes(selected.state))),
    errorNote = error && (
      <p className="live-error" role="alert">
        {error}{" "}
        <button className="button" onClick={() => void refresh()}>
          Refresh statements
        </button>
      </p>
    ),
    stepError = errorAt === "step" && errorNote;
  const ledgerBusy = connectionError instanceof ApiError && connectionError.status === 503;
  return (
    <section className="statements-page" aria-label="Statement details">
      {!selected && errorNote}
      {!loaded && !connectionError && <p role="status">Loading statements…</p>}
      {!loaded && connectionError && !ledgerBusy && (
        <p>Statement items need the live server. Your other ledger views remain available.</p>
      )}
      {discarded && (
        <p id="statement-discarded" tabIndex={-1} className="live-notice" role="status">
          Item moved to Trash.{" "}
          <a href={`${import.meta.env.BASE_URL}trash/?item=${discarded}`}>Open Trash</a>
        </p>
      )}
      {id && !selected && loaded && (
        <p role="status">
          This item is no longer in Queue.{" "}
          <a href={`${import.meta.env.BASE_URL}trash/?item=${id}`}>Open Trash</a>
        </p>
      )}
      {selected && (
        <section aria-label="Current statement" className="statement-current panel">
          <div className="statement-session-heading panel-header">
            <div>
              <h2 id="statement-heading" tabIndex={-1}>
                {identity(selected)}
              </h2>
              <p className="statement-filename">{selected.original_name}</p>
              <p className="live-hint" role="status">
                {stopped ? "Stopped" : openingGap ? "Balances differ" : status[selected.state]} ·
                Started {time(selected.client_time || selected.created_at)}
              </p>
            </div>
            <div className="statement-messages">
              {(errorAt === "heading" || !stepShown) && errorNote}
              <ActionFeedback
                scope={["statement", "retention"]}
                match={(item) =>
                  item.path === `statements/${selected.id}/apply` ||
                  item.path === `statements/${selected.id}`
                }
              />
            </div>
            <div className="statement-actions">
              {!frozen && (
                <button
                  className="button destructive"
                  disabled={busy}
                  onClick={() => void act(() => apiS.discard(selected.id), selected.id, "heading")}
                >
                  Discard
                </button>
              )}
              {["saved", "couldnt_read"].includes(selected.state) && (
                <button
                  className="button primary"
                  disabled={busy}
                  onClick={() =>
                    void act(
                      async () => {
                        saved(await apiS.retry(selected.id));
                      },
                      selected.id,
                      "heading",
                    )
                  }
                >
                  {stopped
                    ? "Retry"
                    : selected.state === "saved"
                      ? "Send to the agent"
                      : "Retry reading"}
                </button>
              )}
              {selected.state === "applying" && !selected.apply_started && (
                <button
                  className="button"
                  disabled={cancelling}
                  onClick={() => {
                    const target = selected.id;
                    setCancellingFor((ids) => [...ids, target]);
                    void act(
                      async () => {
                        saved(await apiS.cancelApply(target));
                        confirmedCancellations.current.add(target);
                        announceCancelled(target);
                        if (active.current && selectedId.current === target)
                          focus("#statement-heading");
                      },
                      target,
                      "cancel",
                    ).finally(() => setCancellingFor((ids) => ids.filter((id) => id !== target)));
                  }}
                >
                  Cancel queued apply
                </button>
              )}
            </div>
          </div>
          {selected.duplicate_of && wip.some((s) => s.id === selected.duplicate_of) && (
            <div className="live-notice">
              <div>
                <strong>There is already a session for this period.</strong>
                <p>Your choices in each session stay separate.</p>
                <a className="button" href={statementHref(selected.duplicate_of)}>
                  Resume existing session
                </a>
              </div>
            </div>
          )}
          {["currency_mismatch", "account_needed"].includes(selected.state) && (
            <StatementAccount session={selected} onSaved={saved} />
          )}
          {selected.state === "locked" && (
            <form
              className="panel statement-password"
              onSubmit={(e) => {
                e.preventDefault();
                const value = password;
                void act(async () => {
                  const result = await apiS.unlock(selected.id, value);
                  if (active.current && selectedId.current === selected.id)
                    setPassword((current) => (current === value ? "" : current));
                  saved(result);
                });
              }}
            >
              <div className="panel-body">
                <h3>This PDF needs a password</h3>
                <p>The password is used to open this PDF and is never saved.</p>
                <label className="field-label" htmlFor="statement-password">
                  PDF password
                </label>
                <input
                  className="field"
                  id="statement-password"
                  type="password"
                  autoComplete="off"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                />
                <button className="button primary" disabled={!password || busy}>
                  Open PDF
                </button>
                {stepError}
              </div>
            </form>
          )}
          {selected.state === "saved" && (
            <div className="statement-saved panel-body">
              <p>Saved for later. Nothing is read or applied until you send it to the agent.</p>
              <section>
                <h3>Files</h3>
                <ul className="attachments">
                  <li>
                    <span className="pdf-page">
                      <Icon name="source" />
                      {selected.original_name.split(".").at(-1)?.toUpperCase() || "File"}
                    </span>
                    <span className="attachment-name">
                      <span className="attachment-file" title={selected.original_name}>
                        {selected.original_name}
                      </span>
                      <small>Statement · kept with this item</small>
                    </span>
                  </li>
                </ul>
              </section>
            </div>
          )}
          {selected.state === "agent_waiting" && (
            <div className="live-notice" role="status">
              <p>
                The statement reading is waiting for the agent. It will continue automatically when
                the pause ends. Your statement is kept.
              </p>
            </div>
          )}
          {selected.state === "reading" && (
            <div className="live-notice" role="status">
              <Icon name="pending" />
              <div>
                <strong>Reading the statement</strong>
                <p>
                  Checking the printed totals and matching the rows. You can leave this page; the
                  session is kept on the server.
                </p>
                {selected.reading_run && (
                  <StopAgent
                    attempt={selected.queued_at || ""}
                    requested={selected.stop_requested}
                    effect="Ends the reading. Your file is kept."
                    stop={async (attempt) => {
                      const session = await apiS.stop(selected.id, attempt);
                      saved(session);
                      return session;
                    }}
                    onAction={refresh}
                  />
                )}
              </div>
            </div>
          )}
          {stopped && (
            <div className="live-notice">
              <div>
                <strong>You stopped the agent</strong>
                <p>Your file is kept. Retry to read it again.</p>
              </div>
            </div>
          )}
          {openingGap && <OpeningGap gap={openingGap} />}
          {!stopped &&
            !openingGap &&
            ["wrong_file", "couldnt_read", "failed"].includes(selected.state) && (
              <div className="live-notice failure">
                <Icon name="alert" />
                <div>
                  <strong>
                    {selected.state === "wrong_file"
                      ? "Choose a statement"
                      : selected.state === "couldnt_read"
                        ? "The statement couldn’t be read"
                        : "The statement wasn’t applied"}
                  </strong>
                  <p>
                    {stale
                      ? "The ledger changed. Upload this statement again to rebuild the checklist."
                      : selected.state === "failed"
                        ? "Your checklist is kept. Check the details, then retry Apply."
                        : "Upload a readable statement for a configured account."}
                  </p>
                  {stale && (
                    <>
                      <button
                        className="button primary"
                        onClick={() => {
                          window.location.href = import.meta.env.BASE_URL + "add/";
                        }}
                      >
                        Upload statement again
                      </button>
                      <p>The old choices remain below for comparison.</p>
                    </>
                  )}
                  <details>
                    <summary>Details</summary>
                    <p className="live-error">{selected.error}</p>
                  </details>
                </div>
              </div>
            )}
          {selected.state === "already_filed" && (
            <div className="live-notice live-success">
              <Icon name="check" />
              <div>
                <strong>This statement is already filed</strong>
                <p>Its stored reconciliation is available below. Nothing was changed.</p>
                <a
                  className="button"
                  href={filedHref(selected.statement!.periodEnd, selected.statement!.account)}
                >
                  View stored reconciliation
                </a>
              </div>
            </div>
          )}
          {selected.state === "reading" && (
            <AgentProgress
              key={selected.id}
              path={`statements/${selected.id}`}
              poll={data.sessions}
            />
          )}
          {/* One reader box: the checklist states carry the agent's reading inside their own reader box. */}
          {selected.agent_verified && ["found", "applied"].includes(selected.state) && (
            <div className="inset statement-reader statement-agent-reading">
              <strong>
                <Icon name="check" /> Read by the agent · source values and totals checked
              </strong>
              {selected.state === "found" && mappingChoice}
            </div>
          )}
          {selected.state === "found" && (
            <section className="panel">
              <PanelHeader
                title="Statement found"
                meta={
                  selected.statement?.kind === "bank"
                    ? "Checked rows, balances and continuity"
                    : "Checked against the printed summary"
                }
              />
              <div className="panel-body">
                <StatementSummary s={selected} />
                <button
                  className="button primary"
                  disabled={busy}
                  onClick={() =>
                    void act(async () => {
                      saved(await apiS.review(selected.id));
                      if (active.current && selectedId.current === selected.id)
                        focus("#statement-heading");
                    })
                  }
                >
                  Review checklist
                </button>
                {stepError}
              </div>
            </section>
          )}
          {selected.replanned &&
            ["found", "review", "failed"].includes(selected.state) &&
            !stale && (
              <aside className="live-notice statement-replanned" role="status">
                <Icon name="check" />
                <div>
                  <strong>Checklist rebuilt</strong>
                  <p>
                    The ledger changed after this statement was read, so its rows were checked again
                    against your current entries.{" "}
                    {selected.replanned.reset
                      ? `${selected.replanned.reset === 1 ? "1 earlier choice no longer fits" : `${selected.replanned.reset} earlier choices no longer fit`}; decide ${selected.replanned.reset === 1 ? "that row" : "those rows"} again.`
                      : "Your earlier choices are kept."}
                  </p>
                </div>
              </aside>
            )}
          {["review", "failed", "applying"].includes(selected.state) && selected.plan && (
            <div className="statement-workspace">
              <div className="inset statement-reader">
                <strong>
                  <Icon name="check" />{" "}
                  {selected.agent_verified ? (
                    "Read by the agent · source values and totals checked"
                  ) : (
                    <>
                      Read by {selected.statement?.readerName || "a built-in reader"}
                      {selected.statement?.readerPersonal ? " (personal reader)" : ""}
                    </>
                  )}
                </strong>
                <p>All declared checks hold. {settledSentence(auto.length, needs.length)}</p>
                {selected.agent_verified && selected.state === "review" && mappingChoice}
              </div>
              <div className="statement-checklist">
                <section className="panel">
                  <PanelHeader title="Rows to settle" />
                  <ol className="statement-rows">{needs.map(row)}</ol>
                  {!needs.length && <p className="panel-body">Nothing to decide.</p>}
                </section>
                {!!auto.length && (
                  <Fold
                    key={`${id}:auto`}
                    session={id}
                    name="automatic"
                    className="panel statement-automatic"
                    title={`Done automatically (${auto.length})`}
                  >
                    {Object.keys(ruleNames)
                      .filter((rule) => auto.some((i) => i.rule === rule))
                      .map((rule) => (
                        <section className="statement-rule-group" key={rule}>
                          <h3>
                            {ruleNames[rule]} · {auto.filter((i) => i.rule === rule).length}
                          </h3>
                          <ol className="statement-rows">
                            {auto.filter((i) => i.rule === rule).map(row)}
                          </ol>
                        </section>
                      ))}
                  </Fold>
                )}
                {!!unmatched.length && (
                  <Fold
                    key={`${id}:unmatched`}
                    session={id}
                    name="unmatched"
                    className="panel statement-unmatched"
                    title={`Not on this statement (${unmatched.length})`}
                  >
                    <p className="panel-body">These store entries stay as they are.</p>
                    <ul className="statement-rows">
                      {unmatched.map((e) => (
                        <li className="statement-row" key={e.entry_id}>
                          <a
                            href={`${import.meta.env.BASE_URL}explorer/?month=${e.date.slice(0, 7)}&entry=${e.entry_id}`}
                          >
                            {e.description}
                          </a>
                          <p>
                            {when(e.date)} · {amount(e.amount, selected.statement!.account)}
                          </p>
                        </li>
                      ))}
                    </ul>
                  </Fold>
                )}
              </div>
              <aside className="panel statement-apply">
                <div className="panel-body">
                  <details>
                    <summary>Statement totals and changes</summary>
                    <StatementSummary s={selected} />
                    <ul className="statement-apply-list">
                      <li>Match {plural(matches, "existing entry", "existing entries")}</li>
                      <li>
                        Convert {plural(conversions, "charge")} to billed{" "}
                        {accountCurrency(selected.statement!.account)}
                      </li>
                      <li>Add {plural(added, "entry", "entries")}</li>
                      {!!left && <li>{plural(left, "row")} still to decide</li>}
                      <li>
                        File the statement, summary
                        {selected.statement?.kind === "bank" &&
                        selected.statement.sourceBalanceStyle !== "debt"
                          ? ", balance assertion"
                          : ""}{" "}
                        and audit record
                      </li>
                    </ul>
                  </details>
                  <div className="statement-review-action">
                    <span>
                      {waitReason && !frozen
                        ? "Waits for the ledger check"
                        : covered
                          ? "All rows covered by opening balances"
                          : left
                            ? `${left} still to decide`
                            : pending
                              ? "Saving choices…"
                              : stale
                                ? "Checklist needs rebuilding"
                                : "All choices saved"}
                    </span>
                    {reviewButton}
                  </div>
                  <div className="statement-apply-note">
                    {waitReason && !frozen ? (
                      <p className="statement-wait" id="statement-wait-reason">
                        {live?.ledgerCheck?.item?.block.accounts === null
                          ? "Every statement waits until the ledger check passes."
                          : "This account waits until the ledger check passes."}{" "}
                        <a href={LEDGER_CHECK_HREF}>Open Ledger check</a>
                      </p>
                    ) : selected.state === "applying" ? (
                      <p role="status">
                        {selected.waiting ||
                          "Applying and checking the statement… You can leave this page."}
                      </p>
                    ) : null}
                    {stepError}
                  </div>
                </div>
              </aside>
            </div>
          )}
          {selected.state === "applied" && selected.result && (
            <section
              className="live-notice live-success statement-applied"
              aria-labelledby="statement-applied-title"
            >
              <Icon name="check" />
              <div>
                <h3 id="statement-applied-title">Statement applied</h3>
                <p>
                  {changesSentence(
                    selected.result.changed,
                    selected.result.converted,
                    selected.result.added,
                    "past",
                  )}{" "}
                  Saved with its audit record.
                </p>
                {(
                  [
                    ["Confirmed pending entries", selected.result.confirmed],
                    ["Matched entries still pending", selected.result.pending_matches],
                  ] as const
                ).map(
                  ([heading, matchedEntries]) =>
                    !!matchedEntries?.length && (
                      <div key={heading}>
                        <p>{heading}</p>
                        <ul>
                          {matchedEntries.map((entry) => (
                            <li key={entry.id}>
                              {"reason" in entry ? (
                                entry.description
                              ) : (
                                <a
                                  href={`${import.meta.env.BASE_URL}explorer/?${new URLSearchParams(
                                    {
                                      entry: entry.id,
                                      ...(entry.date ? { month: entry.date.slice(0, 7) } : {}),
                                    },
                                  )}`}
                                >
                                  {entry.description}
                                </a>
                              )}
                              {entry.date &&
                                entry.amount &&
                                ` · ${when(entry.date)} · ${money(Number(entry.amount), entry.currency)}`}
                              {"reason" in entry && ` · ${entry.reason}`}
                            </li>
                          ))}
                        </ul>
                      </div>
                    ),
                )}
                <a
                  className="button"
                  href={filedHref(selected.result.end, selected.statement?.account)}
                >
                  View stored reconciliation
                </a>
                {selected.result.data_stale && !selected.result.data_pending && (
                  <p className="live-error">
                    The statement is saved. Dashboard data needs a refresh.{" "}
                    {selected.result.refresh_error}
                  </p>
                )}
              </div>
            </section>
          )}
        </section>
      )}
      {/* A lost connection says so after the statement, so the checklist never shifts under the pointer. */}
      {connectionError &&
        (ledgerBusy ? (
          <p className="live-notice" role="status">
            {connectionError.message}
          </p>
        ) : (
          <p className="live-error" role="alert">
            {connectionError.message}{" "}
            <button className="button" onClick={() => void refresh()}>
              Retry connection
            </button>
          </p>
        ))}
      {filed && <StoredStatement filed={filed} account={filedAccount} row={statementRow} />}
      {loaded && (
        <details className="statement-history">
          <summary>Statement history</summary>
          <section id="past-statements">
            <h2 tabIndex={-1}>Past statements</h2>
            <p className="live-hint">The most recent six statements are shown first.</p>
            <ul>
              {past.slice(0, older).map((s) => {
                const viewing = filed === s.end && viewedAccount === s.account;
                return (
                  <li key={`${s.account}:${s.end}`}>
                    <a
                      href={filedHref(s.end, s.account)}
                      aria-current={viewing ? "page" : undefined}
                    >
                      <span>
                        {dashboard.meta.accounts[s.account]?.label || s.account.split(":").at(-1)} ·{" "}
                        {when(s.end)} · {plural(s.rows, "row")}
                        {viewing ? " · Current" : ""}
                      </span>
                      <span>{amount(summaryBalance(s), s.account)}</span>
                    </a>
                  </li>
                );
              })}
            </ul>
            {past.length > older && (
              <button className="button" onClick={() => setOlder((n) => n + 12)}>
                Show older statements ({past.length - older})
              </button>
            )}
          </section>
          <h2>Sessions in progress ({wip.length})</h2>
          {wip.length ? (
            <ul>
              {wip.slice(0, sessionCount).map((s) => (
                <li key={s.id}>
                  <a href={statementHref(s.id)} aria-current={id === s.id ? "page" : undefined}>
                    <span>
                      <strong>{identity(s)}</strong>
                      <span className="statement-session-meta">
                        {isStoppedReading(s) ? "Stopped" : status[s.state]} ·{" "}
                        {s.checklist_stale
                          ? "Rows checked again when you open it · "
                          : s.plan
                            ? s.plan.items.filter((i) => i.needs_user && !i.decision).length +
                              " to decide · "
                            : ""}
                        Started {time(s.client_time || s.created_at)}
                        {id === s.id ? " · Current" : ""}
                      </span>
                      <small>{s.original_name}</small>
                    </span>
                  </a>
                </li>
              ))}
            </ul>
          ) : (
            <p className="live-hint">No statement in progress.</p>
          )}
          {wip.length > sessionCount && (
            <button className="button" onClick={() => setSessionCount((n) => n + 12)}>
              Show more sessions ({wip.length - sessionCount})
            </button>
          )}
        </details>
      )}
      {confirm && selected && (
        <Dialog
          title="Apply this statement?"
          labelId="statement-confirm-title"
          onClose={() => setConfirm(false)}
        >
          <div className="panel-body">
            <p>{changesSentence(matches, conversions, added, "present")}</p>
            <p>
              {selected.statement!.kind === "bank" ? "Closing balance" : "Total due"}{" "}
              {amount(selected.statement!.totalDue, selected.statement!.account)} ·{" "}
              {plural(selected.statement!.rows.length, "row")}.
            </p>
            <div className="statement-apply-message">
              <p>
                {selected.opening && (
                  <>
                    The account starts with an opening balance of{" "}
                    {amount(selected.opening.postings[0].amount, selected.statement!.account)} on{" "}
                    {when(selected.opening.date)}.{" "}
                  </>
                )}
                The statement and summary will be filed together with these changes after all ledger
                checks pass.
              </p>
              <ActionFeedback
                scope="statement"
                path={`statements/${selected.id}/apply`}
                onRetry={(item) =>
                  void act(async () => {
                    const result = await retryWrite(item.id);
                    if (writeSnapshot().find((value) => value.id === item.id)?.state !== "saved")
                      return;
                    saved(result as StatementSession);
                    if (active.current && selectedId.current === selected!.id) setConfirm(false);
                  })
                }
              />
            </div>
            <div className="statement-actions">
              <button className="button" onClick={() => setConfirm(false)}>
                Back to checklist
              </button>
              <button
                className="button primary"
                disabled={busy || !!left || pending || !!waitReason}
                onClick={() => {
                  cancelledNotices.current.delete(selected.id);
                  confirmedCancellations.current.delete(selected.id);
                  void act(async () => {
                    const result = await apiS.apply(selected.id, confirm);
                    saved(result);
                    if (active.current && selectedId.current === selected.id) {
                      setConfirm(false);
                      announce("Statement applied.");
                    }
                  });
                }}
              >
                Apply statement
              </button>
            </div>
          </div>
        </Dialog>
      )}
    </section>
  );
}
