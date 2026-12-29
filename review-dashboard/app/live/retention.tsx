import "../styles/live.css";
import { useWriteCompletion, useCommittedError } from "./write-completion";
import { retryWrite, writeSnapshot, type DirectWrite } from "./direct-writes";
import { ActionFeedback } from "./pending-actions";
import { useCallback, useContext, useEffect, useRef, useState } from "react";
import { request } from "./api";
import { LiveDraftsContext } from "./context";
import { formatTimestamp } from "../date-time";
import { Dialog, PageHeader, Icon, plural } from "../ui";
import { useInteractionSnapshot } from "./interaction";
import {
  retentionOperation,
  type Limits,
  type RetentionResult as Result,
  type TrashItem,
} from "./retention-notice";
type Eligibility = {
  entry_id: string;
  description: string;
  version: string;
  offered: boolean;
  reason: string;
  lock: string;
  delete_until: string;
  restore_until: string;
  limits: Limits;
  files: string[];
  kept: { path: string; citations: number }[];
  rule?: { id: string };
};
export function DeleteEntry({ id, onDeleted }: { id: string; onDeleted: () => void }) {
  const [status, setStatus] = useState<Eligibility | null>(null),
    [confirm, setConfirm] = useState(false),
    [reason, setReason] = useState(""),
    [error, setError] = useCommittedError(
      (write) => write.path === `retention/operations/${operation.current}`,
    ),
    [busy, setBusy] = useState(false);
  const currentId = useRef(id),
    mounted = useRef(true);
  currentId.current = id;
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const operation = useRef<string | null>(null),
    frozen = useRef<object | null>(null);
  useEffect(() => {
    let alive = true;
    setStatus(null);
    void request<Eligibility>(`entries/${id}/retention`).then(
      (value) => {
        if (alive) setStatus(value);
      },
      (e) => {
        if (alive) setError(e.message);
      },
    );
    return () => {
      alive = false;
    };
  }, [id]);
  async function remove(retry?: DirectWrite) {
    if (!status) return;
    setBusy(true);
    setError("");
    try {
      if (!frozen.current) {
        operation.current = crypto.randomUUID().replaceAll("-", "");
        frozen.current = { action: "delete", entry_id: id, version: status.version, reason };
      }
      const result = retry
        ? ((await retryWrite(retry.id)) as Result)
        : await retentionOperation(frozen.current, operation.current!);
      if (retry && writeSnapshot().find((value) => value.id === retry.id)?.state !== "saved")
        return;
      window.dispatchEvent(new CustomEvent("entry-trashed", { detail: result }));
      if (mounted.current && currentId.current === id) {
        setConfirm(false);
        onDeleted();
      }
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <section className="inspector-section retention-control" aria-label="Delete entry">
      {status?.offered ? (
        <>
          <button
            className="button destructive"
            onClick={() => {
              setConfirm(true);
              operation.current = null;
              frozen.current = null;
            }}
          >
            Delete
          </button>
          <p className="live-hint">
            Moves it to Trash, where you can restore it for{" "}
            {plural(status.limits.trash_days, "day")}. Offered until{" "}
            {formatTimestamp(status.delete_until)}, or until a statement includes it.
          </p>
        </>
      ) : status ? (
        <p className="live-hint retention-lock">
          <Icon name={status.lock === "statement" ? "integrity" : "pending"} />
          <span>
            {status.reason}{" "}
            <a href={`${import.meta.env.BASE_URL}explorer/?settings=retention`}>Settings</a>
          </span>
        </p>
      ) : (
        <p className="live-hint">Checking Delete availability…</p>
      )}
      <div className="action-error-slot">
        {error && (
          <p role="alert" className="live-error">
            {error}
          </p>
        )}
      </div>
      {confirm && status && (
        <Dialog
          title="Move this entry to Trash?"
          labelId="delete-entry-title"
          onClose={() => setConfirm(false)}
        >
          <div className="settings-body">
            <strong>{status.description}</strong>
            <p>
              It leaves the ledger and every view now. You can restore it until{" "}
              {formatTimestamp(status.restore_until)}.
            </p>
            {status.rule && (
              <p>The rule will be due again. Restoring this payment marks it paid again.</p>
            )}
            <section className="retention-files" aria-labelledby="delete-files-trash">
              <h3 id="delete-files-trash">Files to Trash</h3>
              {status.files.length ? (
                <ul>
                  {status.files.map((path) => (
                    <li key={path}>{path}</li>
                  ))}
                </ul>
              ) : (
                <p>None</p>
              )}
            </section>
            <section className="retention-files" aria-labelledby="delete-files-kept">
              <h3 id="delete-files-kept">Files kept in Bills</h3>
              {status.kept.length ? (
                <ul>
                  {status.kept.map((file) => (
                    <li key={file.path}>
                      {file.path} · cited by {file.citations}{" "}
                      {file.citations === 1 ? "other entry or bill" : "other entries"}
                    </li>
                  ))}
                </ul>
              ) : (
                <p>None</p>
              )}
            </section>
            <p>The audit log records this deletion.</p>
            <label className="dialog-field">
              Reason (optional)
              <textarea
                className="field"
                rows={3}
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                disabled={busy || !!frozen.current}
              />
            </label>
            <div className="action-error-slot">
              {error && (
                <p role="alert" className="live-error">
                  {error}
                </p>
              )}
            </div>
          </div>
          <ActionFeedback
            scope="retention"
            path={operation.current ? `retention/operations/${operation.current}` : null}
            onRetry={(item) => void remove(item)}
          />
          <footer className="dialog-footer">
            <button className="button" onClick={() => setConfirm(false)}>
              Cancel
            </button>
            <button
              className="button destructive-filled"
              disabled={busy}
              onClick={() => void remove()}
            >
              {busy ? "Moving…" : "Move to Trash"}
            </button>
          </footer>
        </Dialog>
      )}
    </section>
  );
}
export default function Trash() {
  const live = useContext(LiveDraftsContext);
  const hasLive = !!live;
  const [items, setItems] = useState<TrashItem[]>([]),
    [loaded, setLoaded] = useState(false),
    [error, setError] = useCommittedError((write) =>
      [...retryOps.current.values()].some(
        (operation) => write.path === `retention/operations/${operation.id}`,
      ),
    ),
    [busy, setBusy] = useState(false),
    [removing, setRemoving] = useState<TrashItem[] | null>(null),
    [emptying, setEmptying] = useState(false),
    [refused, setRefused] = useState<Record<string, string>>({});
  const [completed, setCompleted] = useState<Record<string, string>>({}),
    completedRef = useRef(completed);
  completedRef.current = completed;
  const [pendingItems, setPendingItems] = useState<string[]>([]),
    pendingSet = useRef(new Set<string>()),
    retryOps = useRef(new Map<string, { id: string; body: object }>());
  const op = useRef<{ id: string; body: object } | null>(null),
    generation = useRef(0),
    retryPoll = useRef<ReturnType<typeof setTimeout> | undefined>(undefined),
    alive = useRef(false),
    acting = useRef(false),
    selected = new URLSearchParams(location.search).get("item");
  const [visible, interaction, release] = useInteractionSnapshot(items, loaded && items.length > 0);
  useWriteCompletion(
    (write) =>
      [...retryOps.current.values()].some(
        (operation) => write.path === `retention/operations/${operation.id}`,
      ),
    (write) => {
      const body = JSON.parse(write.body) as { items?: string[]; item_id?: string };
      const ids = body.items || [body.item_id!];
      setRefused((values) =>
        Object.fromEntries(Object.entries(values).filter(([id]) => !ids.includes(id))),
      );
    },
  );
  const loadRef = useRef<() => void>(() => {});
  const load = useCallback(async () => {
    clearTimeout(retryPoll.current);
    if (acting.current) return;
    const run = ++generation.current;
    try {
      const result = await request<{ items: TrashItem[]; fresh?: false }>("trash", {
        conditional: true,
      });
      if (alive.current && run === generation.current) {
        if (result.fresh === false) {
          retryPoll.current = setTimeout(() => loadRef.current(), 400);
          return;
        }
        setItems((previous) => {
          const fresh = new Map(result.items.map((item) => [item.id, item]));
          return [
            ...previous
              .filter((item) => completedRef.current[item.id] || fresh.has(item.id))
              .map((item) => (completedRef.current[item.id] ? item : fresh.get(item.id)!)),
            ...result.items.filter((item) => !previous.some((old) => old.id === item.id)),
          ];
        });
        setLoaded(true);
      }
    } catch (e) {
      if (alive.current && run === generation.current) setError((e as Error).message);
    }
  }, [setError]);
  useEffect(() => {
    loadRef.current = () => void load();
    alive.current = true;
    void load();
    const changed = () => void load();
    const timer = hasLive ? undefined : setInterval(changed, 30000);
    window.addEventListener("drafts-changed", changed);
    return () => {
      alive.current = false;
      generation.current++;
      if (timer !== undefined) clearInterval(timer);
      clearTimeout(retryPoll.current);
      window.removeEventListener("drafts-changed", changed);
    };
  }, [hasLive, load]);
  const seenTrashCount = useRef<number | undefined>(live?.trashCount);
  useEffect(() => {
    if (!hasLive) return;
    if (seenTrashCount.current === live?.trashCount) return;
    seenTrashCount.current = live?.trashCount;
    void load();
  }, [hasLive, live?.trashCount, load]);
  async function act(body: object, retry?: DirectWrite) {
    const payload = body as { item_id?: string; items?: string[] },
      ids = payload.items || [payload.item_id!],
      signature = JSON.stringify(body);
    if (ids.some((id) => pendingSet.current.has(id))) return;
    ids.forEach((id) => pendingSet.current.add(id));
    setPendingItems([...pendingSet.current]);
    acting.current = true;
    generation.current++;
    setBusy(true);
    setError("");
    const operation = retryOps.current.get(signature) || {
      id: crypto.randomUUID().replaceAll("-", ""),
      body,
    };
    retryOps.current.set(signature, operation);
    op.current = operation;
    let applied = false;
    try {
      const result = retry
        ? ((await retryWrite(retry.id)) as Result)
        : await retentionOperation(operation.body, operation.id);
      if (retry && writeSnapshot().find((value) => value.id === retry.id)?.state !== "saved")
        return;
      if (result.refused) {
        setRefused((xs) => ({ ...xs, [result.item_id!]: result.reason! }));
        retryOps.current.delete(signature);
        op.current = null;
      } else {
        if (alive.current)
          setRemoving((current) =>
            current &&
            current.length === ids.length &&
            current.every((item) => ids.includes(item.id))
              ? null
              : current,
          );
        const action = result.unlinked_rules
          ? "restore-unlinked"
          : (body as { action: string }).action;
        const receipts = {
          ...completedRef.current,
          ...Object.fromEntries(ids.map((id) => [id, action])),
        };
        completedRef.current = receipts;
        setCompleted(receipts);
        retryOps.current.delete(signature);
        applied = true;
      }
      release();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      ids.forEach((id) => pendingSet.current.delete(id));
      setPendingItems([...pendingSet.current]);
      acting.current = pendingSet.current.size > 0;
      setBusy(acting.current);
      if (applied && !acting.current) void load();
    }
  }

  return (
    <section className="page live-page trash-page" {...interaction}>
      <PageHeader
        title="Trash"
        subtitle={`${visible.filter((item) => !completed[item.id]).length} ${visible.filter((item) => !completed[item.id]).length === 1 ? "item" : "items"}`}
      >
        <button
          className="button destructive"
          disabled={busy || !visible.some((item) => !completed[item.id])}
          onClick={() => {
            op.current = null;
            setEmptying(true);
            setRemoving(visible.filter((item) => !completed[item.id]));
          }}
        >
          Empty Trash
        </button>
      </PageHeader>
      <div className="trash-error-slot">
        {error && (
          <div role="alert" className="live-notice failure trash-error">
            <Icon name="alert" />
            <div>
              <strong>
                {error.startsWith("The change was saved")
                  ? "Saved. The views didn’t refresh."
                  : "Trash couldn’t be updated."}
              </strong>
              <p>{error}</p>
            </div>
          </div>
        )}
      </div>
      {!loaded && !error && <p role="status">Loading Trash…</p>}
      {loaded && !visible.length && (
        <div className="panel empty">
          <Icon name="check" />
          <strong>Trash is empty.</strong>
          <p>Removed entries and Queue items appear here until their time limit ends.</p>
        </div>
      )}
      <ActionFeedback
        scope="retention"
        path={op.current ? `retention/operations/${op.current.id}` : null}
        onRetry={(item) => void act(JSON.parse(item.body), item)}
      />
      <div className="panel trash-list">
        {visible.map((item) => (
          <article
            key={item.id}
            className={completed[item.id] ? "trash-result-row" : "trash-row"}
            data-selected={selected === item.id}
            id={`trash-${item.id}`}
          >
            <div>
              <h2>{item.description}</h2>
              <p className="live-hint">
                {item.kind === "entry" ? "Entry deleted" : "Queue item removed"} ·{" "}
                {formatTimestamp(item.removed_at)}
                {item.reason ? ` · ${item.reason}` : ""}
              </p>
              <ul className="filed-evidence">
                {item.files.map((file) => (
                  <li key={file}>{file}</li>
                ))}
              </ul>
              <p className="trash-outcome" role={completed[item.id] ? "status" : undefined}>
                {completed[item.id] ? (
                  completed[item.id] === "remove" ? (
                    "Removed for good."
                  ) : completed[item.id] === "restore-unlinked" ? (
                    "Restored. A rule it was linked to has been deleted, so that link was cleared."
                  ) : (
                    "Restored."
                  )
                ) : (
                  <>Removed for good {formatTimestamp(item.expires_at)}</>
                )}
              </p>
              {refused[item.id] && (
                <div className="live-notice failure trash-refusal" role="alert">
                  <Icon name="alert" />
                  <div>
                    <strong>Restore refused.</strong>
                    <p>{refused[item.id]}</p>
                  </div>
                </div>
              )}
            </div>
            <div className="trash-actions">
              <button
                className="button"
                disabled={!!completed[item.id] || pendingItems.includes(item.id)}
                onClick={() => {
                  void act({
                    action: item.kind === "entry" ? "restore" : "queue-restore",
                    item_id: item.id,
                    version: item.version,
                  });
                }}
              >
                {completed[item.id]
                  ? completed[item.id] === "remove"
                    ? "Removed"
                    : "Restored"
                  : "Restore"}
              </button>
              <button
                className="button destructive"
                disabled={!!completed[item.id] || pendingItems.includes(item.id)}
                onClick={() => {
                  op.current = null;
                  setEmptying(false);
                  setRemoving([item]);
                }}
              >
                Delete now
              </button>
            </div>
          </article>
        ))}
      </div>
      {removing && (
        <Dialog
          title={emptying ? "Empty Trash?" : "Delete this item for good?"}
          labelId="remove-trash-title"
          onClose={() => setRemoving(null)}
        >
          <div className="settings-body">
            <p>
              {removing.length === 1
                ? "This item will be removed for good:"
                : `These ${removing.length} items will be removed for good:`}
            </p>
            <ul className="trash-remove-list">
              {removing.map((item) => (
                <li key={item.id}>
                  <strong>{item.description}</strong>
                  {(item.owned_files || item.files).length > 0 && (
                    <p>Files removed from Trash: {(item.owned_files || item.files).join(", ")}</p>
                  )}
                  {!!item.kept_files?.length && (
                    <p>
                      Files in Bills, removed only if no remaining entry or bill cites them:{" "}
                      {item.kept_files.join(", ")}
                    </p>
                  )}
                </li>
              ))}
            </ul>
            <p>
              Shared files still cited by another entry stay in Bills. The ledger’s version history
              still keeps a copy. This removal is permanent.
            </p>
            <div className="action-error-slot">
              {error && (
                <p role="alert" className="live-error">
                  {error}
                </p>
              )}
            </div>
          </div>
          <ActionFeedback
            scope="retention"
            path={op.current ? `retention/operations/${op.current.id}` : null}
            onRetry={(item) => void act(JSON.parse(item.body), item)}
          />
          <footer className="dialog-footer">
            <button className="button" onClick={() => setRemoving(null)}>
              Cancel
            </button>
            <button
              className="button destructive-filled"
              disabled={busy}
              onClick={() => {
                const versions = removing.filter((item) => item.version);
                void act({
                  action: "remove",
                  items: removing.map((item) => item.id),
                  ...(versions.length && {
                    versions: Object.fromEntries(versions.map((item) => [item.id, item.version])),
                  }),
                });
              }}
            >
              {busy ? "Removing…" : emptying ? "Empty Trash" : "Delete now"}
            </button>
          </footer>
        </Dialog>
      )}
    </section>
  );
}
