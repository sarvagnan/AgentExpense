import { useEffect, useState } from "react";
import { request } from "../live/api";
import { formatTimestamp } from "../date-time";
import { evidenceKind, EvidenceName } from "../ui";
import type { Evidence, HistoryPage, ReviewEvent } from "./weekly-api";

export function reviewEvidenceLabel({ path, href }: Evidence) {
  const name = path.split("/").at(-1) || path;
  const page = href?.match(/#page=([1-9]\d*)$/)?.[1];
  const kind = evidenceKind(path);
  const label =
    kind === "Receipt" && /\.(jpe?g|png|heic|webp)$/i.test(name)
      ? "Receipt photo"
      : kind === "Statement" && /^CardStatement-/i.test(name)
        ? "Card statement"
        : name;
  return page ? `${label}, page ${page}` : label;
}

type EvidenceProbe = {
  controller: AbortController;
  listeners: Set<(missing: boolean) => void>;
};
// Several decisions can cite different pages of one statement. Share only pending HEADs.
const pendingProbes = new Map<string, EvidenceProbe>();

async function checkEvidence(url: URL, probe: EvidenceProbe) {
  const response = await fetch(url, {
    method: "HEAD",
    credentials: "same-origin",
    cache: "no-store",
    signal: probe.controller.signal,
  }).catch(() => undefined); // An interrupted check does not mean the file is missing.
  if (pendingProbes.get(url.href) !== probe) return;
  pendingProbes.delete(url.href);
  if (response) {
    const missing =
      response.headers.get("X-Evidence-Available") === "no" ||
      [403, 404, 410].includes(response.status);
    for (const notify of probe.listeners) notify(missing);
  }
  probe.listeners.clear();
}

function watchEvidence(href: string, notify: (missing: boolean) => void) {
  const url = new URL(href, location.href);
  url.hash = "";
  url.searchParams.set("availability", "1");
  const key = url.href;
  let probe = pendingProbes.get(key);
  if (!probe) {
    probe = { controller: new AbortController(), listeners: new Set() };
    pendingProbes.set(key, probe);
    void checkEvidence(url, probe);
  }
  probe.listeners.add(notify);
  return () => {
    probe.listeners.delete(notify);
    if (!probe.listeners.size && pendingProbes.get(key) === probe) {
      pendingProbes.delete(key);
      probe.controller.abort();
    }
  };
}

type SheetPreview = {
  total: number;
  sheets: { name: string; rows: string[][]; total: number; columns: number }[];
};
function EvidenceLink({ href, path, children }: Evidence & { children: React.ReactNode }) {
  const [missing, setMissing] = useState(false);
  const [preview, setPreview] = useState<SheetPreview | "loading" | "failed" | null>(null);
  const spreadsheet = /\.(xlsx?|csv)$/i.test(path);
  useEffect(() => {
    if (!href) return;
    return watchEvidence(href, setMissing);
  }, [href]);
  if (!href || missing) return <>{children} · Evidence unavailable</>;
  if (!spreadsheet) return <a href={href}>{children}</a>;
  async function load(url: string) {
    if (preview && preview !== "failed") {
      setPreview(null);
      return;
    }
    setPreview("loading");
    try {
      const target = new URL(url, location.href);
      target.searchParams.set("preview", "table");
      const response = await fetch(target);
      if (!response.ok) throw Error();
      setPreview(await response.json());
    } catch {
      setPreview("failed");
    }
  }
  return (
    <>
      {children} ·{" "}
      <a href={href} download>
        Download spreadsheet
      </a>{" "}
      <button className="button" disabled={preview === "loading"} onClick={() => void load(href)}>
        {preview === "loading"
          ? "Loading…"
          : preview && preview !== "failed"
            ? "Hide preview"
            : "Preview"}
      </button>
      {preview === "failed" && (
        <p role="status">Preview unavailable. Download the spreadsheet to read it.</p>
      )}
      {typeof preview === "object" && preview && (
        <div className="sheet-preview" tabIndex={0}>
          <p>
            Showing up to 50 rows and 16 columns per sheet · {preview.sheets.length} of{" "}
            {preview.total} sheets
          </p>
          {preview.sheets.map((s) => (
            <table key={s.name}>
              <caption>
                {s.name} · {s.total} rows · {s.columns} columns
              </caption>
              <tbody>
                {s.rows.map((row, i) => (
                  <tr key={s.name + "!" + (i + 1)}>
                    <th scope="row">{i + 1}</th>
                    {row.map((cell, j) => (
                      <td key={String.fromCharCode(65 + j)}>{cell}</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          ))}
        </div>
      )}
    </>
  );
}

export function ReviewEvidence({
  files = [],
  descriptive = false,
}: {
  files?: Evidence[];
  descriptive?: boolean;
}) {
  const unique = new Map(files.map((file) => [(descriptive && file.href) || file.path, file]));
  const labels = [...unique.values()].map(reviewEvidenceLabel);
  return (
    unique.size > 0 && (
      <ul className="weekly-evidence">
        {[...unique].map(([key, { path, href }], index) => {
          const label = labels[index],
            repeated = labels.indexOf(label) !== labels.lastIndexOf(label);
          const name =
            descriptive && !repeated ? (
              <span title={path}>{label}</span>
            ) : (
              <EvidenceName path={path} />
            );
          return (
            <li key={key}>
              <EvidenceLink key={href} href={href} path={path}>
                {name}
              </EvidenceLink>
            </li>
          );
        })}
      </ul>
    )
  );
}

const eventLabel = (item: ReviewEvent) =>
  item.kind === "review-message"
    ? item.actor === "user"
      ? "Owner answer"
      : item.verified
        ? "Confirmed without changes"
        : "Reviewer"
    : item.kind === "review-carry-over"
      ? "Raised again"
      : item.kind === "review-resolution"
        ? "Kept as is"
        : item.kind === "rule"
          ? "Rule saved"
          : "Correction saved";
export function ReviewEvents({
  items,
  conversation = false,
}: {
  items: ReviewEvent[];
  conversation?: boolean;
}) {
  return (
    <ol className="weekly-thread">
      {items.map((item) => (
        <li key={item.id}>
          <strong>
            {conversation && eventLabel(item) === "Owner answer" ? "You" : eventLabel(item)}
          </strong>
          <span className="live-hint"> · {formatTimestamp(item.time)}</span>
          {item.title && <p>{item.title}</p>}
          {(item.text || item.note || item.decide || item.reason) && (
            <p>{item.text || item.note || item.decide || item.reason}</p>
          )}
          <ReviewEvidence files={item.message_evidence} />
          {item.source_href && <a href={item.source_href}>Open saved record</a>}
        </li>
      ))}
    </ol>
  );
}

export function ReviewHistory({
  entry,
  issue,
  revision,
  paused = false,
}: {
  entry?: string;
  issue?: string;
  revision?: string;
  paused?: boolean;
}) {
  const [initial, setInitial] = useState<HistoryPage>(),
    [extra, setExtra] = useState<HistoryPage>(),
    [error, setError] = useState(""),
    [busy, setBusy] = useState(false),
    [retry, setRetry] = useState(0);
  const read = async (offset: number, signal?: AbortSignal) =>
    entry
      ? request<HistoryPage>(
          `entries/${encodeURIComponent(entry)}/review-history?offset=${offset}`,
          { signal },
        )
      : (
          await request<{ review: { history: HistoryPage } }>(
            `drafts?include_review=true&review_issue_id=${encodeURIComponent(issue!)}&review_offset=${offset}`,
            { signal },
          )
        ).review.history;
  useEffect(() => {
    if (paused) return;
    const controller = new AbortController();
    void read(0, controller.signal).then(
      (page) => {
        if (!controller.signal.aborted) {
          setInitial(page);
          setError("");
        }
      },
      (e) => {
        if (!controller.signal.aborted) setError(e.message);
      },
    );
    return () => controller.abort();
  }, [entry, issue, revision, retry, paused]);
  const next = extra ? extra.next_offset : initial?.next_offset;
  const items = [
    ...new Map(
      [...(initial?.items || []), ...(extra?.items || [])].map((item) => [item.id, item]),
    ).values(),
  ];
  async function more() {
    setBusy(true);
    try {
      const page = await read(next!);
      setExtra({ items: [...(extra?.items || []), ...page.items], next_offset: page.next_offset });
      setError("");
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  if (!items.length && !error) return null;
  const title = entry ? "Entry history" : "Conversation";
  return (
    <section
      className={entry ? "inspector-section weekly-activity" : "weekly-activity"}
      aria-label={title}
    >
      <h3>{title}</h3>
      <ReviewEvents items={items} conversation={!!issue} />
      {next != null && (
        <button className="button" disabled={busy} onClick={() => void more()}>
          Show more
        </button>
      )}
      {error && (
        <p className="live-hint" role="status">
          {error}{" "}
          <button className="button" onClick={() => setRetry((n) => n + 1)}>
            Retry
          </button>
        </p>
      )}
    </section>
  );
}
