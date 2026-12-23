import { MatchButton } from "../payment-match";
import { ChangeTogetherButton, RecordChanges, useChangeSet } from "../change-set";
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
  type ReviewSuggestion,
  type Suggestion,
} from "./weekly-api";
import { findingParts } from "./finding-text";
import "../styles/server-review.css";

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
export function reviewStep(item: ReviewItem) {
  const s = item.suggestion;
  if (item.waiting_evidence) return "Waiting for evidence";
  if (item.refreshing && item.followup === "waiting") return "Refreshing the preview";
  if (item.followup === "waiting") return "Waiting for the reviewer";
  if (item.followup === "failed") return "Reply failed";
  if (item.confirmation) return "Confirmation needed";
  if (item.confirmation_changed) return "Entry changed";
  if (item.evidence_changed) return "New information to check";
  if (s && s.kind !== "question-only") {
    if (s.outdated) return "Entry changed";
    if (item.alternative) return "Choose a change";
    if (s.kind === "changes") return `Review ${s.count} changes`;
    if (s.kind === "rule") return "Review the forecast";
    return s.direct_limit ? "Review in editor" : "Review the changes";
  }
  if (s?.outcome === "question") return "One more detail needed";
  if (s?.outcome === "evidence") return "Supporting file needed";
  if (s?.outcome === "manual") return "Edit the record directly";
  if (s?.outcome === "undecided") return "Needs your decision";
  if (item.manual_edit_only && (s?.reason || item.owner_answer)) return "Check the entry";
  if (s?.reason) return "Edit couldn’t be prepared";
  return item.owner_answer ? "Answer recorded" : "Needs a decision";
}

const allOf = (count: number) => (count === 2 ? "both" : `all ${count}`);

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

export function FindingText({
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

function ReviewerReply({ item, text, label }: { item: ReviewItem; text: string; label: string }) {
  const [expanded, setExpanded] = useState(false);
  // Prefer complete sentences. Keep the full reply available even on older findings.
  let excerpt = "";
  for (const { segment } of sentences.segment(text)) {
    const next = excerpt + segment;
    if (next.length > 420 || next.trim().split(/\s+/u).length > 60) break;
    excerpt = next;
  }
  if (!excerpt) {
    const words = text.match(/\S+\s*/gu) ?? [];
    for (const word of words.slice(0, 60)) {
      if (excerpt.length + word.length > 420) break;
      excerpt += word;
    }
  }
  const longer = excerpt.length < text.length;
  return (
    <section className="weekly-reply">
      <h4>{label}</h4>
      <p>
        {expanded || !longer || excerpt ? (
          <FindingText text={expanded || !longer ? text : excerpt.trimEnd() + "…"} item={item} />
        ) : (
          "The reviewer left a longer explanation."
        )}
      </p>
      {longer && (
        <button
          type="button"
          className="button"
          aria-expanded={expanded}
          onClick={() => setExpanded(!expanded)}
        >
          {expanded ? "Show less" : "Show full reply"}
        </button>
      )}
    </section>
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
    ordered.length > 1 &&
    ordered.every((key) => {
      const finding = visible.get(key);
      return (
        finding?.kind === "review-issue" &&
        !finding.waiting_evidence &&
        finding.followup !== "waiting"
      );
    });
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
          partner={
            visible.get(key)?.same_edit ? visible.get(visible.get(key)!.same_edit!) : undefined
          }
          checkPayment={
            visible.get(key)?.suggestion?.kind === "rule" &&
            !!visible.get(key)?.entry &&
            ordered.some(
              (other) => other !== key && visible.get(other)?.suggestion?.kind === "question-only",
            )
          }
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
          onPartial={() =>
            setBulkError(
              "Correction saved. The other finding could not be closed. Review it separately.",
            )
          }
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
  partner,
  checkPayment,
  revision,
  position,
  nextId,
  bulkBusy,
  onWorking,
  onResolved,
  onPartial,
  onChange,
  onClose,
}: {
  id: string;
  item?: ReviewItem;
  previous: ReviewItem;
  partner?: ReviewItem;
  checkPayment: boolean;
  revision?: string;
  position?: string;
  nextId?: string;
  bulkBusy: boolean;
  onWorking: (id: string, active: boolean) => void;
  onResolved: (ids: string[], from?: Element | null) => void;
  onPartial: () => void;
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
  const [joint, setJoint] = useState("");
  const [independent, setIndependent] = useState(false);
  const jointSave = useRef("");
  const [keepState, setKeepState] = useState<"pending" | "failed">();
  const keepOperation = useRef("");
  const actionFocus = useRef<Element | null>(null);
  const [rule, setRule] = useState<{ rule: Rule; baseline: Rule; form: Rule; link: ReviewLink }>();
  // Keep the exact question on screen while the owner is replying.
  const [last, setLast] = useState(previous);
  const current = form || rule || busy ? last : item || last;
  if (current !== last) setLast(current);
  const finding = current.kind === "review-issue",
    suggestion = current.suggestion;
  const together = suggestion?.kind === "changes" ? suggestion : undefined;
  const editable =
    suggestion && suggestion.kind !== "question-only" && suggestion.kind !== "changes"
      ? suggestion
      : undefined;
  const alternative = current.alternative;
  const owner = useWriteOwner(`finding:${id}:${editable?.id ?? ""}`);
  const writes = useSyncExternalStore(subscribeWrites, writeSnapshot, writeSnapshot);
  const write = writes.findLast(
    (job) => job.owner?.id === owner.id || job.owners?.some((value) => value.id === owner.id),
  );
  const applying = !!write && ["queued", "saving", "waiting"].includes(write.state);
  const changeSet = useChangeSet(() => {
    onResolved([id], actionFocus.current);
    void onChange();
  });
  const outOfDate =
    !!together?.outdated ||
    (!!editable &&
      (editable.outdated ||
        alternative?.outdated ||
        stale === editable.id ||
        stale === alternative?.id ||
        write?.reason === "Suggestion is out of date"));
  const blocked = busy || bulkBusy || applying || changeSet.state === "saving";
  const parked = !!current.waiting_evidence;
  const paymentFirst = checkPayment && !independent && !parked;
  const rejected = suggestion?.kind === "question-only" && !!suggestion.reason;
  const answered = current.owner_answer;
  const jointKey =
    partner && editable && !partner.waiting_evidence && partner.same_edit === id
      ? editable.id + partner.id
      : "";
  useEffect(() => {
    onWorking(id, !!(form || rule || busy || applying || changeSet.state === "saving"));
    return () => onWorking(id, false);
  }, [id, onWorking, form, rule, busy, applying, changeSet.state]);
  useEffect(() => {
    const saved = (event: Event) => {
      const detail = (
        event as CustomEvent<{
          body: string;
          owner?: { key: string };
          result?: { audit_id?: string };
        }>
      ).detail;
      if (!detail?.body || detail.owner?.key !== owner.key) return;
      const body = JSON.parse(detail.body);
      if (
        body.review_issue_id === id &&
        body.review_suggestion_id &&
        (body.review_suggestion_id === editable?.id ||
          body.review_suggestion_id === alternative?.id)
      ) {
        const other = jointSave.current;
        jointSave.current = "";
        if (other && detail.result?.audit_id) {
          setBusy(true);
          void reviewPost("review/issues/" + encodeURIComponent(other) + "/keep/" + requestId(), {
            covered_by: detail.result.audit_id,
          })
            .then(() => onResolved([id, other], actionFocus.current))
            .catch(() => {
              onResolved([id], actionFocus.current);
              onPartial();
            })
            .finally(() => {
              setBusy(false);
              void onChange();
            });
        } else {
          onResolved([id], actionFocus.current);
          void onChange();
        }
      }
    };
    window.addEventListener("direct-write-saved", saved);
    return () => window.removeEventListener("direct-write-saved", saved);
  }, [id, editable?.id, alternative?.id, owner.key, onResolved, onPartial, onChange]);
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

  async function keep(confirm?: string) {
    const from = document.activeElement;
    setBusy(true);
    setKeepState("pending");
    setError("");
    try {
      keepOperation.current ||= requestId();
      await reviewPost(
        `review/issues/${encodeURIComponent(id)}/keep/${keepOperation.current}`,
        confirm ? { confirm } : { note: "" },
      );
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
        action === "answer" || action === "explain" ? { text: (message ?? text).trim() } : {};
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
      if (["answer", "explain", "retry", "refresh"].includes(action)) setReplySent(true);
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

  function apply(choice: ReviewSuggestion) {
    if (!active || outOfDate || !canSave(choice) || blocked || write || form) return;
    jointSave.current = jointKey && joint === jointKey ? partner!.id : "";
    actionFocus.current = document.activeElement;
    const link = { review_issue_id: id, review_suggestion_id: choice.id, review_direct: true },
      op = requestId(),
      version = choice.version;
    const saved =
      choice.kind === "entry"
        ? api.correct(
            choice.target,
            op,
            {
              ...link,
              version,
              proposal: choice.form,
              approved_accounts: choice.new_accounts ?? [],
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
                rule_id: choice.target,
                version,
                rule: choice.form,
              }),
            },
            120000,
          );
    void saved.catch(() => {}); // The shared save status owns failures and retries the same request.
  }

  async function editFirst(choice: ReviewSuggestion, focus?: "date" | "amount" | "account") {
    actionFocus.current = document.activeElement;
    const link = { review_issue_id: id, review_suggestion_id: choice.id };
    if (choice.kind === "entry") {
      window.location.assign(
        import.meta.env.BASE_URL +
          "queue/?" +
          new URLSearchParams({
            correct: choice.target,
            ...(focus ? { focus } : {}),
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
      if (message === "Suggestion is out of date") setStale(choice.id);
    } finally {
      setBusy(false);
    }
  }

  function changes(choice: ReviewSuggestion) {
    return (
      choice.baseline &&
      (choice.kind === "entry"
        ? suggestionDiff(choice.baseline, choice.form, choice.new_accounts)
        : suggestionDiff(choice.baseline, choice.form))
    );
  }
  function canSave(choice: ReviewSuggestion) {
    return (
      !choice.direct_limit &&
      changes(choice)?.complete &&
      !write?.reason?.includes("Open Edit first")
    );
  }
  const diff = editable && changes(editable);
  const canApply = editable && canSave(editable);
  const needsEditor = !canApply;
  const open = !!item,
    waiting = replySent || current.followup === "waiting",
    capped = current.followup === "capped";
  const replyReason = current.reason?.trim();
  const decide = current?.decide?.trim();
  const question = decide === "Review the cited record." ? undefined : decide;
  const outcome = suggestion?.kind === "question-only" ? suggestion.outcome : undefined;
  const manual = current.manual_edit_only || outcome === "manual";
  const retryEdit =
    !current.confirmation &&
    !outcome &&
    !manual &&
    !parked &&
    (rejected ||
      outOfDate ||
      current.confirmation_changed ||
      (!!answered && !editable && !together));
  const active = !waiting && !parked && !paymentFirst && current.followup !== "failed";
  const { check: checkChanges, clear: clearChanges } = changeSet;
  const togetherId = active && !outOfDate ? together?.id : undefined;
  useEffect(() => {
    if (togetherId) void checkChanges({ issue: id, suggestion: togetherId });
    else clearChanges();
  }, [id, togetherId, checkChanges, clearChanges]);
  const editHref =
    current.heading?.kind === "entry" &&
    import.meta.env.BASE_URL +
      "queue/?" +
      new URLSearchParams({ correct: current.heading.id, back: issueHref(id) });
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
            <section className="weekly-next inset" aria-label="Next step">
              <h4>
                {waiting
                  ? "Answer sent"
                  : paymentFirst
                    ? "Check the payment first"
                    : reviewStep(current)}
              </h4>
              {answered && (
                <p className="weekly-answer">
                  <strong>Your answer</strong> · {answered}
                </p>
              )}
              {parked ? (
                <p>
                  This stays open without asking again each week. Attach a file with Answer, or
                  resume when you have the evidence.
                </p>
              ) : waiting ? (
                <p>
                  {current.refreshing
                    ? "The entry changed. The reviewer is checking the older proposal against the latest version. Nothing will be saved without your approval."
                    : "Your message was sent. No changes have been saved."}
                </p>
              ) : current.followup === "failed" ? (
                <p>Your last message is here. Retry the reply without sending it again.</p>
              ) : paymentFirst ? (
                <>
                  <p>
                    Another finding on this payment is unresolved. Settle it first, then check
                    whether the forecast still needs changing.
                  </p>
                  <button type="button" className="button" onClick={() => setIndependent(true)}>
                    Review the rule separately
                  </button>
                </>
              ) : outOfDate ? (
                <p>The saved record changed. Request a fresh preview before saving.</p>
              ) : current.confirmation ? (
                <p>
                  Confirm to close this finding immediately. The saved details stay unchanged and no
                  reviewer reply is needed.
                </p>
              ) : current.confirmation_changed ? (
                <p>The record changed. Check the current details before deciding.</p>
              ) : current.can_match_repayment && current.heading && active ? (
                <>
                  <p>
                    If you recorded the original costs as your own, select them and assign the
                    repaid shares. This closes only this finding.
                  </p>
                  <MatchButton
                    target={current.heading.id}
                    issue={id}
                    finding={title}
                    disabled={busy || !!applying}
                    onSaved={() => {
                      onResolved([id]);
                      void onChange();
                    }}
                  />
                </>
              ) : outcome === "manual" ? (
                <p>
                  Edit the record directly. After saving, choose which findings the change resolves.
                </p>
              ) : outcome === "evidence" ? (
                <p>
                  Attach the missing file with your reply, or wait for evidence and return later.
                </p>
              ) : outcome === "question" ? (
                <p>Reply with the missing detail below. Your earlier answer is saved.</p>
              ) : outcome === "undecided" ? (
                <p>
                  Check the saved details and decide whether to keep them, edit them or send more
                  information.
                </p>
              ) : manual ? (
                <p>
                  This finding comes from an earlier review decision. The reviewer can explain it
                  but can’t change the entry. Edit the entry directly. After saving, choose which
                  findings it resolves.
                </p>
              ) : rejected ? (
                <p>
                  {suggestion.reason}{" "}
                  {answered
                    ? "Your answer is saved. You don’t need to repeat it."
                    : "No change was saved."}
                </p>
              ) : alternative && editable ? (
                <p>
                  {editable.kind === "entry"
                    ? "Only this payment changes."
                    : "Only the recurring rule changes. Past payments stay as recorded."}{" "}
                  Choose one change below or keep the saved details. No reviewer reply is needed.
                </p>
              ) : editable ? (
                <p>
                  {editable.kind === "rule"
                    ? "Check the next payment and schedule. Approving changes the recurring rule and leaves past payments alone."
                    : needsEditor
                      ? "Check the changes in the editor before saving."
                      : "Check the proposed changes below. Approving saves this edit and closes the finding."}
                </p>
              ) : together ? (
                <p>
                  Check the proposed changes below. Approving saves {allOf(together.count)} together
                  and closes the finding.
                </p>
              ) : answered ? (
                <p>
                  If the saved record already matches your answer, keep it and close this finding.
                  Otherwise ask for an edit or attach the missing evidence.
                </p>
              ) : (
                <p>
                  Reply to the reviewer or attach a supporting file. A reply alone won’t change the
                  ledger.
                </p>
              )}
              {active &&
                !editable &&
                !together &&
                !current.confirmation &&
                (rejected || manual || outcome === "undecided") &&
                current.heading?.kind === "entry" && (
                  <>
                    <p>
                      To move a payment with its balance check, or give several entries the same
                      detail, change them in one save.
                    </p>
                    <ChangeTogetherButton
                      entries={[
                        ...new Set([
                          current.heading.id,
                          ...(current.links || [])
                            .filter((link) => link.kind === "entry")
                            .map((link) => link.id),
                        ]),
                      ]}
                      start="date"
                      finding={{ id, title }}
                      disabled={blocked}
                      onSaved={(_, closed) => {
                        if (closed) onResolved([id]);
                        void onChange();
                      }}
                    />
                  </>
                )}
              {active && current.evidence_changed && (
                <p>
                  The record or its supporting information changed while you were waiting. Check the
                  source before closing.
                </p>
              )}
              {active &&
                current.latest_reply &&
                !current.remaining_question &&
                !rejected &&
                !outOfDate &&
                !editable &&
                !together && (
                  <ReviewerReply
                    key={current.latest_reply}
                    item={current}
                    text={current.latest_reply}
                    label="Latest reply"
                  />
                )}
            </section>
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
        {finding &&
          active &&
          (!answered || current.remaining_question) &&
          !outOfDate &&
          (question || !!current.choices?.length) && (
            <section className="weekly-question">
              <h4>
                {answered
                  ? "Still to decide"
                  : editable || together
                    ? "What this edit addresses"
                    : "What to decide"}
              </h4>
              {question && (
                <p>
                  <FindingText text={question} item={current} />
                </p>
              )}
              {!!current.choices?.length && (
                <>
                  <p className="live-hint">
                    These replies go to the reviewer. They don’t save an edit.
                  </p>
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
                </>
              )}
            </section>
          )}
        {waiting && (
          <p className="live-hint" role="status">
            Waiting for the reviewer
            {current.followup === "waiting" && replyReason && ` · ${replyReason}`}
          </p>
        )}
        {capped && (
          <p className="live-hint" role="status">
            This finding has reached ten replies this week. You can still close it or edit the
            entry. Replies resume next week.
          </p>
        )}
        {!waiting && !parked && current.followup === "failed" && (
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
          active &&
          !busy &&
          !bulkBusy &&
          !replySent &&
          item.followup !== "waiting" && (
            <p className="live-hint">
              An older receipt reading supplied the payment reference. Check the printed label
              before moving it to order or invoice numbers.
            </p>
          )}
        {active && !outOfDate && diff && (
          <>
            {current.latest_reply && (
              <ReviewerReply
                key={current.latest_reply}
                item={current}
                text={current.latest_reply}
                label="Why this change"
              />
            )}
            {editable && alternative ? (
              [editable, alternative].map((choice, index) => {
                const preview = changes(choice);
                if (!preview) return null;
                const optionName = choice.kind === "entry" ? "Payment" : "Rule";
                return (
                  <div key={choice.id} className="weekly-prepared">
                    <SuggestionDiff
                      diff={preview}
                      limit={choice.direct_limit}
                      heading={optionName + " option " + (index + 1)}
                    />
                    {open && !form && (
                      <div className="review-action-row">
                        {canSave(choice) && (
                          <button
                            className="button primary"
                            disabled={blocked || !!write}
                            onClick={() => apply(choice)}
                          >
                            Save option {index + 1} and close
                          </button>
                        )}
                        <button
                          className="button"
                          disabled={blocked || !!write}
                          onClick={() => void editFirst(choice)}
                        >
                          Review option {index + 1} in editor
                        </button>
                      </div>
                    )}
                  </div>
                );
              })
            ) : (
              <SuggestionDiff diff={diff} limit={editable?.direct_limit} />
            )}
          </>
        )}
        {active && together && !outOfDate && (
          <>
            {current.latest_reply && (
              <ReviewerReply
                key={current.latest_reply}
                item={current}
                text={current.latest_reply}
                label="Why these changes"
              />
            )}
            {changeSet.preview ? (
              <RecordChanges preview={changeSet.preview} />
            ) : (
              !changeSet.error && <p role="status">Checking the changes…</p>
            )}
            {changeSet.error && (
              <p className="live-error" role="alert">
                {changeSet.error}
              </p>
            )}
          </>
        )}
        {finding &&
          open &&
          active &&
          editHref &&
          !blocked &&
          !form &&
          !alternative &&
          !together &&
          !outOfDate &&
          (!editable || editable.kind === "entry") && (
            <details>
              <summary>Fill in a payment detail</summary>
              <p>
                {editable ? "Start from the proposed edit." : "Start from the saved payment."}{" "}
                Review the whole entry before saving. Statement locks still apply. To have the
                reviewer interpret evidence, send an answer instead.
              </p>
              <div className="review-action-row">
                {(["date", "amount", "account"] as const).map((field) => {
                  const label = { date: "Date", amount: "Amount", account: "Account" }[field];
                  return editable ? (
                    <button
                      key={field}
                      className="button"
                      disabled={!!write}
                      onClick={() => void editFirst(editable, field)}
                    >
                      {label}
                    </button>
                  ) : (
                    <a key={field} className="button" href={editHref + "&focus=" + field}>
                      {label}
                    </a>
                  );
                })}
              </div>
            </details>
          )}
        {active && !outOfDate && canApply && partner && !!jointKey && (
          <label className="weekly-joint">
            <input
              type="checkbox"
              disabled={blocked || !!write}
              checked={joint === jointKey}
              onChange={(e) => setJoint(e.target.checked ? jointKey : "")}
            />
            <span>
              Also close “{findingHeading(partner, partner.points?.[0] || partner.note)}”. Both
              findings propose the same edit using the same evidence.
            </span>
          </label>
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
            {open && active && current.confirmation && (
              <div>
                <p>
                  <strong>Confirm this fact</strong> · {current.confirmation.note}
                </p>
                <button
                  className="button primary"
                  disabled={blocked}
                  onClick={() => void keep(current.confirmation?.token)}
                >
                  {keepState === "failed"
                    ? "Retry confirmation"
                    : current.confirmation.field === "repayment"
                      ? "Yes, this was the repayment"
                      : "Confirm and close"}
                </button>
              </div>
            )}
            {open && active && !form && !alternative && !outOfDate && editable && canApply && (
              <button
                className="button primary"
                disabled={blocked || !!write}
                onClick={() => apply(editable)}
              >
                {jointKey && joint === jointKey
                  ? "Approve and close both"
                  : editable?.kind === "rule"
                    ? "Approve rule change"
                    : current.invoice_move
                      ? "Move to invoice numbers and close"
                      : "Approve and save"}
              </button>
            )}
            {open && active && !form && together && !outOfDate && (
              <button
                className="button primary"
                disabled={blocked || !!changeSet.state}
                onClick={() => {
                  actionFocus.current = document.activeElement;
                  if (changeSet.preview) void changeSet.save();
                  else void checkChanges({ issue: id, suggestion: together.id });
                }}
              >
                {changeSet.state === "saving"
                  ? "Saving…"
                  : changeSet.error && !changeSet.preview
                    ? "Check again"
                    : `Approve and save ${allOf(together.count)}`}
              </button>
            )}
            {open && active && !form && !alternative && editable && !outOfDate && (
              <button
                className="button"
                disabled={blocked}
                onClick={() => void editFirst(editable)}
              >
                Edit first
              </button>
            )}
            {open && active && !form && retryEdit && !capped && (
              <button
                className="button primary"
                disabled={blocked || !!form}
                onClick={() => void act("refresh")}
              >
                {outOfDate ? "Refresh proposal" : rejected ? "Retry edit" : "Request edit"}
              </button>
            )}
            {open && active && editHref && !blocked && !form && (
              <>
                <a
                  className={manual ? "button primary" : "button"}
                  href={
                    editHref +
                    (current.invoice_move || current.legacy_receipt_reference
                      ? "&focus=references"
                      : "")
                  }
                >
                  {current.invoice_move ? "Edit numbers myself" : "Edit entry"}
                </a>
                <a className="button" href={editHref + "&focus=notes"}>
                  Edit notes
                </a>
                {current.legacy_receipt_reference && (
                  <a className="button" href={editHref + "&focus=references"}>
                    Check references
                  </a>
                )}
              </>
            )}
            {open && !form && !waiting && current.followup !== "failed" && (
              <button
                className="button"
                disabled={blocked}
                onClick={() => void act(parked ? "resume" : "wait")}
              >
                {parked ? "Resume review" : "Wait for evidence"}
              </button>
            )}
            {!current.confirmation &&
              ((open && !form && (active || current.followup === "failed")) || keepState) && (
                <button
                  className="button"
                  disabled={blocked}
                  onClick={() => void keep(current.invoice_move)}
                >
                  {keepState === "failed"
                    ? "Retry Keep as is"
                    : keepState === "pending"
                      ? "Keeping as is…"
                      : current.invoice_move
                        ? "This is a payment reference"
                        : answered
                          ? "Keep and close"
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
                  {current.confirmation ? "It was something else" : "Answer"}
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
              retryAllowed={!outOfDate && (!needsEditor || !!(alternative && canSave(alternative)))}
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
