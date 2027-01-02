import type { FormEvent } from "react";
import "../styles/live.css";
import {
  FindingText,
  REVIEW_REPLY_FAILED,
  ReviewIssue,
  reviewEntryDetails,
  reviewItemKey,
  reviewStep,
  reviewItemTitle,
} from "../review/weekly-issue";
import { ReviewEvidence } from "../review/weekly-history";
import { issueHref, type ReviewItem, type ReviewLink } from "../review/weekly-api";
import { EffectAction } from "../review/effect-action";
import { discardEdit, editSaveReason, prepareFixRetry, runFixRetry } from "./edit-recovery";
import { subscribeWrites } from "./direct-writes";
import { useCommittedError } from "./write-completion";
import { ActionFeedback } from "./pending-actions";
import { accountFieldLabel } from "../account-labels";
import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type ChangeEvent,
  type KeyboardEvent,
} from "react";
import { dashboard } from "../data";
import { fetchAddPatterns } from "./add-patterns";
import { buildDraftPieces, mentionsPoints, type PatternData } from "./builder";
import { isPointsCurrency } from "../../scripts/account-metadata.mjs";
import { commodityAmount, isCurrency } from "../../scripts/formatting.mjs";
import {
  ErrorText,
  Dialog,
  Icon,
  PageHeader,
  useQueryState,
  announce,
  money,
  plural,
  evidenceHref,
  dayLabel,
} from "../ui";
import { formatCalendarDate, formatTimestamp } from "../date-time";
import { api, ApiError, isRemoved, isStopped, request, type Draft } from "./api";
import type { Limits } from "./retention-notice";
import { AgentNotice, agentBlocked, ReviewerRetry, FallbackNotice } from "./agent-status";
import { AgentProgress } from "./agent-progress";
import { BalanceNotice } from "./balance-refusal";
import { useAnswer } from "./answers";
import { failureText, readableDates, ruleQuestionText } from "./plain-text";
import HandFinish, { LedgerFixNotice } from "./hand-finish";
import ReceiptReading from "./receipt-reading";
import Correction from "./correction";
import CurrencyForm from "./currency-form";
import StatementDetail from "./statement-detail";
import {
  isStoppedReading,
  statementHref,
  type StatementQueueItem,
  type StatementSession,
} from "./statements-api";
import { StopAgent } from "./stop-agent";
import { FilePreview } from "./file-preview";
import { StatementHandover } from "./statement-handover";
import { LABELS, SOURCES } from "./builder";
import { type LiveDrafts } from "./use-drafts";
import { useInteractionSnapshot } from "./interaction";
import { LedgerCheckDetail, LEDGER_CHECK_HREF } from "./ledger-check";
import { FixInWordsButton, WordsDetail } from "../fix-in-words";
const NO_RECORDS: string[] = [];
export const draftTitle = (d: Draft) =>
  d.text || d.correction?.before.description || d.files[0]?.original_name || "Files only";
export const draftStatus = (d: Draft) =>
  d.ledger_fix?.state === "resolved"
    ? "Resolved"
    : d.state === "editing"
      ? "Saved"
      : d.state === "working"
        ? "Reading"
        : d.state === "queued"
          ? "Next"
          : d.state === "failed"
            ? d.stopped
              ? "Stopped"
              : "Failed"
            : d.words?.state === "changes"
              ? "To check"
              : d.words?.state === "cannot"
                ? "Answered"
                : "Question";
const accountName = (path: string) =>
  dashboard.meta.accounts[path]?.label || path.split(":").at(-1) || path;
/** A piece as people read it: account labels, the app's money format and dates, never raw paths or numbers. */
export function pieceText(key: string, value: string, fields: Record<string, { value: string }>) {
  if (!value) return "";
  if (key === "date" && /^\d{4}-\d{2}-\d{2}$/.test(value)) return formatCalendarDate(value);
  if (key === "pay" || dashboard.meta.accounts[value]) return accountName(value);
  const pay = fields.pay?.value,
    currency =
      fields.currency?.value ||
      (pay ? dashboard.meta.accounts[pay]?.currency : undefined) ||
      dashboard.meta.ledger.defaultCurrency;
  if (["amount", "charged"].includes(key) && /^-?\d+(?:\.\d+)?$/.test(value.trim()))
    return commodityAmount(Number(value), currency);
  // Typed words can name an account by its path: show its label instead.
  return Object.keys(dashboard.meta.accounts)
    .sort((a, b) => b.length - a.length)
    .reduce((text, path) => text.split(path).join(accountName(path)), value)
    .replace(/\b(?:assets|liabilities|expenses|income|equity)(?::[^\s:,]*)*:(?=\s|$|,)/gi, "")
    .replace(/\s+/g, " ")
    .trim();
}
export function typedAmount(d: Draft): { amount: number; currency: string } | null {
  const field = d.pieces?.fields?.amount;
  if (!field || field.source !== "typed") return null;
  const match = field.value.match(/-?\d+(?:\.\d+)?/);
  const pay = d.pieces?.fields?.pay?.value,
    currency = d.pieces?.fields?.currency;
  const code =
    currency?.source === "typed"
      ? currency.value
      : (pay ? dashboard.meta.accounts[pay]?.currency : undefined) || currency?.value;
  if (
    isPointsCurrency(code) ||
    (mentionsPoints(d.text) && (currency?.source !== "typed" || !isCurrency(code)))
  )
    return null;
  return match
    ? { amount: Number(match[0]), currency: code || dashboard.meta.ledger.defaultCurrency }
    : null;
}
function isQueueDraft(d: Draft) {
  const receiptNeedsAttention = ["question", "failed"].includes(d.receipt_reading?.state || "");
  return (
    !d.trashed_at &&
    !d.intake_complete &&
    (d.state !== "editing" || receiptNeedsAttention || !!(d.text.trim() || d.files.length)) &&
    (d.state !== "added" || receiptNeedsAttention || (!!d.statement_file && !d.handover_session))
  );
}
export function queueGroups(drafts: Draft[]) {
  const active = drafts.filter(isQueueDraft);
  return [
    {
      name: "Needs you",
      items: active
        .filter(
          (d) =>
            ["question", "failed"].includes(d.state) ||
            ["question", "failed"].includes(d.receipt_reading?.state || "") ||
            (d.state === "added" && !!d.statement_file && !d.handover_session),
        )
        .sort((a, b) => b.created_at.localeCompare(a.created_at)),
    },
    {
      name: "In progress",
      items: active
        .filter((d) => ["working", "queued"].includes(d.state))
        .sort(
          (a, b) =>
            (a.state === "working" ? 0 : 1) - (b.state === "working" ? 0 : 1) ||
            (a.queued_at || a.created_at).localeCompare(b.queued_at || b.created_at) ||
            a.id.localeCompare(b.id),
        ),
    },
    {
      name: "Saved for later",
      items: active
        .filter((d) => d.state === "editing" && (d.text.trim() || d.files.length))
        .sort((a, b) => b.created_at.localeCompare(a.created_at)),
    },
  ];
}
const PIECE_LABELS: Record<string, string> = { ...LABELS, from: "From", to: "To" };
/** A currency question already names its accounts: a transfer shows From and To, a conversion its card. Never "Missing" for an account the words or the question name. */
export function currencyPieces(
  d: Draft,
  fields: Record<string, { value: string; source: string; note?: string }>,
) {
  const r = d.currency_request;
  if (!r) return fields;
  const typed = (label: string) =>
    !!label && d.text.toLocaleLowerCase().includes(label.toLocaleLowerCase());
  const piece = (account: string, label: string) =>
    typed(label)
      ? { value: account, source: "typed" }
      : { value: account, source: "agent", note: "From the question" };
  if (r.kind === "transfer") {
    // A transfer has no payer or category, and its typed verb ("Sent") is not a description.
    const rest = Object.fromEntries(
      Object.entries(fields).filter(([key]) => !["what", "pay", "category"].includes(key)),
    );
    return {
      from: piece(r.sourceAccount, r.sourceLabel),
      to: piece(r.account, r.accountLabel),
      ...rest,
    };
  }
  return fields.pay?.value ? fields : { ...fields, pay: piece(r.account, r.accountLabel) };
}
type WordsEdit = {
  text: string;
  write: () => ReturnType<typeof api.edit>;
  pending: Promise<Error | null>;
  savedAt?: string;
};
/** The words last typed for each Queue item, kept while its detail is closed. */
const wordsEdits = new Map<string, WordsEdit>();

function queueWordsEdit(id: string, text: string, write: WordsEdit["write"]) {
  const before = wordsEdits.get(id)?.pending;
  const edit: WordsEdit = {
    text,
    write,
    pending: Promise.resolve(before).then(async () => {
      try {
        edit.savedAt = (await write())?.updated_at;
        return null;
      } catch (e) {
        return e as Error;
      }
    }),
  };
  wordsEdits.set(id, edit);
}

/** The kept words, unless the server's copy already includes them or something newer. */
function latestWords({ id, text, updated_at = "" }: Draft) {
  const edit = wordsEdits.get(id);
  return edit && !(edit.savedAt && updated_at >= edit.savedAt) ? edit.text : text;
}

function lastWordsEdit(
  id: string,
): Promise<{ edit: WordsEdit; failure: Error | null } | undefined> {
  const edit = wordsEdits.get(id);
  if (!edit) return Promise.resolve(undefined);
  return edit.pending.then((failure) =>
    wordsEdits.get(id) === edit ? { edit, failure } : lastWordsEdit(id),
  );
}

const finishEffect = "Opens a form for you to check and add the entry yourself.";
const answerEffect = "The agent reads it, then adds the entry or asks again.";
const stopEffect = "Ends the agent’s work. Your words, files and answers are kept.";
const retryEffect = "The agent starts again with the same words and files.";

export function DraftDetail({
  draft: d,
  onAction,
  onDiscard,
  onClose,
  initialEditing = false,
  blocked = false,
  progressPoll,
}: {
  draft: Draft;
  onAction: () => Promise<void>;
  onClose?: () => Promise<void>;
  initialEditing?: boolean;
  onDiscard?: typeof api.discard;
  blocked?: boolean;
  progressPoll?: readonly Draft[];
}) {
  const answer = useAnswer(d),
    openedAs = useRef(d.state).current,
    [hand, setHand] = useState(initialEditing),
    [text, setText] = useState(() => latestWords(d)),
    [answerMissing, setAnswerMissing] = useState(false),
    [busy, setBusy] = useState(false),
    [preparingDiscard, setPreparingDiscard] = useState(false),
    [error, setError] = useCommittedError(
      (write) => write.path === `drafts/${d.id}` || write.path.startsWith(`drafts/${d.id}/`),
    );
  const [retryPrepared, setRetryPrepared] = useState<Awaited<
      ReturnType<typeof prepareFixRetry>
    > | null>(null),
    [, refreshWrites] = useState(0),
    [passwords, setPasswords] = useState<Record<string, string>>({}),
    [retryPasswordsNeeded, setRetryPasswordsNeeded] = useState<string[]>();
  const [trashDays, setTrashDays] = useState<number>();
  useEffect(() => {
    const controller = new AbortController();
    void request<Limits>("settings/retention", {
      conditional: true,
      signal: controller.signal,
    }).then(
      (limits) => setTrashDays(limits.trash_days),
      () => {},
    );
    return () => controller.abort();
  }, []);
  const lockedReceipts = d.files.filter(
    (file) =>
      !d.finished_by && (retryPasswordsNeeded ?? d.receipt_passwords_needed)?.includes(file.id),
  );
  useEffect(() => subscribeWrites(() => refreshWrites((n) => n + 1)), []);
  const saveReason = editSaveReason(d),
    saveNotice = saveReason ? (
      <p id={`discard-save-${d.id}`} role="status" className="live-hint">
        {saveReason}
      </p>
    ) : null;
  const [patterns, setPatterns] = useState<PatternData>({ people: [] });
  useEffect(() => {
    if (d.state !== "editing") wordsEdits.delete(d.id);
  }, [d.id, d.state]);
  useEffect(() => {
    let alive = true;
    if (d.state === "editing")
      void fetchAddPatterns().then(
        (value) => {
          if (alive) setPatterns(value);
        },
        () => {},
      );
    return () => {
      alive = false;
    };
  }, [d.id, d.state]);
  const pieces = (value: string) =>
    buildDraftPieces(value, patterns, dashboard.meta, d.pieces?.edits || {}, !!d.files.length);
  const question = d.questions.findLast((q) => q.answer === null),
    fields = {
      ...(d.state === "editing" ? pieces(text).fields : d.pieces?.fields || {}),
    };
  const proposed = d.proposal?.entry;
  if (proposed) {
    for (const [key, value] of Object.entries({
      what: proposed.description,
      date: proposed.date,
      amount: proposed.postings.find((p) => Number(p.amount) > 0)?.amount,
      pay: proposed.postings.find((p) => Number(p.amount) < 0)?.account,
    })) {
      if (value && (!fields[key] || !fields[key].value)) fields[key] = { value, source: "agent" };
    }
  }
  const pointsPosting = proposed?.postings.find(
    (p) => dashboard.meta.accounts[p.account]?.kind === "points",
  );
  if (pointsPosting) {
    const amount =
      pointsPosting.cost ||
      proposed?.postings.find((p) => !isPointsCurrency(p.commodity) && Number(p.amount) > 0) ||
      pointsPosting;
    fields.amount = { value: String(Math.abs(Number(amount.amount))), source: "agent" };
    fields.currency = { value: amount.commodity, source: "agent" };
    if (amount === pointsPosting || pointsPosting.cost)
      fields.pay = { value: pointsPosting.account, source: "agent" };
  }
  const paymentQuestion =
    !d.prepared_choices?.length &&
    !!question &&
    !/\b(?:expense|income|category)\s+account\b/i.test(question.question) &&
    /\b(?:pay|paid|payment|paying|card)\b/i.test(question.question) &&
    /(?:which|what).*(?:account|card)/i.test(question.question);
  const shownPieces = Object.entries(
    currencyPieces(d, fields) as Record<string, { value: string; source: string; note?: string }>,
  ).filter(
    ([key, piece]) =>
      !(key === "currency" && fields.amount?.value) &&
      !(key === "pay" && !piece.value && paymentQuestion),
  );
  const existingAccounts = (proposed || d.last_proposal?.entry)?.postings || [];
  const payerOptions = Object.entries(dashboard?.meta?.accounts || {}).filter(([account, meta]) =>
    meta.kind === "person"
      ? fields.pay?.value === account || existingAccounts.some((p) => p.account === account)
      : ["bank", "card", "cash", "wallet", "loan"].includes(meta.kind || ""),
  );
  async function act(
    fn: (edit: Awaited<ReturnType<typeof lastWordsEdit>>) => Promise<unknown>,
    message: string,
  ) {
    setBusy(true);
    if (fn === discardCurrent) setPreparingDiscard(true);
    setError("");
    try {
      const result = await fn(await lastWordsEdit(d.id));
      await onAction();
      if (fn !== discardCurrent || result !== false) announce(message);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      if (fn === discardCurrent) setPreparingDiscard(false);
      setBusy(false);
    }
  }
  async function retryFix() {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const check = await prepareFixRetry(d);
      if (check.replace_edits) setRetryPrepared(check);
      else {
        await runFixRetry(d, check);
        await onAction();
        announce("Item queued again.");
      }
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  async function discardCurrent() {
    if (saveReason) throw Error(saveReason);
    await answer.flush();
    const send = (token?: string) => {
      setPreparingDiscard(false);
      return onDiscard ? onDiscard(d.id, token) : api.discard(d.id, token);
    };
    const result = d.correction ? await discardEdit(d, { discard: send }) : await send();
    if (result?.trashed === false) return false;
    wordsEdits.delete(d.id);
    answer.clear("discarded");
  }
  const discardNotice = preparingDiscard ? "Accepted. Keeping your edits…" : undefined;
  const discard = (
    <EffectAction
      effect={`Moves this item to Trash ${trashDays ? `for ${plural(trashDays, "day")}` : "for the time set in Settings"}. ${d.correction ? "Your saved entry stays as it is." : "No entry is recorded."}`}
      className="button destructive"
      disabled={busy || d.state === "working" || !!saveReason}
      aria-describedby={saveReason ? `discard-save-${d.id}` : undefined}
      onClick={() => void act(discardCurrent, "Item moved to Trash.")}
    >
      {d.ledger_fix ? "Discard proposal" : "Discard"}
    </EffectAction>
  );
  const feedback = (
    <>
      <div className="action-error-slot">
        <ErrorText className="live-error">{error}</ErrorText>
      </div>
      <ActionFeedback
        notice={discardNotice}
        scope={["entry", "retention"]}
        match={(item) => item.path === `drafts/${d.id}` || item.path.startsWith(`drafts/${d.id}/`)}
      />
    </>
  );
  const sendAnswer = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!answer.text.trim()) {
      setAnswerMissing(true);
      event.currentTarget.querySelector<HTMLElement>("select, textarea")?.focus();
      return;
    }
    void act(async () => {
      await answer.flush();
      await api.answer(d.id, answer.text);
      answer.clear("sent");
    }, "Answer sent.");
  };
  const answerField = {
    className: "field",
    value: answer.text,
    disabled: busy,
    "aria-invalid": answerMissing || undefined,
    "aria-describedby": `answer-note-${d.id}`,
    onChange: (event: ChangeEvent<HTMLSelectElement | HTMLTextAreaElement>) => {
      setAnswerMissing(false);
      answer.set(event.target.value);
    },
  };
  // One line, always there, so neither typing nor sending moves the buttons under it.
  const answerProblem = answerMissing
    ? paymentQuestion
      ? "Choose an account first."
      : "Write an answer first."
    : answer.error;
  const answerNote = (
    <p
      key={answerProblem ? "problem" : "note"}
      id={`answer-note-${d.id}`}
      className="live-hint answer-note"
      role={answerProblem ? "alert" : undefined}
    >
      {answerProblem ||
        (!answer.text
          ? "Your answer is kept until you send it."
          : answer.serverSaved
            ? "Answer saved to Queue"
            : "Answer kept on this device")}
    </p>
  );
  const stop = (
    <StopAgent
      attempt={d.queued_at || ""}
      requested={d.stop_requested}
      saving={!!d.proposal && !d.ledger_fix}
      effect={d.ledger_fix ? "Ends the agent’s work. Nothing is changed." : stopEffect}
      stop={(attempt) => api.stop(d.id, attempt)}
      onAction={onAction}
    />
  );
  // A correction saved before this page opened it: nothing left to edit.
  if (d.correction && openedAs === "added")
    return (
      <article className="panel draft-detail" aria-label="Item details" data-draft-id={d.id}>
        <div className="panel-body correction-saved" role="status">
          <h2 tabIndex={-1}>
            <Icon name="check" />
            Correction saved
          </h2>
          <p>
            <strong>{d.result?.description || draftTitle(d)}</strong>
          </p>
          <p className="live-hint">To change it again, open Edit entry from the entry.</p>
        </div>
      </article>
    );
  // Old releases could erase the correction payload on Restore. Such a fix
  // must never fall through to the Add form; the erased edits cannot be replayed.
  if (d.ledger_fix && !d.correction) {
    const entry = dashboard.transactions.find(
        (row) => row.id === d.ledger_fix!.entry_id || row.storeId === d.ledger_fix!.entry_id,
      ),
      href = `${import.meta.env.BASE_URL}explorer/?${new URLSearchParams({ ...(d.ledger_fix.entry_id ? { entry: entry?.id || d.ledger_fix.entry_id } : {}), ...(entry ? { month: entry.month } : {}) })}`;
    return (
      <article className="panel draft-detail" aria-label="Item details" data-draft-id={d.id}>
        <div className="panel-header">
          <h2 tabIndex={-1}>{draftTitle(d)}</h2>
        </div>
        <div className="panel-body">
          <div className="live-notice" role="status">
            <p>
              The kept edit details are no longer available. Open the current entry to make a new
              correction.
            </p>
            <div className="notice-actions">
              <EffectAction
                className="button"
                href={href}
                effect="Shows the saved entries so you can open a new edit."
              >
                {d.ledger_fix.entry_id ? "Open current entry" : "Open Explorer"}
              </EffectAction>
              {discard}
            </div>
          </div>
          {error && <p role="alert">{error}</p>}
          <ActionFeedback
            notice={discardNotice}
            scope="retention"
            match={(item) => item.path === `drafts/${d.id}`}
          />
        </div>
      </article>
    );
  }
  // The agent is still proposing a ledger-check fix: Edit entry opens once its proposal is ready.
  if (d.ledger_fix && d.ledger_fix.state !== "resolved" && ["queued", "working"].includes(d.state))
    return (
      <article className="panel draft-detail" aria-label="Item details" data-draft-id={d.id}>
        <div className="panel-header">
          <div>
            <h2 tabIndex={-1}>{draftTitle(d)}</h2>
            <p>{formatTimestamp(d.queued_at || d.created_at)}</p>
          </div>
        </div>
        <div className="panel-body draft-detail-body">
          <section className="queue-next" aria-label="Next step">
            {saveNotice}
            <div role="status">
              <p>
                {d.state === "working"
                  ? "The agent is preparing a fix for you to check."
                  : "The fix is waiting for the agent to start."}
              </p>
              <p>
                {d.waiting ||
                  `${d.ledger_fix.title}. The proposal opens in Edit entry for you to check; nothing changes until you save it.`}
              </p>
            </div>
            <div className="detail-footer">{d.state === "working" ? stop : discard}</div>
            {feedback}
          </section>
        </div>
      </article>
    );
  if (d.correction && hand)
    return (
      <Correction
        entryId={d.correction.entry_id}
        initialDraft={d}
        backLabel="Back to Queue"
        onBack={() => {
          setHand(false);
          void (onClose || onAction)();
        }}
      />
    );
  if (d.correction)
    return (
      <article className="panel draft-detail" aria-label="Item details" data-draft-id={d.id}>
        <div className="panel-header">
          <h2 tabIndex={-1}>{draftTitle(d)}</h2>
        </div>
        <div className="panel-body">
          <h3>{d.ledger_fix ? "Ledger check proposal" : "Unsaved entry changes"}</h3>
          {saveNotice || (
            <p>
              {d.ledger_fix
                ? d.state === "failed"
                  ? d.stopped
                    ? "You stopped the agent. Retry, or continue editing to make the correction yourself."
                    : "The agent couldn’t finish this proposal. Retry, or continue editing to make the correction yourself."
                  : "This proposal has not been saved. Continue editing to check it and any changes you kept."
                : "These edits have not been saved. Continue editing to check and save these changes."}
            </p>
          )}
          <ul>
            {Object.entries(d.hand_form?.entry || {})
              .filter(
                ([key, value]) =>
                  key in (d.correction!.original_form?.entry || d.correction!.before) &&
                  JSON.stringify(value) !==
                    JSON.stringify(
                      (d.correction!.original_form?.entry || d.correction!.before)[key],
                    ),
              )
              .map(([key, value]) => (
                <li key={key}>
                  {key === "description"
                    ? `Description: ${d.correction!.before.description} → ${String(value)}`
                    : key === "postings"
                      ? "Amounts or accounts changed"
                      : key === "date"
                        ? `Date: ${formatCalendarDate(String(value))}`
                        : key === "notes"
                          ? "Notes changed"
                          : `${key.replaceAll("-", " ")} changed`}
                </li>
              ))}
          </ul>
          {d.correction.reason && <p>Reason: {d.correction.reason}</p>}
          {d.ledger_fix && <LedgerFixNotice fix={d.ledger_fix} busy={busy} />}
          <div className="detail-footer">
            {discard}
            <span className="footer-actions">
              {d.ledger_fix && d.state === "failed" && d.ledger_fix.state !== "resolved" && (
                <EffectAction
                  effect="Asks the agent to prepare the fix again."
                  className="button"
                  disabled={busy || blocked}
                  onClick={() => void retryFix()}
                >
                  Retry
                </EffectAction>
              )}
              <EffectAction
                effect="Opens the saved draft so you can check and save the changes."
                className="button primary"
                disabled={busy}
                onClick={() => setHand(true)}
              >
                Continue editing
              </EffectAction>
            </span>
          </div>
          {error && <p role="alert">{error}</p>}
          {retryPrepared && (
            <Dialog
              title="Replace your edits with a new proposal?"
              labelId="retry-fix-title"
              role="alertdialog"
              initialFocus=".keep-fix-changes"
              onClose={() => {
                if (!busy) setRetryPrepared(null);
              }}
            >
              <div className="alert-body">
                <p>The agent’s new proposal will replace your changes.</p>
              </div>
              <div className="alert-actions hand-cancel-actions">
                <EffectAction
                  effect="Closes this message and keeps your edits."
                  className="button keep-fix-changes"
                  disabled={busy}
                  onClick={() => setRetryPrepared(null)}
                >
                  Keep my changes
                </EffectAction>
                <EffectAction
                  effect="Replaces your edits with a new proposal."
                  className="button primary"
                  disabled={busy}
                  onClick={() =>
                    void act(async () => {
                      try {
                        await runFixRetry(d, retryPrepared);
                      } finally {
                        setRetryPrepared(null);
                      }
                    }, "Item queued again.")
                  }
                >
                  Ask the agent again
                </EffectAction>
              </div>
            </Dialog>
          )}
        </div>
      </article>
    );
  if (hand)
    return (
      <HandFinish
        draft={d}
        onDone={async () => {
          setHand(false);
          await onAction();
        }}
      />
    );
  return (
    <article className="panel draft-detail" aria-label="Item details" data-draft-id={d.id}>
      <div className="panel-header">
        <div>
          <h2 tabIndex={-1}>{draftTitle(d)}</h2>
          <p>{formatTimestamp(d.client_time || d.saved_at || d.created_at)}</p>
        </div>
      </div>
      <div className="panel-body draft-detail-body">
        <section className="queue-next" aria-label="Next step">
          <p>
            {d.receipt_reading
              ? ["question", "failed"].includes(d.receipt_reading.state)
                ? "The payment is saved. Its receipt needs your decision."
                : "The payment is saved. The agent is reading its receipt."
              : d.statement_file && !d.handover_session
                ? "The agent found a statement. Open it to check its payments."
                : d.state === "editing"
                  ? "Your draft is saved in Queue. Send it when you’re ready."
                  : d.refusal
                    ? "The payment couldn’t be added. Check the account or date to continue."
                    : d.currency_request
                      ? "The agent needs the amount and currency before adding this entry."
                      : d.state === "question"
                        ? d.account_question
                          ? "The entry is ready to add once you approve its new accounts."
                          : d.rule_question?.index === d.questions.length - 1
                            ? "The payment differs from your usual rule. Choose how to record it."
                            : d.file_warning?.index === d.questions.length - 1
                              ? "The agent hasn’t read this item. Check the file first."
                              : "The agent needs your answer before it can add this entry."
                        : d.state === "failed"
                          ? d.stopped
                            ? "You stopped the agent. Retry or finish it yourself."
                            : "The agent couldn’t finish this item. Retry or finish it yourself."
                          : d.state === "working"
                            ? "The agent is reading this item. It will ask if it needs help."
                            : d.state === "added"
                              ? "This item is finished. There is nothing left to do."
                              : "This item is waiting for the agent to start."}
          </p>
          {!d.receipt_reading && d.state !== "added" && (
            <p className="live-hint">Nothing is recorded until the entry is added.</p>
          )}
          {saveNotice}
          {["question", "failed"].includes(d.receipt_reading?.state || "") ? (
            <ReceiptReading draft={d} onAction={onAction} />
          ) : d.statement_file && !d.handover_session ? (
            <>
              <p>{d.result?.explanation || "This file is a statement."}</p>
              <StatementHandover draftId={d.id} />
              {discard}
            </>
          ) : d.state === "editing" ? (
            <>
              <div className="detail-footer">
                {discard}
                <EffectAction
                  effect="Puts this draft in line for the agent to read."
                  className="button primary"
                  disabled={busy || blocked || (!text.trim() && !d.files.length)}
                  onClick={() =>
                    void act(async (latest) => {
                      if (latest?.failure) {
                        queueWordsEdit(d.id, latest.edit.text, latest.edit.write);
                        const retry = await lastWordsEdit(d.id);
                        if (retry?.failure) throw retry.failure;
                        setError("");
                      }
                      await api.save(d.id);
                      wordsEdits.delete(d.id);
                    }, "Sent to the agent.")
                  }
                >
                  Send to the agent
                </EffectAction>
              </div>
            </>
          ) : d.refusal ? (
            <BalanceNotice refusal={d.refusal}>
              <EffectAction
                effect={finishEffect}
                className="button"
                disabled={busy}
                onClick={() => setHand(true)}
              >
                Finish it yourself
              </EffectAction>
              <EffectAction
                effect="Opens a reply where you can give a different account or date."
                className="button"
                disabled={busy}
                onClick={() =>
                  void act(
                    () => api.resolveRefusal(d.id, "answer"),
                    "Answer the agent with a changed account or date.",
                  )
                }
              >
                Answer the agent
              </EffectAction>
              {discard}
            </BalanceNotice>
          ) : d.currency_request ? (
            <CurrencyForm draft={d} onSaved={onAction} blocked={blocked} discard={discard} />
          ) : d.state === "question" && d.account_question ? (
            <div className="account-question">
              <h3>Create these accounts?</h3>
              <ul className="account-question-list">
                {d.account_question.accounts.map((a) => (
                  <li key={a}>{a}</li>
                ))}
              </ul>
              <h3>Entry</h3>
              <ul className="account-question-list">
                {d.account_question.postings.map((p, i) => (
                  <li key={i}>
                    <span title={p.account}>
                      {d.account_question!.accounts.includes(p.account)
                        ? p.account
                        : accountFieldLabel(p.account)}
                    </span>
                    <span className="money">
                      {money(Number(p.amount), p.commodity)}
                      {p.cost
                        ? ` · total cost ${money(Number(p.cost.amount), p.cost.commodity)}`
                        : ""}
                    </span>
                  </li>
                ))}
              </ul>
              <div className="detail-footer">
                {discard}
                <EffectAction
                  effect={finishEffect}
                  className="button"
                  type="button"
                  disabled={busy}
                  onClick={() => setHand(true)}
                >
                  Finish it yourself
                </EffectAction>
                <EffectAction
                  effect="Creates the listed accounts and adds this entry."
                  className="button primary"
                  disabled={busy}
                  onClick={() =>
                    void act(
                      () => api.approveAccounts(d.id, d.account_question!.proposal_hash),
                      "Entry approved.",
                    )
                  }
                >
                  Create and add
                </EffectAction>
              </div>
              <details className="answer-differently">
                <summary>Answer the agent instead</summary>
                <form className="draft-question" onSubmit={sendAnswer}>
                  <label>
                    <span className="field-label">Your answer</span>
                    <textarea rows={3} {...answerField} />
                  </label>
                  {answerNote}
                  <div className="detail-footer">
                    <span />
                    <EffectAction
                      type="submit"
                      effect={answerEffect}
                      className="button"
                      disabled={busy || blocked}
                    >
                      Send answer
                    </EffectAction>
                  </div>
                </form>
              </details>
            </div>
          ) : d.state === "question" && d.rule_question?.index === d.questions.length - 1 ? (
            <div className="draft-question">
              <p>
                <strong>{ruleQuestionText(question?.question || "")}</strong>
              </p>
              <div className="detail-footer">
                {discard}
                <span className="footer-actions">
                  {["This payment only", "Update the rule too"].map((choice) => (
                    <EffectAction
                      effect={
                        choice === "This payment only"
                          ? "Adds the payment and keeps the rule’s usual amount and date."
                          : "Adds the payment and uses its changes for future payments."
                      }
                      key={choice}
                      className="button"
                      disabled={busy || blocked}
                      onClick={() =>
                        void act(
                          () => api.answer(d.id, choice, d.rule_question!.id),
                          "Answer sent.",
                        )
                      }
                    >
                      {choice}
                    </EffectAction>
                  ))}
                </span>
              </div>
            </div>
          ) : d.state === "question" && d.file_warning?.index === d.questions.length - 1 ? (
            <div className="draft-question">
              <h3>This file has text written to an AI agent</h3>
              <p>
                Receipts don’t normally have this. Someone may be trying to change what gets
                recorded. If you don’t recognise the file, discard the item.
              </p>
              {d.file_warning.files.map((file) => (
                <div className="inset" key={file.name + file.quote}>
                  <strong>{file.name}</strong>
                  <p>“{file.quote}”</p>
                </div>
              ))}
              <div className="detail-footer">
                {discard}
                <EffectAction
                  effect="Lets the agent read the file. It is told not to follow this text."
                  className="button"
                  disabled={busy || blocked}
                  onClick={() =>
                    void act(() => api.allowFile(d.id, d.file_warning!.id), "Sent to the agent.")
                  }
                >
                  Read it anyway
                </EffectAction>
                <EffectAction
                  effect={finishEffect}
                  className="button primary"
                  disabled={busy}
                  onClick={() => setHand(true)}
                >
                  Finish it yourself
                </EffectAction>
              </div>
            </div>
          ) : d.state === "question" ? (
            <form className="draft-question" onSubmit={sendAnswer}>
              {d.prepared_choices?.length && !d.hand_form ? (
                <section aria-label="Prepared entries">
                  <strong>{question?.question}</strong>
                  <p>
                    Choose one entry to save without another agent reply. If neither fits, send an
                    answer below.
                  </p>
                  {d.prepared_choices.map(({ key, proposal }, index, choices) => {
                    const entry = proposal.entry;
                    const [expense, payer] = entry.postings;
                    const other = choices[1 - index].proposal.entry;
                    const different = entry.postings.findIndex(
                      (line, i) => line.account !== other.postings[i].account,
                    );
                    const action =
                      different < 0
                        ? entry.date !== other.date
                          ? "Save for " + dayLabel(entry.date)
                          : "Save " + commodityAmount(Number(expense.amount), expense.commodity)
                        : (different === 0 ? "Save under " : "Record payment from ") +
                          accountFieldLabel(
                            entry.postings[different].account,
                            dashboard.meta.accounts,
                          );
                    return (
                      <div className="inset" key={key}>
                        <strong>
                          {entry.description} · {dayLabel(entry.date)}
                        </strong>
                        <p>
                          {commodityAmount(Number(expense.amount), expense.commodity)} ·{" "}
                          {accountFieldLabel(expense.account, dashboard.meta.accounts)} ·{" "}
                          {accountFieldLabel(payer.account, dashboard.meta.accounts)}
                        </p>
                        {entry.references?.reference && (
                          <p>Payment reference · {entry.references.reference}</p>
                        )}
                        {entry.references?.["order-id"]?.length ? (
                          <p>Order numbers · {entry.references["order-id"].join(", ")}</p>
                        ) : null}
                        {!!entry.notes.length && <p>{entry.notes.join(" · ")}</p>}
                        {!!proposal.doubts.length && <p>Check · {proposal.doubts.join(" · ")}</p>}
                        <EffectAction
                          effect="Saves this entry without another agent reply."
                          className="button primary"
                          type="button"
                          disabled={busy || !!answer.text.trim()}
                          onClick={() =>
                            void act(async () => {
                              await api.chooseAdd(d.id, key);
                              answer.clear();
                            }, "Entry queued for saving.")
                          }
                        >
                          {action}
                        </EffectAction>
                      </div>
                    );
                  })}
                </section>
              ) : null}
              <label>
                <strong>
                  {d.prepared_choices?.length && !d.hand_form
                    ? "Send a different answer to the agent"
                    : question?.question || "The agent needs more information."}
                </strong>
                {paymentQuestion ? (
                  <select {...answerField}>
                    <option value="">Choose an account</option>
                    {payerOptions.map(([a, m]) => (
                      <option key={a} value={a}>
                        {accountFieldLabel(a, dashboard.meta.accounts)} ({m.currency})
                      </option>
                    ))}
                  </select>
                ) : (
                  <textarea rows={3} {...answerField} />
                )}
              </label>
              {answerNote}
              <div className="detail-footer">
                {discard}
                <EffectAction
                  effect={finishEffect}
                  className="button"
                  type="button"
                  disabled={busy}
                  onClick={() => setHand(true)}
                >
                  Finish it yourself
                </EffectAction>
                <EffectAction
                  type="submit"
                  effect={answerEffect}
                  className="button primary"
                  disabled={busy || blocked}
                >
                  Send answer
                </EffectAction>
              </div>
            </form>
          ) : d.state === "failed" ? (
            <>
              <p>Your words and files are kept.</p>
              {failureText(d.error) && <p>{failureText(d.error)}</p>}
              {lockedReceipts.map((file) => (
                <label key={file.id}>
                  <span className="field-label">Password for {file.original_name}</span>
                  <input
                    type="password"
                    className="field"
                    autoComplete="off"
                    value={passwords[file.id] || ""}
                    onChange={(event) => {
                      const value = event.target.value;
                      setPasswords((current) => ({ ...current, [file.id]: value }));
                    }}
                  />
                </label>
              ))}
              <div className="detail-footer">
                {discard}
                <span className="footer-actions">
                  <EffectAction
                    effect={finishEffect}
                    className="button"
                    onClick={() => setHand(true)}
                  >
                    Finish it yourself
                  </EffectAction>
                  <EffectAction
                    effect={retryEffect}
                    className="button primary"
                    disabled={busy || blocked || lockedReceipts.some((file) => !passwords[file.id])}
                    onClick={() =>
                      void act(async () => {
                        const supplied = Object.fromEntries(
                          lockedReceipts.map((file) => [file.id, passwords[file.id]]),
                        );
                        try {
                          await api.retry(
                            d.id,
                            undefined,
                            lockedReceipts.length ? supplied : undefined,
                          );
                          setPasswords({});
                          setRetryPasswordsNeeded(undefined);
                        } catch (e) {
                          if (e instanceof ApiError && e.receiptPasswordsNeeded)
                            setRetryPasswordsNeeded(e.receiptPasswordsNeeded);
                          throw e;
                        }
                      }, "Item queued again.")
                    }
                  >
                    Retry
                  </EffectAction>
                </span>
              </div>
            </>
          ) : (
            <>
              <p role="status">
                {d.waiting || "You can leave this page. Work continues on the server."}
              </p>
              {d.state === "working" && <div className="detail-footer">{stop}</div>}
              {d.state === "queued" && (
                <div className="detail-footer">
                  {discard}
                  <span className="footer-actions">
                    <EffectAction
                      effect={finishEffect}
                      className="button"
                      onClick={() => setHand(true)}
                    >
                      Finish it yourself
                    </EffectAction>
                  </span>
                </div>
              )}
            </>
          )}

          {d.state === "working" && progressPoll && (
            <AgentProgress path={`drafts/${d.id}`} poll={progressPoll} />
          )}
          {feedback}
        </section>
        <section className="draft-words">
          <h3>Your words</h3>
          {d.state === "editing" ? (
            <label>
              <span className="sr-only">Your words</span>
              <textarea
                className="field"
                value={text}
                rows={4}
                disabled={busy}
                onChange={(e) => {
                  const value = e.target.value;
                  setText(value);
                  const draftPieces = pieces(value);
                  queueWordsEdit(d.id, value, () => api.edit(d.id, value, draftPieces));
                }}
                onBlur={() =>
                  void lastWordsEdit(d.id)
                    .then((latest) => {
                      if (latest?.failure) throw latest.failure;
                      return onAction();
                    })
                    .catch((e) => setError((e as Error).message))
                }
              />
            </label>
          ) : (
            <p>{d.text || "Files only — no typed words."}</p>
          )}
        </section>
        {(shownPieces.length > 0 || d.state !== "question") && (
          <section>
            <h3>Understood as</h3>
            <div className="queue-pieces">
              {shownPieces.map(([key, piece]) => (
                <span
                  key={key}
                  className={`sentence-piece source-${piece.value || piece.source === "agent" ? piece.source : "missing"}${d.refusal && key === "date" ? " piece-conflict" : ""}`}
                >
                  <small>
                    {PIECE_LABELS[key] || key}
                    {piece.value
                      ? ` · ${piece.note || SOURCES[piece.source as keyof typeof SOURCES] || piece.source}`
                      : ""}
                  </small>
                  {pieceText(key, piece.value, fields) ||
                    (piece.source === "agent" ? SOURCES.agent : "Missing")}
                </span>
              ))}
              {question && d.state !== "question" && (
                <span className="sentence-piece source-missing">
                  <small>Question</small>
                  {question.question}
                </span>
              )}
              {!shownPieces.length && !(question && d.state !== "question") && (
                <p className="live-hint">The agent will check the details when sent.</p>
              )}
            </div>
            {d.questions
              .filter((q) => q.answer !== null)
              .map((q, i) => (
                <div className="earlier-answer" key={i}>
                  <p>{ruleQuestionText(q.question)}</p>
                  <p>
                    <strong>You:</strong> {q.answer}
                  </p>
                </div>
              ))}
          </section>
        )}
        <section>
          <h3>Files</h3>
          {d.files.length ? (
            <ul className="attachments">
              {d.files.map((f, i) => (
                <li key={f.id}>
                  <FilePreview
                    id={d.id}
                    file={f}
                    completed={!!d.receipt_reading}
                    completedUrl={
                      d.receipt_reading && d.result?.sources?.[i]
                        ? evidenceHref(d.result.sources[i])
                        : undefined
                    }
                    note={
                      d.receipt_reading
                        ? "Filed with the saved payment"
                        : `Filed under Bills/${fields.date?.value || "the entry date"} when added`
                    }
                  />
                </li>
              ))}
            </ul>
          ) : (
            <p className="live-hint">No files attached.</p>
          )}
        </section>
      </div>
    </article>
  );
}
export const isCorrectionId = (id: string) => /^[a-f0-9]{16}$/.test(id);
export default function Drafts({ live }: { live: LiveDrafts }) {
  useEffect(() => {
    for (const draft of live.drafts) if (draft.state !== "editing") wordsEdits.delete(draft.id);
  }, [live.drafts]);

  const [reviewId, setReviewId] = useQueryState("review_issue_id", ""),
    [suggestionId] = useQueryState("review_suggestion_id", "");
  const [reviewSaved] = useQueryState("review_saved", ""),
    [nextReview] = useQueryState("next_review_issue", "");
  const reviewLink: ReviewLink | undefined =
    reviewId && suggestionId
      ? { review_issue_id: reviewId, review_suggestion_id: suggestionId }
      : undefined;
  const [item, setItem] = useQueryState("item", ""),
    [draftId, setId] = useQueryState("draft", ""),
    id = draftId || item,
    [correct] = useQueryState("correct", ""),
    [edit] = useQueryState("edit", ""),
    [back] = useQueryState("back", ""),
    [finishReview] = useQueryState("finish_review", ""),
    [session] = useQueryState("session", ""),
    [filed] = useQueryState("filed", ""),
    [check] = useQueryState("check", "");
  // Finished statements leave Queue even while the surrounding snapshot is held.
  const [finishedStatements, setFinishedStatements] = useState<Set<string>>(() => new Set());
  const [savedChanges, setSavedChanges] = useState(0);
  const [closedFindings, setClosedFindings] = useState(() => new Set<string>());
  const settleFindings = useCallback(
    (keys: string[]) => setClosedFindings((current) => new Set([...current, ...keys])),
    [],
  );
  const [snapshot, interaction, release] = useInteractionSnapshot(
    {
      drafts: live.drafts,
      statements: live.statements,
      ledgerCheck: live.ledgerCheck,
      review: live.review,
    },
    live.online === true,
  );
  // Returning from Trash can leave focus on the discard notice. Release
  // that held list on Restore, without moving controls in another open item.
  useEffect(() => {
    if (id || session || filed || reviewId || check) return;
    window.addEventListener("item-restored", release);
    return () => window.removeEventListener("item-restored", release);
  }, [id, session, filed, reviewId, check, release]);
  // The second ledger check's open problem is the first item in Needs you; once a check passes it leaves the list.
  // Hold row insertion while the person interacts. An already-open check detail
  // still follows live progress, so a held pointer cannot hide the agent's answer.
  const ledgerItem = snapshot.ledgerCheck?.item || null,
    showCheck = check === "ledger" && !!snapshot.ledgerCheck;
  const pause = live.agent.reviewer?.agent_pause;
  const waitingCount =
    live.review?.items.filter((finding) => finding.followup === "waiting").length ?? 0;
  const reviewGroups = new Map<string, ReviewItem[]>();
  // Hold the row order during interaction, but keep reply status in sync with the detail.
  const liveFindings = new Map(live.review?.items.map((finding) => [finding.id, finding]));
  for (const finding of snapshot.review?.items || []) {
    if (closedFindings.has(finding.id)) continue;
    const key = reviewItemKey(finding),
      group = reviewGroups.get(key);
    if (group) group.push(finding);
    else reviewGroups.set(key, [finding]);
  }
  const selectedReview = useRef({ id: "", key: "" });
  const requestedReview = live.review?.items.find((item) => item.id === reviewId);
  if (requestedReview || selectedReview.current.id !== reviewId) {
    selectedReview.current = {
      id: reviewId,
      key: requestedReview ? reviewItemKey(requestedReview) : reviewId,
    };
  }
  const reviewItemsForDetail =
    live.review?.items.filter((item) => reviewItemKey(item) === selectedReview.current.key) || [];
  const groups = queueGroups(snapshot.drafts.filter((d) => !isRemoved(d.id))),
    findingCount = [...reviewGroups.values()].reduce((sum, items) => sum + items.length, 0),
    reviewGroup = (findings: ReviewItem[]) =>
      findings.every((f) => f.waiting_evidence)
        ? "Waiting for evidence"
        : findings.every((f) => f.waiting_evidence || f.followup === "waiting")
          ? "In progress"
          : findings.every(
                (f) => f.waiting_evidence || f.followup === "waiting" || f.followup === "failed",
              )
            ? "Couldn’t finish"
            : "Needs you",
    drafts = groups.flatMap((g) => g.items),
    statements = snapshot.statements
      .filter((s) => !isRemoved(s.id) && !finishedStatements.has(s.id))
      .filter((s) => !s.duplicate_of),
    count = drafts.length + statements.length + (ledgerItem ? 1 : 0) + reviewGroups.size;
  if ([...reviewGroups.values()].some((items) => reviewGroup(items) === "Waiting for evidence"))
    groups.splice(2, 0, { name: "Waiting for evidence", items: [] });
  if ([...reviewGroups.values()].some((items) => reviewGroup(items) === "Couldn’t finish"))
    groups.push({ name: "Couldn’t finish", items: [] });
  function statementChanged(statement?: StatementSession) {
    if (statement?.state === "applied" || statement?.state === "already_filed") {
      setFinishedStatements((ids) =>
        ids.has(statement.id) ? ids : new Set([...ids, statement.id]),
      );
    }
    // An already-filed result can arrive from a poll while the owner is still using the detail.
    if (statement?.state !== "already_filed") release();
    void live.refresh();
  }
  // ?check=ledger selects nothing else while the check's status loads, so the detail never jumps.
  // The open detail follows live progress even while the Queue list holds its order.
  // A completed correction stays open for "Correction saved" after leaving the list.
  const selected =
      id && !isRemoved(id)
        ? live.drafts.find(
            (d) =>
              d.id === id &&
              (isQueueDraft(d) || d.ledger_fix || (d.state === "added" && d.correction)),
          )
        : undefined,
    details = useRef<HTMLDivElement>(null),
    typeAhead = useRef({ text: "", at: 0 });
  const missing = !!id && !selected;
  const draftOpen = !!id && !reviewId && !check && !session && !filed;
  useEffect(() => {
    if (missing && live.online === true) {
      setId("", "replace");
      setItem("", "replace");
    }
  }, [missing, live.online, setId, setItem]);
  useEffect(() => {
    if (id || check || reviewId)
      details.current?.querySelector<HTMLElement>("h2")?.focus({ preventScroll: true });
  }, [id, check, reviewId]);
  function keys(event: KeyboardEvent<HTMLElement>) {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    const links = [...event.currentTarget.querySelectorAll<HTMLAnchorElement>("a.draft-row")],
      at = links.indexOf(document.activeElement as HTMLAnchorElement);
    let next = -1;
    if (event.key === "ArrowDown") next = Math.min(links.length - 1, at + 1);
    else if (event.key === "ArrowUp") next = Math.max(0, at - 1);
    else if (event.key === "Home") next = 0;
    else if (event.key === "End") next = links.length - 1;
    else if (event.key.length === 1) {
      const now = Date.now();
      typeAhead.current = {
        text:
          (now - typeAhead.current.at < 700 ? typeAhead.current.text : "") +
          event.key.toLowerCase(),
        at: now,
      };
      next =
        Array.from({ length: links.length }, (_, i) => (at + 1 + i) % links.length).find((i) =>
          links[i].textContent?.trim().toLowerCase().startsWith(typeAhead.current.text),
        ) ?? -1;
    }
    if (next >= 0) {
      event.preventDefault();
      links[next]?.focus();
    }
  }
  if (isCorrectionId(correct)) {
    const fallback = `${import.meta.env.BASE_URL}queue/`,
      target = new URL(back || fallback, location.origin);
    const fromReview = target.searchParams.get("review_issue_id");
    const context = live.review?.items.find(
      (finding) => finding.id === fromReview && finding.heading?.id === correct,
    );
    const doubtVersion = /^[a-f0-9]{64}$/.test(finishReview) ? finishReview : undefined;
    function returnToQueue(saved?: boolean, finishedDoubt?: boolean) {
      if (
        target.origin !== location.origin ||
        !target.pathname.startsWith(import.meta.env.BASE_URL)
      ) {
        window.location.assign(fallback);
        return;
      }
      if (saved && reviewLink) {
        target.searchParams.set("review_saved", "1");
        if (nextReview) target.searchParams.set("review_issue_id", nextReview);
      }
      const keepSearch =
        target.pathname !== fallback ||
        target.searchParams.has("check") ||
        target.searchParams.has("review_issue_id");
      window.location.assign(
        target.pathname +
          (keepSearch && !target.searchParams.has("correct") ? target.search : "") +
          (finishedDoubt ? target.hash : ""),
      );
    }
    return (
      <section className="page live-page drafts-page">
        <PageHeader title="Edit entry" />
        {context && !reviewLink && (
          <aside className="panel panel-body weekly-next" aria-label="Review context">
            <h3>{readableDates(context.finding_title || reviewItemTitle(context))}</h3>
            <p>
              <FindingText item={context} text={context.note} />
            </p>
            {context.owner_answer && (
              <p>
                <strong>Your answer</strong> · {context.owner_answer}
              </p>
            )}
            {!context.manual_edit_only &&
              context.suggestion?.kind === "question-only" &&
              context.suggestion.reason && <p>{context.suggestion.reason}</p>}
            <ReviewEvidence files={context.evidence} descriptive />
            <p>After saving you can close the findings this change resolves.</p>
          </aside>
        )}
        <Correction
          key={correct + suggestionId}
          entryId={correct}
          findings={
            context && !reviewLink
              ? live.review?.items.filter(
                  (f) =>
                    f.kind === "review-issue" &&
                    f.heading?.kind === "entry" &&
                    f.heading.id === correct &&
                    !f.waiting_evidence &&
                    f.followup !== "waiting" &&
                    !f.evidence_changed,
                )
              : undefined
          }
          review={reviewLink}
          finishReview={doubtVersion}
          backLabel={
            reviewLink || context ? "Back to review item" : back ? "Back" : "Back to Queue"
          }
          onBack={returnToQueue}
        />
      </section>
    );
  }
  const statementTag = (s: StatementQueueItem): [string, string] =>
    s.state === "saved"
      ? ["Saved", "editing"]
      : s.state === "reading"
        ? ["Reading", "working"]
        : s.state === "applying"
          ? ["Applying", "working"]
          : s.state === "agent_waiting"
            ? ["Waiting", "queued"]
            : isStoppedReading(s)
              ? ["Stopped", "stopped"]
              : ["found", "review"].includes(s.state)
                ? ["Decisions", "question"]
                : ["wrong_file", "couldnt_read", "failed"].includes(s.state)
                  ? ["Failed", "failed"]
                  : ["Question", "question"];
  const statementGroup = (s: StatementQueueItem) =>
    s.state === "saved"
      ? "Saved for later"
      : ["reading", "applying", "agent_waiting"].includes(s.state)
        ? "In progress"
        : "Needs you";
  return (
    <section className="page live-page drafts-page">
      <PageHeader
        title="Queue"
        subtitle={
          reviewGroups.size
            ? `${plural(reviewGroups.size, "review card")} · ${plural(findingCount, "finding")} · ${live.attention} need${live.attention === 1 ? "s" : ""} your attention`
            : live.attention
              ? `${live.attention} ${live.attention === 1 ? "needs" : "need"} your attention`
              : "Expenses and statements the agent is helping with."
        }
      >
        <div className="draft-toolbar">
          {(id || session || filed || reviewId) && (
            <a className="button phone-draft-back" href={`${import.meta.env.BASE_URL}queue/`}>
              <Icon name="chevron-left" />
              All items
            </a>
          )}
          {/* An empty Queue offers Add an expense in its panel instead. */}
          {!(live.online === true && !count && !filed && !session) && (
            <a className="button" href={`${import.meta.env.BASE_URL}add/`}>
              Add
            </a>
          )}
          {live.online === true && <FixInWordsButton records={NO_RECORDS} />}
          <button
            className="button"
            onClick={() => {
              release();
              void live.refresh();
            }}
          >
            Refresh
          </button>
        </div>
      </PageHeader>
      {live.online !== false && <AgentNotice status={live.agent} />}
      {live.online && (
        <>
          <FallbackNotice status={live.agent} />
          <FallbackNotice status={live.agent.reviewer} review />
        </>
      )}
      {live.online && pause && waitingCount > 0 && (
        <aside className="live-notice" role="status">
          <div>
            <strong>
              Reviewer paused ·{" "}
              {pause.kind === "usage_limit"
                ? "usage limit reached"
                : pause.kind === "auth"
                  ? "sign-in required"
                  : "service temporarily unavailable"}
            </strong>
            <p>
              {waitingCount === 1
                ? "Your answer is saved. One answer is waiting."
                : `Your answers are saved. ${waitingCount} answers are waiting.`}{" "}
              You don’t need to send anything again.
            </p>
            <ReviewerRetry pause={pause} />
          </div>
        </aside>
      )}
      {live.error && (
        <div className="live-notice" role="status">
          {live.online === false && <strong>Queue needs the live server</strong>}
          <p>{live.error}</p>
        </div>
      )}
      {live.online === null && !live.error && <p role="status">Loading Queue…</p>}
      {savedChanges > 0 && !id && (
        <p className="live-notice" role="status">
          Saved {plural(savedChanges, "change")}.
        </p>
      )}
      {live.discarded && (
        <p className="live-notice" role="status">
          Item moved to Trash.{" "}
          <a href={`${import.meta.env.BASE_URL}trash/?item=${live.discarded}`}>Open Trash</a>
        </p>
      )}
      {live.online === true &&
        !count &&
        !filed &&
        !session &&
        !showCheck &&
        !selected &&
        !reviewId && (
          <div className="panel empty viewing-empty">
            <Icon name="stack" />
            <strong>No items waiting.</strong>
            <p>New expenses, questions and statements appear here while the agent works on them.</p>
            <a className="button primary" href={`${import.meta.env.BASE_URL}add/`}>
              Add an expense
            </a>
          </div>
        )}
      {!!(count || session || filed || showCheck || selected || reviewId) && (
        <div
          className="draft-workspace"
          data-open={!!(id || session || filed || check || reviewId)}
          onFocusCapture={(event) => {
            // Opening a detail, or stopping its agent, focuses its heading: no control is in use.
            if (!(draftOpen || session) || event.target.tagName !== "H2")
              interaction.onFocusCapture();
          }}
          onBlurCapture={interaction.onBlurCapture}
          onPointerEnter={draftOpen ? undefined : interaction.onPointerEnter}
          onPointerLeave={draftOpen ? undefined : interaction.onPointerLeave}
        >
          <section
            className="panel draft-queue queue-table"
            aria-label="Queue items"
            onKeyDown={keys}
            onPointerEnter={draftOpen ? interaction.onPointerEnter : undefined}
            onPointerLeave={draftOpen ? interaction.onPointerLeave : undefined}
          >
            {groups.map((group) => {
              const sessions = statements.filter((s) => statementGroup(s) === group.name),
                totals: Record<string, number> = {};
              for (const d of group.items) {
                if (d.state === "added" && d.receipt_reading) continue;
                const a = typedAmount(d);
                if (a) totals[a.currency] = (totals[a.currency] || 0) + a.amount;
              }
              const reviewItems = [...reviewGroups].filter(
                ([, findings]) => group.name === reviewGroup(findings),
              );
              const checkRow = group.name === "Needs you" && ledgerItem,
                n = group.items.length + sessions.length + reviewItems.length + (checkRow ? 1 : 0);
              return (
                <section key={group.name} aria-label={group.name}>
                  <h2 className="queue-heading">
                    <strong>{group.name}</strong>
                    <span>
                      {n} {n === 1 ? "item" : "items"}
                      {Object.entries(totals).map(([code, total]) => ` · ${money(total, code)}`)}
                    </span>
                  </h2>
                  <ul>
                    {reviewItems.map(([key, findings]) => {
                      const item = findings[0],
                        current = findings.map(
                          (finding) => liveFindings.get(finding.id) ?? finding,
                        ),
                        entry = reviewEntryDetails(item);
                      return (
                        <li key={key}>
                          <a
                            className="draft-row"
                            href={issueHref(item.id)}
                            aria-current={
                              reviewId && selectedReview.current.key === key ? "true" : undefined
                            }
                          >
                            <span className="queue-row-copy">
                              <strong>{reviewItemTitle(item)}</strong>
                              {entry && <span className="live-hint">{entry}</span>}
                              <span className="live-hint">
                                {current.some((finding) => finding.followup === "failed")
                                  ? REVIEW_REPLY_FAILED
                                  : findings.length > 1
                                    ? plural(findings.length, "finding")
                                    : item.kind === "review-issue"
                                      ? [
                                          readableDates(item.finding_title || ""),
                                          reviewStep(current[0]),
                                        ]
                                          .filter(Boolean)
                                          .join(" · ")
                                      : item.title
                                        ? null
                                        : item.note}
                              </span>
                            </span>
                          </a>
                        </li>
                      );
                    })}
                    {checkRow && (
                      <li key="ledger-check">
                        <a
                          className="draft-row"
                          aria-current={showCheck ? "true" : undefined}
                          href={LEDGER_CHECK_HREF}
                        >
                          <span className="queue-row-copy">
                            <strong>Ledger check</strong>
                            <span className="live-hint">
                              <span className="draft-status state-failed">Problem</span> ·{" "}
                              {ledgerItem.title}
                            </span>
                          </span>
                          <span className="queue-amount">—</span>
                        </a>
                      </li>
                    )}
                    {group.items.map((d, i) => {
                      const a = typedAmount(d),
                        rank = group.items
                          .slice(0, i)
                          .filter((item) => item.state === "queued").length,
                        ordinal = ["Next", "2nd", "3rd"][rank] ?? `${rank + 1}th`,
                        tag =
                          d.ledger_fix?.state === "resolved"
                            ? "Resolved"
                            : isStopped(d)
                              ? "Stopped"
                              : d.receipt_reading?.state === "failed"
                                ? "Failed"
                                : d.state === "queued"
                                  ? ordinal
                                  : draftStatus(d);
                      return (
                        <li key={d.id}>
                          <a
                            className="draft-row"
                            aria-current={selected?.id === d.id ? "true" : undefined}
                            href={`${import.meta.env.BASE_URL}queue/?draft=${d.id}`}
                          >
                            <span className="queue-row-copy">
                              <strong>{draftTitle(d)}</strong>
                              <span className="live-hint">
                                <span
                                  className={`draft-status state-${d.ledger_fix?.state === "resolved" ? "added" : isStopped(d) ? "stopped" : d.receipt_reading?.state === "failed" ? "failed" : d.receipt_reading?.state === "question" ? "question" : d.state}`}
                                >
                                  {tag}
                                </span>{" "}
                                · {formatTimestamp(d.client_time || d.saved_at || d.created_at)}
                                {d.files.length ? ` · ${plural(d.files.length, "file")}` : ""}
                              </span>
                            </span>
                            <span className="queue-amount">
                              {a ? money(a.amount, a.currency) : "—"}
                            </span>
                          </a>
                        </li>
                      );
                    })}
                    {sessions.map((s) => (
                      <li key={s.id}>
                        <a className="draft-row" href={statementHref(s.id)}>
                          <span className="queue-row-copy">
                            <strong>{s.original_name}</strong>
                            <span className="live-hint">
                              <span className={`draft-status state-${statementTag(s)[1]}`}>
                                {statementTag(s)[0]}
                              </span>{" "}
                              · Statement · {formatTimestamp(s.created_at)}
                            </span>
                          </span>
                          <span className="queue-amount">—</span>
                        </a>
                      </li>
                    ))}
                  </ul>
                </section>
              );
            })}
          </section>
          <div className="draft-detail-wrap" ref={details}>
            {reviewId ? (
              <ReviewIssue
                key={reviewId}
                id={reviewId}
                items={reviewItemsForDetail}
                held={reviewGroups.get(selectedReview.current.key) || []}
                revision={live.review?.revision}
                onChange={async () => {
                  release();
                  await live.refresh();
                }}
                onClose={() => setReviewId("")}
                onSettled={settleFindings}
                returned={reviewSaved === "1"}
              />
            ) : showCheck && live.ledgerCheck ? (
              <LedgerCheckDetail
                status={live.ledgerCheck}
                onChange={async () => {
                  release();
                  await live.refresh();
                }}
              />
            ) : session || filed ? (
              <StatementDetail initialId={session} onChange={statementChanged} />
            ) : selected?.words ? (
              <WordsDetail
                key={selected.id}
                draft={selected}
                progressPoll={live.drafts}
                blocked={agentBlocked(live.agent)}
                onAction={async () => {
                  release();
                  await live.refresh();
                }}
                onSaved={(changed) => {
                  setSavedChanges(changed);
                  setId("");
                  release();
                }}
                onDiscard={async (draft, token) => {
                  const result = await live.discard(draft, token);
                  if (result?.trashed !== false) release();
                  return result;
                }}
              />
            ) : selected ? (
              <DraftDetail
                key={selected.id}
                draft={selected}
                progressPoll={live.drafts}
                initialEditing={edit === "1" && !!selected.ledger_fix}
                onAction={async () => {
                  release();
                  await live.refresh();
                }}
                onClose={async () => {
                  if (back === `${import.meta.env.BASE_URL}queue/?check=ledger`) {
                    window.location.assign(back);
                    return;
                  }
                  setId("");
                  if (item) {
                    const url = new URL(location.href);
                    url.searchParams.delete("item");
                    history.replaceState({}, "", url);
                    window.dispatchEvent(new Event("ledger-navigate"));
                  }
                  release();
                  await live.refresh();
                }}
                onDiscard={async (id, token) => {
                  const result = await live.discard(id, token);
                  if (result?.trashed !== false) release();
                  return result;
                }}
                blocked={agentBlocked(live.agent)}
              />
            ) : (
              <article className="panel draft-detail queue-choose">
                <div className="panel-body">
                  <h2>Choose an item</h2>
                  <p>Select an item in Queue to see its details.</p>
                </div>
              </article>
            )}
          </div>
        </div>
      )}
    </section>
  );
}
