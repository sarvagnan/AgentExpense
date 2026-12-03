import { useWriteOwner } from "./pending-actions";
import { useCallback, useEffect, useRef, useState } from "react";
import { fetchGzipJson, reloadData } from "../data";
import { clientTime } from "../date-time";
import { request } from "./api";
import { draftsChanged } from "./use-drafts";
export type RulePosting = {
  account: string;
  amount: string;
  commodity: string;
  cost?: { amount: string; commodity: string; per: "unit" | "total" };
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
};
export type RuleData = {
  stamp?: string;
  defaultCurrency?: string;
  rules: Rule[];
  suggestions: { rule: Rule; reason: string; automatic?: boolean }[];
};
export const rulesApi = {
  list: (signal?: AbortSignal) => request<RuleData>("rules", { signal }),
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
export function useRules(online: boolean | null) {
  const [data, setData] = useState<RuleData>({ rules: [], suggestions: [] }),
    [error, setError] = useState(""),
    [ready, setReady] = useState(false);
  const receivedLive = useRef(false),
    connection = useRef<{ started: number; published: number } | null>(null);
  const refresh = useCallback(async () => {
    const live = connection.current;
    if (!live) return;
    const run = ++live.started;
    try {
      const value = await rulesApi.list();
      // A later read in flight cannot prevent a Save refresh from publishing.
      if (connection.current !== live || run < live.published) return;
      live.published = run;
      receivedLive.current = true;
      setData(value);
      setError("");
      setReady(true);
      return value.stamp;
    } catch (e) {
      if (connection.current === live && run === live.started) {
        setError((e as Error).message);
        setReady(false);
      }
    }
  }, []);
  // The built snapshot belongs to this mount; connection changes refresh only live data.
  useEffect(() => {
    let alive = true;
    void fetchGzipJson<{ rules?: Rule[] }>("add-patterns").then(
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
    connection.current = { started: 0, published: 0 };
    const run = () => void refresh();
    run();
    window.addEventListener("drafts-changed", run);
    const timer = setInterval(run, 30000);
    return () => {
      connection.current = null;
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
  async function operate(body: object, clearRetained?: Record<string, string | null>) {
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
    owner,
    retry: () => (lastBody.current ? operate(lastBody.current) : Promise.resolve(false)),
  };
}
