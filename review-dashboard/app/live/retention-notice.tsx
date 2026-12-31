import { useEffect, useRef, useState } from "react";
import { clientTime } from "../date-time";
import { dayLabel, ErrorText, Icon } from "../ui";
import { json, request } from "./api";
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
  unlinked_rules?: string[];
  covered_dates?: { id: string; description: string; occurrence: string }[];
  refused?: boolean;
  reason?: string;
  data_stale?: boolean;
  data_pending?: boolean;
};

/** What a restore did, with any link to a recurring rule that it left out. */
export const restoredText = ({ unlinked_rules, covered_dates = [] }: RetentionResult) =>
  [
    "Restored.",
    unlinked_rules && "A rule it was linked to has been deleted, so that link was cleared.",
    ...covered_dates.map(
      ({ description, occurrence }) =>
        `Another payment already covers ${description} due ${dayLabel(occurrence)}, so this one is no longer linked to that rule.`,
    ),
  ]
    .filter(Boolean)
    .join(" ");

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
      ...json("POST", operations.get(id)),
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
let notice: (RetentionResult & { restored?: string }) | null = null;
const listeners = new Set<() => void>();
const setNotice = (next: typeof notice) => {
  notice = next;
  listeners.forEach((listener) => listener());
};
if (typeof window !== "undefined") {
  window.addEventListener("entry-trashed", (event) =>
    setNotice((event as CustomEvent<RetentionResult>).detail),
  );
  window.addEventListener("trash-items-removed", (event) => {
    const ids = (event as CustomEvent<string[]>).detail;
    if (notice?.item_id && ids.includes(notice.item_id)) setNotice(null);
  });
}

// A restore that left out a link says so. Any other one needs no more words.
const finish = (result?: RetentionResult) =>
  setNotice(
    notice && (result?.covered_dates || result?.unlinked_rules)
      ? { ...notice, restored: restoredText(result) }
      : null,
  );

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
      const result = write.result as RetentionResult | undefined;
      if (!result?.refused) finish(result);
    },
  );
  useEffect(() => {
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
          } else finish(r);
        },
        (e) => setError(e.message),
      )
      .finally(() => setBusy(false));
  };
  if (current.restored)
    return (
      <div className="live-notice live-success retention-notice" role="status">
        <Icon name="check" />
        <div>
          <strong>{current.description}</strong>
          <p>{current.restored}</p>
          <div className="notice-actions">
            <button className="button" onClick={() => setNotice(null)}>
              Dismiss
            </button>
          </div>
        </div>
      </div>
    );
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
          <ErrorText className="live-error">{error}</ErrorText>
        </div>
      </div>
    </div>
  );
}
