import {
  json,
  request,
  conditionalList,
  keepPendingItems,
  pendingRemovalItem,
  isRemovalPending,
  removedItem,
  rememberRemoved,
  isRemoved,
} from "./api";
import { clientTime } from "../date-time";
export type StatementRow = {
  date: string;
  serial: string;
  description: string;
  amount: string;
  direction: "Debit" | "Credit";
  page: number;
  citation?: { page?: number; line?: number; sheet?: string; row?: number };
  balance?: string | null;
  disposition?: string;
  foreignAmount: string | null;
  foreignCurrency: string | null;
  entry_id?: string;
  entry_description?: string;
  conversion_notes?: string[];
};
type Conversion = { old: string; billed: string };
export type Decision =
  | { action: "match"; entry_id: string }
  | { action: "account" | "pending"; account?: string }
  | { action: "reset" }
  | { action: "conversion"; entry_id?: string };
export type StatementItem = {
  row: StatementRow;
  rule: string;
  why: string;
  entry_id: string | null;
  entry_description: string | null;
  postings: { account: string; amount: string; commodity: string }[] | null;
  conversion?: Conversion;
  needs_user: boolean;
  decision: Decision | null;
  candidates: { entryId: string; date: string; description: string; conversion?: Conversion }[];
};
export type Summary = {
  account: string;
  end: string;
  source: string;
  "total-due"?: string;
  kind?: "bank";
  "closing-balance"?: string;
  rows: number;
};
export type StatementSession = {
  id: string;
  agent_verified?: boolean;
  learning?: Record<string, unknown> | null;
  learn_mapping?: boolean;
  state:
    | "agent_waiting"
    | "account_needed"
    | "currency_mismatch"
    | "locked"
    | "saved"
    | "reading"
    | "wrong_file"
    | "couldnt_read"
    | "already_filed"
    | "found"
    | "review"
    | "applying"
    | "failed"
    | "applied";
  opening?: { date: string; postings: { amount: string; commodity: string }[] } | null;
  file_currency?: string;
  candidate_accounts?: string[];
  reader?: string;
  suggested_account?: string;
  assigned_account?: string;
  original_name: string;
  client_time?: string;
  created_at: string;
  updated_at?: string;
  discarded_until?: string;
  trashed_at?: string | null;
  duplicate_of?: string;
  apply_started?: boolean;
  failure_reason?: string;
  /** The account's first statement opens at another balance than the ledger has. */
  opening_gap?: {
    statement: string;
    ledger: string;
    difference: string;
    currency: string;
    start: string;
    /** The one entry that makes up the difference, and the day that would settle it. */
    entry: {
      id: string;
      date: string;
      description: string;
      amount: string;
      move_to: string;
    } | null;
  };
  queued_at?: string;
  /** The agent's run on this file now. */
  reading_run?: { start: string };
  stop_requested?: boolean;
  checklist_revision?: string;
  replanned?: { time: string; reset: number };
  /** The list only: the ledger changed since this checklist was made. Opening it rebuilds it. */
  checklist_stale?: boolean;
  error: string | null;
  waiting: string | null;
  statement?: {
    kind?: "bank";
    sourceBalanceStyle?: "debt";
    readerName?: string;
    readerPersonal?: boolean;
    currency: string;
    account: string;
    accountLabel: string;
    periodStart: string;
    periodEnd: string;
    totalDue: string;
    previousBalance: string;
    purchasesCharges: string;
    paymentsCredits: string;
    rows: StatementRow[];
  };
  checks?: { ok: boolean; text: string }[];
  plan?: {
    items: StatementItem[];
    unmatched: { entry_id: string; date: string; description: string; amount: string }[];
  };
  result?: {
    changed: number;
    added: number;
    converted: number;
    confirmed?: AppliedMatch[];
    pending_matches?: (AppliedMatch & { reason: string })[];
    end: string;
    data_stale?: boolean;
    data_pending?: boolean;
    refresh_error?: string;
  } | null;
};
export type StatementQueueItem = Pick<
  StatementSession,
  | "id"
  | "state"
  | "original_name"
  | "created_at"
  | "error"
  | "discarded_until"
  | "duplicate_of"
  | "failure_reason"
  | "trashed_at"
> & {
  statement?: Pick<
    NonNullable<StatementSession["statement"]>,
    "account" | "accountLabel" | "currency" | "periodEnd"
  >;
};
type AppliedMatch = {
  id: string;
  description: string;
  date?: string;
  amount?: string;
  currency?: string;
};
export type StatementList = {
  sessions: StatementSession[];
  recoverable?: StatementSession[];
  filed: Summary[];
  accounts: string[];
};
const readList = conditionalList<StatementList>("statements");
// Older servers ignore the view. Drop their rows and plans before caching or
// comparing the poll, including when a tab spans an upgrade or rollback.
export function statementCaption(s: StatementQueueItem): StatementQueueItem {
  const { id, state, original_name, created_at, error, duplicate_of, trashed_at, statement } = s,
    { failure_reason } = s;
  if (!id || !state || typeof original_name !== "string" || !created_at)
    throw new Error("The statement list was incomplete. Try again.");
  const item: StatementQueueItem = { id, state, original_name, created_at, error };
  if (duplicate_of) item.duplicate_of = duplicate_of;
  if (trashed_at) item.trashed_at = trashed_at;
  if (failure_reason) item.failure_reason = failure_reason;
  if (statement) {
    const { account, accountLabel, currency, periodEnd } = statement;
    item.statement = { account, accountLabel, currency, periodEnd };
  }
  return item;
}
const readQueue = conditionalList<{ sessions: StatementQueueItem[] }>(
  "statements?view=queue-v1",
  false,
  ({ sessions }) => ({
    sessions: sessions.map(statementCaption),
  }),
);
export const statementsApi = {
  queue: async (signal?: AbortSignal, previous: StatementQueueItem[] = []) => {
    const value = await readQueue(signal);
    return { ...value, sessions: keepPendingItems("statements", value.sessions, previous) };
  },
  mapping: (id: string, enabled: boolean) =>
    request<StatementSession>(`statements/${id}/mapping`, json("POST", { enabled })),
  stop: (id: string, attempt: string) =>
    request<StatementSession>(`statements/${id}/stop`, json("POST", { attempt })),
  retry: (id: string) => request<StatementSession>(`statements/${id}/retry`, json("POST")),
  assign: (id: string, account: string) =>
    request<StatementSession>(`statements/${id}/account`, json("POST", { account })),
  list: async (signal?: AbortSignal) => {
    const value = await readList(signal);
    return { ...value, sessions: keepPendingItems("statements", value.sessions) };
  },
  get: async (id: string, signal?: AbortSignal) => {
    if (isRemoved(id)) return removedItem<StatementSession>(id)!;
    const pending = pendingRemovalItem<StatementSession>(id);
    if (pending) return pending;
    const result = await request<StatementSession>(`statements/${id}`, { signal });
    if (result.trashed_at && !isRemovalPending(id)) rememberRemoved(result);
    return removedItem<StatementSession>(id) || keepPendingItems("statements", [result])[0];
  },
  // Statement files get the same two-minute transfer window as receipts.
  upload: (file: File, token: string, signal?: AbortSignal) => {
    const data = new FormData();
    data.append("file", file);
    data.append("upload_id", token);
    for (const [key, value] of Object.entries(clientTime())) data.append(key, value);
    return request<StatementSession>("statements", { method: "POST", body: data, signal }, 120000);
  },
  cancelUpload: (token: string) => request<void>(`statements/uploads/${token}`, json("DELETE")),
  cancelApply: (id: string) => request<StatementSession>(`statements/${id}/cancel`, json("POST")),
  unlock: (id: string, password: string) =>
    request<StatementSession>(`statements/${id}/unlock`, json("POST", { password })),
  review: (id: string) => request<StatementSession>(`statements/${id}/review`, json("POST")),
  decide: (id: string, serial: string, body: Decision) =>
    request<StatementSession>(`statements/${id}/rows/${serial}`, json("PATCH", body)),
  apply: (id: string, checklist_revision: string) =>
    request<StatementSession>(`statements/${id}/apply`, json("POST", { checklist_revision })),
  discard: (id: string) => request<void>(`statements/${id}`, json("DELETE")),
  filed: (end: string, signal?: AbortSignal, account?: string) =>
    request<{ summary: Summary; rows: StatementRow[] }>(
      `statements/filed/${end}${account ? `?account=${encodeURIComponent(account)}` : ""}`,
      { signal },
    ),
  handover: (id: string) => request<StatementSession>(`drafts/${id}/statements`, json("POST")),
};
/** The owner stopped the agent while it read this file. */
export const isStoppedReading = (s: StatementQueueItem) =>
  s.state === "couldnt_read" && s.failure_reason === "stopped";
export const statementHref = (id: string) => `${import.meta.env.BASE_URL}queue/?session=${id}`;
export const filedHref = (end: string, account?: string) =>
  `${import.meta.env.BASE_URL}queue/?filed=${end}${account ? `&account=${encodeURIComponent(account)}` : ""}`;
