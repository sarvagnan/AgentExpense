import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ApiError, type Proposal } from "./live/api";
import type { Rule } from "./live/rules-api";
import { requestId } from "./review/api";
import { reviewPost } from "./review/weekly-api";
import { SuggestionDiff, suggestionDiff } from "./review/suggestion-diff";
import { dashboard, refreshSavedViews } from "./data";
import { accountFieldLabel } from "./account-labels";
import { dayLabel, moneyTotal, plural } from "./ui";
import { useWordsRequest, WordsField } from "./words-request";
import "./styles/payment-match.css";
import "./styles/server-review.css";

/** The most entries one save changes (change_sets.LIMIT). */
export const CHANGE_LIMIT = 100;
type RecordChange = {
  id: string;
  description: string;
  date: string;
} & (
  | {
      kind: "entry";
      totals: Record<string, string>;
      balance_check: boolean;
      before: Proposal;
      after: Proposal;
      link: [string | null, string | null] | null;
      files: string[];
    }
  | { kind: "rule"; before: Rule; after: Rule }
);
type Preview = {
  changes: RecordChange[];
  skipped: { id: string; description: string; date: string; reason: string }[];
  version: string;
};
type Field = "category" | "date" | "description" | "note";
type ChangeRequest =
  | { issue: string; suggestion: string }
  | { issue: string; draft: string }
  | { issue: string; entries: string[]; field: Field; value: string; linked: boolean };

/** Preview several changes, then save exactly that preview. */
export function useChangeSet(onSaved: (changed: number) => void) {
  const [preview, setPreview] = useState<Preview & { request: ChangeRequest }>(),
    [state, setState] = useState<"checking" | "saving">(),
    [error, setError] = useState("");
  const turn = useRef(0),
    operation = useRef({ version: "", id: "" });
  const check = useCallback(async (request: ChangeRequest) => {
    const current = ++turn.current;
    setState("checking");
    setError("");
    try {
      const result = await reviewPost<Preview>("changes/preview", request);
      if (current === turn.current) setPreview({ ...result, request });
    } catch (e) {
      if (current !== turn.current) return;
      setPreview(undefined);
      setError((e as Error).message);
    }
    if (current === turn.current) setState(undefined);
  }, []);
  const clear = useCallback(() => {
    turn.current++;
    setPreview(undefined);
    setState(undefined);
    setError("");
  }, []);
  async function save() {
    if (!preview || state) return;
    const { request, version } = preview;
    // A retry after a lost reply repeats the same save.
    if (operation.current.version !== version) operation.current = { version, id: requestId() };
    setState("saving");
    setError("");
    try {
      const result = await reviewPost<{ audit_id: string; changed: number }>("changes", {
        ...request,
        version,
        operation: operation.current.id,
      });
      refreshSavedViews(result);
      window.dispatchEvent(new Event("drafts-changed"));
      onSaved(result.changed);
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) setPreview(undefined);
      setError((e as Error).message);
    }
    setState(undefined);
  }
  return { preview, state, error, check, clear, save };
}

function recordDiff(change: RecordChange) {
  const diff =
    change.kind === "entry"
      ? suggestionDiff(change.before, change.after)
      : suggestionDiff(change.before, change.after);
  const fields = [...diff.fields],
    [old = [], next = []] = diff.postings;
  let postings = diff.postings;
  if (
    old.length === next.length &&
    old.every((p, i) => JSON.stringify({ ...next[i], account: p.account }) === JSON.stringify(p))
  ) {
    // Only accounts differ. Name them instead of listing every amount twice.
    const moved = new Map(
      old.flatMap((p, i) => (p.account === next[i].account ? [] : [[p.account, next[i].account]])),
    );
    for (const [from, to] of moved)
      fields.push([
        /^(Expenses|Income):/.test(from) ? "Category" : "Account",
        accountFieldLabel(from),
        accountFieldLabel(to),
      ]);
    postings = [];
  }
  if (change.kind === "entry" && change.link)
    fields.push(["Recurring rule", change.link[0] || "None", change.link[1] || "None"]);
  // The server sent the saved values, so a varying rule's estimate is already its new one.
  const otherChanges = diff.otherChanges && change.kind === "entry";
  return { ...diff, fields, postings, otherChanges, sameMoney: false };
}

export function RecordChanges({ preview }: { preview: Preview }) {
  const rows = preview.changes.map((change) => ({ change, diff: recordDiff(change) }));
  return (
    <div className="weekly-prepared">
      {rows.every(({ diff }) => !diff.postings.length) && <p>Amounts stay the same.</p>}
      {rows.map(({ change, diff }) => {
        const totals = change.kind === "entry" ? Object.entries(change.totals) : [];
        return (
          <SuggestionDiff
            key={change.id}
            diff={diff}
            heading={change.description}
            detail={[
              change.kind === "rule"
                ? "Recurring rule, future payments"
                : change.balance_check && "Balance check",
              change.kind === "entry" && dayLabel(change.date),
              totals.length > 0 &&
                moneyTotal(Object.fromEntries(totals.map(([code, v]) => [code, Number(v)]))),
              change.kind === "entry" &&
                change.files.length > 0 &&
                `${change.files.join(", ")} moves to the new date’s folder`,
            ]
              .filter(Boolean)
              .join(" · ")}
          />
        );
      })}
      {preview.skipped.length > 0 && (
        <section aria-label="Entries left as they are">
          <strong>{plural(preview.skipped.length, "entry", "entries")} left as is</strong>
          <ul>
            {preview.skipped.map((entry) => (
              <li key={entry.id}>
                {entry.description} · {dayLabel(entry.date)}. {entry.reason}.
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}

const placeholderCategory = /(^|:)\s*(uncategori[sz]ed|unclassified|unknown|suspense)\s*(:|$)/i;
const fields: Record<Field, string> = {
  category: "Category",
  date: "Date",
  description: "Description",
  note: "Add a note",
};
type DialogProps = {
  entries: string[];
  start?: Field;
  finding?: { id: string; title: string };
  onSaved: (changed: number, closed: boolean) => void;
};

/** Change one detail of several entries: choose it, check the preview, save them together. */
export function ChangeDialog({
  entries,
  start = "category",
  finding,
  onSaved,
  close,
}: DialogProps & { close: () => void }) {
  const title = useId(),
    dialog = useRef<HTMLDialogElement>(null),
    heading = useRef<HTMLHeadingElement>(null),
    input = useRef<HTMLInputElement & HTMLSelectElement>(null);
  const [field, setField] = useState<Field | "words">(start),
    [value, setValue] = useState(""),
    [linked, setLinked] = useState(start === "category" || !!finding),
    [resolves, setResolves] = useState(true);
  const set = useChangeSet((changed) => {
    close();
    onSaved(changed, resolves);
  });
  const { preview, state } = set,
    words = useWordsRequest(entries);
  const accounts = dashboard.meta.accounts;
  // A layout effect closes the dialog while it is still in the page, so focus returns to its opener.
  useLayoutEffect(() => {
    const node = dialog.current!;
    node.showModal();
    input.current?.focus();
    return () => node.close();
  }, []);
  useEffect(() => {
    if (preview) heading.current?.focus();
  }, [preview]);
  function change(next: Field | "words") {
    setField(next);
    setValue("");
    setLinked(next === "category" || !!finding);
    set.clear();
  }
  const shared = {
    ref: input,
    className: "field",
    value,
    required: true,
    "aria-label": field === "words" ? undefined : fields[field],
    onChange: (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) =>
      setValue(e.target.value),
  };
  return createPortal(
    <dialog
      className="payment-match change-set"
      aria-labelledby={title}
      ref={dialog}
      onCancel={(e) => {
        e.preventDefault();
        if (state !== "saving" && !words.busy) close();
      }}
      onClose={() => {
        if (dialog.current?.open) return;
        // The browser closes it at a second Escape. Keep it for the result.
        if (state === "saving" || words.busy) dialog.current?.showModal();
        else close();
      }}
    >
      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (state) return;
          if (field === "words") void words.send(value.trim());
          else if (preview) void set.save();
          else
            void set.check({
              entries,
              field,
              value,
              linked: linked && (field === "category" || field === "date"),
              issue: finding && resolves ? finding.id : "",
            });
        }}
      >
        <header>
          <h2 id={title} ref={heading} tabIndex={-1}>
            {preview
              ? `Check ${plural(preview.changes.length, "change")}`
              : `Change ${plural(entries.length, "entry", "entries")}`}
          </h2>
          <p>
            {preview
              ? "Nothing is saved yet. These changes are saved together or not at all."
              : field === "words"
                ? "The agent proposes the changes in Queue. Nothing is saved until you approve them."
                : "Choose one detail to change. You see every change before anything is saved."}
          </p>
        </header>
        {preview ? (
          <div className="match-options">
            <RecordChanges preview={preview} />
          </div>
        ) : (
          <div className="match-options">
            <label className="change-field">
              What to change
              <select
                className="field"
                value={field}
                onChange={(e) => change(e.target.value as Field | "words")}
              >
                {(Object.keys(fields) as Field[]).map((key) => (
                  <option key={key} value={key}>
                    {fields[key]}
                  </option>
                ))}
                {!finding && <option value="words">Something else, in my words</option>}
              </select>
            </label>
            {field === "words" ? (
              <WordsField label="What should change?" value={value} onChange={setValue} />
            ) : (
              <label className="change-field">
                {field === "note" ? "Note" : `New ${field}`}
                {field === "category" ? (
                  <select {...shared}>
                    <option value="">Choose a category</option>
                    {Object.keys(accounts)
                      .filter((a) => /^(Expenses|Income):/.test(a) && !placeholderCategory.test(a))
                      .map((a) => (
                        <option key={a} value={a}>
                          {a.startsWith("Income:") && "Income · "}
                          {accountFieldLabel(a, accounts)}
                        </option>
                      ))}
                  </select>
                ) : (
                  <input {...shared} type={field === "date" ? "date" : "text"} />
                )}
              </label>
            )}
            {(field === "category" || field === "date") && (
              <label>
                <input
                  type="checkbox"
                  checked={linked}
                  onChange={(e) => setLinked(e.target.checked)}
                />
                <span>
                  {field === "category"
                    ? "Also change their recurring rules"
                    : "Also move a balance check recorded on the same day"}
                  <small>
                    {field === "category"
                      ? "Future payments get the same category. The next step shows any payment that loses its link."
                      : "Without it, a payment that a confirmed balance covers can’t move past that date."}
                  </small>
                </span>
              </label>
            )}
            {finding && (
              <label>
                <input
                  type="checkbox"
                  checked={resolves}
                  onChange={(e) => setResolves(e.target.checked)}
                />
                <span>Close “{finding.title}” when this is saved</span>
              </label>
            )}
          </div>
        )}
        <footer>
          {(set.error || words.error) && <p role="alert">{set.error || words.error}</p>}
          <div className="match-actions">
            <button
              type="button"
              className="button"
              disabled={state === "saving" || words.busy}
              onClick={
                preview
                  ? () => {
                      set.clear();
                      requestAnimationFrame(() => input.current?.focus());
                    }
                  : close
              }
            >
              {preview ? "Back" : "Cancel"}
            </button>
            <button className="button primary" disabled={!!state || words.busy || !value.trim()}>
              {field === "words"
                ? words.busy
                  ? "Sending…"
                  : "Ask the agent"
                : state === "saving"
                  ? "Saving…"
                  : state === "checking"
                    ? "Checking…"
                    : preview
                      ? `Save ${plural(preview.changes.length, "change")}`
                      : "Preview changes"}
            </button>
          </div>
        </footer>
      </form>
    </dialog>,
    document.body,
  );
}

export function ChangeTogetherButton({ disabled, ...props }: DialogProps & { disabled: boolean }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" className="button" disabled={disabled} onClick={() => setOpen(true)}>
        Change together
      </button>
      {open && <ChangeDialog {...props} close={() => setOpen(false)} />}
    </>
  );
}
