import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { api, isStopped, type Draft } from "./live/api";
import { StopAgent } from "./live/stop-agent";
import { AgentProgress } from "./live/agent-progress";
import { failureText } from "./live/plain-text";
import { RecordChanges, useChangeSet } from "./change-set";
import { useWordsRequest, WordsField } from "./words-request";
import { reviewPost } from "./review/weekly-api";
import { formatTimestamp } from "./date-time";
import { ErrorText, announce, plural } from "./ui";
import "./styles/payment-match.css";
import "./styles/live.css";

function WordsDialog({
  records,
  subject,
  close,
}: {
  records: string[];
  subject?: string;
  close: () => void;
}) {
  const title = useId(),
    dialog = useRef<HTMLDialogElement>(null);
  const [text, setText] = useState(""),
    { busy, error, send } = useWordsRequest(records);
  // A layout effect closes the dialog while it is still in the page, so focus returns to its opener.
  useLayoutEffect(() => {
    const node = dialog.current!;
    node.showModal();
    node.querySelector("textarea")?.focus();
    return () => node.close();
  }, []);
  return createPortal(
    <dialog
      className="payment-match change-set"
      aria-labelledby={title}
      ref={dialog}
      // The entry behind it has its own Escape and arrow keys.
      onKeyDown={(e) => e.stopPropagation()}
      onCancel={(e) => {
        e.preventDefault();
        if (!busy) close();
      }}
      onClose={() => {
        if (dialog.current?.open) return;
        // The browser closes it at a second Escape. Keep it for the result.
        if (busy) dialog.current?.showModal();
        else close();
      }}
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void send(text.trim());
        }}
      >
        <header>
          <h2 id={title}>Fix in words</h2>
          <p>
            {subject && `About ${subject}. `}
            The agent finds the records and proposes the changes in Queue. Nothing is saved until
            you approve them.
          </p>
        </header>
        <div className="match-options">
          <WordsField
            label="What should change?"
            value={text}
            onChange={setText}
            placeholder={
              records.length
                ? "This was a gift, not groceries"
                : "The gym payments since June belong under Health"
            }
          />
        </div>
        <footer>
          {error && <p role="alert">{error}</p>}
          <div className="match-actions">
            <button type="button" className="button" disabled={busy} onClick={close}>
              Cancel
            </button>
            <button className="button primary" disabled={busy || !text.trim()}>
              {busy ? "Sending…" : "Ask the agent"}
            </button>
          </div>
        </footer>
      </form>
    </dialog>,
    document.body,
  );
}

export function FixInWordsButton({
  records,
  subject,
  disabled,
}: {
  records: string[];
  subject?: string;
  disabled?: boolean;
}) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button
        type="button"
        className="button"
        disabled={disabled}
        onClick={(e) => {
          // Safari leaves a clicked button unfocused; the dialog returns focus to it.
          e.currentTarget.focus();
          setOpen(true);
        }}
      >
        Fix in words
      </button>
      {open && <WordsDialog records={records} subject={subject} close={() => setOpen(false)} />}
    </>
  );
}

const NEXT = {
  queued: "In the queue",
  working: "The agent is finding the records",
  changes: "",
  question: "The agent has a question",
  cannot: "The agent can’t do this",
  failed: "The agent couldn’t prepare these changes",
};

/** One request in Queue: what was said, the proposed changes, and the owner's approval. */
export function WordsDetail({
  draft: d,
  onAction,
  onSaved,
  onDiscard,
  blocked,
  progressPoll,
}: {
  draft: Draft;
  onAction: () => Promise<void>;
  onSaved: (changed: number) => void;
  onDiscard: typeof api.discard;
  blocked: boolean;
  progressPoll?: readonly Draft[];
}) {
  const words = d.words!,
    waiting = d.state === "queued" || d.state === "working";
  const [text, setText] = useState(""),
    [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  const set = useChangeSet(onSaved),
    { preview, state, check, clear } = set;
  const proposed = !waiting && words.state === "changes",
    // Each answer is a new proposal, even when the page never saw the agent working.
    proposal = proposed ? words.exchange.length : 0;
  // The server compiles the proposal against the ledger as it is now, so ask at every opening.
  useEffect(() => {
    if (proposal) void check({ draft: d.id, issue: "" });
    else clear();
  }, [proposal, d.id, check, clear]);
  async function act(work: () => Promise<unknown>, message: string) {
    setBusy(true);
    setError("");
    try {
      await work();
      announce(message);
      await onAction();
      return true;
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const ask = (reply?: string) =>
    void act(
      () => reviewPost("changes/words", { draft: d.id, text: reply }),
      "Sent to the agent.",
      // The words stay in the field until the item shows the agent's work on them.
    ).then((sent) => {
      if (sent) setText("");
    });
  const locked = busy || !!state;
  const reply = !waiting && (
    <form
      onSubmit={(e) => {
        e.preventDefault();
        ask(text.trim());
      }}
    >
      <WordsField
        label={words.state === "question" ? "Your answer" : "Ask for something different"}
        value={text}
        onChange={setText}
      />
      <button
        className={words.state === "question" ? "button primary" : "button"}
        disabled={locked || blocked || !text.trim()}
      >
        Send to the agent
      </button>
    </form>
  );
  const footer =
    d.state === "working" ? (
      <div className="detail-footer">
        <StopAgent
          attempt={d.queued_at || ""}
          requested={d.stop_requested}
          stop={(attempt) => api.stop(d.id, attempt)}
          onAction={onAction}
        />
      </div>
    ) : (
      <div className="detail-footer">
        <button
          className="button destructive"
          disabled={locked}
          onClick={() => void act(() => onDiscard(d.id), "Item moved to Trash.")}
        >
          Discard
        </button>
        <span className="footer-actions">
          {d.state === "failed" && (
            <button className="button primary" disabled={locked || blocked} onClick={() => ask()}>
              Try again
            </button>
          )}
          {proposed &&
            (preview || state ? (
              <button
                className="button primary"
                disabled={locked || !preview || !!text.trim()}
                onClick={() => void set.save()}
              >
                {state === "saving"
                  ? "Saving…"
                  : `Save ${plural(preview?.changes.length ?? 0, "change")}`}
              </button>
            ) : (
              <button
                className="button"
                disabled={busy}
                onClick={() => void check({ draft: d.id, issue: "" })}
              >
                Check again
              </button>
            ))}
        </span>
      </div>
    );
  return (
    <article className="panel draft-detail" aria-label="Item details" data-draft-id={d.id}>
      <div className="panel-header">
        <div>
          <h2 tabIndex={-1}>Fix in words</h2>
          <p>{formatTimestamp(d.client_time || d.created_at)}</p>
        </div>
      </div>
      <div className="panel-body draft-detail-body words-detail">
        <ol className="words-exchange" aria-label="Messages">
          {words.exchange.map((said) => (
            <li key={said.time + said.actor} data-actor={said.actor}>
              <strong>{said.actor === "user" ? "You" : "Agent"}</strong>
              <p>{said.text}</p>
            </li>
          ))}
        </ol>
        <section aria-label="Next step">
          <div role="status">
            {NEXT[words.state] && (
              <strong>{isStopped(d) ? "You stopped the agent" : NEXT[words.state]}</strong>
            )}
            {waiting && (
              <p className="live-hint">
                {d.waiting || "You check every change before anything is saved."}
              </p>
            )}
            {state === "checking" && <p className="live-hint">Checking the changes…</p>}
          </div>
          {d.state === "failed" && failureText(d.error) && (
            <p className="live-hint">{failureText(d.error)}</p>
          )}
          {d.state === "working" && progressPoll && (
            <AgentProgress path={`drafts/${d.id}`} poll={progressPoll} />
          )}
          {preview && (
            <>
              <h3>{plural(preview.changes.length, "change")} to check</h3>
              <RecordChanges preview={preview} />
            </>
          )}
          <ErrorText className="live-error">{set.error || error}</ErrorText>
          {!proposed && reply}
          {footer}
          {proposed && reply}
        </section>
      </div>
    </article>
  );
}
