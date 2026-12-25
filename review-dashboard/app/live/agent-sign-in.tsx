import { useEffect, useRef, useState } from "react";
import { request } from "./api";
import type { AgentStatus } from "./agent-status";

type SignInRun = {
  adapter: string;
  name: string;
  state: "starting" | "waiting" | "confirming" | "checking" | "done" | "failed" | "cancelled";
  link?: string;
  /** Codex: the one-time code to enter on the linked page. */
  code?: string;
  /** Claude Code: the linked page gives a code to paste back. */
  paste?: boolean;
  message?: string;
};
const POLL_MS = 1500;
const ENDED = new Set(["done", "failed", "cancelled"]);

/** The programs the server can sign in without a terminal (server/sign_in.py). */
export const signsInHere = (status?: AgentStatus) =>
  ["codex", "claude"].includes(status?.adapter?.id || "") && !status?.adapter?.program_problem;

const ask = (body: { action: string; adapter?: string; code?: string }) =>
  // A POST even to read: only someone who may save can see the link and the code.
  request<{ run: SignInRun | null }>("agent-sign-in", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });

/** Sign the agent in from this page. `again` replaces a sign-in that still works. */
export function AgentSignIn({ status, again = false }: { status: AgentStatus; again?: boolean }) {
  const id = status.adapter?.id || "",
    name = status.adapter?.display_name || id;
  const [run, setRun] = useState<SignInRun | null>(null);
  const [sending, setSending] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState("");
  const [copied, setCopied] = useState(false);
  const [pasted, setPasted] = useState("");
  const mine = run?.adapter === id ? run : null;
  const active = !!mine && !ENDED.has(mine.state);
  const link = useRef<HTMLAnchorElement>(null);
  const waiting = mine?.state === "waiting";
  useEffect(() => {
    // Pick up a sign-in that this page started before it was reloaded.
    let stopped = false;
    ask({ action: "status" }).then(
      (value) => {
        if (!stopped && value.run && !ENDED.has(value.run.state)) setRun(value.run);
      },
      () => undefined, // Starting one says why it can't.
    );
    return () => {
      stopped = true;
    };
  }, []);
  useEffect(() => {
    if (!active) return;
    let stopped = false,
      timer = 0;
    const read = async () => {
      try {
        const value = await ask({ action: "status" });
        if (stopped) return;
        setRun(value.run);
        setError("");
      } catch {
        if (stopped) return;
        setError("The server isn’t answering. This page keeps trying.");
      }
      timer = window.setTimeout(read, POLL_MS);
    };
    timer = window.setTimeout(read, POLL_MS);
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [active]);
  useEffect(() => {
    if (waiting) link.current?.focus();
  }, [waiting]);
  async function send(action: string, code?: string) {
    setSending(true);
    setError("");
    setConfirming(false);
    setCopied(false);
    try {
      setRun((await ask({ action, adapter: id, code })).run);
      setPasted("");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "The request didn’t reach the server.");
    } finally {
      setSending(false);
    }
  }
  return (
    // Settings shows this inside its own form, which must not count a pasted code as a change.
    <div
      className="agent-sign-in"
      data-sign-in={mine?.state || "idle"}
      onChange={(event) => event.stopPropagation()}
    >
      {active ? (
        <>
          {waiting && mine.link ? (
            <ol>
              <li>
                <a ref={link} href={mine.link} target="_blank" rel="noopener noreferrer">
                  Open the {name} sign-in page
                </a>{" "}
                and sign in there.
              </li>
              {mine.paste ? (
                <li>
                  <label>
                    Paste the code it gives you
                    <input
                      className="field"
                      value={pasted}
                      onChange={(event) => setPasted(event.target.value)}
                      onKeyDown={(event) => {
                        if (event.key !== "Enter") return;
                        event.preventDefault();
                        if (pasted.trim() && !sending) void send("code", pasted);
                      }}
                      autoComplete="off"
                      autoCapitalize="none"
                      autoCorrect="off"
                      spellCheck={false}
                    />
                  </label>
                  <button
                    type="button"
                    className="button primary"
                    disabled={sending || !pasted.trim()}
                    onClick={() => void send("code", pasted)}
                  >
                    Finish sign-in
                  </button>
                </li>
              ) : (
                <li>
                  Enter this code there. It works for 15 minutes.
                  <span className="sign-in-code">
                    <code>{mine.code}</code>
                    <button
                      type="button"
                      className="button"
                      onClick={() =>
                        navigator.clipboard?.writeText(mine.code || "").then(
                          () => setCopied(true),
                          () => undefined,
                        )
                      }
                    >
                      {copied ? "Copied" : "Copy code"}
                    </button>
                  </span>
                </li>
              )}
            </ol>
          ) : (
            <p>
              {mine.state === "starting"
                ? `Starting the ${name} sign-in…`
                : mine.state === "confirming"
                  ? "Checking the code…"
                  : "Signed in. Checking the agent…"}
            </p>
          )}
          {mine.state !== "checking" && (
            <button
              type="button"
              className="button"
              disabled={sending}
              onClick={() => void send("cancel")}
            >
              Cancel sign-in
            </button>
          )}
        </>
      ) : confirming ? (
        <div role="group" aria-label={`Sign in to ${name} again?`}>
          <p>
            {id === "codex"
              ? "Codex is signed out as soon as this starts. If you don’t finish, the agent stays signed out."
              : "The current sign-in stays until the new one is finished."}
          </p>
          <div className="sign-in-actions">
            <button
              type="button"
              className="button primary"
              autoFocus
              disabled={sending}
              onClick={() => void send("start")}
            >
              Start sign-in
            </button>
            <button type="button" className="button" onClick={() => setConfirming(false)}>
              Keep the current one
            </button>
          </div>
        </div>
      ) : (
        <>
          {mine?.state === "failed" && <p>The sign-in didn’t work. {mine.message}</p>}
          {mine?.state === "done" && <p>Signed in to {name}.</p>}
          <button
            type="button"
            className={again ? "text-button" : "button primary"}
            disabled={sending}
            onClick={() => (again ? setConfirming(true) : void send("start"))}
          >
            {again
              ? `Sign in to ${name} again`
              : mine?.state === "failed"
                ? "Try again"
                : `Sign in to ${name}`}
          </button>
        </>
      )}
      {error && (
        <p className="live-error" role="alert">
          {error}
        </p>
      )}
    </div>
  );
}
