import {
  markApplyCancellation,
  committedResult,
  enqueueWrite,
  writeSnapshot,
  type WriteOptions,
} from "./direct-writes";
import type { BalanceRefusal, BalanceLock } from "./balance-refusal";
import type { Piece } from "./builder";
import type { ReviewLink, ReviewQueue } from "../review/weekly-api";
import { clientTime, localDate } from "../date-time";
/** Who changes an unfinished item: this open page, and the item's time when it last read it. */
export type AddPage = { tab: string; seen?: string };
export type Attachment = { id: string; original_name: string; media_type: string; size: number };
/** The hand form (and Edit entry): the agent's answer shape, kebab-case, with every extension's fields (docs/STORE.md). */
export type Proposal = {
  "account-metadata"?: Record<string, { kind: string; currency: string }>;
  status: string;
  question: string | null;
  explanation: string | null;
  entry: {
    date: string;
    status: string;
    description: string;
    notes: string[];
    postings: {
      account: string;
      amount: string;
      commodity: string;
      cost: { amount: string; commodity: string } | null;
    }[];
    references?: { reference: string | null; "order-id": string[] } | null;
    classification?: string | null;
    "original-amount"?: { amount: string; commodity: string } | null;
    extensions?: import("../data-types").ExtensionGroups;
    [key: string]: unknown;
  };
  "new-accounts": string[];
  doubts: string[];
  "attachment-names": string[];
};
export type AgentPause = {
  kind: "usage_limit" | "auth" | "transient";
  reason: string;
  resumes_at: string;
  attempt: number;
};
export type HandChecks = {
  forecast_warning?: {
    status: "kept" | "dropped";
    description: string;
    previous: string;
    next_due: string;
  };
  refusal?: BalanceRefusal;
  unchanged?: boolean;
  ok: boolean;
  checks: string[];
  field?: string;
  new_accounts: string[];
  proposal_hash: string;
};
type AgentProposal = Omit<Proposal, "entry"> & { entry: Proposal["entry"] | null };
export type Draft = {
  receipt_passwords_needed?: string[];
  last_proposal?: AgentProposal | null;
  prepared_choices?: { key: string; proposal: Proposal }[];
  file_choices?: Record<string, import("./add-intake").FileChoice>;
  correction_save?: string;
  hand_form?: Proposal | null;
  proposal?: AgentProposal | null;
  trashed_at?: string | null;
  refusal?: BalanceRefusal;
  intake_complete?: boolean;
  intake_result?: { statements: { id: string }[]; drafts: { id: string }[] };
  correction?: {
    review_issue_id?: string;
    review_suggestion_id?: string;
    original_form?: Proposal;
    entry_id: string;
    version: string;
    locked: boolean;
    balance_locks?: BalanceLock[];
    reason?: string;
    before: {
      description: string;
      postings: Proposal["entry"]["postings"];
      [key: string]: unknown;
    };
    sources: string[];
  };
  receipt_reading?: {
    refusal?: BalanceRefusal;
    state: string;
    queued_at?: string;
    /** With `failed`: the owner stopped the agent. */
    stopped?: boolean;
    message?: string;
    version?: string;
    reask?: string;
    answer?: {
      date: string | null;
      amount: string | null;
      currency: string | null;
      paying_account: string | null;
    };
    entry?: { date: string };
    entry_totals?: Record<string, string>;
    entry_expense?: { amount: string; currency: string } | null;
  };
  claim?: { expires_at: string };
  agent_pause?: AgentPause | null;
  finished_by?: { actor: string; reason: string };
  account_question?: {
    proposal_hash: string;
    accounts: string[];
    postings: Proposal["entry"]["postings"];
  };
  rule_question?: { id: string; index: number };
  file_warning?: { id: string; index: number; files: { name: string; quote: string }[] };
  ledger_fix?: {
    entry_id?: string;
    state: "queued" | "working" | "ready" | "question" | "failed" | "resolved";
    title: string;
    summary: string;
    question?: string | null;
    message?: string | null;
    doubts?: string[];
  };
  /** A correction asked for in words (server/fix_in_words.py). */
  words?: {
    exchange: { actor: "user" | "agent"; text: string; time: string }[];
    state: "queued" | "working" | "changes" | "question" | "cannot" | "failed";
  };
  declined_rules?: string[];
  id: string;
  description?: string;
  client_updated_at?: number;
  /** The open page that last changed the words or files here. */
  edited_by?: string;
  state: "editing" | "queued" | "working" | "question" | "failed" | "added";
  /** With `failed`: the owner stopped the agent, so nothing went wrong. */
  stopped?: boolean;
  /** With `working`: the owner's Stop is ending the agent's work. */
  stop_requested?: boolean;
  text: string;
  pieces: {
    pattern: string;
    edits?: Record<string, string>;
    fields: Record<string, Pick<Piece, "value" | "source">>;
  } | null;
  currency_request?: {
    kind: "expense" | "transfer";
    amount: string;
    sourceCurrency: string;
    currency: string;
    sourceAccount: string;
    account: string;
    sourceLabel: string;
    accountLabel: string;
  };
  statement_file?: string;
  handover_session?: string;
  client_time?: string;
  created_at: string;
  updated_at?: string;
  saved_at: string | null;
  queued_at: string | null;
  files: Attachment[];
  runs: { start: string; doubts: string[]; error?: string | null }[];
  questions: { question: string; answer: string | null }[];
  unsent_answer?: { question_index: number; answer: string; updated_at?: number };
  error: string | null;
  waiting: string | null;
  /** Add as usual and Save bill: the server saves these itself, without the agent. */
  usual_payment?: object | null;
  bill_request?: object | null;
  result: null | {
    rule?: { id: string; occurrence: string };
    rule_id?: string;
    next_due?: string;
    made_rules?: string[];
    resume_rules?: { id: string; description: string }[];
    audit_id?: string;
    usual_payment?: { estimated: boolean };
    outcome: string;
    explanation?: string;
    entry_id?: string;
    description?: string;
    total?: string;
    payment_account?: string;
    new_accounts?: string[];
    sources?: string[];
    data_stale?: boolean;
    data_pending?: boolean;
    refresh_error?: string;
  };
};
export type CorrectionResult = {
  audit_id?: string;
  entry_id: string;
  description: string;
  changed: string[];
  rule: { status: string; description: string | null; next_due: string | null };
  data_stale?: boolean;
  data_pending?: boolean;
};
export const apiUrl = (path: string, base = import.meta.env.BASE_URL) =>
  `${base.replace(/\/?$/, "/")}api/${path.replace(/^\//, "")}`;
const staleRuleCardMessages = new Set([
  "This rule changed. Check the suggestion again.",
  "The rule changed; reload it",
  "The rule version is missing; reload it",
  "The rule removal proposal changed; reload rules",
  "Choose an active rule that has not been declined",
  "Choose an active varying rule without a saved bill",
]);
export const DAY_CHANGED = "The day has changed. Check the payment date, then add it again.";
export const staleRuleCard = (message: string) => staleRuleCardMessages.has(message);
export class ApiError extends Error {
  readonly status: number;
  readonly refusal?: BalanceRefusal;
  readonly retryable?: boolean;
  readonly receiptPasswordsNeeded?: string[];
  /** Another page changed or sent this item first. */
  readonly otherPage?: boolean;
  constructor(status: number, message: string, body?: unknown) {
    super(message);
    const detail = (
      body as {
        detail?:
          | BalanceRefusal
          | { kind: "receipt_edit_required" }
          | { kind: "other_page" }
          | { kind: "receipt_passwords_needed"; file_ids: string[] };
      } | null
    )?.detail;
    this.refusal = detail?.kind === "confirmed_balance" ? detail : undefined;
    if (detail?.kind === "receipt_edit_required") this.retryable = false;
    if (detail?.kind === "other_page") {
      this.otherPage = true;
      this.retryable = false;
    }
    if (
      status === 409 &&
      (staleRuleCard(message) ||
        message === DAY_CHANGED ||
        message === "This page is out of date. Reload it to save.")
    )
      this.retryable = false;
    if (detail?.kind === "receipt_passwords_needed") this.receiptPasswordsNeeded = detail.file_ids;
    this.status = status;
    this.name = "ApiError";
  }
}
export function errorMessage(status: number, body: unknown) {
  const detail =
    typeof body === "object" && body !== null && "detail" in body
      ? (body as { detail: unknown }).detail
      : null;
  const { kind, message } = Object(detail) as { kind?: unknown; message?: unknown };
  if (kind === "confirmed_balance") return "Not saved: a confirmed balance would change.";
  if (kind === "amount_check")
    return "The recent payment range changed. Check the amount and explicitly add it anyway.";
  if (
    ["receipt_edit_required", "receipt_passwords_needed", "other_page"].includes(String(kind)) &&
    typeof message === "string"
  )
    return message;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) return "Please check the entered values and try again.";
  return `The server could not complete this action (HTTP ${status}). Try again.`;
}
// An autosave timer can resume during document teardown. WebKit reports even a
// caught fetch started there as a page error; keep the local recovery copy and
// leave that request for the next document. Already-started writes still finish.
let departing = false;
if (typeof window !== "undefined") {
  window.addEventListener("pagehide", () => {
    departing = true;
    progressPoll?.abort();
  });
  window.addEventListener("pageshow", () => {
    departing = false;
  });
}
// Ordinary requests have time for a slow connection while keeping failures actionable.
const REQUEST_TIMEOUT_MS = 12000;
type Progress = {
  cursor: string;
  ready: string[];
  stages?: Record<string, string>;
  data?: import("../data").DataStatus;
};
const PROGRESS_TARGET_LIMIT = 64;
const progressWaiters = new Map<string[], (result?: Progress) => void>();
let progressPoll: AbortController | undefined,
  retryProgressAt = 0,
  progressBackoff = 1000;
function waitForSaveProgress(
  targets: string[],
  stage?: (text: string) => void,
  signal?: AbortSignal,
) {
  const active = [...progressWaiters.keys()].flat();
  if (Date.now() < retryProgressAt || new Set([...active, ...targets]).size > PROGRESS_TARGET_LIMIT)
    return Promise.resolve(undefined);
  return new Promise<Progress | undefined>((resolve) => {
    progressWaiters.set(targets, (result) => {
      const text = targets.map((target) => result?.stages?.[target]).find(Boolean);
      if (text) stage?.(text);
      if (!result || targets.some((target) => result.ready.includes(target))) {
        progressWaiters.delete(targets);
        resolve(result);
      }
    });
    const cancel = () => {
      if (progressWaiters.delete(targets) && !progressWaiters.size) progressPoll?.abort();
      resolve(undefined);
    };
    signal?.addEventListener("abort", cancel, { once: true });
    if (progressPoll) progressPoll.abort();
    else void pollSaveProgress();
  });
}
export const waitForDataProgress = async (key: string, signal: AbortSignal) =>
  (await waitForSaveProgress(["data@" + key], undefined, signal))?.data;
async function pollSaveProgress() {
  let cursor = "";
  while (progressWaiters.size) {
    const poll = (progressPoll = new AbortController()),
      targets = new Set([...progressWaiters.keys()].flat()),
      query = [...targets].map((target) => "&target=" + encodeURIComponent(target)).join("");
    const started = Date.now();
    try {
      // oxlint-disable-next-line no-await-in-loop -- Keep one outstanding progress request.
      const result = await transport<Progress>(
        "save-progress?cursor=" + encodeURIComponent(cursor) + query,
        { signal: poll.signal, keepalive: false },
        30000,
      );
      if (poll.signal.aborted) throw new DOMException("Request cancelled", "AbortError");
      if (typeof result.cursor !== "string" || !result.cursor || !Array.isArray(result.ready))
        throw new Error("Save progress is unavailable");
      const [epoch, version] = result.cursor.split("."),
        [prior, after] = cursor.split(".");
      if (epoch === prior && Number(version) < Number(after))
        throw new Error("Old progress cursor");
      // Attach may answer immediately, but only a held or terminal reply resets backoff.
      const held = Date.now() - started >= 20000;
      const advanced = result.cursor !== cursor && Object.keys(result.stages ?? {}).length;
      if (!result.ready.length && !advanced && cursor && !held)
        throw new Error("Save progress ended before the hold");
      if (held || result.ready.length) progressBackoff = 1000;
      cursor = result.cursor;
      for (const notify of progressWaiters.values()) notify(result);
    } catch {
      if (poll.signal.aborted && !departing) {
        cursor = "";
        continue;
      }
      retryProgressAt = Date.now() + progressBackoff;
      progressBackoff = Math.min(8000, progressBackoff * 2);
      for (const notify of progressWaiters.values()) notify();
    }
  }
  progressPoll = undefined;
}
export type RequestOptions = WriteOptions & { conditional?: boolean };
export async function request<T>(
  path: string,
  options: RequestOptions = {},
  timeout = REQUEST_TIMEOUT_MS,
): Promise<T> {
  if (departing) throw new DOMException("Request cancelled", "AbortError");
  const method = (options.method || "GET").toUpperCase();
  if (options.conditional && method === "GET")
    return readConditional<T>(path, options.signal ?? undefined, timeout);
  return enqueueWrite(path, options, (retry = false, accepted, waiting, id) => {
    if (id && /^(drafts|statements)\/[^/]+$/.test(path)) {
      const headers = new Headers(options.headers);
      headers.set("X-Retention-Operation", id.replaceAll("-", ""));
      options = { ...options, headers };
    }
    const { onAccepted } = options;
    const took = (value?: unknown) => {
      accepted?.();
      const { state, refusal } = Object(value) as { state?: string; refusal?: unknown };
      if (!refusal && ["queued", "working", "added"].includes(state || "")) onAccepted?.();
    };
    return resumeWrite<T>(path, options, timeout, retry, took, waiting);
  });
}
/** A request outside the page FIFO that reports the server's stage while it waits
 * (Add's Continue waits for the ledger's FIFO only to create a statement account). */
export function requestWithStage<T>(
  path: string,
  options: RequestInit,
  timeout: number,
  stage: (text: string) => void,
): Promise<T> {
  const key = crypto.randomUUID().replaceAll("-", ""),
    controller = new AbortController(),
    headers = new Headers(options.headers);
  headers.set("X-Save-Attempt", key);
  void waitForSaveProgress(["write/" + key], stage, controller.signal);
  return request<T>(path, { ...options, headers }, timeout).finally(() => controller.abort());
}
// Large writes may send more data and need verified saves to finish.
export async function resumeWrite<T>(
  path: string,
  options: RequestInit,
  timeout = 120000,
  recover = false,
  accepted?: (value?: unknown) => void,
  waiting?: (stage?: string) => void,
): Promise<T> {
  if (recover && ["accounts", "setup/accounts"].includes(path)) {
    const body = JSON.parse(String(options.body || "{}")) as {
      kind: string;
      name?: string;
      label?: string;
      currency: string;
    };
    const parent = (
        {
          bank: "Assets:Bank",
          card: "Liabilities:Credit Cards",
          cash: "Assets:Cash",
          wallet: "Assets:Wallet",
          loan: "Liabilities:Loans",
          investment: "Assets:Investments",
          person: "Assets:People",
        } as Record<string, string>
      )[body.kind],
      account = parent + ":" + (body.label || body.name || "").trim();
    const known = await transport<{ accounts: string[] }>("setup", {}, timeout);
    if (parent && known.accounts.includes(account)) {
      const current = await transport<{ account_currency: string; commit_id: string }>(
        "settings?account=" + encodeURIComponent(account),
        {},
        timeout,
      );
      if (current.account_currency === body.currency)
        return { ...body, account, commit_id: current.commit_id, replayed: true } as T;
    }
  }
  if (recover && path === "setup/opening") {
    const body = JSON.parse(String(options.body || "{}")) as { operation_id?: string };
    if (body.operation_id) {
      const result = await transport<{ committed?: boolean }>(
        "setup/operations/" + body.operation_id,
        {},
        timeout,
      );
      if (result.committed !== false) return result as T;
    }
  }
  if (
    recover &&
    [
      "settings/name",
      "settings/default-currency",
      "settings/time-zone",
      "accounts/currency",
    ].includes(path)
  ) {
    const wanted = JSON.parse(String(options.body || "{}")) as {
      name?: string;
      currency?: string;
      timeZone?: string | null;
      account?: string;
    };
    const current = await transport<{
      name: string;
      currency: string;
      timeZone: string | null;
      account_currency?: string;
      commit_id: string;
    }>(
      "settings" + (wanted.account ? "?account=" + encodeURIComponent(wanted.account) : ""),
      {},
      timeout,
    );
    const matches =
      path === "settings/name"
        ? current.name === wanted.name
        : path === "settings/time-zone"
          ? current.timeZone === wanted.timeZone
          : path === "accounts/currency"
            ? current.account_currency === wanted.currency
            : current.currency === wanted.currency;
    if (matches) return { ...wanted, commit_id: current.commit_id, replayed: true } as T;
  }
  // A payment dated "today" that the server never got must not keep that date tomorrow.
  if (recover && /^drafts\/[^/]+\/(usual|bill)$/.test(path)) {
    const { date, client_time } = JSON.parse(String(options.body)) as {
      date?: string;
      client_time?: string;
    };
    if (date && date === client_time?.slice(0, 10) && date !== localDate()) {
      const { state } = await transport<Draft>(path.replace(/\/[^/]+$/, ""), {}, timeout);
      if (state === "editing") throw new ApiError(409, DAY_CHANGED);
    }
  }
  // Usual and bill endpoints already validate their frozen request hash/body
  // on replay, including queued and completed drafts. Let that check run.
  const source = path.match(
    /^(drafts\/[^/]+)\/(hand-add|approve-accounts)$|^(statements\/[^/]+)\/apply$/,
  );
  const cancellation = path.match(/^(statements\/[^/]+)\/cancel$/);
  if (cancellation) markApplyCancellation(cancellation[1]);
  const result = await committedResult(
    path,
    async (direct) => {
      if (recover && path === "setup/import") {
        const body = JSON.parse(String(options.body || "{}")) as { sessions: string[] };
        const sessions = await Promise.all(
          body.sessions.map((id) => transport<{ state: string }>("statements/" + id, {}, timeout)),
        );
        if (sessions.every((item) => ["applying", "applied"].includes(item.state)))
          return { sessions } as T;
      }
      if (recover && source) {
        const value = await transport<{
          state: string;
          result?: unknown;
          claim?: unknown;
          finished_by?: unknown;
          account_question?: unknown;
        }>(source[1] || source[3], {}, timeout);
        // An added Hand draft counts only if this endpoint finished it: after an
        // expired claim the agent may have added the draft from the original words.
        const action = source[2],
          pending = ["queued", "working"].includes(value.state),
          committed =
            value.state === "added" &&
            !!value.result &&
            (action !== "hand-add" || !!value.finished_by);
        // A queued draft can still be claimed for Hand, or waiting for account
        // consent. Only the marker set by this endpoint proves it was accepted.
        const sent = source[3]
          ? ["applying", "applied"].includes(value.state)
          : committed ||
            (action === "hand-add" && pending && !!value.finished_by && !value.claim) ||
            (action === "approve-accounts" && value.state === "queued" && !value.account_question);
        if (sent) return value as T;
      }
      if (!direct || !waiting) return transport<T>(path, options, timeout);
      const key = crypto.randomUUID().replaceAll("-", ""),
        controller = new AbortController();
      const headers = new Headers(options.headers);
      headers.set("X-Save-Attempt", key);
      void waitForSaveProgress(["write/" + key], waiting, controller.signal);
      return transport<T>(path, { ...options, headers }, timeout).finally(() => controller.abort());
    },
    (source) => transport(source, {}, timeout),
    (slow) => new Promise((resolve) => setTimeout(resolve, slow ? 1000 : 250)),
    (value) =>
      new ApiError(
        409,
        value.error || value.refusal?.message || "The entry was not saved. Open Queue to check it.",
        { detail: value.refusal },
      ),
    accepted,
    waiting,
    async (targets) => (await waitForSaveProgress(targets, waiting))?.ready,
  );
  completeWrite(path, options, result);
  return result;
}
/** All successful paths, including shelf retry and reload recovery, publish the
 * same tombstones and notifications before the job is acknowledged. */
function completeWrite(path: string, options: RequestInit, result: unknown) {
  const value = result as { refused?: boolean; trashed?: boolean } | undefined;
  if (value?.refused) return;
  const method = (options.method || "GET").toUpperCase();
  if (["GET", "HEAD"].includes(method)) return;
  const queue = path.match(/^(drafts|statements)\/([^/]+)$/);
  if (queue && method === "DELETE") {
    if (value?.trashed === false) {
      forgetRemoved(queue[2]);
    } else {
      rememberRemoved({ id: queue[2] });
    }
  }
  if (path.startsWith("retention/operations/")) {
    const body = JSON.parse(String(options.body || "{}")) as {
      action: string;
      item_id?: string;
      items?: string[];
    };
    if (body.action === "queue-restore" && body.item_id) {
      forgetRemoved(body.item_id);
    }
    if (["restore", "remove", "queue-restore"].includes(body.action))
      window.dispatchEvent(
        new CustomEvent("trash-items-removed", { detail: body.items || [body.item_id] }),
      );
  }
  if ((queue && method === "DELETE") || path.startsWith("retention/operations/"))
    window.dispatchEvent(new Event("drafts-changed"));
}
async function readJson<T>(response: Response): Promise<T> {
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    throw new ApiError(response.status, errorMessage(response.status, body), body);
  }
  return response.status === 204 ? (undefined as T) : ((await response.json()) as T);
}

export type SnapshotRead<T> = { etag: string | null; value: T; fresh?: false };
const conditionalCache = new Map<string, SnapshotRead<unknown>>();
const conditionalOrder = new Map<string, { issued: number; shown: number }>();
async function readConditional<T>(
  path: string,
  signal: AbortSignal | undefined,
  timeout: number,
  shouldCache: (value: T) => boolean = () => true,
): Promise<T> {
  if (departing) throw new DOMException("Request cancelled", "AbortError");
  let order = conditionalOrder.get(path);
  if (!order) {
    order = { issued: 0, shown: 0 };
    conditionalOrder.set(path, order);
  }
  const ticket = ++order.issued;
  const previous = conditionalCache.get(path) as SnapshotRead<T> | undefined;
  const next = await readSnapshot(path, previous, signal, timeout);
  if (!signal?.aborted && ticket >= order.shown && next.fresh !== false) {
    if (shouldCache(next.value) && next.etag) conditionalCache.set(path, next);
    else conditionalCache.delete(path);
    order.shown = ticket;
  }
  return next.value;
}
export function readSnapshot<T>(
  path: string,
  previous?: SnapshotRead<T>,
  signal?: AbortSignal,
  timeout = REQUEST_TIMEOUT_MS,
) {
  const headers = previous?.etag ? { "If-None-Match": previous.etag } : undefined;
  return transport<SnapshotRead<T>>(path, { signal, headers }, timeout, async (response) => {
    if (response.status === 304 && previous) return previous;
    const value = await readJson<T & { fresh?: boolean }>(response);
    return {
      etag: response.headers.get("etag"),
      value,
      ...(value?.fresh === false ? { fresh: false } : {}),
    };
  });
}

export function conditionalList<T extends object>(
  path: string,
  live = false,
  project?: (value: T) => T,
) {
  let cached: SnapshotRead<T> | undefined,
    issued = 0,
    shown = 0;
  return async (signal?: AbortSignal): Promise<T & { fresh?: false }> => {
    const ticket = ++issued;
    const next = await readSnapshot(path, cached, signal);
    if (cached && ticket < shown) return cached.value;
    // Validate and reduce a new body before accepting its ETag. A 304 already
    // points at the reduced snapshot.
    if (project && next !== cached) next.value = project(next.value);
    if (next.fresh === false)
      return { ...(live ? next.value : (cached?.value ?? next.value)), fresh: false };
    if (!signal?.aborted) {
      cached = next;
      shown = ticket;
    }
    return next.value;
  };
}

async function transport<T>(
  path: string,
  options: RequestInit,
  timeout: number,
  decode = readJson<T>,
): Promise<T> {
  if (departing) throw new DOMException("Request cancelled", "AbortError");
  const item = path.match(/^drafts\/([^/]+)/)?.[1],
    method = (options.method || "GET").toUpperCase();
  if (
    item &&
    (isRemoved(item) || isRemovalPending(item)) &&
    !["GET", "HEAD", "DELETE"].includes(method)
  )
    throw new DOMException("Item moved to Trash", "AbortError");
  const read = ["GET", "HEAD"].includes((options.method || "GET").toUpperCase());
  // A write can already be in flight before pagehide. Keep ordinary JSON writes
  // alive too, without changing explicit cancellation. Eight thousand UTF-16
  // units use at most 24 KiB, leaving room in the browser's 64 KiB budget for
  // another autosave; larger supported inputs retain the normal transport.
  const smallBody = typeof options.body === "string" && options.body.length <= 8192;
  const keepalive = options.keepalive ?? (read || smallBody);
  const controller = new AbortController(),
    timer = setTimeout(() => controller.abort(), timeout);
  let rejectCancellation: ((reason: DOMException) => void) | undefined;
  const cancellation =
    read && keepalive && options.signal
      ? new Promise<never>((_, reject) => {
          rejectCancellation = reject;
        })
      : null;
  const abortError = () => new DOMException("Request cancelled", "AbortError");
  // Read cancellation is logical: the caller stops waiting immediately, while a
  // keepalive transport finishes safely across WebKit document teardown. Writes
  // retain transport cancellation. Both retain the original network deadline.
  const cancelled = () => {
    if (read && keepalive) rejectCancellation?.(abortError());
    else controller.abort();
  };
  let started = false;
  try {
    if (options.signal?.aborted) throw abortError();
    options.signal?.addEventListener("abort", cancelled, { once: true });
    started = true;
    const operation = (async () => {
      try {
        const response = await fetch(apiUrl(path), {
          ...options,
          keepalive,
          signal: controller.signal,
          cache: "no-store",
        });
        return await decode(response);
      } finally {
        clearTimeout(timer);
      }
    })();
    return await (cancellation ? Promise.race([operation, cancellation]) : operation);
  } catch (error) {
    if (error instanceof Error && error.name === "AbortError" && options.signal?.aborted)
      throw error;
    if (error instanceof Error && error.name === "AbortError")
      throw new Error("The server took too long. Try again.");
    if (error instanceof TypeError)
      throw new Error("Could not reach the live server. Check your connection and try again.");
    throw error;
  } finally {
    if (!started) clearTimeout(timer);
    options.signal?.removeEventListener("abort", cancelled);
  }
}

/** A removal is visibly pending until its own committed response. List reads
 * may finish in any order; keep the last visible item in that slot meanwhile. */
const visibleItems = new Map<string, { id: string; trashed_at?: string | null }>();
const pendingRemovals = () =>
  writeSnapshot().filter(
    (item) =>
      item.method === "DELETE" &&
      /^(drafts|statements)\/[^/]+$/.test(item.path) &&
      ["queued", "saving", "waiting"].includes(item.state),
  );
export const isRemovalPending = (id: string) =>
  pendingRemovals().some((item) => item.path.split("/")[1] === id);
export const pendingRemovalItem = <T>(id: string) =>
  isRemovalPending(id) ? (visibleItems.get(id) as T | undefined) : undefined;
export function keepPendingItems<T extends { id: string; trashed_at?: string | null }>(
  kind: "drafts" | "statements",
  items: T[],
  previous?: T[],
): T[] {
  const pending = pendingRemovals()
    .filter((item) => item.path.startsWith(kind + "/"))
    .map((item) => item.path.split("/")[1]);
  // Queue summaries are scoped to the rows still visible in the caller. Never
  // put them in the shared detail cache or retain them after they leave Queue.
  if (previous && !pending.length) return items;
  const visible = previous ? new Map(previous.map((item) => [item.id, item])) : visibleItems;
  const result = items.map((item) => {
    if (pending.includes(item.id)) return (visible.get(item.id) || item) as T;
    if (!previous && !item.trashed_at) visibleItems.set(item.id, item);
    return item;
  });
  for (const id of pending)
    if (!result.some((item) => item.id === id) && visible.has(id))
      result.push(visible.get(id) as T);
  return result;
}
// A read started before a discard must never undo it. A later fresh Queue
// snapshot can observe a restore from another tab, even on a validated 304.
type RemovedItem = { id: string; trashed_at?: string | null };
const removed = new Map<string, { item: RemovedItem; revision: number }>();
export let removalRevision = 0;
export function forgetRemoved(id: string) {
  removed.delete(id);
  window.dispatchEvent(new CustomEvent("item-restored", { detail: id }));
}
export function restoreListedItem(id: string, started: number) {
  const marker = removed.get(id);
  if (!marker || marker.revision > started || isRemovalPending(id)) return false;
  forgetRemoved(id);
  return true;
}
export const isRemoved = (id: string) => removed.has(id);
export const removedItem = <T>(id: string) => removed.get(id)?.item as T | undefined;
export function rememberRemoved<T extends RemovedItem>(item: T) {
  removed.set(item.id, {
    item: { ...item, trashed_at: item.trashed_at || new Date().toISOString() },
    revision: ++removalRevision,
  });
}
export const json = (method: string, body?: unknown): RequestInit => ({
  method,
  ...(body === undefined
    ? {}
    : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }),
});
const readList = conditionalList<Draft[]>("drafts?include_added=true");
const readQueue = conditionalList<{ drafts: Draft[]; review: ReviewQueue }>(
  "drafts?include_added=true&include_review=true",
  true,
);
export const api = {
  correctionForm: (id: string, review?: ReviewLink) =>
    request<Draft>(`entries/${id}/correction-form`, json("POST", review)),
  correct: (id: string, op: string, body: object, options: WriteOptions = {}) =>
    request<CorrectionResult>(
      `entries/${id}/corrections/${op}`,
      { ...json("POST", body), ...options },
      120000,
    ),
  receiptDismiss: (id: string) => request<Draft>(`drafts/${id}/receipt-dismiss`, json("POST", {})),
  receiptChoice: (
    id: string,
    choice: "use" | "keep",
    version: string | undefined,
    options: WriteOptions = {},
  ) =>
    request<Draft>(
      `drafts/${id}/receipt-choice`,
      { ...json("POST", { choice, version }), ...options },
      120000,
    ),
  // A small health request gets a short deadline so a lost connection shows promptly.
  health: (signal?: AbortSignal) =>
    readConditional<{ ok: boolean; data?: import("../data").DataStatus }>(
      "health",
      signal,
      5000,
      (value) => value.ok === true,
    ),
  list: async (signal?: AbortSignal) => keepPendingItems("drafts", await readList(signal)),
  queue: async (signal?: AbortSignal) => {
    const value = await readQueue(signal);
    return { ...value, drafts: keepPendingItems("drafts", value.drafts) };
  },
  get: async (id: string, signal?: AbortSignal) => {
    if (removed.has(id)) return removedItem<Draft>(id)!;
    const pending = pendingRemovalItem<Draft>(id);
    if (pending) return pending;
    const value = await request<Draft>(`drafts/${encodeURIComponent(id)}`, { signal });
    if (value.trashed_at && !isRemovalPending(id)) rememberRemoved(value);
    return removedItem<Draft>(id) || keepPendingItems("drafts", [value])[0];
  },
  create: (
    text: string,
    pieces: unknown,
    client_updated_at = 0,
    declined_rules?: string[],
    page?: AddPage,
  ) =>
    request<Draft>(
      "drafts",
      json("POST", {
        text,
        pieces,
        client_updated_at,
        ...(declined_rules?.length ? { declined_rules } : {}),
        page,
        ...clientTime(),
      }),
    ),
  edit: (
    id: string,
    text?: string,
    pieces?: unknown,
    client_updated_at?: number,
    declined_rules?: string[],
    file_choices?: Draft["file_choices"],
    page?: AddPage,
  ) =>
    request<Draft>(
      `drafts/${id}`,
      json("PATCH", {
        ...(text !== undefined ? { text } : {}),
        ...(pieces !== undefined ? { pieces } : {}),
        ...(client_updated_at !== undefined ? { client_updated_at } : {}),
        ...(declined_rules !== undefined ? { declined_rules } : {}),
        ...(file_choices !== undefined ? { file_choices } : {}),
        page,
        ...clientTime(),
      }),
    ),
  save: (id: string, page?: AddPage) =>
    request<Draft>(`drafts/${id}/save`, json("POST", { page, ...clientTime() })),
  answer: (id: string, answer: string, rule_choice?: string) =>
    request<Draft>(`drafts/${id}/answer`, json("POST", { answer, rule_choice })),
  allowFile: (id: string, file_warning: string) =>
    request<Draft>(`drafts/${id}/answer`, json("POST", { answer: "Read it anyway", file_warning })),
  chooseAdd: (id: string, key: string) =>
    request<Draft>(`drafts/${id}/answer`, json("POST", { prepared_choice: key })),
  currency: (id: string, body: { amount?: string; rate?: string; estimate: boolean }) =>
    request<Draft>(`drafts/${id}/currency`, json("POST", body)),
  claim: (id: string, claim_token?: string, previous_token?: string) =>
    request<{
      draft: Draft;
      claim_token: string;
      form: Proposal;
      original_form?: Proposal;
      baseline?: { form: Proposal; sources: string[]; reason: string; files: Draft["files"] };
    }>(`drafts/${id}/claim`, json("POST", { claim_token, previous_token })),
  handForm: (
    id: string,
    claim_token: string,
    proposal: Proposal,
    sources?: string[],
    reason?: string,
  ) =>
    request<HandChecks>(
      `drafts/${id}/hand-form`,
      json("POST", {
        claim_token,
        proposal,
        ...(sources ? { sources } : {}),
        ...(reason !== undefined ? { reason } : {}),
      }),
    ),
  handAdd: (
    id: string,
    claim_token: string,
    proposal_hash: string,
    approved_accounts: string[],
    options: WriteOptions = {},
  ) =>
    request<Draft>(`drafts/${id}/hand-add`, {
      ...json("POST", { claim_token, proposal_hash, approved_accounts }),
      ...options,
    }),
  editStatus: (id: string) =>
    request<{ changed: boolean; entry_id: string; date: string | null }>(
      `drafts/${id}/edit-status`,
    ),
  cancelEdit: (id: string, claim_token: string) =>
    request<{ cancelled: boolean }>(`drafts/${id}/cancel-edit`, json("POST", { claim_token })),
  release: (id: string, claim_token: string, proposal?: Proposal) =>
    request<Draft>(`drafts/${id}/release`, json("POST", { claim_token, proposal })),
  approveAccounts: (id: string, proposal_hash: string) =>
    request<Draft>(`drafts/${id}/approve-accounts`, json("POST", { proposal_hash })),
  resolveRefusal: (id: string, action: "edit" | "answer") =>
    request<Draft>(`drafts/${id}/resolve-refusal`, json("POST", { action })),
  retryCheck: (id: string) =>
    request<{ replace_edits: boolean; version: string }>(`drafts/${id}/retry-check`),
  retry: (id: string, replace_edits?: string, passwords?: Record<string, string>) =>
    request<Draft>(
      `drafts/${id}/retry`,
      json("POST", passwords ? { passwords } : replace_edits ? { replace_edits } : undefined),
    ),
  stop: (id: string, attempt: string) =>
    request<Draft>(`drafts/${id}/stop`, json("POST", { attempt })),
  keepAnswer: (id: string, question_index: number, answer: string, updated_at = 0) =>
    request<Draft>(
      `drafts/${id}/unsent-answer`,
      json("PATCH", { question_index, answer, updated_at }),
    ),
  cancelUpload: (id: string, token: string) =>
    request<Draft>(`drafts/${id}/uploads/${token}`, json("DELETE")),
  discard: (id: string, claim_token?: string) =>
    request<{ trashed: false } | undefined>(
      `drafts/${id}`,
      json("DELETE", claim_token ? { claim_token } : undefined),
    ),
  remove: (id: string, file: string, claimToken?: string, page?: AddPage) => {
    const query = new URLSearchParams({
      ...(claimToken ? { claim_token: claimToken } : {}),
      ...(page ? { tab: page.tab, seen: page.seen || "" } : {}),
    }).toString();
    return request<Draft>(`drafts/${id}/files/${file}${query ? "?" + query : ""}`, json("DELETE"));
  },
};
/** The owner stopped the agent on this item, or on its receipt. */
export const isStopped = (d: Draft) =>
  d.receipt_reading
    ? d.receipt_reading.state === "failed" && !!d.receipt_reading.stopped
    : d.state === "failed" && !!d.stopped;
export const fileUrl = (id: string, file: string) =>
  apiUrl(`drafts/${encodeURIComponent(id)}/files/${encodeURIComponent(file)}`);
/** XHR exposes upload progress; the browser supplies the multipart boundary. */
export function upload(
  id: string,
  file: File,
  progress: (value: number) => void,
  signal?: AbortSignal,
  token?: string,
  claimToken?: string,
  page?: AddPage,
): Promise<Draft> {
  return new Promise((resolve, reject) => {
    // Receipts can be large and take longer to transfer over a slow connection.
    const xhr = new XMLHttpRequest();
    xhr.open("POST", apiUrl(`drafts/${id}/files`));
    xhr.timeout = 120000;
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) progress(Math.round((e.loaded / e.total) * 100));
    };
    const abort = () => {
      xhr.abort();
      reject(new DOMException("Upload cancelled", "AbortError"));
    };
    xhr.onabort = () => reject(new DOMException("Upload cancelled", "AbortError"));
    xhr.onloadend = () => signal?.removeEventListener("abort", abort);
    signal?.addEventListener("abort", abort, { once: true });
    if (signal?.aborted) {
      abort();
      return;
    }
    xhr.onerror = () => reject(new Error("Upload interrupted. Check your connection and retry."));
    xhr.ontimeout = () => reject(new Error("Upload took too long. Retry this file."));
    xhr.onload = () => {
      let body;
      try {
        body = JSON.parse(xhr.responseText);
      } catch {
        reject(new Error("The server returned an unreadable upload response. Retry."));
        return;
      }
      if (xhr.status >= 200 && xhr.status < 300) resolve(body);
      else reject(new ApiError(xhr.status, errorMessage(xhr.status, body), body));
    };
    const data = new FormData();
    data.append("files", file);
    if (token) data.append("upload_id", token);
    if (claimToken) data.append("claim_token", claimToken);
    for (const [key, value] of Object.entries(page || {})) if (value) data.append(key, value);
    xhr.send(data);
  });
}
