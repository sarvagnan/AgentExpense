import "../styles/live.css";
import { useWriteCompletion, useCommittedError } from "./write-completion";
import { ActionFeedback, useWriteOwner } from "./pending-actions";
import { useState } from "react";
import { ErrorText, dayLabel, money } from "../ui";
import { dashboard } from "../data";
import { EffectAction } from "../review/effect-action";
import { StopAgent } from "./stop-agent";
import { BalanceNotice, type BalanceRefusal } from "./balance-refusal";
import { api, ApiError, type Draft } from "./api";
export default function ReceiptReading({
  draft,
  onAction,
  compact = false,
}: {
  draft: Draft;
  onAction: () => Promise<void>;
  compact?: boolean;
}) {
  const owner = useWriteOwner(`receipt:${draft.id}`);
  const [refusal, setRefusal] = useState<BalanceRefusal | undefined>(undefined);
  const [attemptedVersion, setAttemptedVersion] = useState<string>();
  const [error, setError] = useCommittedError(
      (write) => write.path === `drafts/${draft.id}/receipt-choice`,
    ),
    [busy, setBusy] = useState(false),
    [more, setMore] = useState(false),
    reading = draft.receipt_reading;
  useWriteCompletion<Draft>(
    (write) => write.path === `drafts/${draft.id}/receipt-choice`,
    (write) => {
      setError("");
      setRefusal(write.result.receipt_reading?.refusal);
      void onAction().catch((e) => setError((e as Error).message));
    },
  );
  if (!reading) return null;
  const answer = reading.answer;
  async function choose(choice: "use" | "keep") {
    setBusy(true);
    setError("");
    setRefusal(undefined);
    setAttemptedVersion(reading?.version);
    try {
      await api.receiptChoice(draft.id, choice, reading?.version, { writeOwner: owner });
    } catch (e) {
      if (e instanceof ApiError && e.refusal) setRefusal(e.refusal);
      else if (!(e instanceof ApiError) || e.retryable !== false) setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const totals = reading.entry_expense
    ? money(Number(reading.entry_expense.amount), reading.entry_expense.currency)
    : Object.entries(reading.entry_totals || {})
        .map(([code, value]) => money(Number(value), code))
        .join(" + ");
  const detail = answer ? (
    <p>
      The receipt says {answer.date ? dayLabel(answer.date) : "no date"},{" "}
      {answer.amount && answer.currency
        ? money(Number(answer.amount), answer.currency)
        : answer.amount
          ? "an amount without a currency"
          : "no amount"}
      {answer.paying_account
        ? `, paid with ${dashboard.meta.accounts[answer.paying_account]?.label || answer.paying_account}`
        : ""}
      ; the entry says {reading.entry ? dayLabel(reading.entry.date) : ""}, {totals}. Use the
      receipt’s details, or keep the entry?
    </p>
  ) : null;
  const act = (operation: () => Promise<unknown>) => {
    setBusy(true);
    setError("");
    void operation()
      .then(onAction)
      .catch((failure) => setError(failure.message))
      .finally(() => setBusy(false));
  };
  return (
    <section aria-label="Receipt reading" className={compact ? "receipt-inline" : "live-notice"}>
      <div>
        {!compact && <h3>Receipt reading</h3>}
        {reading.state === "question" && answer ? (
          <>
            {compact ? (
              <p>
                Receipt:{" "}
                {answer.amount && answer.currency
                  ? money(Number(answer.amount), answer.currency)
                  : "details differ"}{" "}
                · Entry: {totals}
              </p>
            ) : (
              detail
            )}
            <div className="detail-footer">
              <EffectAction
                effect={compact ? undefined : "Changes the entry to match the receipt."}
                className="button primary"
                disabled={busy}
                onClick={() => void choose("use")}
              >
                Use the receipt
              </EffectAction>
              <EffectAction
                effect={compact ? undefined : "Leaves the entry as it is and keeps the receipt."}
                className="button"
                disabled={busy}
                onClick={() => void choose("keep")}
              >
                Keep the entry
              </EffectAction>
            </div>
            {compact && (
              <>
                <button className="text-button" aria-expanded={more} onClick={() => setMore(!more)}>
                  {more ? "Less" : "More"}
                </button>
                {more && (
                  <>
                    {detail}
                    <p>Both answers keep the attached receipt.</p>
                  </>
                )}
              </>
            )}
          </>
        ) : (
          <p role="status">
            {reading.message ||
              (reading.state === "queued"
                ? "The payment is saved. Its filed receipt is waiting to be read."
                : reading.state === "reading"
                  ? "The payment is saved. The agent is reading its receipt."
                  : "Receipt details are being saved.")}
          </p>
        )}
        {reading.state === "reading" && (
          <StopAgent
            attempt={reading.queued_at || ""}
            requested={draft.stop_requested}
            effect={compact ? undefined : "Ends the reading. The payment and its receipt stay."}
            stop={(attempt) => api.stop(draft.id, attempt)}
            onAction={onAction}
          />
        )}
        {reading.state === "failed" && (
          <div className="detail-footer">
            <EffectAction
              effect={compact ? undefined : "Reads the receipt again."}
              className="button"
              disabled={busy}
              onClick={() => act(() => api.retry(draft.id))}
            >
              Retry
            </EffectAction>
            <EffectAction
              effect={compact ? undefined : "Leaves the entry as it is and stops asking."}
              className="button"
              disabled={busy}
              onClick={() => act(() => api.receiptDismiss(draft.id))}
            >
              Dismiss
            </EffectAction>
          </div>
        )}
        {reading.state !== "done" && (
          <>
            {(refusal || reading.refusal) && (
              <BalanceNotice refusal={(refusal || reading.refusal)!} />
            )}
            <div className="action-error-slot">
              <ErrorText className="live-error">{error}</ErrorText>
            </div>
            <ActionFeedback
              owner={owner}
              scope="entry"
              path={`drafts/${draft.id}/receipt-choice`}
              notice={
                !busy && reading.state === "question" && reading.version !== attemptedVersion
                  ? reading.reask
                  : undefined
              }
            />
          </>
        )}
      </div>
    </section>
  );
}
