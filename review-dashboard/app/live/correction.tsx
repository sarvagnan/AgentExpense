import { useEffect, useState } from "react";
import { dashboard, reloadData } from "../data";
import { dayLabel, Icon } from "../ui";
import { api, type Draft, type CorrectionResult } from "./api";
import { reviewPost, type ReviewItem, type ReviewLink } from "../review/weekly-api";
import { fetchReviewDetails, requestId } from "../review/api";
import HandFinish from "./hand-finish";
import { draftsChanged } from "./use-drafts";
import { readableDates } from "./plain-text";

export default function Correction({
  entryId,
  onBack,
  backLabel = "Back",
  initialDraft,
  review,
  finishReview,
  findings,
}: {
  findings?: ReviewItem[];
  entryId: string;
  onBack: (saved?: boolean, finishedDoubt?: boolean) => void;
  backLabel?: string;
  initialDraft?: Draft;
  review?: ReviewLink;
  finishReview?: string;
}) {
  const [atSave, setAtSave] = useState<ReviewItem[]>([]);
  const [closed, setClosed] = useState<string[]>([]);
  const [closing, setClosing] = useState("");
  async function resolve(id: string, audit: string) {
    setClosing(id);
    setError("");
    try {
      await reviewPost("review/issues/" + encodeURIComponent(id) + "/keep/" + requestId(), {
        corrected_by: audit,
      });
      setClosed((c) => [...c, id]);
      draftsChanged();
    } catch {
      setError("The edit is saved. Recheck the finding in Queue before closing it.");
    } finally {
      setClosing("");
    }
  }
  const [draft, setDraft] = useState<Draft | null>(null),
    [error, setError] = useState(""),
    [result, setResult] = useState<CorrectionResult | null>(null);
  useEffect(() => {
    // Mark this history entry before any request: reload must return to Queue
    // even when navigation timing metadata is unavailable.
    history.replaceState({ ...history.state, agentExpenseEditing: true }, "", location.href);
    let alive = true;
    void (async () => {
      if (initialDraft) {
        const status = await api.editStatus(initialDraft.id);
        if (!alive) return;
        if (status.changed) {
          if (!status.date) {
            setError("This entry is no longer in the ledger. Your kept edits remain in Queue.");
            return;
          }
          const current = dashboard.transactions.find(
            (row) => row.id === entryId || row.storeId === entryId,
          );
          const query = new URLSearchParams({
            entry: current?.id || entryId,
            edit_changed: status.date.slice(0, 7),
            ...(status.date ? { month: status.date.slice(0, 7) } : {}),
          });
          window.location.assign(`${import.meta.env.BASE_URL}explorer/?${query}`);
          return;
        }
        setDraft(initialDraft);
      } else {
        const opened = await api.correctionForm(entryId, review);
        if (alive) setDraft(opened);
      }
    })().catch((e) => {
      if (alive) setError(e.message);
    });
    return () => {
      alive = false;
    };
  }, [entryId]);
  const [finishing, setFinishing] = useState(false);
  async function finishDoubt(saved: CorrectionResult) {
    setFinishing(true);
    try {
      if (!saved.audit_id) throw new Error();
      const completed = await reviewPost<{ changes?: unknown[] }>("review/actions", {
        request_id: requestId(),
        action: "acknowledge",
        entry_id: entryId,
        versions: { [entryId]: finishReview },
        correction_id: saved.audit_id,
      });
      if (!completed?.changes?.length) throw new Error();
      onBack(true, true);
    } catch {
      setError("The edit is saved. The question is still in Review.");
      setFinishing(false);
    }
  }

  return (
    <>
      {finishReview && <ReviewQuestion entryId={entryId} />}
      {draft ? (
        <HandFinish
          key={draft.id}
          draft={draft}
          backLabel={backLabel}
          finishReview={!!finishReview}
          finishingReview={finishing}
          onDone={async () => onBack(!!result)}
          onCorrected={(r) => {
            setAtSave(findings ?? []);
            setResult(r);
            draftsChanged();
            if (finishReview) void finishDoubt(r);
            else
              void reloadData().catch(() => setError("Saved. Dashboard refresh is still needed."));
          }}
        />
      ) : (
        <article className="panel draft-detail">
          <div className="panel-body">
            <h2>Edit entry</h2>
            {error ? (
              <p role="alert">
                {error}
                {review &&
                  error === "Suggestion is out of date" &&
                  ". Use Explain more on the review item to request a fresh suggestion."}
              </p>
            ) : (
              <p role="status">Opening the saved entry…</p>
            )}
            <button className="button" onClick={() => onBack()}>
              {backLabel}
            </button>
          </div>
        </article>
      )}
      {result && (
        <article className="panel draft-detail">
          <div className="panel-body correction-saved" role="status">
            <h2>
              <Icon name="check" />
              Correction saved
            </h2>
            <p>
              <strong>{result.description}</strong>
            </p>
            {result.rule.status === "kept" ? (
              <p>
                Still linked to {result.rule.description} · next due{" "}
                {dayLabel(result.rule.next_due!)}
              </p>
            ) : result.rule.status === "dropped" ? (
              <p>
                No longer linked to {result.rule.description} · next due{" "}
                {dayLabel(result.rule.next_due!)}
              </p>
            ) : null}
            {result.data_stale && !result.data_pending && (
              <p role="status">Saved. Dashboard refresh is still needed.</p>
            )}
            {result.audit_id && atSave.some((f) => !closed.includes(f.id)) && (
              <>
                <h3>Which findings did this edit resolve?</h3>
                <p>Check the saved changes. Leave any unanswered questions open.</p>
                {atSave
                  .filter((f) => !closed.includes(f.id))
                  .map((f) => (
                    <div className="settings-inset" key={f.id}>
                      <strong>{readableDates(f.finding_title || f.title || f.note)}</strong>
                      <p>{f.decide}</p>
                      <button
                        className="button"
                        disabled={!!closing}
                        onClick={() => void resolve(f.id, result.audit_id!)}
                      >
                        Close as corrected
                      </button>
                    </div>
                  ))}
              </>
            )}
            {!!closed.length && <p>Closed {closed.length} after this correction.</p>}
            {finishing && <p>Closing the review question…</p>}
            {error && <p role="alert">{error}</p>}
            <p className="live-hint">To change it again, open Edit entry from the entry.</p>
          </div>
        </article>
      )}
    </>
  );
}

/** The doubt this edit was opened to settle. */
function ReviewQuestion({ entryId }: { entryId: string }) {
  const [doubts, setDoubts] = useState<string[]>();
  useEffect(() => {
    let alive = true;
    void fetchReviewDetails()
      .then((snapshot) =>
        snapshot.items.find((item) => item.kind === "doubt" && item.id === entryId),
      )
      .catch(() => undefined)
      .then((item) => {
        if (alive) setDoubts(item?.doubts || []);
      });
    return () => {
      alive = false;
    };
  }, [entryId]);
  return (
    <aside
      className="panel panel-body weekly-next edit-review-question"
      aria-label="Review question"
    >
      <h3>What the agent wasn’t sure about</h3>
      {!doubts ? (
        <p role="status">Loading the review question…</p>
      ) : doubts.length ? (
        doubts.map((doubt) => <p key={doubt}>{doubt}</p>)
      ) : (
        <p>The review question is unavailable.</p>
      )}
    </aside>
  );
}
