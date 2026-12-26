import { useEffect, useState } from "react";
import { request } from "./api";
import { formatTimestamp } from "../date-time";

type Row = { check: string; status: "ok" | "info" | "warn" | "FAIL"; detail: string; fix: string };
type Status = {
  running: boolean;
  result: {
    finished_at: string;
    computer: { ok: boolean; rows: Row[]; message: string };
    ledger: { ok: boolean; message: string };
  } | null;
};
const POLL_MS = 1500;

/** The full checks of server/full_check.py: this computer, and the whole ledger. */
export function FullCheck() {
  const [status, setStatus] = useState<Status>(),
    [error, setError] = useState("");
  const running = !!status?.running;
  useEffect(() => {
    let stopped = false,
      timer = 0;
    const read = async () => {
      try {
        const next = await request<Status>("full-check");
        if (stopped) return;
        setStatus(next);
        setError("");
      } catch (reason) {
        if (stopped) return;
        setError((reason as Error).message);
      }
      if (running) timer = window.setTimeout(read, POLL_MS);
    };
    void read();
    return () => {
      stopped = true;
      clearTimeout(timer);
    };
  }, [running]);
  async function start() {
    setError("");
    try {
      setStatus(await request<Status>("full-check", { method: "POST" }));
    } catch (reason) {
      setError((reason as Error).message);
    }
  }
  const result = running ? null : status?.result,
    rows = result?.computer.rows ?? [],
    problems = rows.filter((row) => row.status === "warn" || row.status === "FAIL");
  return (
    <section className="settings-section full-check" aria-busy={running}>
      <h3>Full checks</h3>
      <p className="live-hint">
        Checks this computer’s setup and every entry, file and balance in the ledger. You can keep
        using the app meanwhile.
      </p>
      <div role="status">
        {running && <p>Checking… This can take a minute.</p>}
        {result && (
          <>
            <p>
              <strong>
                {result.ledger.ok ? "The ledger passed." : "The ledger has a problem."}
              </strong>{" "}
              Checked {formatTimestamp(result.finished_at)}.
            </p>
            {result.ledger.ok ? (
              <details>
                <summary>Show details</summary>
                <pre>{result.ledger.message}</pre>
              </details>
            ) : (
              <pre>{result.ledger.message}</pre>
            )}
            <p>
              <strong>
                {result.computer.message
                  ? "This computer couldn’t be checked."
                  : problems.length
                    ? result.computer.ok
                      ? "This computer’s setup works. It could be improved:"
                      : "This computer’s setup has a problem:"
                    : "This computer’s setup is ready."}
              </strong>
            </p>
            {result.computer.message && <pre>{result.computer.message}</pre>}
            {problems.length > 0 && (
              <ul>
                {problems.map((row) => (
                  <li key={row.check + row.detail}>
                    {row.check}: {row.detail}
                    {row.fix && <small>{row.fix}</small>}
                  </li>
                ))}
              </ul>
            )}
          </>
        )}
      </div>
      {error && (
        <p className="live-error" role="alert">
          {error}
        </p>
      )}
      <button type="button" className="button" disabled={running} onClick={() => void start()}>
        Run full checks
      </button>
    </section>
  );
}
