import { useSyncExternalStore, type ReactNode } from "react";
import type { AgentPause } from "./api";
import { AgentSignIn, signsInHere } from "./agent-sign-in";
import { formatTimestamp } from "../date-time";
import { Icon } from "../ui";

export function ReviewerRetry({ pause }: { pause: AgentPause }) {
  const deadline = Date.parse(pause.resumes_at);
  const pending = () => Date.now() < deadline;
  const upcoming = useSyncExternalStore(
    (notify) => {
      let timer: ReturnType<typeof setTimeout>;
      function check() {
        const delay = deadline - Date.now();
        if (delay > 0) timer = setTimeout(check, Math.min(delay, 2_147_483_647));
        else notify();
      }
      check();
      return () => clearTimeout(timer);
    },
    pending,
    pending,
  );
  return (
    <p>
      {pause.kind === "auth" && "The reviewer isn’t signed in. "}
      {upcoming
        ? `Next automatic retry · ${formatTimestamp(pause.resumes_at)}.${
            pause.kind === "usage_limit" ? " The limit may still apply then." : ""
          }`
        : "The retry time has passed. The server will keep checking automatically."}
    </p>
  );
}

export function FallbackNotice({
  status,
  review = false,
}: {
  status?: AgentStatus;
  review?: boolean;
}) {
  const routes = status?.routing;
  const next = routes?.find((r) => r.active);
  if (!routes?.[0]?.until || !next || status?.agent_pause) return null;
  return (
    <aside className="live-notice" role="status">
      <div>
        <strong>
          {review ? "Review" : "Add"}
          {next.state === "ready" ? " is using " : " fallback · "}
          {next.model}
        </strong>
        <p>
          {routes[0].model} reached its usage limit. We'll try it again after{" "}
          {formatTimestamp(routes[0].until)}.
        </p>
      </div>
    </aside>
  );
}
export type AgentStatus = {
  routing?: {
    adapter: string;
    model: string;
    effort: string;
    until: string | null;
    active: boolean;
    state: string;
  }[];
  profile_overrides?: string[];
  reviewer?: AgentStatus & { inherited: boolean };
  agent_pause?: AgentPause | null;
  state: "unchecked" | "checking" | "ready" | "signed out" | "paused" | "unavailable";
  reason: string | null;
  adapter?: {
    id: string;
    display_name: string;
    pinned_version: string;
    isolation: boolean;
    /** The installed program: null until its first check. Absent for a direct API. */
    version?: string | null;
    tested?: boolean | null;
    program_problem?: string | null;
  };
  model?: string;
  effort?: string;
  login_command?: string;
  isolation_warning?: string | null;
};
export const agentBlocked = (status?: AgentStatus) =>
  status?.state === "signed out" || status?.state === "paused";
/** Where a notice appears: Add keeps the typed words and still reads built-in statements. */
export type NoticePlace = "add" | "queue" | "settings";
type Copy = {
  state: string;
  title: string;
  body: ReactNode;
  detail?: string | null;
  /** Offer the sign-in here. */
  signIn?: boolean;
};
const BUILT_IN = "Statements read by the built-in reader still work.";
const login = (status: AgentStatus) =>
  ["openai", "anthropic"].includes(status.adapter?.id || "") ? (
    <>
      Set the API key environment variable or key file configured in <code>local.json</code> on the
      computer that runs AgentExpense.
    </>
  ) : signsInHere(status) ? (
    "Sign in here to let it read new items."
  ) : (
    <>
      Run <code>{status.login_command || "make agent-login"}</code> on the computer that runs
      AgentExpense.
    </>
  );
/**
 * One wording for every screen: a plain title and sentence, with any technical
 * diagnostic behind a disclosure. Add adds only what differs there (the words
 * stay, and built-in statement readers still work).
 */
export function agentNoticeCopy(status: AgentStatus | undefined, place: NoticePlace): Copy | null {
  if (!status) return null;
  const add = place === "add";
  const pause = status.agent_pause;
  const program = status.adapter;
  if (program?.program_problem)
    return {
      state: "paused",
      title: `${program.display_name} can’t run.`,
      body: (
        <>
          {program.program_problem} Items keep their place in Queue.{add && ` ${BUILT_IN}`}
        </>
      ),
    };
  if (pause && status.state !== "paused") {
    const auth = pause.kind === "auth";
    return {
      state: "outage",
      title: auth ? "The agent isn’t signed in." : `The agent is paused (${pause.reason}).`,
      body: (
        <>
          {auth
            ? signsInHere(status)
              ? "Sign in here. Work continues once the agent passes its check."
              : "Sign-in and self-check are retried every 30 seconds."
            : `Resumes at ${formatTimestamp(pause.resumes_at)}.`}{" "}
          {add
            ? `Your words and files stay here. ${BUILT_IN}`
            : "Items keep their place in Queue. You can finish one yourself."}
        </>
      ),
      signIn: auth && signsInHere(status),
    };
  }
  if (status.state === "signed out")
    return {
      state: status.state,
      title: "The agent isn’t signed in.",
      body: (
        <>
          {add && `${BUILT_IN} `}
          {login(status)}
        </>
      ),
      signIn: signsInHere(status),
    };
  if (status.state === "paused")
    return {
      state: status.state,
      title: "Add is paused.",
      body: (
        <>
          {program?.version
            ? `${program.display_name} ${program.version} did not pass the isolation check, so it isn’t used. Install a tested version, or update AgentExpense.`
            : "An agent update changed what it can do. Add is paused until AgentExpense supports this update."}
          {add && ` ${BUILT_IN}`}
        </>
      ),
      detail: status.reason,
    };
  // An unavailable check retries with the next item, so Add stays usable and says nothing.
  if (status.state === "unavailable" && !add)
    return {
      state: status.state,
      title: "The agent couldn’t be checked.",
      body: "It will retry on the next item. You can still send an item.",
      detail: status.reason,
    };
  return null;
}
/** The adapter, model and effort Settings shows beside its Agent status heading. */
export const agentIdentity = (status?: AgentStatus) =>
  status?.adapter ? `${status.adapter.display_name} · ${status.model} · ${status.effort}` : "";
/** The installed program in use; nothing before its first check or for a direct API. */
export const agentProgram = (status?: AgentStatus) =>
  status?.adapter?.version
    ? `${status.adapter.display_name} ${status.adapter.version} · ${status.adapter.tested ? "tested" : "untested"} version`
    : "";
export function AgentNotice({
  status,
  place = "queue",
  className = "",
}: {
  status?: AgentStatus;
  place?: NoticePlace;
  className?: string;
}) {
  const settings = place === "settings";
  const warning = status?.isolation_warning ? (
    <p className="live-hint" role="status">
      {status.isolation_warning}
    </p>
  ) : null;
  const copy = agentNoticeCopy(status, place);
  if (copy)
    return (
      <>
        {warning}
        <aside
          className={`agent-notice ${className}`.trim()}
          role="status"
          data-agent-state={copy.state}
        >
          <Icon name="alert" />
          <div>
            <strong>{copy.title}</strong>
            <p>{copy.body}</p>
            {status && copy.signIn && <AgentSignIn status={status} />}
            {copy.detail && (
              <details className="agent-reason">
                <summary>Check details</summary>
                <p>{copy.detail}</p>
              </details>
            )}
          </div>
        </aside>
      </>
    );
  if (!settings) return null;
  if (!status || status.state === "checking")
    return (
      <p className="live-hint" role="status">
        Checking the agent…
      </p>
    );
  return (
    <>
      {warning}
      <div className="agent-ready">
        <strong>
          <Icon name="check" />
          Ready
        </strong>
        <p>The agent is signed in and can read new items.</p>
      </div>
    </>
  );
}
