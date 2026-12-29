import { ErrorText } from "../ui";
import { useEffect, useState } from "react";
import { json, request } from "./api";
import { formatTimestamp } from "../date-time";

export type UpdateStatus = {
  enabled: boolean;
  current: string;
  latest?: string | null;
  checkedAt?: string | null;
  failed?: boolean;
  command?: string;
  /** The server can check, update and restart itself (server/maintenance.py). */
  manage?: boolean;
  run?: UpdateRun | null;
};
type UpdateRun = {
  action: "check" | "install" | "restart";
  state: "running" | "available" | "current" | "done" | "refused" | "failed";
  to?: string;
  notes?: string;
  step?: string;
  message?: string;
  restored?: boolean;
  problems?: string[];
};
const POLL_MS = 1500;
const LATEST = "You are on the latest version";
// Installing takes about a minute; a longer silence needs a look at the computer.
const LONG_SILENCE_MS = 5 * 60 * 1000;
/** The version that served this page: a different one means the page is out of date. */
let loaded: string | null = null;
let known: UpdateStatus | null = null,
  pending: Promise<void> | null = null;

function remember(value: UpdateStatus) {
  loaded ??= value.current;
  known = value;
}

/** Read the server's recorded update check (it never contacts the remote on request).
 *  The result is kept for the next Settings view and never changes an open one. */
export function refreshUpdateStatus() {
  pending ??= request<UpdateStatus>("update", { conditional: true })
    .then(remember, () => undefined)
    .finally(() => {
      pending = null;
    });
  return pending;
}
export const knownUpdateStatus = () => known;

export function UpdateNotice({ status }: { status: UpdateStatus | null }) {
  if (!status) return null;
  if (status.manage) return <UpdateControls initial={status} />;
  if (!status.enabled)
    return (
      <section className="settings-section update-notice">
        <h3>Updates</h3>
        <p className="live-hint">
          AgentExpense {status.current}. Daily release checks are off. The operator can enable them
          to contact the configured release source.
        </p>
      </section>
    );
  const command = status.command || "make update";
  return (
    <section
      className="settings-section update-notice"
      data-update-notice={status.latest ? "available" : status.failed ? "failed" : "current"}
    >
      <h3>Updates</h3>
      {status.latest ? (
        <>
          <p>
            <strong>AgentExpense {status.latest} is available.</strong> You have {status.current}.
          </p>
          <p className="live-hint">
            Run <code>{command}</code> in the AgentExpense folder on the computer that runs it.
          </p>
        </>
      ) : (
        <p className="live-hint">
          {status.failed
            ? `AgentExpense ${status.current}. The last check couldn’t read the list of releases; it tries again daily.`
            : status.checkedAt
              ? `${LATEST} (${status.current}), as of ${formatTimestamp(status.checkedAt)}.`
              : `AgentExpense ${status.current}. It checks for a newer release once a day.`}
        </p>
      )}
    </section>
  );
}

/** A changelog section as plain headings and lines: only what CHANGELOG.md uses. */
export function changelogBlocks(notes: string) {
  const blocks: { id: number; kind: "version" | "heading" | "item" | "text"; text: string }[] = [];
  let open = false;
  for (const [id, line] of notes.split("\n").entries()) {
    const text = line.trim().replace(/\*\*|`/g, "");
    const marker = line.match(/^(## |### |- |\d+\. )/)?.[1];
    if (!text) open = false;
    else if (marker === "## ")
      blocks.push({ id, kind: "version", text: text.slice(3).replace(/[[\]]/g, "") });
    else if (marker === "### ") blocks.push({ id, kind: "heading", text: text.slice(4) });
    else if (marker) {
      blocks.push(
        marker === "- " ? { id, kind: "item", text: text.slice(2) } : { id, kind: "text", text },
      );
      open = true;
    } else if (open) blocks[blocks.length - 1].text += " " + text;
    else {
      blocks.push({ id, kind: "text", text });
      open = true;
    }
  }
  return blocks;
}

function ReleaseNotes({ version, notes }: { version: string; notes: string }) {
  return (
    <details className="release-notes">
      <summary>What’s new in {version}</summary>
      <div tabIndex={0} role="region" aria-label={"What’s new in " + version}>
        {changelogBlocks(notes).map((block) =>
          block.kind === "version" ? (
            <h4 key={block.id}>{block.text}</h4>
          ) : block.kind === "heading" ? (
            <h5 key={block.id}>{block.text}</h5>
          ) : (
            <p key={block.id} data-item={block.kind === "item" || undefined}>
              {block.text}
            </p>
          ),
        )}
      </div>
    </details>
  );
}

function progress(run: UpdateRun, away: boolean) {
  if (run.action === "check") return "Checking for updates…";
  if (run.action === "restart") return "Restarting the server…";
  return `Updating to ${run.to}. ${away ? "The server is stopped for now" : run.step || "Starting"}…`;
}

/** `followed`: the run ended while this section was open, so its result is news. */
export function updateMessage(status: UpdateStatus, followed: boolean) {
  const run = status.run;
  if (run && ["refused", "failed"].includes(run.state)) return failure(status, run);
  if (followed && run?.state === "done" && run.action === "restart") return "The server restarted.";
  if (status.latest)
    return `AgentExpense ${status.latest} is available. You have ${status.current}.`;
  if (run?.state === "done" && run.action === "install")
    return `${followed ? `Updated to ${run.to}. ` : ""}${LATEST} (${status.current}).`;
  // Without a check, or after `make update` in a terminal, this is not known.
  return run?.state === "current" || (status.checkedAt && !status.failed)
    ? `${LATEST} (${status.current}).`
    : `You have AgentExpense ${status.current}. Check whether it is the latest version.`;
}

function failure(status: UpdateStatus, run: UpdateRun) {
  if (run.action === "check") return "The check didn’t finish.";
  if (run.action === "restart") return "The server didn’t restart.";
  return run.state === "refused" || run.restored
    ? `The update to ${run.to} didn’t go through. You still have ${status.current}.`
    : `The update to ${run.to} failed.`;
}

/** Check, update and restart from the page, followed through the server's restart. */
function UpdateControls({ initial }: { initial: UpdateStatus }) {
  const [status, setStatus] = useState(initial);
  const [sending, setSending] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState("");
  const [awaySince, setAwaySince] = useState<number | null>(null);
  const [silent, setSilent] = useState(false);
  const [followed, setFollowed] = useState(initial.run?.state === "running");
  const run = status.run;
  const running = run?.state === "running";
  useEffect(() => {
    if (!running) return;
    let stopped = false,
      timer = 0;
    const read = async () => {
      try {
        const next = await request<UpdateStatus>("update");
        if (stopped) return;
        remember(next);
        setStatus(next);
        setAwaySince(null);
        setSilent(false);
      } catch {
        if (stopped) return;
        // An update and a restart both stop the server; keep asking until it is back.
        setAwaySince((since) => {
          const from = since ?? Date.now();
          setSilent(Date.now() - from > LONG_SILENCE_MS);
          return from;
        });
      }
      timer = window.setTimeout(read, POLL_MS);
    };
    timer = window.setTimeout(read, POLL_MS);
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [running]);
  async function start(action: UpdateRun["action"], to?: string) {
    setSending(true);
    setError("");
    setConfirming(false);
    try {
      const next = await request<UpdateStatus>("update", json("POST", { action, to }));
      remember(next);
      setStatus(next);
      setFollowed(true);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "The request didn’t reach the server.");
    } finally {
      setSending(false);
    }
  }
  const busy = sending || running;
  const stale = !running && loaded !== null && loaded !== status.current;
  const problem = run && ["refused", "failed"].includes(run.state);
  return (
    <section
      className="settings-section update-notice"
      data-update-notice={running || problem ? run.state : status.latest ? "available" : "current"}
      aria-busy={busy}
    >
      <h3>Updates</h3>
      <div role="status">
        <p>{running ? progress(run, awaySince !== null) : updateMessage(status, followed)}</p>
        {problem && run.message && <p className="live-hint">{run.message}</p>}
        {problem && run.problems?.map((text) => <p key={text}>Not put back: {text}</p>)}
        {silent && (
          <p>
            The server hasn’t answered for several minutes. Check it on the computer that runs
            AgentExpense.
          </p>
        )}
      </div>
      {running && run.action === "install" && (
        <p className="live-hint">
          Saving is unavailable until the server is back, usually within two minutes. You can leave
          this page open.
        </p>
      )}
      {!running && status.latest && (
        <>
          {run?.state === "available" && run.to === status.latest && run.notes && (
            <ReleaseNotes version={run.to} notes={run.notes} />
          )}
          <p className="live-hint">
            The update saves a checkpoint of your ledger first and goes back to {status.current} if
            a step fails. Anything the agent is working on starts again afterwards.
          </p>
        </>
      )}
      <ErrorText className="live-error">{error}</ErrorText>
      {confirming ? (
        <div className="update-actions" role="group" aria-label="Restart the server?">
          <p>Restart the server? Anything the agent is working on starts again afterwards.</p>
          <button className="button primary" autoFocus onClick={() => void start("restart")}>
            Restart
          </button>
          <button className="button" onClick={() => setConfirming(false)}>
            Cancel
          </button>
        </div>
      ) : (
        <div className="update-actions">
          {stale && (
            <button className="button primary" onClick={() => location.reload()}>
              Reload the page
            </button>
          )}
          {!running && status.latest && (
            <button
              className="button primary"
              disabled={busy}
              onClick={() => void start("install", status.latest!)}
            >
              Update to {status.latest}
            </button>
          )}
          <button className="button" disabled={busy} onClick={() => void start("check")}>
            Check for updates
          </button>
          <button className="button" disabled={busy} onClick={() => setConfirming(true)}>
            Restart server
          </button>
        </div>
      )}
    </section>
  );
}
