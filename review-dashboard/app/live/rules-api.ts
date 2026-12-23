import { useWriteOwner } from "./pending-actions";
import { useCallback, useEffect, useRef, useState } from "react";
import { reloadData } from "../data";
import { clientTime } from "../date-time";
import { fetchAddPatterns } from "./add-patterns";
import { readSnapshot, request, type SnapshotRead } from "./api";
import { draftsChanged } from "./use-drafts";
export type RulePosting = {
  account: string;
  amount: string;
  commodity: string;
  cost?: { amount: string; commodity: string; per: "unit" | "total" } | null;
};
export type Bill = {
  amount: string;
  received: string;
  "pay-by": string | null;
  occurrence: string;
  evidence: string[];
};
export type Rule = {
  amount?: "fixed" | "varies";
  bill?: Bill | null;
  varying?: {
    history: { id: string; date: string; amount: string }[];
    min: string | null;
    max: string | null;
  };
  id: string;
  description: string;
  date: string;
  status: string;
  postings: RulePosting[];
  notes?: string[];
  evidence?: string[];
  schedule: { every: "month" | "year"; interval?: number; from: string; "anchor-day"?: number };
  lifecycle?: string;
  origin?: {
    kind: string;
    words?: string | null;
    "entry-ids"?: string[];
    "came-back"?: boolean;
  } | null;
  version?: string;
  next_due?: string;
  last_payment?: { id: string; date: string; rule?: { id: string; occurrence: string } } | null;
  payments?: { id: string; date: string; rule?: { id: string; occurrence: string } }[];
  paid_periods?: string[];
  rule_status?: string;
  review_state?: string;
  review?: { id: string; rule_verdict: string; reason: string } | null;
};
export type RuleMatch = {
  id: string;
  description: string;
  score: number;
  next_due: string;
  matched_words: string[];
  matched_alias: string | null;
  matched_amounts: { amount: string; currency: string }[];
};
/** `matches` are proposals; `suggestions` share one word only and are offered quietly. */
export type MatchResult = {
  matches: RuleMatch[];
  suggestions?: RuleMatch[];
  pick_list: boolean;
  rule_id: string | null;
  stamp?: string | null;
  fresh?: false;
  retry_error?: string;
};
export type RuleData = {
  stamp?: string;
  projection?: number;
  fresh?: false;
  defaultCurrency?: string;
  rules: Rule[];
  suggestions: { rule: Rule; reason: string; automatic?: boolean }[];
};
export const rulesApi = {
  list: async (
    signal?: AbortSignal,
    read = () => request<RuleData>("rules?compact=1", { signal }),
  ) => {
    let value = await read();
    let retries = 0;
    while (value.fresh === false) {
      if (signal?.aborted) break;
      if (retries === 8) throw new Error("Rules could not refresh. Try Refresh rules again.");
      // oxlint-disable-next-line no-await-in-loop -- Wait for this snapshot before scheduling another retry.
      value = await new Promise<void>((resolve) =>
        setTimeout(resolve, retries++ < 5 ? 400 : 3000),
      ).then(() => (signal?.aborted ? value : read()));
    }
    return value;
  },
  match: (text: string, currency: string, today: string, signal?: AbortSignal) =>
    request<MatchResult>(
      "rules/match?" +
        new URLSearchParams({
          text,
          today,
          currency,
        }),
      { signal },
    ),
};
let cachedRulesSnapshot: SnapshotRead<RuleData> | undefined,
  rulesReading: Promise<unknown> = Promise.resolve(),
  rulesNext: Promise<SnapshotRead<RuleData>> | undefined;
/**
 * One rules read at a time: WebKit can crash when several identical conditional reads overlap.
 * Callers that arrive before a read starts share it; later callers share the next one, so nobody
 * receives a reply that began before they asked. No caller's unmount cancels a shared read.
 */
function readRules() {
  return (rulesNext ??= rulesReading
    .catch(() => undefined)
    .then(() => {
      rulesReading = rulesNext!;
      rulesNext = undefined;
      return readSnapshot<RuleData>("rules?compact=1", cachedRulesSnapshot);
    }));
}
export function useRules(online: boolean | null) {
  const [data, setData] = useState<RuleData>({ rules: [], suggestions: [] }),
    [error, setError] = useState(""),
    [ready, setReady] = useState(false);
  const receivedLive = useRef(false),
    connection = useRef<{
      started: number;
      controller: AbortController;
      value?: RuleData;
    } | null>(null);
  const refresh = useCallback(async () => {
    const live = connection.current;
    if (!live) return;
    const signal = live.controller.signal;
    let sent = 0;
    try {
      const value = await rulesApi.list(signal, async () => {
        sent = ++live.started;
        const reply = await readRules();
        const answer = reply.value;
        // The higher projection wins: a late reply never replaces a newer projection.
        if (!signal.aborted && (answer.projection ?? 0) >= (live.value?.projection ?? 0)) {
          live.value = answer;
          if (connection.current === live) {
            if (reply.fresh !== false) cachedRulesSnapshot = reply;
            receivedLive.current = true;
            setData(answer);
            setReady(true);
            setError("");
          }
        }
        return answer;
      });
      if (!signal.aborted) return live.value ?? value;
    } catch (e) {
      if (connection.current === live && sent === live.started) {
        setError((e as Error).message);
        setReady(false);
      }
    }
  }, []);
  // The built snapshot belongs to this mount; connection changes refresh only live data.
  useEffect(() => {
    let alive = true;
    void fetchAddPatterns().then(
      (value) => {
        if (alive && !receivedLive.current)
          setData((old) => ({ ...old, rules: value.rules || [] }));
      },
      () => {},
    );
    return () => {
      alive = false;
    };
  }, []);
  useEffect(() => {
    if (online !== true) {
      setReady(false);
      return;
    }
    const controller = new AbortController();
    connection.current = { started: 0, controller };
    const run = () => void refresh();
    run();
    window.addEventListener("drafts-changed", run);
    const timer = setInterval(run, 30000);
    return () => {
      connection.current = null;
      controller.abort();
      window.removeEventListener("drafts-changed", run);
      clearInterval(timer);
    };
  }, [online, refresh]);
  return { data, error, ready, refresh };
}
/** Preserve operation identity after an uncertain response; a changed payload gets a new identity. */
export function useRuleOperation(
  onSaved?: () => void | Promise<unknown>,
  resource = "page",
  resume = true,
) {
  const owner = useWriteOwner(`rule:${resource}`, resume);
  const [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  const retry = useRef<{ signature: string; id: string; body: object } | null>(null),
    running = useRef(false);
  const inFlight = useRef(new Set<string>()),
    lastBody = useRef<object | null>(null);
  useEffect(() => {
    const saved = (event: Event) => {
      const detail = (event as CustomEvent<{ path: string; previousReason: string }>).detail;
      if (detail?.path === `rules/operations/${retry.current?.id}` && detail.previousReason)
        setError((current) => (current === detail.previousReason ? "" : current));
    };
    window.addEventListener("direct-write-saved", saved);
    return () => window.removeEventListener("direct-write-saved", saved);
  }, []);
  async function operate(
    body: object,
    clearRetained?: Record<string, string | null>,
    writeHref?: string,
  ) {
    const signature = JSON.stringify(body);
    if (inFlight.current.has(signature)) return false;
    inFlight.current.add(signature);
    lastBody.current = body;
    if (retry.current?.signature !== signature)
      retry.current = {
        signature,
        id: crypto.randomUUID().replaceAll("-", ""),
        body: { ...body, ...clientTime() },
      };
    running.current = true;
    setBusy(true);
    setError("");
    try {
      const result = await request<{ data_stale?: boolean; data_pending?: boolean }>(
        "rules/operations/" + retry.current.id,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(retry.current.body),
          writeOwner: owner,
          writeHref,
          clearRetained,
        },
        120000,
      );
      if (retry.current?.signature === signature) retry.current = null;
      let refreshFailed = false;
      try {
        await reloadData();
      } catch {
        refreshFailed = true;
      }
      try {
        await onSaved?.();
      } catch {
        refreshFailed = true;
      }
      if (refreshFailed)
        setError(
          "Saved. The dashboard could not refresh; use Refresh rules to load the saved change.",
        );
      draftsChanged();
      if (result.data_stale && !result.data_pending)
        setError("Saved. Dashboard refresh is still needed.");
      return true;
    } catch (e) {
      setError((e as Error).message);
      return false;
    } finally {
      inFlight.current.delete(signature);
      running.current = inFlight.current.size > 0;
      setBusy(running.current);
    }
  }
  return {
    operate,
    busy,
    error,
    setError,
    owner,
    retry: () => (lastBody.current ? operate(lastBody.current) : Promise.resolve(false)),
  };
}
