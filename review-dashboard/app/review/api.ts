import { useCallback, useEffect, useRef, useState } from "react";
import type { ReviewEvent } from "./weekly-api";
import { readSnapshot, request, type ApiError, type SnapshotRead } from "../live/api";
import { dashboard, subscribeData } from "../data";
export type NoteEdit = { index: number; before: string; after: string };
export type Decision = {
  status: "resolved" | "followup" | "unreviewed";
  account: string;
  label: string;
  notes: string;
  updatedAt: string;
  noteEdits?: NoteEdit[];
};
export type Entry = {
  id: string;
  version: string;
  date: string;
  originalDate: string;
  description: string;
  amount: string;
  signedAmount?: string;
  signedAmounts?: Record<string, string>;
  amounts?: Record<string, string>;
  currency: string;
  account: string;
  accountLabel: string;
  currentAccount: string;
  kind: string;
  sources: string[];
  source: string;
  sourceReference: string;
  statement: boolean;
  notes: string[];
  status: string;
  postings: { account: string; amount: string; commodity: string }[];
};
export type Item = {
  id: string;
  kind: "duplicate" | "doubt" | "pending" | "overlap";
  important: boolean;
  reason: string;
  pendingReason?: string;
  canConfirm?: boolean;
  reviewAccount?: string;
  machineReason?: string;
  doubts?: string[];
  matches?: { id: string; description: string; date: string; version: string }[];
  personOffset?: { id: string; description: string };
  added_at?: string;
  entries: Entry[];
  kept_id?: string;
  statement_id?: string;
  row_serial?: string;
  row?: { date: string; description: string; amount: string };
};
export type ReviewChange = {
  entry_id: string;
  before_version?: string;
  after_version?: string;
  other_id?: string;
  reason?: string;
  decision?: Decision;
  kept_id?: string;
  removed_id?: string;
  sources?: string[];
  notes?: string[];
};
export type History = {
  id: string;
  time: string;
  action: string;
  canUndo: boolean;
  changes: ReviewChange[];
};
export type Snapshot = {
  snapshot_revision?: string;
  observations?: { entry: string; time: string; detail: string }[];
  weekly_history?: ReviewEvent[];
  export_entries: Record<string, Entry>;
  count: number;
  important: number;
  items: Item[];
  entries: Record<string, Entry>;
  decisions: Record<string, Decision>;
  accounts: string[];
  history: History[];
};
export type Preview = {
  drafts: number;
  valid: number;
  unknown: number;
  changed: number;
  already: number;
  token: string;
};
type Counts = Pick<Snapshot, "count" | "important">;
export const fetchReviewDetails = () => request<Snapshot>("review/details");

export type ReviewedVersion = { version: string; ticket: number };
export function useReview(detailed: boolean, ready = true) {
  const [projection, setProjection] = useState<{ data: Snapshot; ticket: number } | null>(null),
    [failure, setFailure] = useState<{ message: string; busy: boolean } | null>(null);
  const [counts, setCounts] = useState<Counts>({ count: 0, important: 0 });
  const path = detailed ? "review" : "review?summary=true";
  // Overlapping polls and post-action reads publish in ticket order.
  const issued = useRef(0),
    shown = useRef(0),
    latest = useRef<SnapshotRead<Snapshot> | undefined>(undefined);
  // Save receipts outlive the Entries view, which unmounts when another Review section opens.
  const [receipts] = useState(() => {
    let saved: Record<string, ReviewedVersion> = {};
    return { read: () => saved, keep: (next: typeof saved) => void (saved = next) };
  });
  const poll = useRef<{ path: string; result: SnapshotRead<Counts> } | null>(null);
  const lifetime = useRef<AbortController | null>(null),
    retry = useRef<(() => void) | undefined>(undefined);
  const refresh = useCallback(async () => {
    const signal = lifetime.current?.signal;
    if (!signal || signal.aborted || document.hidden) return null;
    const ticket = ++issued.current,
      previous = poll.current?.path === path ? poll.current.result : undefined;
    try {
      const next = await readSnapshot<Counts>(path, previous, signal, 120000);
      if (signal.aborted || ticket < shown.current) return latest.current?.value ?? null;
      if (next.fresh === false) {
        retry.current?.();
        return latest.current?.value ?? null;
      }
      // Read the complete Review state only after a changed poll. Both reads
      // have to succeed before we remember the poll tag, so a failure can retry.
      const details =
        detailed && next !== poll.current?.result
          ? await readSnapshot<Snapshot>("review/details", latest.current, signal, 120000)
          : latest.current;
      if (signal.aborted || ticket < shown.current) return latest.current?.value ?? null;
      if (details?.fresh === false) {
        retry.current?.();
        return latest.current?.value ?? null;
      }
      shown.current = ticket;
      poll.current = { path, result: next };
      latest.current = details;
      const { count, important } = detailed && details ? details.value : next.value;
      setCounts((old) =>
        old.count === count && old.important === important ? old : { count, important },
      );
      if (detailed && details) setProjection({ data: details.value, ticket });
      setFailure(null);
      return details?.value ?? null;
    } catch (e) {
      if (!signal.aborted && ticket > shown.current)
        setFailure({
          message: e instanceof Error ? e.message : String(e),
          busy: (e as ApiError | null)?.status === 503,
        });
      return null;
    }
  }, [detailed, path]);
  useEffect(() => {
    if (!ready) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const stop = () => {
      lifetime.current?.abort();
      lifetime.current = null;
      clearTimeout(timer);
      retry.current = undefined;
    };
    const start = () => {
      if (document.hidden || lifetime.current) return;
      const controller = (lifetime.current = new AbortController());
      const tick = async () => {
        timer = undefined;
        await refresh();
        if (!controller.signal.aborted && timer === undefined)
          timer = setTimeout(tick, detailed ? 2000 : 30000);
      };
      retry.current = () => {
        clearTimeout(timer);
        timer = setTimeout(tick, 400);
      };
      void tick();
    };
    const visibility = () => {
      if (document.hidden) stop();
      else start();
    };
    const saved = (event: Event) => {
      const path = (event as CustomEvent<{ path?: string }>).detail?.path || "";
      if (
        path === "review/actions" ||
        /^(entries\/|retention\/operations\/|drafts\/[^/]+\/(hand-add|usual|approve-accounts|receipt-choice)$|statements\/[^/]+\/apply$)/.test(
          path,
        )
      )
        void refresh();
    };
    let published = dashboard;
    const unsubscribe = subscribeData(() => {
      if (published !== dashboard) {
        published = dashboard;
        void refresh();
      }
    });
    start();
    document.addEventListener("visibilitychange", visibility);
    window.addEventListener("pagehide", stop);
    window.addEventListener("pageshow", start);
    window.addEventListener("direct-write-saved", saved);
    return () => {
      stop();
      unsubscribe();
      document.removeEventListener("visibilitychange", visibility);
      window.removeEventListener("pagehide", stop);
      window.removeEventListener("pageshow", start);
      window.removeEventListener("direct-write-saved", saved);
    };
  }, [detailed, ready, refresh]);
  return {
    data: projection?.data ?? null,
    readTicket: projection?.ticket ?? 0,
    issued,
    receipts,
    error: failure?.message || "",
    ledgerBusy: failure?.busy ?? false,
    refresh,
    counts,
  };
}
export const postReview = <T>(path: string, body: unknown) =>
  request<T>(
    "review/" + path,
    { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) },
    180000,
  );
export const requestId = () => crypto.randomUUID().replaceAll("-", "");
