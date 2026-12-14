import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { api, request, upload } from "../live/api";
import { rulesApi, type Rule } from "../live/rules-api";
import { RuleEditor } from "../rule-editor";
import { accountLabel, dayLabel, moneyTotal, plural } from "../ui";
import { clientTime, formatTimestamp } from "../date-time";
import { ActionFeedback, useWriteOwner } from "../live/pending-actions";
import { subscribeWrites, writeSnapshot } from "../live/direct-writes";
import { SuggestionDiff, suggestionDiff } from "./suggestion-diff";
import { requestId } from "./api";
import { ReviewEvidence, ReviewHistory } from "./weekly-history";
import {
  issueHref,
  reviewPost,
  suggestionPath,
  type ReviewItem,
  type ReviewLink,
  type Suggestion,
} from "./weekly-api";
import { findingParts } from "./finding-text";

const sentences = new Intl.Segmenter(undefined, { granularity: "sentence" });

const titles = {
  "review-issue": "Weekly review issue",
  "rule-removal": "Remove this rule?",
  "history-diagnostic": "History needs checking",
  "missing-actor": "Who made this change?",
};
export const reviewItemTitle = (item: ReviewItem) => item.title || titles[item.kind];
export const REVIEW_REPLY_FAILED = "The reviewer's reply couldn't be used.";

export const reviewItemKey = (item: ReviewItem) => item.target || item.id;
export function reviewEntryDetails(item: ReviewItem) {
  if (!item.entry) return "";
  const totals = Object.entries(item.entry.totals).map(([code, value]) => [code, Number(value)]);
  return [
    dayLabel(item.entry.date),
    totals.length && moneyTotal(Object.fromEntries(totals)),
    item.entry.accounts.map(accountLabel).join(", "),
  ]
    .filter(Boolean)
    .join(" · ");
}

function FindingText({
  text,
  item,
  links = true,
}: {
  text: string;
  item: ReviewItem;
  links?: boolean;
}) {
  return findingParts(text, item).map(({ text, href }, index) =>
    href && links ? (
      <a key={index} href={href}>
        {text}
      </a>
    ) : (
      text
    ),
  );
}

const headingText = (text: string) => text.trim().replace(/\s+/g, " ").replace(/\.$/, "");
function findingHeading(item: ReviewItem, firstPoint: string) {
  if (item.finding_title) return item.finding_title;
  const text = headingText(
    findingParts(firstPoint, item)
      .map((part) => part.text)
      .join(""),
  );
  const letters = Array.from(text);
  if (letters.length <= 60) return text || "Finding";
  const excerpt = letters.slice(0, 59).join("");
  const boundary = /\s/u.test(letters[59]) ? excerpt : excerpt.replace(/\s+\S*$/u, "") || excerpt;
  return boundary.trimEnd() + "…";
}

export function ReviewIssue({
  id,
  items,
  held,
  revision,
  onChange,
  onClose,
  onSettled,
  returned,
}: {
  id: string;
  items: ReviewItem[];
  held: ReviewItem[];
  revision?: string;
  onChange: () => Promise<void>;
  onClose: () => void;
  onSettled: (keys: string[]) => void;
  returned: boolean;
}) {
  // Retain the mounted findings so a background removal cannot interrupt a form in use.
  const seen = useRef(new Map<string, ReviewItem>());
  const [resolved, setResolved] = useState(() => new Set<string>());
  const [completion, setCompletion] = useState<
      { count: number; after: string; from?: Element | null } | undefined
    >(() => (returned ? { count: 1, after: "" } : undefined)),
    [focusPending, setFocusPending] = useState(returned);
  const [bulkBusy, setBulkBusy] = useState(false),
    [bulkError, setBulkError] = useState("");
  const [working, setWorking] = useState(() => new Set<string>());
  const bulk = useRef<{ id: string; operation: string }[]>([]),
    bulkClosed = useRef<string[]>([]);
  const article = useRef<HTMLElement>(null);
  const onWorking = useCallback(
    (key: string, active: boolean) =>
      setWorking((current) => {
        if (current.has(key) === active) return current;
        const next = new Set(current);
        if (active) next.add(key);
        else next.delete(key);
        return next;
      }),
    [],
  );
  const visible = new Map(
    [...held, ...items].filter((item) => !resolved.has(item.id)).map((item) => [item.id, item]),
  );
  for (const item of visible.values()) seen.current.set(item.id, item);
  const ordered = [...seen.current.keys()].filter((key) => visible.has(key));
  const head = visible.values().next().value || seen.current.values().next().value;
  const heading = head && reviewItemTitle(head);
  const finish = useCallback(
    (keys: string[], from?: Element | null) => {
      setResolved((current) => new Set([...current, ...keys]));
      onSettled(keys);
      setCompletion({ count: keys.length, after: keys.at(-1)!, from });
      setFocusPending(true);
    },
    [onSettled],
  );
  useEffect(() => {
    if (!focusPending || !completion || working.size || bulkBusy || !revision) return;
    const keys = [...seen.current.keys()],
      at = keys.indexOf(completion.after);
    const next = completion.after
      ? [...keys.slice(at + 1), ...keys.slice(0, at)].find((key) => ordered.includes(key))
      : ordered.includes(id)
        ? id
        : undefined;
    const target = next
      ? document.getElementById("finding-title-" + next)
      : article.current?.querySelector<HTMLElement>("h2");
    const focused = document.activeElement;
    if (
      !focused ||
      focused === completion.from ||
      focused === document.body ||
      focused === document.documentElement ||
      article.current?.contains(focused)
    )
      target?.focus();
    setFocusPending(false);
  }, [focusPending, completion, ordered, working, bulkBusy, revision, id]);

  async function keepAll() {
    if (bulkBusy || working.size) return;
    const from = document.activeElement;
    if (!bulk.current.length) {
      bulk.current = ordered.map((id) => ({ id, operation: requestId() }));
      bulkClosed.current = [];
    }
    setBulkBusy(true);
    setBulkError("");
    try {
      while (bulk.current.length) {
        const { id, operation } = bulk.current[0];
        try {
          await reviewPost(`review/issues/${encodeURIComponent(id)}/keep/${operation}`, {
            note: "",
          });
          bulkClosed.current.push(id);
        } catch (e) {
          if ((e as Error).message !== "This review issue is already closed or unavailable")
            throw e;
        }
        bulk.current.shift();
        setResolved((current) => new Set([...current, id]));
      }
    } catch (e) {
      setBulkError((e as Error).message);
    } finally {
      if (bulkClosed.current.length) finish(bulkClosed.current, from);
      setBulkBusy(false);
      await onChange();
    }
  }

  const group =
    ordered.length > 1 && ordered.every((key) => visible.get(key)?.kind === "review-issue");
  return (
    <article ref={article} className="panel draft-detail weekly-issue" aria-label="Review item">
      <div className="panel-header">
        <div>
          <h2 tabIndex={-1}>
            {head?.heading ? (
              <a href={head.heading.href}>{heading}</a>
            ) : (
              heading || (revision ? "Weekly review issue" : "Loading review item…")
            )}
          </h2>
          {head?.entry && <p className="weekly-entry-details">{reviewEntryDetails(head)}</p>}
        </div>
      </div>
      {(group || bulkBusy || bulkError || completion) && (
        <div className="panel-body weekly-group-actions">
          {(group || bulk.current.length > 0) && (
            <button
              className="button"
              disabled={bulkBusy || working.size > 0}
              onClick={() => void keepAll()}
            >
              {bulkBusy ? "Keeping findings…" : bulkError ? "Retry Keep all" : "Keep all as is"}
            </button>
          )}
          <div role="status">
            {completion && (
              <p>
                {plural(completion.count, "finding")} closed
                {visible.size
                  ? `, ${visible.size} left on this ${head?.heading?.kind === "rule" ? "rule" : "expense"}`
                  : ""}
              </p>
            )}
          </div>
          {bulkError && (
            <p className="live-error" role="alert">
              {bulkError}
            </p>
          )}
        </div>
      )}
      {[...seen.current].map(([key, previous]) => (
        <ReviewFinding
          key={key}
          id={key}
          item={visible.get(key)}
          previous={previous}
          revision={revision}
          position={
            ordered.length > 1 && visible.has(key)
              ? `${ordered.indexOf(key) + 1} of ${ordered.length}`
              : undefined
          }
          nextId={
            ordered.length > 1 ? ordered[(ordered.indexOf(key) + 1) % ordered.length] : undefined
          }
          bulkBusy={bulkBusy}
          onWorking={onWorking}
          onResolved={finish}
          onChange={onChange}
          onClose={onClose}
        />
      ))}
      {!visible.size && revision && !completion && (
        <div className="panel-body weekly-activity">
          <p role="status">This issue is closed or no longer available.</p>
          {!seen.current.size && <ReviewHistory issue={id} revision={revision} />}
        </div>
      )}
    </article>
  );
}

function ReviewFinding({
  id,
  item,
  previous,
  revision,
  position,
  nextId,
  bulkBusy,
  onWorking,
  onResolved,
  onChange,
  onClose,
}: {
  id: string;
  item?: ReviewItem;
  previous: ReviewItem;
  revision?: string;
  position?: string;
  nextId?: string;
  bulkBusy: boolean;
  onWorking: (id: string, active: boolean) => void;
  onResolved: (ids: string[], from?: Element | null) => void;
  onChange: () => Promise<void>;
  onClose: () => void;
}) {
  const [form, setForm] = useState<"answer" | "explain">(),
    [text, setText] = useState(""),
    [file, setFile] = useState<File>();
  const [error, setError] = useState(""),
    [busy, setBusy] = useState(false),
    [stale, setStale] = useState("");
  const [replySent, setReplySent] = useState(false);
  const [keepState, setKeepState] = useState<"pending" | "failed">();
  const keepOperation = useRef("");
  const actionFocus = useRef<Element | null>(null);
  const [rule, setRule] = useState<{ rule: Rule; baseline: Rule; form: Rule; link: ReviewLink }>();
  const last = useRef(previous);
  if (item && !form && !rule && !busy) last.current = item;
  const current = form || rule || busy ? last.current : item || last.current;
  const finding = current.kind === "review-issue",
    suggestion = current.suggestion;
  const editable = suggestion && suggestion.kind !== "question-only" ? suggestion : undefined;
  const owner = useWriteOwner(`finding:${id}:${editable?.id ?? ""}`);
  const writes = useSyncExternalStore(subscribeWrites, writeSnapshot, writeSnapshot);
  const write = writes.findLast(
    (job) => job.owner?.id === owner.id || job.owners?.some((value) => value.id === owner.id),
  );
  const applying = !!write && ["queued", "saving", "waiting"].includes(write.state);
  const outOfDate =
    !!editable &&
    (editable.outdated || stale === editable.id || write?.reason === "Suggestion is out of date");
  const blocked = busy || bulkBusy || applying;
  useEffect(() => {
    onWorking(id, !!(form || rule || busy || applying));
    return () => onWorking(id, false);
  }, [id, onWorking, form, rule, busy, applying]);
  useEffect(() => {
    const saved = (event: Event) => {
      const detail = (event as CustomEvent<{ body: string; owner?: { key: string } }>).detail;
      if (!detail?.body || detail.owner?.key !== owner.key) return;
      const body = JSON.parse(detail.body);
      if (body.review_issue_id === id && body.review_suggestion_id === editable?.id) {
        onResolved([id], actionFocus.current);
        void onChange();
      }
    };
    window.addEventListener("direct-write-saved", saved);
    return () => window.removeEventListener("direct-write-saved", saved);
  }, [id, editable?.id, owner.key, onResolved, onChange]);
  const operation = useRef({ signature: "", id: "" }),
    staged = useRef<{ id: string; token: string; file: File } | undefined>(undefined),
    fileInput = useRef<HTMLInputElement>(null);
  const answer = useRef<HTMLTextAreaElement>(null),
    answerButton = useRef<HTMLButtonElement>(null),
    explainButton = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (form) answer.current?.focus();
  }, [form]);

  async function clearUpload(keep?: File) {
    const upload = staged.current;
    if (upload && upload.file !== keep) {
      await api.cancelUpload(upload.id, upload.token);
      staged.current = undefined;
    }
  }
  async function cancelForm() {
    const opener = form === "explain" ? explainButton : answerButton;
    setBusy(true);
    try {
      await clearUpload();
      setForm(undefined);
      setFile(undefined);
      requestAnimationFrame(() => opener.current?.focus());
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function keep() {
    const from = document.activeElement;
    setBusy(true);
    setKeepState("pending");
    setError("");
    try {
      keepOperation.current ||= requestId();
      await reviewPost(`review/issues/${encodeURIComponent(id)}/keep/${keepOperation.current}`, {
        note: "",
      });
      onResolved([id], from);
      setKeepState(undefined);
    } catch (e) {
      setKeepState("failed");
      setError((e as Error).message);
    } finally {
      setBusy(false);
      void onChange();
    }
  }

  async function act(action: string, actor?: string, message?: string) {
    setBusy(true);
    setError("");
    try {
      const path = `review/issues/${encodeURIComponent(id)}/${action}/`;
      let body: Record<string, string> =
        action === "answer" || action === "explain" ? { text: message ?? text } : {};
      if (action === "answer" && message === undefined && file) {
        await clearUpload(file);
        staged.current ??= { id: (await api.create("", null)).id, token: requestId(), file };
        const { id: draft_id, token } = staged.current;
        await upload(draft_id, file, () => {}, undefined, token);
        body = { ...body, draft_id };
      } else if (action === "answer") await clearUpload();
      const signature = JSON.stringify([action, body]);
      if (operation.current.signature !== signature)
        operation.current = { signature, id: requestId() };
      if (actor) await reviewPost(`review/unattributed/${encodeURIComponent(id)}`, { actor });
      else
        await reviewPost(
          path + (action === "retry" ? current!.reply_id : operation.current.id),
          body,
        );
      if (action === "answer" || action === "explain" || action === "retry") setReplySent(true);
      operation.current = { signature: "", id: "" };
      staged.current = undefined;
      setForm(undefined);
      setText("");
      setFile(undefined);
      if (actor) onResolved([id]);
      await onChange();
      if (actor) onClose();
      return true;
    } catch (e) {
      setError((e as Error).message);
      return false;
    } finally {
      setReplySent(false);
      setBusy(false);
    }
  }

  function apply() {
    if (!editable || outOfDate || !canApply || blocked) return;
    actionFocus.current = document.activeElement;
    const link = { review_issue_id: id, review_suggestion_id: editable.id, review_direct: true },
      op = requestId(),
      version = editable.version;
    const saved =
      editable.kind === "entry"
        ? api.correct(
            editable.target,
            op,
            {
              ...link,
              version,
              proposal: editable.form,
              approved_accounts: editable.new_accounts ?? [],
            },
            { writeOwner: owner },
          )
        : request(
            `rules/operations/${op}`,
            {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              writeOwner: owner,
              body: JSON.stringify({
                ...link,
                ...clientTime(),
                action: "edited",
                rule_id: editable.target,
                version,
                rule: editable.form,
              }),
            },
            120000,
          );
    void saved.catch(() => {}); // The shared save status owns failures and retries the same request.
  }

  async function editFirst() {
    const suggestion = current?.suggestion;
    if (!suggestion || suggestion.kind === "question-only") return;
    actionFocus.current = document.activeElement;
    const link = { review_issue_id: id, review_suggestion_id: suggestion.id };
    if (suggestion.kind === "entry") {
      window.location.assign(
        import.meta.env.BASE_URL +
          "queue/?" +
          new URLSearchParams({
            correct: suggestion.target,
            back: issueHref(id),
            ...link,
            ...(nextId ? { next_review_issue: nextId } : {}),
          }),
      );
      return;
    }
    setBusy(true);
    setError("");
    try {
      const [checked, { rules }] = await Promise.all([
        request<Suggestion<Rule>>(suggestionPath(link)),
        rulesApi.list(),
      ]);
      const saved = rules.find(
        (rule) => rule.id === checked.target && rule.version === checked.version,
      );
      if (!saved) throw new Error("Suggestion is out of date");
      setRule({
        rule: { ...saved, ...checked.form },
        baseline: { ...saved, ...checked.baseline },
        form: checked.form,
        link,
      });
    } catch (e) {
      const message = (e as Error).message;
      setError(message);
      if (message === "Suggestion is out of date") setStale(suggestion.id);
    } finally {
      setBusy(false);
    }
  }

  const diff =
    editable?.baseline &&
    (editable.kind === "entry"
      ? suggestionDiff(editable.baseline, editable.form, editable.new_accounts)
      : suggestionDiff(editable.baseline, editable.form));
  const needsEditor = !!editable?.direct_limit || !!write?.reason?.includes("Open Edit first");
  const canApply = diff?.complete && !needsEditor;
  const open = !!item,
    waiting = replySent || current.followup === "waiting",
    capped = current.followup === "capped";
  const replyReason = current.reason?.trim();
  const decide = current?.decide?.trim();
  const question = decide === "Review the cited record." ? undefined : decide;
  const points =
    current.points ||
    Array.from(sentences.segment(current.note), (part) => part.segment.trim()).filter(Boolean);
  const title = findingHeading(current, points[0] || "");
  const details =
    !current.finding_title && headingText(points[0] || "") === title ? points.slice(1) : points;
  const related = current.related_sources || [];
  const headingId = "finding-title-" + id,
    explaining = form === "explain";
  if (
    !open &&
    !form &&
    !rule &&
    !busy &&
    !applying &&
    !keepState &&
    write?.state !== "failed" &&
    write?.state !== "interrupted"
  )
    return null;
  return (
    <section
      className="weekly-finding"
      aria-labelledby={finding ? headingId : undefined}
      id={"finding-" + id}
    >
      <div className="panel-body weekly-activity">
        {finding && (
          <>
            <header className="weekly-finding-heading">
              <h3 id={headingId} tabIndex={-1}>
                {title}
              </h3>
              {position && <span className="live-hint">{position}</span>}
            </header>
            {(current.first_raised || details.length > 0) && (
              <div className="weekly-concern">
                {current.first_raised && (
                  <p className="live-hint">
                    Raised before · {formatTimestamp(current.first_raised)}
                  </p>
                )}
                {details.length > 1 ? (
                  <ul>
                    {details.map((point, index) => (
                      <li key={index}>
                        <FindingText text={point} item={current} />
                      </li>
                    ))}
                  </ul>
                ) : (
                  details[0] && (
                    <p>
                      <FindingText text={details[0]} item={current} />
                    </p>
                  )
                )}
              </div>
            )}
          </>
        )}
        {finding && (question || !!current.choices?.length) && (
          <section className="weekly-question">
            <h4>What to decide</h4>
            {question && (
              <p>
                <FindingText text={question} item={current} />
              </p>
            )}
            {!!current.choices?.length && (
              <div className="review-action-row">
                {current.choices.map((choice, i) => (
                  <button
                    key={i}
                    className="button"
                    disabled={blocked || waiting || capped || !!form}
                    onClick={() => void act("answer", undefined, choice)}
                  >
                    <FindingText text={choice} item={current} links={false} />
                  </button>
                ))}
              </div>
            )}
          </section>
        )}
        {!waiting && suggestion?.kind === "question-only" && suggestion.reason && (
          <p className="live-hint">No edit is available. {suggestion.reason}</p>
        )}
        {waiting && (
          <p className="live-hint" role="status">
            Waiting for the reviewer
            {current.followup === "waiting" && replyReason && ` · ${replyReason}`}
          </p>
        )}
        {capped && (
          <p className="live-hint" role="status">
            After ten replies this week, this conversation is going round in circles. Choose Keep as
            is, edit the entry, or wait for next week to continue.
          </p>
        )}
        {!waiting && current.followup === "failed" && (
          <div role="status">
            <p>
              {REVIEW_REPLY_FAILED}
              {replyReason &&
                `${replyReason.replace(/\.$/, "")}.` !== REVIEW_REPLY_FAILED &&
                ` ${replyReason}`}
            </p>
            <button
              className="button"
              disabled={blocked || !!form}
              onClick={() => void act("retry")}
            >
              Retry
            </button>
          </div>
        )}
        {!finding && (
          <section>
            <h3>{current.kind === "missing-actor" ? "Change awaiting attribution" : "Concern"}</h3>
            <p>{current.note}</p>
          </section>
        )}
        {current.source_href && (
          <section className="weekly-sources">
            <h4>Evidence</h4>
            <ReviewEvidence files={current.evidence} descriptive />
            <a href={current.source_href}>Audit line</a>
            {related.map((source, index) => (
              <a key={source.id} href={source.href}>
                Related audit line{related.length > 1 && ` ${index + 1}`}
              </a>
            ))}
            {current.links
              ?.filter((link) => link.id !== current.heading?.id && link.kind !== "change")
              .map((link) => (
                <a key={link.href} href={link.href}>
                  {link.label || "Filed statement"}
                </a>
              ))}
          </section>
        )}
        {item?.legacy_receipt_reference &&
          item.heading &&
          (!item.suggestion || item.suggestion.kind === "question-only") &&
          !busy &&
          !bulkBusy &&
          !replySent &&
          item.followup !== "waiting" && (
            <p className="live-hint">
              An older receipt reading supplied the payment reference. Check the printed label
              before moving it to order or invoice numbers.{" "}
              <a
                href={
                  import.meta.env.BASE_URL +
                  "queue/?" +
                  new URLSearchParams({ correct: item.heading.id, back: issueHref(id) })
                }
              >
                Review saved numbers
              </a>
            </p>
          )}
        {diff && <SuggestionDiff diff={diff} limit={editable?.direct_limit} />}
        {outOfDate && (
          <p role="status">
            The saved record changed. Choose Explain more to request a fresh suggestion.
          </p>
        )}
        {current?.kind === "rule-removal" && (
          <a className="button" href={current.href}>
            Open Rules
          </a>
        )}
        {error && (
          <p className="live-error" role="alert">
            {error}
          </p>
        )}
        {form && (
          <form
            className="weekly-activity"
            onSubmit={(e) => {
              e.preventDefault();
              void act(form);
            }}
          >
            <h3>{explaining ? "Ask for an explanation" : "Answer the reviewer"}</h3>
            <label>
              {explaining ? "What’s unclear? (optional)" : "Your answer"}
              <textarea
                ref={answer}
                className="field"
                rows={explaining ? 2 : undefined}
                maxLength={2000}
                value={text}
                disabled={busy}
                onChange={(e) => setText(e.target.value)}
              />
            </label>
            {!explaining && (
              <div className="review-action-row">
                <input
                  ref={fileInput}
                  type="file"
                  hidden
                  aria-label="Choose a supporting file"
                  onChange={(e) => setFile(e.target.files?.[0])}
                />
                <button
                  type="button"
                  className="button"
                  disabled={busy}
                  onClick={() => fileInput.current?.click()}
                >
                  Attach file
                </button>
                {file && (
                  <>
                    <span>{file.name}</span>
                    <button
                      type="button"
                      className="button"
                      disabled={busy}
                      aria-label="Remove attached file"
                      onClick={() => {
                        setFile(undefined);
                        if (fileInput.current) fileInput.current.value = "";
                      }}
                    >
                      Remove
                    </button>
                  </>
                )}
              </div>
            )}
            <div className="review-action-row">
              <button
                type="button"
                className="button"
                disabled={busy}
                onClick={() => void cancelForm()}
              >
                Cancel
              </button>
              <button
                className="button primary"
                disabled={busy || (!explaining && !text.trim() && !file)}
              >
                {busy ? "Sending…" : explaining ? "Ask reviewer" : "Send answer"}
              </button>
            </div>
          </form>
        )}
      </div>
      {finding && !form && (open || applying || !!write || !!keepState) && (
        <footer className="weekly-issue-actions">
          <div className="review-action-row">
            {open && !outOfDate && canApply && (
              <button className="button primary" disabled={blocked || !!write} onClick={apply}>
                Apply
              </button>
            )}
            {open && editable && !outOfDate && (
              <button className="button" disabled={blocked} onClick={() => void editFirst()}>
                Edit first
              </button>
            )}
            {(open || keepState) && (
              <button className="button" disabled={blocked} onClick={() => void keep()}>
                {keepState === "failed"
                  ? "Retry Keep as is"
                  : keepState === "pending"
                    ? "Keeping as is…"
                    : "Keep as is"}
              </button>
            )}
            {open && (
              <>
                <button
                  className="button"
                  ref={answerButton}
                  disabled={blocked || waiting || capped}
                  onClick={() => {
                    setError("");
                    setText("");
                    setForm("answer");
                  }}
                >
                  Answer
                </button>
                <button
                  className="button"
                  ref={explainButton}
                  disabled={blocked || waiting || capped}
                  onClick={() => {
                    setError("");
                    setText("");
                    setForm("explain");
                  }}
                >
                  Explain more
                </button>
              </>
            )}
          </div>
          {write && (
            <ActionFeedback
              scope={["entry", "rules"]}
              owner={owner}
              retryAllowed={!outOfDate && !needsEditor}
            />
          )}
        </footer>
      )}
      {finding && (
        <div className="weekly-conversation">
          <ReviewHistory issue={id} revision={revision} paused={!!(form || rule)} />
        </div>
      )}
      {open && current?.kind === "missing-actor" && (
        <footer className="detail-footer">
          <button className="button" disabled={busy} onClick={() => void act("attribute", "user")}>
            You
          </button>
          <button className="button" disabled={busy} onClick={() => void act("attribute", "agent")}>
            An agent
          </button>
        </footer>
      )}
      {rule && (
        <RuleEditor
          rule={rule.rule}
          review={{ ...rule, explain: (question) => act("explain", undefined, question) }}
          onClose={() => setRule(undefined)}
          onSaved={async () => {
            onResolved([id], actionFocus.current);
            await onChange();
          }}
        />
      )}
    </section>
  );
}
