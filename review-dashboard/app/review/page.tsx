import { retryWrite, writeSnapshot, type DirectWrite } from "../live/direct-writes";
import { useActionGuard } from "../live/interaction";
import { ActionFeedback, PendingLabel } from "../live/pending-actions";
import { useEffect, useRef, useState } from "react";
import { dashboard, reloadData } from "../data";
import { reviewKeys } from "../../scripts/account-metadata.mjs";
import { Dialog, Icon, PageHeader, dayLabel, evidenceHref, EvidenceName } from "../ui";
import { commodityAmount } from "../../scripts/formatting.mjs";
import { formatTimestamp } from "../date-time";
import {
  postReview,
  requestId,
  type Decision,
  type Entry,
  type Item,
  type History,
  type Preview,
  type ReviewChange,
  type Snapshot,
  type useReview,
} from "./api";
import "../styles/server-review.css";
import { ReviewEvents } from "./weekly-history";
import { WeeklyReview } from "./weekly";
import type { LiveDrafts } from "../live/use-drafts";
import { hasExtension } from "../../scripts/ledger-modules.mjs";
import FuelLog from "./fuel-log";
import { reviewExportRows } from "../../scripts/review-export.mjs";

type Draft = { account: string; label: string; notes: string; version?: string };
type Action = {
  statement_id?: string;
  row_serial?: string;
  request_id: string;
  action: string;
  entry_id?: string;
  other_id?: string;
  versions?: Record<string, string>;
  decision?: Decision;
  undoes?: string;
  payload?: unknown;
  preview_token?: string;
};
type Export = {
  reviewVersion: number;
  transactions: (Omit<Partial<Entry>, "amount" | "signedAmount"> & {
    id: string;
    storeId?: string;
    amount?: number;
    signedAmount?: number;
    decision: Decision;
  })[];
  unmatched?: Record<string, Decision>;
  drafts?: Record<string, Draft>;
};
const blank: Draft = { account: "", label: "", notes: "" };
function read<T>(key: string, fallback: T): T {
  try {
    return JSON.parse(localStorage.getItem(key) || "null") || fallback;
  } catch {
    return fallback;
  }
}
function downloadFile(content: string, type: string, name: string) {
  const url = URL.createObjectURL(new Blob([content], { type }));
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  link.click();
  URL.revokeObjectURL(url);
}
function saveFile(value: unknown) {
  downloadFile(JSON.stringify(value, null, 2), "application/json", "expense-review-decisions.json");
}
const storedDecision = (id: string, decisions: Record<string, Decision>) =>
  decisions[id] || decisions[id.match(/^([0-9a-f]{16})-[A-Z]{3}$/)?.[1] || ""];
const decisionEqual = (a: Decision | undefined, b: Decision) =>
  !!a &&
  ["status", "account", "label", "notes"].every(
    (k) => a[k as keyof Decision] === b[k as keyof Decision],
  );
const entryMoney = (entry: Entry) =>
  Object.entries(entry.amounts || { [entry.currency]: entry.amount })
    .map(([currency, amount]) => commodityAmount(Number(amount), currency))
    .join(" + ");
function EntryIdentity({ entry, detail }: { entry: Entry; detail?: string }) {
  return (
    <>
      <div className="review-entry-heading">
        <strong>{entry.description}</strong>
        <span className="money">{entryMoney(entry)}</span>
      </div>
      <p className="review-entry-meta">
        {dayLabel(entry.date)} · {entry.accountLabel} ·{" "}
        {detail ||
          (entry.statement ? "Statement" : entry.sources.length ? "Receipt" : "Ledger entry")}
      </p>
    </>
  );
}
/** The saved outcome of a Review action, shown as a success notice rather than a plain line. */
const reviewDone = (text: string) =>
  /^(Marked as separate|Separation undone|Same expense settled|Marked for follow-up|Saved decisions moved|Review saved to the ledger)/.test(
    text,
  );
export default function Review({
  live,
  agent,
  foreground,
  section,
  setSection,
}: {
  live: ReturnType<typeof useReview>;
  agent: LiveDrafts["agent"];
  foreground: boolean;
  section: string;
  setSection: (section: string) => void;
}) {
  const active = section === "weekly" || section === "history" ? section : "entries";
  const page = useRef<HTMLElement>(null);
  useEffect(() => {
    const node = page.current,
      scroller = document.scrollingElement;
    if (active !== "entries" || !node || !scroller) return;
    // A removed card can shorten the document past the current scroll position.
    // Keep just enough room below the entries for that position to stay reachable.
    const keepScrollReachable = () => {
      const { scrollTop, scrollHeight, clientHeight } = scroller;
      if (scrollTop <= 0) {
        node.style.removeProperty("min-block-size");
        return;
      }
      const remainingScroll = Math.max(0, scrollHeight - clientHeight - scrollTop);
      const minimum = Math.max(0, node.getBoundingClientRect().height - remainingScroll);
      node.style.minBlockSize = `${minimum}px`;
    };
    keepScrollReachable();
    window.addEventListener("scroll", keepScrollReachable, { passive: true });
    window.addEventListener("resize", keepScrollReachable);
    return () => {
      window.removeEventListener("scroll", keepScrollReachable);
      window.removeEventListener("resize", keepScrollReachable);
      node.style.removeProperty("min-block-size");
    };
  }, [active]);
  return (
    <section className="page server-review" ref={page}>
      <PageHeader title="Review" />
      <nav className="review-sections" aria-label="Review sections">
        <button
          type="button"
          className="button"
          aria-current={active === "entries" ? "page" : undefined}
          onClick={() => setSection("entries")}
        >
          Entries for review
        </button>
        <button
          type="button"
          className="button"
          aria-current={active === "weekly" ? "page" : undefined}
          onClick={() => setSection("weekly")}
        >
          Weekly review
        </button>
        <button
          type="button"
          className="button"
          aria-current={active === "history" ? "page" : undefined}
          onClick={() => setSection("history")}
        >
          Change history
        </button>
      </nav>
      {active === "weekly" ? (
        <WeeklyReview agent={agent} foreground={foreground} />
      ) : active === "history" ? (
        <section className="server-review-content panel panel-body review-history">
          <h2>Change history</h2>
          {live.ledgerBusy && live.data && (
            <p className="live-notice" role="status">
              {live.error}
            </p>
          )}
          {live.data ? (
            <ReviewChanges data={live.data} />
          ) : (
            <p role={live.error && !live.ledgerBusy ? "alert" : "status"}>
              {live.error || "Loading history…"}
            </p>
          )}
        </section>
      ) : (
        <EntryReview live={live} />
      )}
    </section>
  );
}
function ReviewChanges({ data }: { data: Snapshot }) {
  return (
    <>
      {!!data.weekly_history?.length && <ReviewEvents items={data.weekly_history} />}{" "}
      {data.history.length === 0 ? (
        data.weekly_history?.length ? null : (
          <p className="live-hint">No review changes yet.</p>
        )
      ) : (
        data.history.map((h) => (
          <div key={h.id}>
            <strong>
              {h.action === "undo-separate"
                ? "Separation undone"
                : h.action === "separate"
                  ? "Marked as separate"
                  : h.action === "merge"
                    ? "Same expense settled"
                    : h.action === "import"
                      ? "Imported decisions"
                      : h.action === "followup"
                        ? "Follow-up recorded"
                        : "Review saved"}
            </strong>
            <span className="live-hint"> · {formatTimestamp(h.time)}</span>
            {h.changes.map((c, i) => (
              <p key={i}>
                {data.entries[c.kept_id || c.entry_id]?.description || "Reviewed entry"}
                {c.decision?.notes ? ` · ${c.decision.notes}` : ""}
              </p>
            ))}
          </div>
        ))
      )}
    </>
  );
}
export function EntryReview({ live }: { live: ReturnType<typeof useReview> }) {
  const { data, error, ledgerBusy, refresh } = live;
  const guard = useActionGuard();
  const entryForId = (id: string) =>
    data && Object.hasOwn(data.entries, id) ? data.entries[id] : undefined;
  const keys = reviewKeys(dashboard.meta.ledger),
    outboxKey = keys.decisions + ":outbox";
  const [drafts, setDrafts] = useState<Record<string, Draft>>(() => read(keys.drafts, {}));
  const [acknowledgedDraft, setAcknowledgedDraft] = useState<{ id: string; value: Draft } | null>(
    null,
  );
  const [legacy, setLegacy] = useState<Record<string, Decision>>(() => read(keys.decisions, {}));
  const [outbox, setOutbox] = useState<Action | null>(() => read(outboxKey, null));
  const [recoveredRequest] = useState(() => read<Action | null>(outboxKey, null)?.request_id);
  const [storageError, setStorageError] = useState("");
  const [selected, setSelected] = useState<Entry | null>(null),
    [busy, setBusy] = useState(false),
    [notice, setNotice] = useState(""),
    [noticeFor, setNoticeFor] = useState<string | null>(null);
  const [showAll, setShowAll] = useState(false),
    [merge, setMerge] = useState<Item | null>(null),
    [settled, setSettled] = useState<{
      entry: Entry;
      removed: Entry;
      sources: string[];
      notes: string[];
    } | null>(null);
  const [preview, setPreview] = useState<{
    payload: Export;
    result: Preview;
    local: boolean;
  } | null>(null);
  const [later, setLater] = useState(() => read(keys.decisions + ":later", false));
  const [fuelOpen, setFuelOpen] = useState(false);
  const file = useRef<HTMLInputElement>(null);
  const persist = (key: string, value: unknown) => {
    try {
      if (value === null) localStorage.removeItem(key);
      else localStorage.setItem(key, JSON.stringify(value));
      setStorageError("");
      return true;
    } catch {
      setStorageError(
        "This browser could not keep the recovery copy. Export your work before leaving.",
      );
      return false;
    }
  };
  const pendingLegacy = Object.entries(legacy)
    .filter(([, d]) => d && ["resolved", "followup"].includes(d.status))
    .filter(([id, d]) => !decisionEqual(storedDecision(id, data?.decisions || {}), d));
  const exportPayload = (): Export => {
    const waiting = new Set(data?.items.flatMap((item) => item.entries.map((e) => e.id)) || []);
    for (const id of Object.keys(data?.decisions || {})) waiting.add(id);
    for (const id of Object.keys(legacy))
      waiting.add(id.match(/^([0-9a-f]{16})-[A-Z]{3}$/)?.[1] || id);
    const entries = Object.fromEntries(
      Object.entries(data?.export_entries || data?.entries || {}).filter(([id]) => waiting.has(id)),
    );
    const transactions = reviewExportRows(entries, data?.decisions || {}, legacy);
    const known = new Set(transactions.map((row: { id: string }) => row.id));
    return {
      reviewVersion: 2,
      transactions,
      unmatched: Object.fromEntries(
        Object.entries(legacy).filter(([id]) => !known.has(id) && !entryForId(id)),
      ),
      drafts,
    };
  };
  const exportCsv = () => {
    const headers = [
      "id",
      "date",
      "description",
      "amount",
      "currency",
      "kind",
      "source",
      "source_reference",
      "current_account",
      "review_status",
      "chosen_account",
      "label",
      "notes",
    ];
    const rows = exportPayload().transactions.map((e) => [
      e.id,
      e.originalDate,
      e.description,
      e.signedAmount,
      e.currency,
      e.kind,
      e.source,
      e.sourceReference,
      e.currentAccount,
      e.decision.status,
      e.decision.account,
      e.decision.label,
      e.decision.notes,
    ]);
    const cell = (v: unknown) => '"' + String(v ?? "").replaceAll('"', '""') + '"';
    downloadFile(
      [headers, ...rows].map((row) => row.map(cell).join(",")).join("\n"),
      "text/csv;charset=utf-8",
      "expense-review-decisions.csv",
    );
  };
  const exportWork = () =>
    saveFile({
      ...exportPayload(),
      exportedAt: new Date().toISOString(),
      sourceLedger: "data/expenses/*.json",
      recovery: { request: outbox },
    });
  useEffect(() => {
    const warn = (e: BeforeUnloadEvent) => {
      if (storageError && (Object.keys(drafts).length || outbox)) {
        e.preventDefault();
        e.returnValue = "";
      }
    };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [storageError, drafts, outbox]);
  const stagePreview = async (payload: Export, local = false) => {
    setBusy(true);
    try {
      const result = await postReview<Preview>("import-preview", payload);
      setPreview({ payload, result, local });
      setNotice("");
    } catch (e) {
      setNotice((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const adoptDrafts = (payload: Export) => {
    const imported = payload.drafts || {};
    const next = { ...imported, ...drafts };
    let skipped = 0;
    for (const [id, value] of Object.entries(imported))
      if (
        drafts[id] &&
        ["account", "label", "notes"].some(
          (key) => drafts[id][key as keyof Draft] !== value[key as keyof Draft],
        )
      )
        skipped++;
    for (const [id, value] of Object.entries(next)) {
      const entry = entryForId(id);
      if (!value.version && entry) next[id] = { ...value, version: entry.version };
    }
    setDrafts(next);
    persist(keys.drafts, next);
    return skipped;
  };
  const restoreDrafts = () => {
    if (!preview) return;
    const skipped = adoptDrafts(preview.payload);
    setPreview(null);
    setNotice(
      `Unsent edits restored in this browser. Review them before saving to the ledger.${skipped ? ` ${skipped} differing local edits were kept.` : ""}`,
    );
  };
  const latestDrafts = useRef(drafts),
    latestSelected = useRef(selected);
  latestDrafts.current = drafts;
  latestSelected.current = selected;
  const latestOutbox = useRef(outbox);
  latestOutbox.current = outbox;
  useEffect(() => {
    const complete = (event: Event) => {
      const detail = (event as CustomEvent<{ path: string; body: string }>).detail,
        action = latestOutbox.current;
      if (detail?.path !== "review/actions" || !action || JSON.stringify(action) !== detail.body)
        return;
      setOutbox(null);
      persist(outboxKey, null);
      setNoticeFor(action.entry_id || null);
      setNotice("Review saved to the ledger.");
      void refresh();
    };
    window.addEventListener("direct-write-saved", complete);
    return () => window.removeEventListener("direct-write-saved", complete);
  }, []);
  const run = async (action: Action, retry?: DirectWrite) => {
    const actionNotice = (text: string) => {
      setNoticeFor(action.entry_id || null);
      setNotice(text);
    };
    const ticket = guard.begin(),
      submitted =
        action.entry_id &&
        (!action.decision ||
          ["account", "label", "notes"].every(
            (key) =>
              (latestDrafts.current[action.entry_id!]?.[key as keyof Draft] || "") ===
              (action.decision?.[key as keyof typeof action.decision] || ""),
          ))
          ? latestDrafts.current[action.entry_id]
          : undefined;
    setBusy(true);
    actionNotice("");
    setOutbox(action);
    persist(outboxKey, action);
    try {
      const result = (retry ? await retryWrite(retry.id) : await postReview("actions", action)) as {
        audit_id: string;
        changes?: ReviewChange[];
      };
      if (retry && writeSnapshot().find((value) => value.id === retry.id)?.state !== "saved")
        return;
      setOutbox(null);
      persist(outboxKey, null);
      if (action.entry_id && ["resolve", "followup"].includes(action.action)) {
        if (JSON.stringify(latestDrafts.current[action.entry_id]) === JSON.stringify(submitted)) {
          if (submitted && latestSelected.current?.id === action.entry_id)
            setAcknowledgedDraft({
              id: action.entry_id,
              value: {
                ...submitted,
                version:
                  result.changes?.find((change) => change.entry_id === action.entry_id)
                    ?.after_version || submitted.version,
              },
            });
          const next = { ...latestDrafts.current };
          delete next[action.entry_id];
          setDrafts(next);
          persist(keys.drafts, next);
          if (guard.unchanged(ticket) && latestSelected.current?.id === action.entry_id)
            setSelected(null);
        }
      }
      if (action.action === "import") {
        adoptDrafts(action.payload as Export);
        setPreview(null);
      }
      if (action.action === "merge" && merge) {
        const kept = merge.entries.find((e) => e.id === merge.kept_id)!;
        const removed = merge.entries.find((e) => e.id !== kept.id)!;
        setSettled({ entry: kept, removed, sources: removed.sources, notes: removed.notes });
        setMerge(null);
      }
      const state = await refresh();
      if (action.action === "import" && preview?.local && state) {
        const next = { ...legacy };
        for (const [id, decision] of pendingLegacy)
          if (decisionEqual(storedDecision(id, state.decisions), decision)) delete next[id];
        setLegacy(next);
        persist(keys.decisions, next);
      }

      actionNotice(
        action.action === "separate"
          ? "Marked as separate."
          : action.action === "undo-separate"
            ? "Separation undone."
            : action.action === "merge"
              ? "Same expense settled. Receipt and notes moved."
              : action.action === "followup"
                ? "Marked for follow-up. It stays in Review."
                : action.action === "import"
                  ? "Saved decisions moved into the ledger."
                  : "Review saved to the ledger.",
      );
      void reloadData().catch(() =>
        actionNotice("Review saved. The viewing data could not refresh; reload to try again."),
      );
    } catch (e) {
      actionNotice((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const pairAction = (item: Item, action: string) =>
    run({
      request_id: requestId(),
      action,
      entry_id: item.entries[0].id,
      other_id: item.entries[1].id,
      versions: Object.fromEntries(item.entries.map((e) => [e.id, e.version])),
    });

  const edit = (patch: Partial<Draft>) => {
    if (!selected) return;
    const next = {
      ...drafts,
      [selected.id]: {
        ...blank,
        ...(data?.decisions[selected.id] || {}),
        ...(acknowledgedDraft?.id === selected.id ? acknowledgedDraft.value : {}),
        ...drafts[selected.id],
        version:
          drafts[selected.id]?.version ||
          (acknowledgedDraft?.id === selected.id ? acknowledgedDraft.value.version : undefined) ||
          selected.version,
        ...patch,
      },
    };
    latestDrafts.current = next;
    setDrafts(next);
    persist(keys.drafts, next);
  };
  const draft = selected
    ? drafts[selected.id] ||
      (acknowledgedDraft?.id === selected.id ? acknowledgedDraft.value : null) ||
      data?.decisions[selected.id] ||
      blank
    : blank;
  const saveDecision = (action: "resolve" | "followup") => {
    if (!selected) return;
    void run({
      request_id: requestId(),
      action,
      entry_id: selected.id,
      versions: {
        [selected.id]:
          drafts[selected.id]?.version ||
          (acknowledgedDraft?.id === selected.id ? acknowledgedDraft.value.version : undefined) ||
          selected.version,
      },
      decision: {
        status: action === "resolve" ? "resolved" : "followup",
        account: draft.account,
        label: draft.label,
        notes: draft.notes,
        updatedAt: new Date().toISOString(),
      },
    });
  };
  const open = (entry: Entry) => {
    setAcknowledgedDraft(null);
    setSelected(entry);
    setNoticeFor(entry.id);
    setNotice("");
  };
  if (!data)
    return (
      <div className="panel empty">
        <p role={error && !ledgerBusy ? "alert" : "status"}>{error || "Loading review…"}</p>
        {error && !ledgerBusy && (
          <button className="button" onClick={() => void refresh()}>
            Retry
          </button>
        )}
      </div>
    );
  const important = data.items.filter((i) => i.important),
    ordinary = data.items.filter((i) => !i.important);
  const fresh =
    data.count === 0 &&
    data.history.length === 0 &&
    pendingLegacy.length === 0 &&
    Object.keys(drafts).length === 0 &&
    !outbox;
  const kept = merge?.entries.find((e) => e.id === merge.kept_id),
    removed = merge?.entries.find((e) => e.id !== merge.kept_id);
  const fuel = hasExtension(dashboard.meta.ledger, "fuel");
  return (
    <div
      {...guard.interaction}
      onDragOver={(e) => {
        if (e.dataTransfer.types.includes("Files")) e.preventDefault();
      }}
      onDrop={(e) => {
        e.preventDefault();
        const f = e.dataTransfer.files[0];
        if (f)
          void f
            .text()
            .then((t) => stagePreview(JSON.parse(t)))
            .catch(() => setNotice("Choose a JSON review export."));
      }}
    >
      <input
        ref={file}
        type="file"
        className="sr-only"
        tabIndex={-1}
        aria-label="Import review decisions"
        accept="application/json,.json"
        onChange={(e) => {
          const f = e.target.files?.[0];
          e.target.value = "";
          if (f)
            void f
              .text()
              .then((t) => stagePreview(JSON.parse(t)))
              .catch(() => setNotice("Choose a JSON review export."));
        }}
      />
      <div className="server-review-content">
        {(!fresh || fuel) && (
          <div className="review-tools">
            {!fresh && (
              <p className="review-count">
                {data.count} waiting ·{" "}
                {data.important ? `${data.important} important` : "none important"}
              </p>
            )}
            <div className="page-tools">
              {fuel && (
                <button className="button" onClick={() => setFuelOpen(true)}>
                  <Icon name="fuel" />
                  Fuel Log
                </button>
              )}
              {!fresh && (
                <>
                  <button className="button" onClick={exportWork}>
                    Export decisions
                  </button>
                  <button
                    className="button plain"
                    disabled={busy}
                    onClick={() => file.current?.click()}
                  >
                    Import
                  </button>
                </>
              )}
            </div>
          </div>
        )}
        {error &&
          (ledgerBusy ? (
            <p className="live-notice" role="status">
              {error}
            </p>
          ) : (
            <p className="message error" role="alert">
              {error}
              <button className="button" onClick={() => void refresh()}>
                Refresh
              </button>
            </p>
          ))}
        {storageError && (
          <p className="message error" role="alert">
            {storageError}
            <button className="button" onClick={exportWork}>
              Export recovery copy
            </button>
          </p>
        )}
        {pendingLegacy.length > 0 && !later && (
          <section className="panel review-recovery">
            <strong>Move {pendingLegacy.length} saved decisions into the ledger?</strong>
            <p>Your browser’s saved decisions can be previewed before they are applied.</p>
            <div className="review-action-row">
              <button
                className="button primary"
                disabled={busy}
                onClick={() => void stagePreview(exportPayload(), true)}
              >
                Preview saved decisions
              </button>
              <button
                className="button plain"
                onClick={() => {
                  setLater(true);
                  persist(keys.decisions + ":later", true);
                }}
              >
                Keep for later
              </button>
            </div>
          </section>
        )}
        {pendingLegacy.length > 0 && later && (
          <button className="button plain" onClick={() => void stagePreview(exportPayload(), true)}>
            Move {pendingLegacy.length} saved decisions…
          </button>
        )}
        {Object.keys(drafts).length > 0 && (
          <details className="review-recovery panel">
            <summary>{Object.keys(drafts).length} unsent edits in this browser</summary>
            {Object.keys(drafts).map((id) => (
              <div className="review-action-row" key={id}>
                <span>{entryForId(id)?.description || "Entry no longer in Review"}</span>
                {entryForId(id) && (
                  <button className="button" disabled={busy} onClick={() => open(entryForId(id)!)}>
                    Resume edits
                  </button>
                )}
                <button
                  className="button plain"
                  disabled={busy}
                  onClick={() => {
                    const next = { ...drafts };
                    delete next[id];
                    setDrafts(next);
                    persist(keys.drafts, next);
                  }}
                >
                  Discard edits
                </button>
              </div>
            ))}
          </details>
        )}
        {outbox && outbox.request_id === recoveredRequest && (
          <section className="panel review-recovery" aria-label="Unsent review">
            <strong>Unsent review decision</strong>
            <p>Your recovery copy is safe here. Retry sends the same request once.</p>
            <button className="button" disabled={busy} onClick={() => void run(outbox)}>
              Retry saved request
            </button>{" "}
            <button
              className="button plain"
              disabled={busy}
              onClick={() => {
                setOutbox(null);
                persist(outboxKey, null);
              }}
            >
              Discard saved request
            </button>
          </section>
        )}
        {settled && (
          <section className="panel review-settled">
            <div className="panel-header">
              <h2>Same expense settled</h2>
            </div>
            <div className="panel-body">
              <EntryIdentity entry={settled.entry} />
              <p>
                The kept {settled.entry.statement ? "statement" : "ledger"} entry now holds the
                other entry’s receipts and notes.
              </p>
              {settled.sources.map((s) => (
                <p key={s}>
                  Receipt: <EvidenceName path={s} />
                </p>
              ))}
              {settled.notes.map((n, i) => (
                <p key={i}>Note: “{n}”</p>
              ))}
              <p className="review-entry-meta">
                Removed: {settled.removed.description} · {dayLabel(settled.removed.date)} ·{" "}
                {entryMoney(settled.removed)} · {settled.removed.accountLabel}
              </p>
            </div>
          </section>
        )}
        {data.count === 0 && (
          <div className="panel empty viewing-empty">
            <Icon name="review" />
            <strong>Nothing to review.</strong>
            <p>
              Entries that need a second look will appear here. Add an expense whenever you’re
              ready.
            </p>
            <a className="button primary" href={`${import.meta.env.BASE_URL}add/`}>
              Add an expense
            </a>
          </div>
        )}
        {important.length > 0 && (
          <>
            <div className="review-section-title">
              <h2 className="review-important-title">Important</h2>
              <span className="count">{important.length}</span>
            </div>
            {important.map((item) => (
              <article key={item.id} className="panel review-card" data-kind={item.kind}>
                <div className="review-reason">
                  {["duplicate", "overlap"].includes(item.kind)
                    ? "Possible duplicate"
                    : item.reason}
                </div>
                {item.kind === "overlap" ? (
                  <>
                    <p>
                      {item.row?.description} · {item.row?.date}
                    </p>
                    <p>{item.reason} No second movement was booked.</p>
                    <div className="review-comparison">
                      {item.entries.map((entry) => (
                        <div key={entry.id}>
                          <EntryIdentity entry={entry} />
                          <button
                            className="button"
                            disabled={busy}
                            onClick={() =>
                              void run({
                                request_id: requestId(),
                                action: "acknowledge",
                                entry_id: entry.id,
                                statement_id: item.statement_id,
                                row_serial: item.row_serial,
                                versions: { [entry.id]: entry.version },
                              })
                            }
                          >
                            Use this ledger entry
                          </button>
                        </div>
                      ))}
                    </div>
                  </>
                ) : item.kind === "duplicate" ? (
                  <>
                    <div className="review-comparison">
                      {item.entries.map((entry, index) => (
                        <div key={entry.id}>
                          <p className="review-caption">
                            {index === 0 ? "Waiting for review" : "Other entry"}
                          </p>
                          <EntryIdentity entry={entry} />
                        </div>
                      ))}
                    </div>
                    <p className="review-match-reason">{item.reason}</p>
                    <div className="review-action-row">
                      <button
                        className="button"
                        disabled={busy}
                        onClick={() => {
                          setMerge(item);
                          setNotice("");
                        }}
                      >
                        Same expense
                      </button>
                      <button
                        className="button plain"
                        disabled={busy}
                        onClick={() => void pairAction(item, "separate")}
                      >
                        These are separate
                      </button>
                    </div>
                  </>
                ) : (
                  <>
                    <div className="review-doubt">
                      <EntryIdentity
                        entry={item.entries[0]}
                        detail={
                          item.added_at
                            ? `Added ${dayLabel(item.added_at.slice(0, 10))}`
                            : undefined
                        }
                      />
                      {item.doubts?.map((d, i) => (
                        <p key={i}>
                          <strong>Agent’s doubt:</strong> “{d}”
                        </p>
                      ))}
                    </div>
                    <div className="review-action-row">
                      <button
                        className="button"
                        disabled={busy}
                        onClick={() => open(item.entries[0])}
                      >
                        Choose a category
                      </button>
                      {item.entries[0].status !== "pending" && (
                        <button
                          className="button plain"
                          disabled={busy}
                          onClick={() =>
                            void run({
                              request_id: requestId(),
                              action: "acknowledge",
                              entry_id: item.entries[0].id,
                              versions: { [item.entries[0].id]: item.entries[0].version },
                            })
                          }
                        >
                          Looks right
                        </button>
                      )}
                    </div>
                  </>
                )}
              </article>
            ))}
          </>
        )}
        {ordinary.length > 0 && (
          <>
            <div className="review-section-title">
              <h2>{important.length ? "The rest" : "Waiting for review"}</h2>
              <span className="count">{ordinary.length}</span>
            </div>
            <section className="panel review-backlog">
              {(showAll ? ordinary : ordinary.slice(0, 3)).map((item) => {
                const entry = item.entries[0];
                return (
                  <div className="review-rest-row" key={item.id}>
                    <span className="review-date">{dayLabel(entry.date)}</span>
                    <div>
                      <strong>{entry.description}</strong>
                      <small>
                        {data.decisions[entry.id]?.status === "followup"
                          ? "Follow-up · " + data.decisions[entry.id].notes
                          : item.reason}
                      </small>
                    </div>
                    <span className="money">{entryMoney(entry)}</span>
                    <button className="button" onClick={() => open(entry)}>
                      Review
                    </button>
                  </div>
                );
              })}
              {ordinary.length > 3 && !showAll && (
                <div className="panel-body">
                  <p className="live-hint">Showing 3 of {ordinary.length} imported entries.</p>
                  <button className="button plain" onClick={() => setShowAll(true)}>
                    Show {ordinary.length - 3} more
                  </button>
                </div>
              )}
            </section>
          </>
        )}
        {!fresh && (
          <div className="review-footer-tools">
            <button className="button plain review-csv" onClick={exportCsv}>
              Export CSV
            </button>
          </div>
        )}
        <div className="review-list-feedback">
          <ActionFeedback
            scope="review"
            match={(item) => {
              const action = JSON.parse(item.body);
              return !selected && !merge && !preview && action.request_id === outbox?.request_id;
            }}
            onRetry={(item) => void run(JSON.parse(item.body), item)}
          />
          {notice &&
            (!selected || noticeFor === selected.id) &&
            !(settled && notice.startsWith("Same expense settled")) && (
              <div
                className={`live-notice review-notice${reviewDone(notice) ? " live-success" : ""}`}
                role="status"
              >
                <Icon name={reviewDone(notice) ? "check" : "alert"} />
                <p>{notice}</p>
              </div>
            )}
        </div>
      </div>
      {fuelOpen && (
        <Dialog title="Fuel Log" labelId="review-fuel-title" onClose={() => setFuelOpen(false)}>
          <FuelLog onClose={() => setFuelOpen(false)} />
        </Dialog>
      )}
      {selected && (
        <Dialog
          title={`Review ${selected.description}`}
          labelId="review-entry-title"
          onClose={() => setSelected(null)}
        >
          <form
            className="review-server-form"
            onSubmit={(e) => {
              e.preventDefault();
              saveDecision("resolve");
            }}
          >
            <EntryIdentity entry={selected} />
            <div className="review-evidence">
              {selected.sources.map((s) => (
                <p key={s}>
                  {evidenceHref(s) ? (
                    <a href={evidenceHref(s)!} target="_blank" rel="noopener">
                      <EvidenceName path={s} />
                    </a>
                  ) : (
                    <EvidenceName path={s} />
                  )}
                </p>
              ))}
            </div>
            <label>
              Ledger account
              <input
                aria-label="Ledger account"
                autoFocus
                className="field"
                list="review-account-options"
                value={draft.account}
                onChange={(e) => edit({ account: e.target.value })}
              />
            </label>
            <datalist id="review-account-options">
              {data.accounts.map((a) => (
                <option key={a} value={a} />
              ))}
            </datalist>
            <label>
              Label (optional)
              <input
                aria-label="Label (optional)"
                className="field"
                value={draft.label}
                onChange={(e) => edit({ label: e.target.value })}
              />
            </label>
            <label>
              Notes (optional)
              <textarea
                aria-label="Notes (optional)"
                className="field"
                rows={3}
                value={draft.notes}
                onChange={(e) => edit({ notes: e.target.value })}
              />
            </label>
            <p className="live-hint">
              {drafts[selected.id]
                ? "Unsent work is kept in this browser."
                : "Resolve saves the chosen account, label and notes to the ledger."}
            </p>
            <div className="action-error-slot">
              {notice && noticeFor === selected.id && <p role="status">{notice}</p>}
            </div>
            <ActionFeedback
              scope="review"
              match={(item) => {
                const action = JSON.parse(item.body);
                return (
                  action.request_id === outbox?.request_id &&
                  (!selected || action.entry_id === selected.id)
                );
              }}
              onRetry={(item) => void run(JSON.parse(item.body), item)}
            />
            <div className="review-action-row">
              <button type="button" className="button plain" onClick={() => setSelected(null)}>
                Close
              </button>
              {(drafts[selected.id] || acknowledgedDraft?.id === selected.id) && (
                <button
                  type="button"
                  className="button plain"
                  disabled={busy || !drafts[selected.id]}
                  onClick={() => {
                    const next = { ...drafts };
                    delete next[selected.id];
                    setDrafts(next);
                    persist(keys.drafts, next);
                  }}
                >
                  <PendingLabel
                    pending={false}
                    text={drafts[selected.id] ? "Discard unsent edits" : "Edits saved"}
                  >
                    Discard unsent edits
                  </PendingLabel>
                </button>
              )}
              <button
                type="button"
                className="button"
                disabled={busy}
                onClick={() => saveDecision("followup")}
              >
                Mark for Follow-up
              </button>
              <button
                className="button primary"
                disabled={busy || !draft.account.trim()}
                type="submit"
              >
                {busy ? "Saving…" : "Resolve"}
              </button>
            </div>
          </form>
        </Dialog>
      )}
      {merge && kept && removed && (
        <Dialog title="Same expense?" labelId="review-merge-title" onClose={() => setMerge(null)}>
          <div className="review-merge-body">
            <p>Keep the {kept.statement ? "statement’s" : "earlier ledger"} entry:</p>
            <EntryIdentity entry={kept} />
            <div className="review-merge-inset">
              <p>Move the receipts and notes from this entry, then remove it:</p>
              <EntryIdentity entry={removed} />
            </div>
            {removed.sources.map((s) => (
              <p key={s}>
                Receipt: <EvidenceName path={s} />
              </p>
            ))}
            {removed.notes.map((n, i) => (
              <p key={i}>Note: “{n}”</p>
            ))}
            <p className="live-hint">The kept entry’s financial postings stay the same.</p>
            <ActionFeedback
              scope="review"
              match={(item) => {
                const action = JSON.parse(item.body);
                return (
                  action.request_id === outbox?.request_id &&
                  action.action === "merge" &&
                  action.entry_id === merge.entries[0].id
                );
              }}
              onRetry={(item) => void run(JSON.parse(item.body), item)}
            />
            <div className="review-action-row">
              <button className="button" onClick={() => setMerge(null)}>
                Cancel
              </button>
              <button
                className="button primary"
                disabled={busy}
                onClick={() => void pairAction(merge, "merge")}
              >
                <PendingLabel pending={busy}>
                  {kept.statement ? "Keep statement entry" : "Keep earlier entry"}
                </PendingLabel>
              </button>
            </div>
          </div>
        </Dialog>
      )}
      {preview && (
        <Dialog
          title="Move saved decisions"
          labelId="review-import-title"
          onClose={() => setPreview(null)}
        >
          <div className="review-merge-body">
            <p>{preview.result.valid} decisions apply.</p>
            {preview.result.drafts > 0 && (
              <p>{preview.result.drafts} unsent edits can be restored in this browser.</p>
            )}
            <p>
              {preview.result.unknown} refer to unknown entries · {preview.result.changed} refer to
              changed entries · {preview.result.already} already saved.
            </p>
            <p className="live-hint">
              Valid decisions are applied together in one audited ledger commit. Unsent form drafts
              stay in this browser.
            </p>
            <ActionFeedback
              scope="review"
              match={(item) => {
                const action = JSON.parse(item.body);
                return action.request_id === outbox?.request_id && action.action === "import";
              }}
              onRetry={(item) => void run(JSON.parse(item.body), item)}
            />
            <div className="review-action-row">
              <button className="button" onClick={() => setPreview(null)}>
                Keep for later
              </button>
              {preview.result.drafts > 0 && (
                <button className="button" disabled={busy} onClick={restoreDrafts}>
                  Restore unsent edits
                </button>
              )}
              <button
                className="button primary"
                disabled={busy || !preview.result.valid}
                onClick={() =>
                  void run({
                    request_id: requestId(),
                    action: "import",
                    payload: preview.payload,
                    preview_token: preview.result.token,
                  })
                }
              >
                <PendingLabel pending={busy}>Apply valid decisions</PendingLabel>
              </button>
            </div>
          </div>
        </Dialog>
      )}
    </div>
  );
}
