import { useEffect, useRef, useState } from "react";
import { clientTime } from "../date-time";
import { Icon } from "../ui";
import { request } from "./api";
import type { WriteOwner } from "./direct-writes";
import { useCommittedError, useWriteCompletion } from "./write-completion";

export type Limits = { delete_days: number; trash_days: number; saved_hours: number };
export type TrashItem = {
  id: string;
  kind: "entry" | "queue" | "statement";
  entry_id?: string;
  description: string;
  removed_at: string;
  version?: string;
  reason: string;
  files: string[];
  owned_files?: string[];
  kept_files?: string[];
  expires_at: string;
};
export type RetentionResult = {
  item_id?: string;
  entry_id?: string;
  description?: string;
  refused?: boolean;
  reason?: string;
  data_stale?: boolean;
  data_pending?: boolean;
};

export const retentionChanged = () => window.dispatchEvent(new Event("drafts-changed"));
const operations = new Map<string, object>();

export async function retentionOperation(
  body: object,
  id: string = crypto.randomUUID().replaceAll("-", ""),
  owner?: WriteOwner,
) {
  if (!operations.has(id)) operations.set(id, { ...body, ...clientTime() });
  const result = await request<RetentionResult>(
    `retention/operations/${id}`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(operations.get(id)),
      writeOwner: owner,
    },
    120000,
  );
  if (result.data_stale && !result.data_pending)
    throw new Error(
      "The change was saved, but dashboard data could not refresh. Retry this action to refresh it.",
    );
  return result;
}

// The notice outlives the page that showed it (Explorer → Journal), so its state lives here.
let notice: RetentionResult | null = null,
  listening = false;
const listeners = new Set<() => void>();
const setNotice = (next: RetentionResult | null) => {
  notice = next;
  listeners.forEach((listener) => listener());
};
function listen() {
  if (listening || typeof window === "undefined") return;
  listening = true;
  window.addEventListener("entry-trashed", (event) =>
    setNotice((event as CustomEvent<RetentionResult>).detail),
  );
  window.addEventListener("trash-items-removed", (event) => {
    const ids = (event as CustomEvent<string[]>).detail;
    if (notice?.item_id && ids.includes(notice.item_id)) setNotice(null);
  });
}
listen();

export function RetentionNotice() {
  const op = useRef<string | null>(null);
  const [current, setCurrent] = useState(notice),
    [error, setError] = useCommittedError(
      (write) => write.path === `retention/operations/${op.current}`,
    ),
    [busy, setBusy] = useState(false);
  useWriteCompletion(
    (write) => write.path === `retention/operations/${op.current}`,
    (write) => {
      if (!(write.result as RetentionResult)?.refused) setNotice(null);
    },
  );
  useEffect(() => {
    listen();
    const update = () => {
      setCurrent(notice);
      setError("");
      op.current = null;
    };
    listeners.add(update);
    update();
    return () => {
      listeners.delete(update);
    };
  }, [setError]);
  // On Trash itself the item's own highlighted row carries Restore; the notice would repeat it.
  if (!current || location.pathname.startsWith(`${import.meta.env.BASE_URL}trash`)) return null;
  const restore = () => {
    setBusy(true);
    const id = op.current ?? crypto.randomUUID().replaceAll("-", "");
    op.current = id;
    void retentionOperation({ action: "restore", item_id: current.item_id }, id)
      .then(
        (r) => {
          if (r.refused) {
            setError(r.reason || "Restore refused");
            op.current = null;
          } else setNotice(null);
        },
        (e) => setError(e.message),
      )
      .finally(() => setBusy(false));
  };
  return (
    <div className="live-notice live-success retention-notice" role="status">
      <Icon name="check" />
      <div>
        <strong>{current.description} moved to Trash.</strong>
        <p>You can restore it from Trash until its time limit ends.</p>
        <div className="notice-actions">
          <button className="button" disabled={busy} onClick={restore}>
            {busy ? "Restoring…" : "Restore"}
          </button>
          <a href={`${import.meta.env.BASE_URL}trash/?item=${current.item_id}`}>Open Trash</a>
        </div>
        <div className="action-error-slot">
          {error && (
            <p role="alert" className="live-error">
              {error}
            </p>
          )}
        </div>
      </div>
    </div>
  );
}
