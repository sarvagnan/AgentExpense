import * as React from "react";
import { useCallback, useEffect, useRef, useState } from "react";
import { reloadData, observeDataStatus, savedViewRevision } from "../data";
import {
  api,
  type ApiError,
  type Draft,
  request,
  isRemoved,
  rememberRemoved,
  removalRevision,
  restoreListedItem,
} from "./api";
import type { ReviewQueue } from "../review/weekly-api";
import type { AgentStatus } from "./agent-status";
import { statementsApi, type StatementQueueItem } from "./statements-api";
import type { LedgerCheckStatus } from "./ledger-check";

const useStableMemo: typeof React.useMemo =
  typeof React.useMemo === "function" ? React.useMemo : (factory) => factory();
const payloadSignature = (value: unknown) =>
  value === undefined ? "undefined" : JSON.stringify(value);
const INITIAL_AGENT: AgentStatus = { state: "checking", reason: null };
export const statementNeedsAttention = (s: StatementQueueItem) =>
  [
    "account_needed",
    "currency_mismatch",
    "locked",
    "wrong_file",
    "couldnt_read",
    "found",
    "review",
    "failed",
  ].includes(s.state) &&
  !s.discarded_until &&
  !s.duplicate_of;
export const needsAttention = (d: Draft) =>
  ["question", "failed"].includes(d.receipt_reading?.state || "") ||
  d.state === "question" ||
  d.state === "failed" ||
  (d.state === "added" && !!d.statement_file && !d.handover_session);
export const isRunning = (d: Draft) =>
  ["queued", "reading", "ready"].includes(d.receipt_reading?.state || "") ||
  d.state === "queued" ||
  d.state === "working";
export const newestFirst = (drafts: Draft[]) =>
  [...drafts].sort((a, b) => b.created_at.localeCompare(a.created_at) || b.id.localeCompare(a.id));
const reviewWaiting = (review?: ReviewQueue) =>
  review?.items.some((item) => item.followup === "waiting");
/** The background ledger check counts as running work: its result shows within three seconds. */
export const pollDelay = (
  drafts: Draft[],
  statements: StatementQueueItem[] = [],
  ledgerCheck: LedgerCheckStatus | null = null,
  review?: ReviewQueue,
) =>
  reviewWaiting(review) ||
  drafts.some(isRunning) ||
  statements.some((s) => ["reading", "applying", "agent_waiting"].includes(s.state)) ||
  !!ledgerCheck?.checking
    ? 3000
    : 30000;
/** The optional check never breaks the poll: an error keeps its last status (none at first). */
const NO_CHECK: LedgerCheckStatus = { available: false, checking: false, item: null };
/** A failed check is retried this soon; only a second consecutive failure means offline. */
export const OFFLINE_RETRY_MS = 2000;
export function useDrafts(ready = true) {
  const [review, setReview] = useState<ReviewQueue>(),
    latestReview = useRef<ReviewQueue | undefined>(undefined),
    lastReviewSig = useRef(payloadSignature(undefined));
  const [agent, setAgent] = useState<AgentStatus>(INITIAL_AGENT),
    lastAgentSig = useRef(payloadSignature(INITIAL_AGENT));
  const [statements, setStatements] = useState<StatementQueueItem[]>([]),
    lastStatementsSig = useRef("[]");
  const [ledgerCheck, setLedgerCheck] = useState<LedgerCheckStatus | null>(null),
    latestCheck = useRef<LedgerCheckStatus | null>(null),
    lastCheckSig = useRef("null");
  const [discarded, setDiscarded] = useState(""),
    [trashCount, setTrashCount] = useState(0),
    lastTrashCount = useRef(0);
  const [drafts, setDrafts] = useState<Draft[]>([]),
    lastDraftsSig = useRef("[]"),
    [online, setOnline] = useState<boolean | null>(null),
    [error, setError] = useState("");
  const [reloadError, setReloadError] = useState("");
  const latest = useRef<Draft[]>([]),
    latestStatements = useRef<StatementQueueItem[]>([]),
    reloaded = useRef(new Set<string>()),
    busy = useRef<{
      token: number;
      promise: Promise<void>;
      passive: boolean;
      aborted: boolean;
    } | null>(null),
    runToken = useRef(0),
    again = useRef(false),
    mounted = useRef(false);
  const leaving = useRef(false),
    controller = useRef<AbortController | null>(null);
  // One slow or failed read (a loaded remote server, a laptop waking) is not "offline":
  // the quick follow-up check decides, and nothing on screen changes in between.
  const failures = useRef(0),
    stale = useRef(false),
    retry = useRef<ReturnType<typeof setTimeout> | undefined>(undefined),
    retryRun = useRef<() => void>(() => {});
  const abortActive = useCallback(() => {
    runToken.current++;
    if (busy.current) {
      busy.current.aborted = true;
      busy.current = null;
    }
    again.current = false;
    controller.current?.abort();
    controller.current = null;
  }, []);
  const runRefresh = useCallback(async (passive: boolean) => {
    if (leaving.current || document.hidden) return;
    if (busy.current && !busy.current.aborted) {
      if (passive && busy.current.passive) return busy.current.promise;
      busy.current.passive = false;
      again.current = true;
      return busy.current.promise;
    }
    const token = ++runToken.current;
    const promise = (async () => {
      do {
        again.current = false;
        const requestController = new AbortController();
        controller.current = requestController;
        const superseded = () =>
          token !== runToken.current ||
          !mounted.current ||
          leaving.current ||
          document.hidden ||
          requestController.signal.aborted;
        try {
          // Let this cheap read finish across navigation. Aborting a health fetch
          // during document teardown can surface a WebKit access-control error.
          const revision = savedViewRevision();
          const health = await api.health();
          if (token !== runToken.current) return;
          if (!health.ok) throw new Error("The live server is unavailable.");
          if (health.data) observeDataStatus(health.data, true, revision);
          clearTimeout(retry.current);
          retry.current = undefined;
          if (superseded()) continue;
          const started = removalRevision;
          const [{ drafts: listed, review: weekly, fresh }, status, statementList, trash, check] =
            await Promise.all([
              api.queue(requestController.signal),
              request<AgentStatus>("agent-status", {
                signal: requestController.signal,
                conditional: true,
              }),
              statementsApi.queue(requestController.signal, latestStatements.current),
              request<{ items: { id: string }[]; fresh?: false }>("trash", {
                signal: requestController.signal,
                conditional: true,
              }),
              request<LedgerCheckStatus>("ledger-check", {
                signal: requestController.signal,
                conditional: true,
              }).catch(() => latestCheck.current ?? NO_CHECK),
            ]);
          if (token !== runToken.current) return;
          // Health can still succeed while a list transfer keeps disconnecting.
          failures.current = 0;
          // A write/focus refresh queued while these reads were in flight. Publish
          // only the follow-up snapshot, never the older rows or receipt facts.
          if (again.current) continue;
          if (superseded()) return;
          for (const d of listed) if (d.trashed_at) rememberRemoved(d);
          stale.current = fresh === false || statementList.fresh === false || trash.fresh === false;
          // Only a published poll can retire a removal. The lists and Trash
          // can straddle a write, so wait for agreement before showing the row.
          const visible = (item: { id: string; trashed_at?: string | null }, current: boolean) => {
            if (item.trashed_at) return false;
            if (!isRemoved(item.id)) return true;
            if (!current || trash.fresh === false) return false;
            if (trash.items.some((entry) => entry.id === item.id)) return false;
            return restoreListedItem(item.id, started);
          };
          const next = newestFirst(listed.filter((d) => visible(d, fresh !== false)));
          const nextStatements = statementList.sessions.filter((s) =>
            visible(s, statementList.fresh !== false),
          );
          if (mounted.current && token === runToken.current) {
            if (trash.fresh !== false && trash.items.length !== lastTrashCount.current) {
              lastTrashCount.current = trash.items.length;
              setTrashCount(trash.items.length);
            }
            const agentSig = payloadSignature(status);
            if (agentSig !== lastAgentSig.current) {
              lastAgentSig.current = agentSig;
              setAgent(status);
            }
            latestCheck.current = check;
            const checkSig = payloadSignature(check);
            if (checkSig !== lastCheckSig.current) {
              lastCheckSig.current = checkSig;
              setLedgerCheck(check);
            }
            latestStatements.current = nextStatements;
            const statementsSig = payloadSignature(nextStatements);
            if (statementsSig !== lastStatementsSig.current) {
              lastStatementsSig.current = statementsSig;
              setStatements(nextStatements);
            }
          }
          if (!mounted.current || token !== runToken.current) return;
          setOnline((prev) => (prev === true ? prev : true));
          setError((prev) => (prev === "" ? prev : ""));
          latest.current = next;
          const draftsSig = payloadSignature(next);
          // Progress events can change between polls while the working draft stays the same.
          if (
            draftsSig !== lastDraftsSig.current ||
            next.some((draft) => draft.state === "working")
          ) {
            lastDraftsSig.current = draftsSig;
            setDrafts(next);
          }
          latestReview.current = weekly;
          const reviewSig = payloadSignature(weekly);
          if (reviewSig !== lastReviewSig.current) {
            lastReviewSig.current = reviewSig;
            setReview(weekly);
          }
          const additions = next.filter(
            (d) => d.state === "added" && d.result?.entry_id && !reloaded.current.has(d.id),
          );
          if (additions.length) {
            try {
              await reloadData();
              if (mounted.current) setReloadError("");
              additions.forEach((d) => reloaded.current.add(d.id));
            } catch {
              if (mounted.current)
                setReloadError(
                  "The entry was added, but the dashboard could not refresh. Retry refresh below.",
                );
            }
          }
        } catch (e) {
          if (
            token === runToken.current &&
            mounted.current &&
            !again.current &&
            !requestController.signal.aborted
          ) {
            const responseError = e as ApiError | null;
            stale.current = false;
            if (responseError?.status === 503) {
              failures.current = 0;
              setOnline((old) => (old === false ? null : old));
              setError(responseError.message);
            } else failures.current++;
            if (failures.current >= 2) {
              clearTimeout(retry.current);
              retry.current = undefined;
              setOnline(false);
              setError(e instanceof Error ? e.message : String(e));
            } else {
              clearTimeout(retry.current);
              retry.current = setTimeout(() => {
                retry.current = undefined;
                retryRun.current();
              }, OFFLINE_RETRY_MS);
            }
          }
        } finally {
          if (controller.current === requestController) controller.current = null;
        }
      } while (
        again.current &&
        token === runToken.current &&
        mounted.current &&
        !leaving.current &&
        !document.hidden
      );
    })().finally(() => {
      if (busy.current?.token === token) busy.current = null;
    });
    busy.current = { token, promise, passive, aborted: false };
    return promise;
  }, []);
  const refresh = useCallback(() => runRefresh(false), [runRefresh]);
  useEffect(() => {
    retryRun.current = () => void runRefresh(false);
    mounted.current = true;
    leaving.current = false;
    return () => {
      mounted.current = false;
      leaving.current = true;
      abortActive();
      clearTimeout(retry.current);
      retry.current = undefined;
    };
  }, [abortActive, runRefresh]);
  const running =
    !!reviewWaiting(review) ||
    drafts.some(isRunning) ||
    statements.some((s) => ["reading", "applying", "agent_waiting"].includes(s.state)) ||
    !!ledgerCheck?.checking;
  useEffect(() => {
    if (!ready) return;
    let timer: ReturnType<typeof setTimeout>;
    let active = true,
      generation = 0;
    const tick = async (passive = true) => {
      if (document.hidden || leaving.current) {
        generation++;
        clearTimeout(timer);
        abortActive();
        return;
      }
      const run = ++generation;
      clearTimeout(timer);
      await runRefresh(passive);
      if (active && run === generation && !document.hidden && !leaving.current)
        timer = setTimeout(
          () => void tick(true),
          stale.current
            ? 400
            : pollDelay(
                latest.current,
                latestStatements.current,
                latestCheck.current,
                latestReview.current,
              ),
        );
    };
    const focus = () => {
      void tick(true);
    };
    const changed = () => {
      void tick(false);
    };
    const hide = () => {
      leaving.current = true;
      generation++;
      clearTimeout(timer);
      abortActive();
    };
    const show = () => {
      leaving.current = false;
      void tick(true);
    };
    void tick(true);
    window.addEventListener("pagehide", hide);
    window.addEventListener("pageshow", show);
    window.addEventListener("focus", focus);
    document.addEventListener("visibilitychange", focus);
    window.addEventListener("drafts-changed", changed);
    return () => {
      active = false;
      generation++;
      clearTimeout(timer);
      window.removeEventListener("pagehide", hide);
      window.removeEventListener("pageshow", show);
      window.removeEventListener("focus", focus);
      document.removeEventListener("visibilitychange", focus);
      window.removeEventListener("drafts-changed", changed);
    };
    // oxlint-disable-next-line react/exhaustive-effect-dependencies -- A change in running work restarts the poll immediately.
  }, [abortActive, ready, runRefresh, running]);
  useEffect(() => {
    const restored = (event: Event) =>
      setDiscarded((id) => (id === (event as CustomEvent<string>).detail ? "" : id));
    window.addEventListener("item-restored", restored);
    return () => window.removeEventListener("item-restored", restored);
  }, []);
  const discard = useCallback(
    async (id: string, claimToken?: string) => {
      const result = await api.discard(id, claimToken);
      if (result?.trashed === false) {
        await refresh();
        return result;
      }
      setDiscarded(id);
      const next = latest.current.filter((d) => d.id !== id);
      latest.current = next;
      lastDraftsSig.current = payloadSignature(next);
      setDrafts(next);
      await refresh();
    },
    [refresh],
  );
  const restore = useCallback(
    async (id: string) => {
      await api.restore(id);
      setDiscarded("");
      await refresh();
    },
    [refresh],
  );
  return useStableMemo(
    () => ({
      agent,
      review,
      statements,
      trashCount,
      discarded,
      discard,
      restore,
      drafts,
      online,
      error,
      reloadError,
      refresh,
      ledgerCheck,
      attention:
        drafts.filter(needsAttention).length +
        statements.filter(statementNeedsAttention).length +
        (ledgerCheck?.item ? 1 : 0) +
        (review?.needs_you || 0),
    }),
    [
      agent,
      review,
      statements,
      trashCount,
      discarded,
      discard,
      restore,
      drafts,
      online,
      error,
      reloadError,
      refresh,
      ledgerCheck,
    ],
  );
}
export type LiveDrafts = ReturnType<typeof useDrafts>;
export const draftsChanged = () => window.dispatchEvent(new Event("drafts-changed"));
