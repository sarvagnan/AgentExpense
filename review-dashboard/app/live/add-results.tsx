import { MatchButton, ForecastMatches } from "../payment-match";
import { memo, useEffect, useMemo, useRef, useState } from "react";
import { dashboard, dataStatus } from "../data";
import { announce, money, useQueryState, EntryLink, Icon } from "../ui";
import { failureText, ruleQuestionText } from "./plain-text";
import { plainReason } from "../first-run-state";
import { ruleHref } from "../entry-links";
import { api, type Draft, isRemoved, isStopped } from "./api";
import {
  isStoppedReading,
  statementsApi,
  statementCaption,
  statementHref,
  filedHref,
  type StatementQueueItem,
} from "./statements-api";
import { readVisit, type VisitResult } from "./add-visit";
import { RuleSaved } from "./rule-saved";
import ReceiptReading from "./receipt-reading";
import { TransactionDetails } from "../dashboard";
import type { LiveDrafts } from "./use-drafts";
export function draftStatus(d: Draft) {
  return d.receipt_reading?.state === "question"
    ? "Needs an answer"
    : d.state === "added"
      ? d.result?.outcome === "not_expense"
        ? "Not an expense"
        : d.result?.outcome === "bill"
          ? "Bill saved"
          : "Added"
      : d.state === "question"
        ? "Needs an answer"
        : isStopped(d)
          ? "Stopped"
          : d.state === "failed"
            ? "Failed"
            : "Working";
}
export function statementStatus(s: StatementQueueItem) {
  if (s.state === "saved") return "Saved";
  if (isStoppedReading(s)) return "Stopped";
  return s.state === "applied"
    ? "Applied"
    : ["found", "review"].includes(s.state)
      ? "Needs decisions"
      : s.state === "applying"
        ? "Applying"
        : s.state === "agent_waiting"
          ? "Waiting for agent"
          : s.state === "reading"
            ? "Reading"
            : s.state === "already_filed"
              ? "Already filed"
              : ["locked", "account_needed", "currency_mismatch"].includes(s.state)
                ? "Needs an answer"
                : "Failed";
}
export function useAddResults(live: LiveDrafts) {
  const [ids, setIds] = useState(readVisit),
    [saved, setSaved] = useState<Record<string, Draft | StatementQueueItem>>({});
  const statuses = useRef<Record<string, string>>({}),
    initialIds = useRef(new Set(ids.map((x) => x.id)));
  useEffect(() => {
    const update = () => {
      const visit = readVisit();
      const keep = new Set(visit.map((item) => item.id));
      setSaved((old) => Object.fromEntries(Object.entries(old).filter(([id]) => keep.has(id))));
      for (const id of Object.keys(statuses.current))
        if (!keep.has(id)) delete statuses.current[id];
      setIds(visit);
    };
    const acknowledge = (event: Event) => {
      const detail = (event as CustomEvent<{ path: string; result?: Draft }>).detail,
        draft = detail?.result;
      if (
        draft?.state === "added" &&
        [`drafts/${draft.id}/usual`, `drafts/${draft.id}/bill`].includes(detail.path)
      )
        setSaved((old) => ({ ...old, [draft.id]: draft }));
    };
    window.addEventListener("add-results-changed", update);
    window.addEventListener("direct-write-saved", acknowledge);
    return () => {
      window.removeEventListener("add-results-changed", update);
      window.removeEventListener("direct-write-saved", acknowledge);
    };
  }, []);
  useEffect(() => {
    if (live.online === false) return;
    // A session leaving Queue needs a final detail read. Its next poll can
    // be a 304 with identical references, so retry only the failed lookup.
    const controller = new AbortController();
    const { signal } = controller;
    const retry = new Set<VisitResult>();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const retryFailed = () => {
      if (document.hidden || signal.aborted) return;
      for (const item of retry) {
        retry.delete(item);
        void read(item, false);
      }
    };
    async function read(item: VisitResult, automatic: boolean) {
      const { id } = item;
      if (isRemoved(id) || live.drafts.some((d) => d.id === id && d.trashed_at)) return;
      try {
        const value =
          item.type === "draft"
            ? await api.get(id, signal)
            : (live.statements.find((s) => s.id === id) ??
              statementCaption(await statementsApi.get(id, signal)));
        if (signal.aborted) return;
        setSaved((old) =>
          hasPaymentReceipt(old[id]) && value.state !== "added" ? old : { ...old, [id]: value },
        );
      } catch (error) {
        if (signal.aborted || (error as { status?: number })?.status === 404) return;
        retry.add(item);
        if (automatic) {
          clearTimeout(timer);
          timer = setTimeout(retryFailed, 2000);
        }
      }
    }
    for (const item of ids) void read(item, true);
    window.addEventListener("focus", retryFailed);
    return () => {
      controller.abort();
      clearTimeout(timer);
      window.removeEventListener("focus", retryFailed);
    };
  }, [ids, live.drafts, live.statements, live.online]);
  const rows = useMemo(
    () =>
      ids
        .map((item) => {
          const found = saved[item.id];
          if (item.type === "statement")
            return { ...item, value: live.statements.find((s) => s.id === item.id) || found };
          const listed = live.drafts.find((d) => d.id === item.id);
          // The Queue list may still show the draft before it was sent, or before its save was
          // acknowledged.
          const behind =
            !listed?.trashed_at &&
            (listed?.state === "editing" ||
              (hasPaymentReceipt(found) && listed?.state !== "added"));
          return { ...item, value: behind && found ? found : listed || found };
        })
        .filter(
          (item): item is VisitResult & { value: Draft | StatementQueueItem } => !!item.value,
        ),
    [ids, saved, live.drafts, live.statements],
  );
  useEffect(() => {
    for (const row of rows) {
      const status =
        row.type === "draft"
          ? draftStatus(row.value as Draft)
          : statementStatus(row.value as StatementQueueItem);
      const old = statuses.current[row.id];
      if (
        (old && old !== status) ||
        (!old &&
          !initialIds.current.has(row.id) &&
          ["Added", "Applied", "Needs an answer", "Needs decisions"].includes(status))
      )
        announce(
          `${status}: ${row.type === "draft" ? (row.value as Draft).result?.description || (row.value as Draft).text : (row.value as StatementQueueItem).original_name}`,
        );
      statuses.current[row.id] = status;
    }
  }, [rows]);
  const transactions = dashboard?.transactions,
    stale = dataStatus?.data_stale;
  const removed = rows
    .filter((row) => isRemoved(row.id))
    .map((row) => row.id)
    .join(",");
  return useMemo(
    () =>
      rows.filter((row) => {
        if (isRemoved(row.id) || (row.value as Draft).trashed_at) return false;
        const entryId = row.type === "draft" ? (row.value as Draft).result?.entry_id : undefined;
        return (
          !entryId ||
          stale ||
          !transactions ||
          transactions.some((entry) => entry.storeId === entryId || entry.id === entryId)
        );
      }),
    [rows, removed, stale, transactions],
  );
}
const hasPaymentReceipt = (value: Draft | StatementQueueItem | undefined) =>
  value?.state === "added" && (!!value.result?.usual_payment || value.result?.outcome === "bill");
export const AddResults = memo(function AddResults({
  live,
  rows,
}: {
  live: LiveDrafts;
  rows: ReturnType<typeof useAddResults>;
}) {
  const [selected, setSelected] = useQueryState("entry", "");
  const entry = selected
    ? dashboard.transactions.find((e) => e.id === selected || e.storeId === selected)
    : undefined;
  const details = entry && (
    <TransactionDetails transaction={entry} onClose={() => setSelected("")} />
  );
  // Open entry in a new tab starts without this visit's results.
  if (!rows.length) return details || null;
  return (
    <section className="just-added" aria-labelledby="just-added-title">
      <h2 id="just-added-title">Just added</h2>
      <div className="just-added-rows">
        {rows.map((row) => (
          <ResultRow
            key={row.id}
            type={row.type}
            value={row.value}
            live={live}
            onOpen={(id) => setSelected(id)}
          />
        ))}
      </div>
      {details}
      <footer>
        <a href={`${import.meta.env.BASE_URL}queue/`}>Questions and work in Queue</a>
      </footer>
    </section>
  );
});
const queueHref = (id: string) => `${import.meta.env.BASE_URL}queue/?draft=${id}`;
/** "18.60 USD" → the app's currency format; account paths → their labels. */
export function resultFacts(r: NonNullable<Draft["result"]>) {
  const total =
    r.total?.replace(/(-?\d+(?:\.\d+)?) ([A-Z]{3})/g, (all, amount, code) =>
      dashboard.meta.currencyMinorUnits?.[code] !== undefined ? money(Number(amount), code) : all,
    ) || "";
  const account = r.payment_account
    ? Object.entries(dashboard.meta.accounts).reduce(
        (text, [path, meta]) => text.replaceAll(path, meta.label || path.split(":").at(-1) || path),
        r.payment_account,
      )
    : "";
  return { total, account };
}
const statusKind = (status: string) =>
  ["Added", "Bill saved", "Applied"].includes(status)
    ? "done"
    : ["Needs an answer", "Needs decisions", "Failed"].includes(status)
      ? "attention"
      : ["Not an expense", "Saved", "Stopped"].includes(status)
        ? "quiet"
        : "working";
function Summary({ title, status }: { title: string; status: string }) {
  return (
    <div className="result-summary">
      <h3>{title}</h3>
      <span className={`result-status status-${statusKind(status)}`}>{status}</span>
    </div>
  );
}
function ResultRow({
  type,
  value,
  live,
  onOpen,
}: {
  onOpen: (id: string) => void;
  type: VisitResult["type"];
  value: Draft | StatementQueueItem;
  live: LiveDrafts;
}) {
  const [more, setMore] = useState(false),
    [error, setError] = useState("");
  if (type === "statement") {
    const s = value as StatementQueueItem,
      status = statementStatus(s),
      [reason, detail] = plainReason(s.error || "");
    const href =
      s.state === "applied" && s.statement
        ? filedHref(s.statement.periodEnd, s.statement.account)
        : statementHref(s.id);
    return (
      <article className="just-added-row" data-result-id={s.id}>
        <Summary title={s.original_name} status={status} />
        {s.statement && (
          <p className="result-meta">
            {s.statement.accountLabel} · {s.statement.currency}
          </p>
        )}
        {s.error && (
          <p className="result-note">
            {reason}
            {detail && (
              <>
                {" "}
                <button className="text-button" aria-expanded={more} onClick={() => setMore(!more)}>
                  {more ? "Less" : "Details"}
                </button>
              </>
            )}
          </p>
        )}
        {more && detail && <p className="result-detail">{detail}</p>}
        {["wrong_file", "couldnt_read"].includes(s.state) && (
          <button
            className="button"
            onClick={() =>
              void statementsApi.retry(s.id).then(
                () => live.refresh(),
                (e) => setError((e as Error).message),
              )
            }
          >
            Retry reading
          </button>
        )}
        {error && <p className="live-error">{error}</p>}
        {status === "Reading" && (
          <p className="result-meta">No rows have been applied. You can keep adding.</p>
        )}
        {status === "Needs decisions" && (
          <p className="result-meta">Settle its rows in Queue before applying.</p>
        )}
        <a className="result-link" href={href}>
          {s.state === "applied"
            ? "View the filed statement"
            : status === "Needs decisions"
              ? "Decide in Queue"
              : "Open in Queue"}
          <Icon name="chevron-right" />
        </a>
      </article>
    );
  }
  const d = value as Draft,
    status = draftStatus(d),
    r = d.result,
    facts = r ? resultFacts(r) : { total: "", account: "" };
  const expenses =
    d.proposal?.entry?.postings.filter((p) => p.account.startsWith("Expenses:")) || [];
  const planned =
    r?.usual_payment?.estimated &&
    expenses.length === 1 &&
    expenses[0].cost &&
    expenses[0].cost.commodity !== expenses[0].commodity
      ? expenses[0]
      : null;
  const total =
    planned && facts.total
      ? `${money(Number(planned.amount), planned.commodity)} (${facts.total} planned)`
      : facts.total;
  const title =
    (r?.description || d.text || "Expense with an attachment") + (total ? ` · ${total}` : "");
  // The saved entry link comes first so it stays above the phone save bar; receipt and rule lines stay together below it.
  const savedEntry = r?.entry_id
    ? dashboard.transactions.find(
        (entry) => entry.id === r.entry_id || entry.storeId === r.entry_id,
      )
    : undefined;
  const entryReady = !!savedEntry;
  const entryLink = r?.entry_id && (
    <EntryLink
      className="result-link"
      aria-disabled={!entryReady || undefined}
      entryId={r.entry_id}
      onOpen={() => {
        if (entryReady) onOpen(r.entry_id!);
      }}
    >
      Open entry
      <Icon name="chevron-right" />
    </EntryLink>
  );
  const followupLink =
    status === "Bill saved" ? (
      r?.rule_id ? (
        <a className="result-link" href={ruleHref(r.rule_id)}>
          Open the rule’s bill
          <Icon name="chevron-right" />
        </a>
      ) : null
    ) : status === "Needs an answer" && !d.receipt_reading ? (
      <a className="result-link" href={queueHref(d.id)}>
        {ruleQuestionText(d.questions.at(-1)?.question || "Answer in Queue")}
        <Icon name="chevron-right" />
      </a>
    ) : status === "Failed" || status === "Stopped" ? (
      <a className="result-link" href={queueHref(d.id)}>
        Retry in Queue
        <Icon name="chevron-right" />
      </a>
    ) : status === "Working" ? (
      <a className="result-link" href={queueHref(d.id)}>
        Open in Queue
        <Icon name="chevron-right" />
      </a>
    ) : null;
  return (
    <article className="just-added-row" data-result-id={d.id}>
      <Summary title={title} status={status} />
      {facts.account && status !== "Not an expense" && (
        <p className="result-meta">
          {status === "Bill saved" ? "Bill for" : "Paid with"} {facts.account}
        </p>
      )}
      {status === "Not an expense" && (
        <p className="result-note">{r?.explanation || "Nothing was added."}</p>
      )}
      {(status === "Failed" || status === "Stopped") && (
        <p className="result-note">
          Your words and files are kept.
          {failureText(d.error) && (
            <>
              {" "}
              <button className="text-button" aria-expanded={more} onClick={() => setMore(!more)}>
                {more ? "Less" : "More"}
              </button>
            </>
          )}
        </p>
      )}
      {status === "Working" && (
        <p className="result-meta">
          {d.usual_payment || d.bill_request
            ? "It is being saved. You can keep adding."
            : d.state === "editing"
              ? // The page still has the copy from before it was sent.
                "Sent. You can keep adding."
              : "The agent is working on it. You can keep adding."}
        </p>
      )}
      {entryLink && <div>{entryLink}</div>}
      {live.online &&
        r?.entry_id &&
        savedEntry?.kind === "Reimbursement" &&
        !savedEntry.reimbursementGroup && <MatchButton target={r.entry_id} />}
      {live.online && r?.entry_id && savedEntry?.kind === "Expense" && (
        <ForecastMatches payment={r.entry_id} />
      )}
      {d.receipt_reading && <ReceiptReading draft={d} onAction={live.refresh} compact />}
      {d.receipt_reading?.state !== "question" && <RuleSaved draft={d} online={live.online} />}
      {status !== "Failed" && status !== "Not an expense" && r?.explanation && (
        <button className="text-button" aria-expanded={more} onClick={() => setMore(!more)}>
          {more ? "Less" : "More"}
        </button>
      )}
      {more && <p className="result-detail">{status === "Failed" ? d.error : r?.explanation}</p>}
      {error && <p className="live-error">{error}</p>}
      {!entryLink && followupLink}
      {d.statement_file && !d.handover_session && (
        <button
          className="button"
          onClick={() =>
            void statementsApi.handover(d.id).then(
              () => live.refresh(),
              (e) => setError((e as Error).message),
            )
          }
        >
          Continue as statement
        </button>
      )}
    </article>
  );
}
