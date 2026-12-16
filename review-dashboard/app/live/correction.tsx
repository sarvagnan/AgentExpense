import { useEffect, useState } from "react";
import { dashboard, reloadData } from "../data";
import { dayLabel, Icon } from "../ui";
import { api, type Draft, type CorrectionResult } from "./api";
import { reviewPost, type ReviewItem, type ReviewLink } from "../review/weekly-api";
import { requestId } from "../review/api";
import HandFinish from "./hand-finish";
import { draftsChanged } from "./use-drafts";

export default function Correction({
  entryId,
  onBack,
  backLabel = "Back",
  initialDraft,
  review,
  findings,
}: {
  findings?: ReviewItem[];
  entryId: string;
  onBack: (saved?: boolean) => void;
  backLabel?: string;
  initialDraft?: Draft;
  review?: ReviewLink;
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

  return (
    <>
      {draft ? (
        <HandFinish
          key={draft.id}
          draft={draft}
          backLabel={backLabel}
          onDone={async () => onBack(!!result)}
          onCorrected={(r) => {
            setAtSave(findings ?? []);
            setResult(r);
            void reloadData().catch(() => setError("Saved. Dashboard refresh is still needed."));
            draftsChanged();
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
                      <strong>{f.finding_title || f.title || f.note}</strong>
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
            {error && <p role="alert">{error}</p>}
            <p className="live-hint">To change it again, open Edit entry from the entry.</p>
          </div>
        </article>
      )}
    </>
  );
}
