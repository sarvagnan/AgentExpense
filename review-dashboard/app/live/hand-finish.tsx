import { useWriteCompletion } from "./write-completion";
import { clearEditRecovery, discardEdit, editRecoveryNames } from "./edit-recovery";
import { subscribeWrites, writeSnapshot, dismissWrite, retryWrite } from "./direct-writes";
import { useRetainedState, clearRetained, retainedSnapshot } from "./retained-state";
import { ActionFeedback, PendingLabel } from "./pending-actions";
import { useCallback, useEffect, useRef, useState } from "react";
import { BalanceNotice, balanceSource, type BalanceRefusal } from "./balance-refusal";
import { formatCalendarDate } from "../date-time";
import { json, ApiError } from "./api";
import { dashboard } from "../data";
import { ErrorText, Dialog, Icon, plural, copyAndAnnounce, dayLabel } from "../ui";
import { AccountField } from "./account-field";
import { unsettledAccount } from "../account-picker";
import { ExtensionFields } from "../extensions";
import { SuggestionBanner } from "../review/suggestion-diff";
import {
  api,
  apiUrl,
  fileUrl,
  upload,
  type Draft,
  type Proposal,
  type HandChecks,
  type CorrectionResult,
} from "./api";

const liveEditors = new Map<string, string>();
type FieldIssue = { field?: string; message: string; unchanged?: boolean };
const PAYING_KINDS = new Set(["bank", "card", "cash", "wallet", "loan"]);
const unsigned = (amount: string) => amount.replace(/^-/, "");
const decimalValue = (amount: string) =>
  unsigned(amount)
    .replace(/^0+(?=\d)/, "")
    .replace(/(\.\d*?)0+$/, "$1")
    .replace(/\.$/, "");

/** One category and one paying account in one currency: the short form. A blank account may be either. */
function simplePostings(form: Proposal | null) {
  if (!form || form.entry.postings.length !== 2) return;
  const postings = form.entry.postings;
  let category = postings.findIndex((p) => /^(Expenses|Income):/.test(p.account));
  if (category < 0) category = postings.findIndex((p) => !p.account);
  if (category < 0) return;
  const payer = 1 - category;
  const expense = postings[category],
    payment = postings[payer];
  const kind =
    dashboard.meta.accounts[payment.account]?.kind ||
    form["account-metadata"]?.[payment.account]?.kind;
  if (
    (payment.account && !PAYING_KINDS.has(kind || "")) ||
    expense.cost ||
    payment.cost ||
    expense.commodity !== payment.commodity ||
    !expense.commodity ||
    (expense.amount &&
      payment.amount &&
      (expense.amount.startsWith("-") === payment.amount.startsWith("-") ||
        decimalValue(expense.amount) !== decimalValue(payment.amount)))
  )
    return;
  return { category, payer };
}
/** Edit entry opened from Ledger check › Ask the agent to fix it: what hledger found and what the agent proposes. */
export function LedgerFixNotice({
  fix,
  busy,
  onDiscard,
}: {
  fix: NonNullable<Draft["ledger_fix"]>;
  busy: boolean;
  onDiscard?: () => void;
}) {
  // The check passed since (the entry was fixed another way): the proposal is no longer needed.
  if (fix.state === "resolved")
    return (
      <div className="live-notice live-success ledger-fix-notice" role="status">
        <Icon name="check" />
        <div>
          <p>
            <strong>The ledger check now passes</strong>
          </p>
          <p>
            This proposal for “{fix.title}” is no longer needed. Discard it, or save it only if you
            still want the change.
          </p>
          {onDiscard && (
            <div className="notice-actions">
              <button type="button" className="button" disabled={busy} onClick={onDiscard}>
                Discard proposal
              </button>
            </div>
          )}
        </div>
      </div>
    );
  return (
    <div className="live-notice ledger-fix-notice" role="status">
      <Icon name="alert" />
      <div>
        <p>
          <strong>
            {fix.state === "ready"
              ? "The agent’s proposed fix for the ledger check"
              : "Fix the ledger check"}
          </strong>
        </p>
        <p>
          {fix.title}. {fix.summary}
        </p>
        {fix.state === "ready" ? (
          <p>
            {!onDiscard
              ? "The agent proposed a change. Continue editing to review and save it."
              : "Review the agent’s proposal below. Save checks it before updating the entry."}
          </p>
        ) : (
          <p>
            {fix.question
              ? `The agent asks: ${fix.question}`
              : fix.message || "Correct the entry yourself, then Save."}
          </p>
        )}
        {fix.state === "ready" && fix.message && <p>{fix.message}</p>}
        {fix.state === "ready" && !!fix.doubts?.length && (
          <p className="live-hint">Doubts: {fix.doubts.join("; ")}</p>
        )}
        {onDiscard && (
          <div className="notice-actions">
            <button type="button" className="button" disabled={busy} onClick={onDiscard}>
              Discard proposal
            </button>
          </div>
        )}
      </div>
    </div>
  );
}

function ReceiptIdentifiers({
  value,
  original,
  notes,
  hasEvidence,
  onChange,
}: {
  value: Proposal["entry"]["references"];
  original: Proposal["entry"]["references"];
  notes: string[];
  hasEvidence: boolean;
  onChange: (value: Proposal["entry"]["references"]) => void;
}) {
  const reference = value?.reference ?? "";
  const orders = value?.["order-id"] ?? [];
  const changed =
    reference !== (original?.reference ?? "") ||
    JSON.stringify(orders) !== JSON.stringify(original?.["order-id"] ?? []);
  const update = (ref: string, ids: string[]) =>
    onChange(ref || ids.length ? { reference: ref || null, "order-id": ids } : null);
  return (
    <div data-references>
      <h3>Payment and order numbers</h3>
      <div className="hand-attachments">
        <p className="live-hint">
          Check the printed labels on the receipt. Leave the payment reference blank if only an
          order or invoice number is shown.
        </p>
        <label>
          Payment reference
          <input
            className="field"
            value={reference}
            onChange={(e) => update(e.target.value, orders)}
          />
        </label>
        {notes
          .map((note) => /^Receipt identifier: (.+)$/.exec(note)?.[1]?.trim())
          .filter((id): id is string => !!id && id !== reference && !orders.includes(id))
          .filter((id, i, ids) => ids.indexOf(id) === i)
          .map((id) => (
            <div key={id}>
              <p>
                Unclassified receipt number · {id}. Check the receipt before choosing. The note
                stays until you edit it.
              </p>
              <button
                className="button"
                type="button"
                onClick={() => update(reference, [...orders, id])}
              >
                Add as order or invoice number
              </button>
              {!reference && (
                <button className="button" type="button" onClick={() => update(id, orders)}>
                  Use as payment reference
                </button>
              )}
            </div>
          ))}
        {hasEvidence && reference && original?.reference === reference && (
          <button
            type="button"
            className="button plain"
            onClick={() => update("", Array.from(new Set([...orders, reference])))}
          >
            Move to order or invoice numbers
          </button>
        )}
        <label>
          Order or invoice numbers (one per line)
          <textarea
            className="field"
            rows={2}
            value={orders.join("\n")}
            onChange={(e) => update(reference, e.target.value ? e.target.value.split("\n") : [])}
          />
        </label>
        {changed && (
          <p className="live-hint" role="status">
            Payment reference · {original?.reference || "None"} → {reference || "None"}
            <br />
            Order or invoice numbers · {original?.["order-id"]?.join(", ") || "None"} →{" "}
            {orders.join(", ") || "None"}
          </p>
        )}
        {changed && (
          <button type="button" className="button plain" onClick={() => onChange(original)}>
            Restore saved numbers
          </button>
        )}
      </div>
    </div>
  );
}

export default function HandFinish({
  draft,
  onDone,
  backLabel = "Back to Queue",
  onCorrected,
  finishReview = false,
  finishingReview = false,
}: {
  draft: Draft;
  onDone: () => Promise<void>;
  backLabel?: string;
  onCorrected?: (result: CorrectionResult) => void;
  finishReview?: boolean;
  finishingReview?: boolean;
}) {
  const correction = draft.correction;
  const locks = correction?.balance_locks || [];
  const minimum = locks
    .map((l) => l.start)
    .filter((d): d is string => !!d)
    .sort()
    .at(-1);
  const maximum = locks.map((l) => l.end).sort()[0];
  const [confirmCancel, setConfirmCancel] = useState(false);
  const [forecastWarning, setForecastWarning] = useState<HandChecks["forecast_warning"]>();
  const [refusal, setRefusal] = useState<BalanceRefusal | undefined>(undefined);
  const recovery = `hand-${draft.id}`;
  const [sources, setSources] = useRetainedState(recovery + "-sources", correction?.sources || []),
    [reason, setReason] = useRetainedState(recovery + "-reason", correction?.reason || "", true);
  const [baseVersion, setBaseVersion] = useRetainedState<string | null>(
    recovery + "-version",
    correction?.version || null,
    true,
  );
  const staleRecovery = !!correction && !!baseVersion && baseVersion !== correction.version;
  const remoteForm = useRef<Proposal | null>(null);
  const latestExtras = useRef("");
  latestExtras.current = JSON.stringify({ sources, reason });
  const original = useRef(""),
    baseline = useRef({
      sources: correction?.before.evidence || [],
      reason: "",
      files: [] as Draft["files"],
    });
  const uncertainCorrection = useRef<string | null>(null);
  const writePath = correction
    ? `entries/${correction.entry_id}/corrections/${draft.id}`
    : `drafts/${draft.id}/hand-add`;
  const pendingSave = useCallback(
    () =>
      writeSnapshot().some(
        (item) => item.path === writePath && ["queued", "saving", "waiting"].includes(item.state),
      ),
    [writePath],
  );
  const unknownSave = useCallback(
    () =>
      writeSnapshot().some(
        (item) =>
          item.path === writePath &&
          ["failed", "interrupted"].includes(item.state) &&
          item.outcomeUnknown !== false,
      ),
    [writePath],
  );
  const [directBusy, setDirectBusy] = useState(pendingSave);
  const [unknownWrite, setUnknownWrite] = useState(unknownSave);
  useEffect(
    () =>
      subscribeWrites(() => {
        setDirectBusy(pendingSave());
        setUnknownWrite(unknownSave());
      }),
    [pendingSave, unknownSave],
  );
  const [files, setFiles] = useState(draft.files);
  const [fullPostings, setFullPostings] = useState(false);
  // `turnedIn`: an Income category made this money in, so an expense one turns it back.
  const [shortForm, setShortForm] = useState<{
    postings: ReturnType<typeof simplePostings>;
    turnedIn: boolean;
  }>();
  const [moreOpen, setMoreOpen] = useState<boolean>();
  const moreDetails = useRef<HTMLDetailsElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  const [form, setForm, initializeForm] = useRetainedState<Proposal | null>(
      recovery + "-form",
      null,
      true,
    ),
    [newAccounts, setNewAccounts] = useState<string[]>([]),
    [ticks, setTicks] = useState<string[]>([]),
    [error, setError] = useState(""),
    [busy, setBusy] = useState(false),
    // Back, Cancel and Discard lock the fields, so nothing typed while they wait is lost.
    [leaving, setLeaving] = useState(false);
  const [createdAccounts, setCreatedAccounts] = useRetainedState<string[]>(
    recovery + "-created-accounts",
    [],
    true,
  );
  const consent = new Set([...createdAccounts, ...ticks]);
  const latestTicks = useRef(ticks);
  latestTicks.current = ticks;
  const [issue, setIssue] = useState<FieldIssue | null>(null);
  const editor = useRef<HTMLFormElement>(null),
    focusAfterCheck = useRef(false);
  const offeredSave = useRef<{ form: Proposal; extras: string } | null>(null);
  const [notesText, setNotesText] = useState<string | null>(null);
  // Capture native Notes before a pending controlled render can write back its old value.
  const capturedNotes = useRef<string | null>(null);
  const lastActivity = useRef(Date.now());
  const departing = useRef(false),
    cancelling = useRef(false),
    discarding = useRef(false),
    autosave = useRef<ReturnType<typeof setTimeout> | null>(null);
  const generation = useRef("");
  const token = useRef(""),
    latest = useRef<Proposal | null>(form),
    active = useRef(true),
    saved = useRef(false),
    submitting = useRef(false),
    chain = useRef<Promise<unknown>>(Promise.resolve());
  const key = `hand-claim-${dashboard.meta.ledger.id}-${draft.id}`;
  const ownsGeneration = useCallback(
    () =>
      liveEditors.get(key) === generation.current &&
      [generation.current, token.current].includes(sessionStorage.getItem(key) || ""),
    [key],
  );
  const clearClaim = useCallback(() => {
    if (ownsGeneration()) sessionStorage.removeItem(key);
  }, [key, ownsGeneration]);
  const persist = (force = false) => {
    if (!ownsGeneration() || !token.current || !latest.current || (departing.current && !force))
      return chain.current;
    const value = latest.current,
      claim = token.current;
    chain.current = chain.current
      .catch(() => {})
      .then(() => {
        if (ownsGeneration() && !pendingSave() && !unknownSave() && !saved.current)
          return api.handForm(
            draft.id,
            claim,
            value,
            correction ? sources : undefined,
            correction ? reason : undefined,
          );
      });
    return chain.current;
  };
  const stopAutosave = useCallback(() => {
    departing.current = true;
    if (autosave.current) clearTimeout(autosave.current);
  }, []);
  useEffect(() => {
    active.current = true;
    departing.current = false;
    // Keep the claim identity before sending: reload can recover a lost reply.
    const previousToken = sessionStorage.getItem(key) || undefined;
    const claimToken =
      crypto.randomUUID().replaceAll("-", "") + crypto.randomUUID().replaceAll("-", "");
    generation.current = claimToken;
    liveEditors.set(key, claimToken);
    sessionStorage.setItem(key, claimToken);
    // Back waits on this chain, so it releases with the token.
    chain.current = api
      .claim(draft.id, claimToken, previousToken)
      .then((result) => {
        // Left before the claim arrived: cleanup had no token to release, so give it back now.
        if (generation.current !== claimToken || !ownsGeneration()) {
          // A reordered request may have won after its successor was refused.
          // Releasing only this token (with no form) cannot affect a successor.
          void api.release(draft.id, result.claim_token).catch(() => {});
          return;
        }
        if (!active.current) {
          token.current = result.claim_token;
          void api
            .release(draft.id, result.claim_token)
            .then(clearClaim)
            .catch(() => {});
          return;
        }
        remoteForm.current = result.form;
        token.current = result.claim_token;
        sessionStorage.setItem(key, token.current);
        const value = latest.current || result.form;
        latest.current = value;
        original.current = JSON.stringify(result.original_form || result.form);
        if (result.baseline) baseline.current = result.baseline;
        if (active.current) initializeForm({ ...value });
      })
      .catch((e) => {
        if (active.current && generation.current === claimToken && ownsGeneration())
          setError(e.message);
      });
    const canRelease = () =>
      !saved.current &&
      !submitting.current &&
      !cancelling.current &&
      !discarding.current &&
      !pendingSave() &&
      token.current;
    const leave = () => {
      stopAutosave();
      if (canRelease() && ownsGeneration()) {
        void fetch(apiUrl(`drafts/${draft.id}/release`), {
          ...json("POST", { claim_token: token.current, proposal: latest.current }),
          keepalive: true,
        }).catch(() => {});
      }
    };
    window.addEventListener("pagehide", leave);

    return () => {
      active.current = false;
      stopAutosave();
      window.removeEventListener("pagehide", leave);
      if (canRelease())
        void chain.current
          .catch(() => {})
          .then(() => {
            if (ownsGeneration())
              return api.release(draft.id, token.current, latest.current || undefined);
          })
          .catch(() => {});
    };
  }, [draft.id, pendingSave, ownsGeneration, key, clearClaim, initializeForm, stopAutosave]);
  useEffect(() => {
    if (!form || busy || directBusy || unknownWrite || departing.current || saved.current) return;
    autosave.current = setTimeout(() => {
      void persist().catch((e) => {
        if (active.current) setError(e.message);
      });
    }, 500);
    return () => {
      if (autosave.current) clearTimeout(autosave.current);
    };
  }, [form, sources, reason, busy, directBusy, unknownWrite]);
  function activity() {
    if (Date.now() - lastActivity.current < 60000 || !token.current || departing.current) return;
    lastActivity.current = Date.now();
    void persist().catch((e) => {
      if (active.current) setError(e.message);
    });
  }
  function clearCheck() {
    setForecastWarning(undefined);
    setIssue(null);
    setRefusal(undefined);
    setError("");
    setTicks([]);
  }
  function change(next: Proposal, version = baseVersion) {
    setBaseVersion(version);
    latest.current = next;
    setForm(next);
    // Typed Notes text (with its blank lines) stays only while it still matches the entry's notes.
    setNotesText((text) => (text === next.entry.notes.join("\n") ? text : null));
    if (newAccounts.some((account) => !next.entry.postings.some((p) => p.account === account)))
      setNewAccounts(
        newAccounts.filter((account) => next.entry.postings.some((p) => p.account === account)),
      );
    const kept = createdAccounts.filter((account) =>
      next.entry.postings.some((p) => p.account === account),
    );
    if (kept.length !== createdAccounts.length) setCreatedAccounts(kept);
    clearCheck();
  }
  function changeAccount(i: number, account: string, detail?: { created: true; kind?: string }) {
    if (!form) return;
    const postings = form.entry.postings.slice();
    postings[i] = { ...postings[i], account };
    const cameIn = account.startsWith("Income:");
    if (
      !correction &&
      simple?.category === i &&
      (cameIn ? !moneyIn : shortForm?.turnedIn && moneyIn && account.startsWith("Expenses:"))
    ) {
      setShortForm({ ...shortForm!, turnedIn: cameIn });
      setSimpleAmounts(postings, unsigned(postings[i].amount), cameIn);
    }
    const next = { ...form, entry: { ...form.entry, postings } };
    if (detail?.kind)
      next["account-metadata"] = {
        ...next["account-metadata"],
        [account]: { kind: detail.kind, currency: postings[i].commodity },
      };
    change(next);
    if (detail?.created) {
      const kept = createdAccounts.filter((name) => postings.some((p) => p.account === name));
      if (!kept.includes(account)) setCreatedAccounts([...kept, account]);
    }
  }
  /** Both sides of the short form. The minus stays without an amount, so one typed later is right. */
  function setSimpleAmounts(
    postings: Proposal["entry"]["postings"],
    amount: string,
    cameIn: boolean,
  ) {
    for (const side of [simple!.category, simple!.payer])
      postings[side] = {
        ...postings[side],
        amount: (side === simple!.category) === cameIn ? `-${amount}` : amount,
      };
  }
  const checkControl = (field: string) =>
    editor.current?.querySelector<HTMLElement>(`[data-check-field="${CSS.escape(field)}"]`);
  function showIssue(next: FieldIssue, accounts: string[] = []) {
    let field = next.field;
    // The short form shows one amount for both sides.
    if (simple && field === `entry.postings.${simple.payer}.amount`)
      field = `entry.postings.${simple.category}.amount`;
    if (field === "entry.postings.amount")
      field = Array.from(
        editor.current?.querySelectorAll<HTMLElement>(".hand-amount input:not([readonly])") || [],
      )[0]?.dataset.checkField;
    if (
      field &&
      !checkControl(field) &&
      !accounts.some((account) => field === `account-metadata.${account}.kind`)
    )
      field = undefined;
    focusAfterCheck.current = true;
    setIssue({ ...next, field });
  }
  useEffect(() => {
    if (!focusAfterCheck.current) return;
    focusAfterCheck.current = false;
    const target = issue
      ? (issue.field && checkControl(issue.field)) ||
        editor.current?.querySelector<HTMLElement>(".hand-form-error")
      : editor.current?.querySelector<HTMLElement>("[data-consent]:not(:checked)");
    if (target && moreDetails.current?.contains(target)) moreDetails.current.open = true;
    target?.focus();
  }, [issue, newAccounts]);
  const [checkingSave, setCheckingSave] = useState(false);
  async function save() {
    if (
      busy ||
      directBusy ||
      saved.current ||
      staleRecovery ||
      changedUncertain ||
      !latest.current ||
      !token.current
    )
      return;
    // Retry an uncertain write with its original body, even if the server has already released the claim.
    if (unknownWrite) {
      const retry = writeSnapshot().findLast(
        (item) => item.path === writePath && item.outcomeUnknown && item.retryable !== false,
      );
      if (retry) void retryWrite(retry.id);
      return;
    }
    const invalid = Array.from(
      editor.current?.querySelectorAll<HTMLInputElement>("[data-check-field]:invalid") || [],
    ).find(
      (field) =>
        field.validity.valueMissing || field.validity.badInput || field.validity.patternMismatch,
    );
    if (invalid) {
      showIssue({ field: invalid.dataset.checkField, message: invalid.validationMessage });
      return;
    }
    const submitted = latest.current,
      submittedExtras = latestExtras.current;
    const current = () =>
      active.current &&
      ownsGeneration() &&
      latest.current === submitted &&
      latestExtras.current === submittedExtras;
    setCheckingSave(true);
    setBusy(true);
    setError("");
    setIssue(null);
    setRefusal(undefined);
    try {
      if (autosave.current) clearTimeout(autosave.current);
      const result = (await persist()) as HandChecks | undefined;
      setCheckingSave(false);
      if (!result || !current() || latestTicks.current !== ticks || departing.current) return;
      const approved = result.new_accounts.filter((account) => consent.has(account));
      setNewAccounts(result.new_accounts);
      setTicks(approved.filter((account) => !createdAccounts.includes(account)));
      setRefusal(result.refusal);
      if (!result.ok) {
        showIssue(
          { field: result.field, message: result.checks[0], unchanged: result.unchanged },
          result.new_accounts,
        );
        return;
      }
      if (approved.length !== result.new_accounts.length) {
        focusAfterCheck.current = true;
        return;
      }

      if (
        result.forecast_warning &&
        JSON.stringify(forecastWarning) !== JSON.stringify(result.forecast_warning)
      ) {
        setForecastWarning(result.forecast_warning);
        return;
      }
      submitting.current = true;
      stopAutosave();
      offeredSave.current = { form: submitted, extras: submittedExtras };
      const names = editRecoveryNames(draft.id);
      const options = { clearRetained: retainedSnapshot(names) };
      if (correction) {
        uncertainCorrection.current = JSON.stringify({ form: submitted, sources, reason });
        await api.correct(
          correction.entry_id,
          draft.id,
          {
            version: baseVersion || correction.version,
            proposal: { ...submitted, "new-accounts": result.new_accounts },
            sources,
            reason,
            approved_accounts: approved,
            draft_id: draft.id,
            ...(correction.review_issue_id
              ? {
                  review_issue_id: correction.review_issue_id,
                  review_suggestion_id: correction.review_suggestion_id,
                }
              : {}),
          },
          options,
        );
        uncertainCorrection.current = null;
      } else {
        await api.handAdd(draft.id, token.current, result.proposal_hash, approved, options);
      }
    } catch (e) {
      const wasWriting = submitting.current;
      if (correction && e instanceof ApiError && e.status >= 400 && e.status < 500)
        uncertainCorrection.current = null;
      if (current()) {
        if (e instanceof ApiError && e.refusal) {
          setRefusal(e.refusal);
          showIssue({ field: "entry.date", message: e.message });
        } else setError((e as Error).message);
      }
      if (
        !correction &&
        wasWriting &&
        (e as { terminal?: boolean }).terminal &&
        active.current &&
        ownsGeneration()
      ) {
        try {
          const reclaimed = await api.claim(draft.id, token.current);
          token.current = reclaimed.claim_token;
          sessionStorage.setItem(key, token.current);
        } catch {
          if (current())
            setError((e as Error).message + " Open Queue and reopen the form to continue.");
        }
      }
    } finally {
      if (submitting.current && !saved.current) departing.current = false;
      submitting.current = false;
      if (active.current) setCheckingSave(false);
      if (active.current) setBusy(false);
    }
  }
  useWriteCompletion<CorrectionResult>(
    (write) => write.path === writePath && !saved.current,
    ({ result }) => {
      saved.current = true;
      uncertainCorrection.current = null;
      clearClaim();
      setError("");
      if (correction) onCorrected?.(result);
    },
  );
  async function back() {
    if (finishReview && (submitting.current || pendingSave() || finishingReview)) return;
    const names = editRecoveryNames(draft.id);
    if (submitting.current || pendingSave() || saved.current) {
      // A pending Save clears the edits it sent once it succeeds.
      if (saved.current) clearRetained(names);
      await onDone();
      return;
    }
    stopAutosave();
    setLeaving(true);
    setBusy(true);
    try {
      await chain.current.catch(() => {});
      if (!active.current) return;
      // Without a claim nothing can be saved, so edits recovered from this browser stay.
      if (token.current) {
        const retained = retainedSnapshot(names);
        // An earlier Save of unknown outcome blocks this write, so its edits stay here.
        const written = await persist(true);
        if (!active.current) return;
        await api.release(draft.id, token.current, latest.current || undefined);
        saved.current = true;
        // The item may be open again by now; its new edits are not this form's to clear.
        if (written && ownsGeneration()) clearEditRecovery(draft.id, retained);
        clearClaim();
      }
      if (active.current) await onDone();
    } catch (e) {
      departing.current = false;
      setLeaving(false);
      if (e instanceof ApiError && e.refusal) setRefusal(e.refusal);
      else setError((e as Error).message);
      setBusy(false);
    }
  }
  async function cancel() {
    if (
      cancelling.current ||
      busy ||
      directBusy ||
      pendingSave() ||
      unknownWrite ||
      uncertainCorrection.current ||
      !token.current
    )
      return;
    const names = editRecoveryNames(draft.id),
      retained = retainedSnapshot(names);
    cancelling.current = true;
    setLeaving(true);
    stopAutosave();
    setBusy(true);
    setError("");
    for (const item of writeSnapshot()) if (item.path === writePath) dismissWrite(item.id);
    try {
      await chain.current.catch(() => {});
      try {
        await api.cancelEdit(draft.id, token.current);
      } catch (failure) {
        // A lost acknowledgement is resolved by an idempotent Cancel replay.
        if (failure instanceof ApiError && failure.status >= 400 && failure.status < 500)
          throw failure;
        await api.cancelEdit(draft.id, token.current);
      }
      saved.current = true;
      if (ownsGeneration()) {
        const currentRetained = retainedSnapshot(names);
        if (Object.entries(retained).every(([key, value]) => currentRetained[key] === value))
          clearRetained(names);
      }
      clearClaim();
      if (active.current) {
        setConfirmCancel(false);
        await onDone();
      }
    } catch (e) {
      cancelling.current = false;
      departing.current = false;
      if (active.current) {
        setError((e as Error).message);
        setBusy(false);
        setLeaving(false);
      }
    }
  }
  async function discard() {
    if (busy || directBusy || unknownWrite || uncertainCorrection.current) return;
    discarding.current = true;
    setLeaving(true);
    stopAutosave();
    setBusy(true);
    setError("");
    try {
      await chain.current;
      const result = await discardEdit(draft, {
        current:
          token.current && latest.current
            ? { token: token.current, form: latest.current, sources, reason }
            : undefined,
        released: () => {
          saved.current = true;
        },
      });
      if (result?.trashed === false) {
        discarding.current = departing.current = false;
        if (active.current) {
          setBusy(false);
          setLeaving(false);
        }
        return;
      }
      if (active.current) await onDone();
    } catch (e) {
      discarding.current = false;
      departing.current = false;
      if (active.current) {
        setError((e as Error).message);
        setBusy(false);
        setLeaving(false);
      }
    }
  }
  const cancelChanged =
    JSON.stringify(form) !== original.current ||
    reason !== baseline.current.reason ||
    JSON.stringify(sources) !== JSON.stringify(baseline.current.sources) ||
    JSON.stringify(files) !== JSON.stringify(baseline.current.files);
  const changedUncertain =
    !!correction &&
    !!uncertainCorrection.current &&
    uncertainCorrection.current !== JSON.stringify({ form, sources, reason });
  const unknownCorrection = !!(uncertainCorrection.current || unknownWrite);
  const matchesOfferedSave =
    offeredSave.current?.form === latest.current &&
    offeredSave.current.extras === latestExtras.current;
  const saveLabel = finishReview
    ? forecastWarning
      ? "Save anyway and finish review"
      : "Save and finish review"
    : forecastWarning
      ? "Save anyway"
      : correction
        ? "Save"
        : "Save and add";
  const fieldErrorId = `hand-error-${draft.id}`;
  function fieldAttrs(field: string, description?: string) {
    const failed = issue?.field === field;
    return {
      "data-check-field": field,
      "aria-invalid": failed || undefined,
      "aria-describedby":
        [description, failed ? fieldErrorId : null].filter(Boolean).join(" ") || undefined,
    };
  }
  const fieldError = (field: string) =>
    issue?.field === field && (
      <small id={fieldErrorId} className="field-error" aria-hidden="true">
        {issue.message}
      </small>
    );
  const unknownSaveText =
    "Save’s result is unknown. Check the saved entry or retry Save before cancelling.";
  const entry = form?.entry;
  // Decided once, when the form opens: typing a new account must not swap the form underneath.
  if (form && !shortForm) {
    const postings = simplePostings(form);
    setShortForm({
      postings,
      // A guessed income turns back too; a repayment comes in whatever it was for.
      turnedIn:
        !!postings &&
        form.entry.postings[postings.category].account.startsWith("Income:") &&
        !["payback", "rewards"].includes(draft.pieces?.pattern || ""),
    });
  }
  const simple = !fullPostings && entry?.postings.length === 2 ? shortForm?.postings : undefined;
  const moneyIn = !!simple && entry!.postings[simple.category].amount.startsWith("-");
  const offeredAccounts = [...new Set([...newAccounts, ...createdAccounts])];
  // Every saved entry has sources and most have a number: the heading names those instead.
  const detailsFilled = !!(
    reason.trim() ||
    Object.values(entry?.extensions || {}).some((values) =>
      Object.values(values || {}).some((value) => value !== null && value !== ""),
    )
  );
  const orderNumbers = entry?.references?.["order-id"]?.length ?? 0;
  const detailsInside = [
    entry?.references?.reference && "payment reference",
    orderNumbers && plural(orderNumbers, "order number", "order numbers"),
    correction?.sources.length && plural(correction.sources.length, "source", "sources"),
  ].filter(Boolean);
  const readyToFocus = !!entry && !!correction;
  useEffect(() => {
    if (!readyToFocus) return;
    const focus = new URLSearchParams(location.search).get("focus");
    if (focus === "references") {
      const details = editor.current?.querySelector<HTMLElement>("[data-references]");
      if (details) {
        if (moreDetails.current) moreDetails.current.open = true;
        details.querySelector("input")?.focus();
      }
    } else if (focus === "date" || focus === "amount" || focus === "account") {
      const selector =
        focus === "date"
          ? '[data-check-field="entry.date"]'
          : `[data-check-field^="entry.postings."][data-check-field$=".${focus}"]`;
      editor.current
        ?.querySelector<HTMLElement>(selector + ":not([readonly]):not(:disabled)")
        ?.focus();
    } else if (focus === "notes")
      editor.current?.querySelector<HTMLTextAreaElement>('textarea[aria-label="Notes"]')?.focus();
  }, [readyToFocus]);
  // The save status below the form already gives a failed save's reason.
  const saveFailure = writeSnapshot().some(
    (write) => write.path === writePath && write.state === "failed" && error === write.reason,
  );
  return (
    <article
      className="panel draft-detail hand-finish"
      aria-label={correction ? "Edit entry" : "Finish it yourself"}
    >
      <div className="panel-header">
        {correction &&
          (finishReview && (busy || directBusy || finishingReview) ? (
            <button type="button" className="button" disabled>
              {backLabel}
            </button>
          ) : (
            <button
              type="button"
              className="button"
              onClick={() => void back()}
              disabled={busy && !submitting.current}
            >
              {backLabel}
            </button>
          ))}
        <div>
          <h2>
            {correction ? correction.before.description || "Saved entry" : "Finish it yourself"}
          </h2>
          <p>
            {correction
              ? "Saving updates this entry. It stays on its statement if it has one."
              : "Your work is kept in Queue. Nothing is recorded until you save."}
          </p>
        </div>
      </div>
      <div className="panel-body">
        {correction?.review_issue_id && correction.original_form && draft.hand_form && (
          <SuggestionBanner before={correction.original_form} after={draft.hand_form} />
        )}
        {correction?.review_issue_id && error === "Suggestion is out of date" && (
          <button type="button" className="button" onClick={() => void back()}>
            Back to review item for Explain more
          </button>
        )}
        {changedUncertain && (
          <div className="live-notice" role="status">
            <p>
              The earlier correction may already be saved. Open the saved entry and compare it
              before saving these newer edits.{" "}
              <a href={`${import.meta.env.BASE_URL}explorer/?entry=${correction!.entry_id}`}>
                Open saved entry
              </a>
            </p>
          </div>
        )}
        {staleRecovery && (
          <div className="live-notice" role="status">
            <div>
              <strong>The saved entry changed</strong>
              <p>
                Your kept edits are still below. Copy them before discarding them and starting from
                the current saved entry.
              </p>
              <div className="notice-actions">
                <button
                  type="button"
                  className="button"
                  onClick={() => {
                    const entry = latest.current?.entry;
                    if (entry)
                      void copyAndAnnounce(
                        [
                          entry.date,
                          entry.description,
                          ...entry.postings.map(
                            (posting) =>
                              `${posting.account}: ${posting.amount} ${posting.commodity}`,
                          ),
                          ...entry.notes,
                        ].join("\n"),
                        "kept entry",
                      );
                  }}
                >
                  Copy kept entry
                </button>
                <button
                  type="button"
                  className="button"
                  disabled={!remoteForm.current}
                  onClick={() => {
                    if (leaving) return;
                    setSources(correction!.sources);
                    setReason("");
                    setNotesText(null);
                    setShortForm(undefined);
                    change(remoteForm.current!, correction!.version);
                  }}
                >
                  Discard kept edits
                </button>
              </div>
            </div>
          </div>
        )}
        {draft.ledger_fix && (
          <LedgerFixNotice
            fix={draft.ledger_fix}
            busy={
              busy || directBusy || unknownWrite || !!uncertainCorrection.current || !token.current
            }
            onDiscard={() => void discard()}
          />
        )}

        {!form || !entry ? (
          <p role="status">{error ? "The form could not be opened." : "Opening the form…"}</p>
        ) : (
          <form
            ref={editor}
            noValidate
            onPointerDown={activity}
            onKeyDown={activity}
            onSubmit={(e) => {
              e.preventDefault();
              void save();
            }}
          >
            <p className="sr-only" role={issue?.message && !refusal ? "alert" : undefined}>
              {issue?.message}
            </p>
            <fieldset className="hand-fields" disabled={leaving}>
              <label>
                Date
                <input
                  aria-label="Date"
                  {...fieldAttrs("entry.date", maximum ? `hand-window-${draft.id}` : undefined)}
                  id={`hand-date-${draft.id}`}
                  type="date"
                  min={minimum}
                  max={maximum}
                  className="field"
                  value={entry.date}
                  onChange={(e) => change({ ...form, entry: { ...entry, date: e.target.value } })}
                  required
                />
                {maximum && (
                  <small id={`hand-window-${draft.id}`} className="live-hint">
                    {minimum
                      ? `${formatCalendarDate(minimum)} – ${formatCalendarDate(maximum)}`
                      : `On or before ${formatCalendarDate(maximum)}`}{" "}
                    · same-day order must stay before the closing balance
                  </small>
                )}
                {fieldError("entry.date")}
              </label>
              <label>
                Description
                <input
                  aria-label="Description"
                  {...fieldAttrs("entry.description")}
                  className="field"
                  value={entry.description}
                  onChange={(e) =>
                    change({ ...form, entry: { ...entry, description: e.target.value } })
                  }
                  required
                  maxLength={1000}
                />
                {fieldError("entry.description")}
              </label>
              {correction?.locked && (
                <p className="live-notice">
                  This entry belongs to a filed statement. Amounts, currencies, costs, posting count
                  and paying accounts are locked. Date, description, category and notes can be
                  corrected.
                </p>
              )}
              {locks
                .filter((l, i) => locks.findIndex((x) => x.account === l.account) === i)
                .map((l) => (
                  <p className="live-notice" key={l.account}>
                    Amount and paying account are locked by {balanceSource(l.source)}
                  </p>
                ))}
              {simple ? (
                <>
                  <label className="hand-amount">
                    Amount · {entry.postings[simple.payer].commodity}
                    <input
                      aria-label="Amount"
                      {...fieldAttrs(`entry.postings.${simple.category}.amount`)}
                      className="field"
                      inputMode="decimal"
                      readOnly={!!correction?.locked || locks.length > 0}
                      value={unsigned(entry.postings[simple.category].amount)}
                      onChange={(event) => {
                        const postings = entry.postings.slice();
                        setSimpleAmounts(postings, unsigned(event.target.value), moneyIn);
                        change({ ...form, entry: { ...entry, postings } });
                      }}
                      required
                    />
                    {fieldError(`entry.postings.${simple.category}.amount`)}
                  </label>
                  {(["category", "payer"] as const).map((side) => {
                    const index = simple[side];
                    const path = `entry.postings.${index}.account`;
                    return (
                      <div key={side}>
                        <AccountField
                          label={
                            side === "category" ? "Category" : moneyIn ? "Paid into" : "Paid from"
                          }
                          only={side === "category" ? "category" : "payment"}
                          hint={entry.description}
                          attributes={fieldAttrs(path)}
                          value={entry.postings[index].account}
                          readOnly={
                            (side === "payer" && !!correction?.locked) ||
                            locks.some((lock) => lock.posting === index)
                          }
                          onChange={(account, detail) => changeAccount(index, account, detail)}
                        />
                        {fieldError(path)}
                      </div>
                    );
                  })}
                  <div>
                    <button
                      type="button"
                      className="button plain"
                      onClick={() => {
                        if (!unsettledAccount(editor.current)) setFullPostings(true);
                      }}
                    >
                      Show all postings
                    </button>
                  </div>
                </>
              ) : (
                <>
                  <h3>Postings</h3>
                  <p className="live-hint">
                    Positive amounts receive money; negative amounts pay. A total cost balances a
                    foreign-currency posting.
                  </p>
                  {entry.postings.map((p, i) => {
                    const editPosting = (patch: Partial<typeof p>) => {
                      const postings = entry.postings.slice();
                      postings[i] = { ...p, ...patch };
                      return { ...form, entry: { ...entry, postings } };
                    };
                    const path = `entry.postings.${i}`;
                    const failed = issue?.field?.startsWith(path + ".") ? issue.field : null;
                    return (
                      <fieldset
                        key={i}
                        className="hand-posting"
                        data-balance-locked={locks.some((l) => l.posting === i)}
                      >
                        <legend className="sr-only">Posting {i + 1}</legend>
                        <p className="hand-posting-title" aria-hidden="true">
                          Posting {i + 1}
                        </p>
                        <AccountField
                          attributes={fieldAttrs(path + ".account")}
                          hint={entry.description}
                          value={p.account}
                          readOnly={
                            (!!correction?.locked && !!dashboard.meta.accounts[p.account]?.kind) ||
                            locks.some((l) => l.posting === i)
                          }
                          onChange={(account, detail) => changeAccount(i, account, detail)}
                        />
                        {(["amount", "commodity"] as const).map((key) => {
                          const field = path + "." + key,
                            label = key === "commodity" ? "Currency" : "Amount";
                          return (
                            <label key={key} className={`hand-${key}`}>
                              {label}
                              <input
                                aria-label={label}
                                {...fieldAttrs(field)}
                                readOnly={
                                  !!correction?.locked || locks.some((l) => l.posting === i)
                                }
                                className="field"
                                inputMode={key === "amount" ? "decimal" : undefined}
                                value={p[key]}
                                onChange={(e) => {
                                  const next = editPosting({ [key]: e.target.value });
                                  const metadata = form["account-metadata"]?.[p.account];
                                  if (key === "commodity" && metadata?.kind === "points")
                                    next["account-metadata"] = {
                                      ...next["account-metadata"],
                                      [p.account]: { ...metadata, currency: e.target.value },
                                    };
                                  change(next);
                                }}
                                required
                              />
                            </label>
                          );
                        })}
                        <button
                          type="button"
                          className="icon-button hand-remove"
                          aria-label={`Remove posting ${i + 1}`}
                          title="Remove posting"
                          disabled={
                            !!correction?.locked || locks.length > 0 || entry.postings.length <= 2
                          }
                          onClick={() =>
                            change({
                              ...form,
                              entry: {
                                ...entry,
                                postings: entry.postings.filter((_, n) => n !== i),
                              },
                            })
                          }
                        >
                          <Icon name="close" />
                        </button>
                        {failed && !failed.startsWith(path + ".cost") && fieldError(failed)}
                        <label className="hand-cost-toggle">
                          <input
                            aria-label="Total cost"
                            {...fieldAttrs(path + ".cost")}
                            type="checkbox"
                            disabled={!!correction?.locked || locks.some((l) => l.posting === i)}
                            checked={!!p.cost}
                            onChange={(e) =>
                              change(
                                editPosting({
                                  cost: e.target.checked ? { amount: "", commodity: "" } : null,
                                }),
                              )
                            }
                          />
                          Total cost
                        </label>
                        {p.cost &&
                          (["amount", "commodity"] as const).map((key) => {
                            const field = path + ".cost." + key,
                              label = key === "commodity" ? "Cost currency" : "Cost amount";
                            return (
                              <label key={key} className={`hand-cost-${key}`}>
                                {label}
                                <input
                                  aria-label={label}
                                  {...fieldAttrs(field)}
                                  readOnly={
                                    !!correction?.locked || locks.some((l) => l.posting === i)
                                  }
                                  className="field"
                                  value={p.cost![key]}
                                  onChange={(e) =>
                                    change(
                                      editPosting({ cost: { ...p.cost!, [key]: e.target.value } }),
                                    )
                                  }
                                  required
                                />
                              </label>
                            );
                          })}
                        {failed?.startsWith(path + ".cost") && fieldError(failed)}
                      </fieldset>
                    );
                  })}
                  <button
                    type="button"
                    className="button plain hand-add-posting"
                    disabled={!!correction?.locked || locks.length > 0}
                    onClick={() =>
                      change({
                        ...form,
                        entry: {
                          ...entry,
                          postings: [
                            ...entry.postings,
                            {
                              account: "",
                              amount: "",
                              commodity:
                                entry.postings[0]?.commodity ||
                                dashboard.meta.ledger.defaultCurrency,
                              cost: null,
                            },
                          ],
                        },
                      })
                    }
                  >
                    <Icon name="plus" />
                    Add posting
                  </button>
                </>
              )}
              <label>
                Notes
                <textarea
                  {...fieldAttrs("entry.notes")}
                  aria-label="Notes"
                  className="field"
                  rows={3}
                  value={notesText ?? entry.notes.join("\n")}
                  onInputCapture={(e) => {
                    capturedNotes.current = e.currentTarget.value;
                  }}
                  onInput={(e) => {
                    const text = capturedNotes.current ?? e.currentTarget.value;
                    capturedNotes.current = null;
                    setNotesText(text);
                    // Blank lines separate paragraphs and are saved as empty journal comments.
                    const notes = text ? text.split("\n") : [];
                    if (
                      notes.length !== entry.notes.length ||
                      notes.some((line, i) => line !== entry.notes[i])
                    )
                      change({ ...form, entry: { ...entry, notes } });
                  }}
                />
                {fieldError("entry.notes")}
              </label>
              <div className="hand-attachments">
                <span className="field-label" id={`attachments-${draft.id}`}>
                  Attachments
                </span>
                <div className="attach-row">
                  <button
                    type="button"
                    className="button"
                    disabled={busy}
                    aria-describedby={`attachments-${draft.id}`}
                    onClick={() => picker.current?.click()}
                  >
                    <Icon name="import" />
                    Attach files
                  </button>
                  <span className="live-hint">
                    {form["attachment-names"].length
                      ? plural(form["attachment-names"].length, "attachment")
                      : "Photos or PDFs"}
                  </span>
                </div>
                <input
                  ref={picker}
                  aria-label="Attachments"
                  className="sr-only"
                  tabIndex={-1}
                  type="file"
                  multiple
                  accept="image/jpeg,image/png,image/webp,application/pdf"
                  disabled={busy}
                  onChange={(e) => {
                    const files = Array.from(e.target.files || []);
                    setBusy(true);
                    void (async () => {
                      let result = draft;
                      for (const file of files)
                        result = await upload(
                          draft.id,
                          file,
                          () => {},
                          undefined,
                          crypto.randomUUID().replaceAll("-", ""),
                          token.current,
                        );
                      setFiles(result.files);
                      change({
                        ...latest.current!,
                        "attachment-names": result.files.map((f) =>
                          f.original_name.replace(/\.[^.]+$/, ""),
                        ),
                      });
                    })()
                      .catch((e) => setError(e.message))
                      .finally(() => setBusy(false));
                    e.target.value = "";
                  }}
                />
                {!!files.length && (
                  <ul className="filed-evidence">
                    {files.map((file, i) => (
                      <li key={file.id}>
                        <a href={fileUrl(draft.id, file.id)} target="_blank" rel="noopener">
                          {file.original_name}
                        </a>
                        <button
                          className="button plain"
                          type="button"
                          disabled={busy}
                          onClick={() => {
                            setBusy(true);
                            void api
                              .remove(draft.id, file.id, token.current)
                              .then((result) => {
                                setFiles(result.files);
                                change({
                                  ...latest.current!,
                                  "attachment-names": latest.current!["attachment-names"].filter(
                                    (_, n) => n !== i,
                                  ),
                                });
                              })
                              .catch((e) => setError(e.message))
                              .finally(() => setBusy(false));
                          }}
                          aria-label={`Remove ${file.original_name}`}
                        >
                          Remove
                        </button>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
              {(entry.extensions || correction) && (
                <details
                  className="hand-more-details"
                  ref={moreDetails}
                  open={moreOpen ?? detailsFilled}
                  onToggle={(event) => setMoreOpen(event.currentTarget.open)}
                >
                  <summary>
                    <span>More details</span>
                    {detailsInside.length > 0 && <small> · {detailsInside.join(", ")}</small>}
                  </summary>
                  <div className="hand-attachments">
                    {entry.extensions && (
                      <ExtensionFields
                        fieldAttrs={fieldAttrs}
                        fieldError={fieldError}
                        idPrefix={`hand-${draft.id}`}
                        value={entry.extensions}
                        onChange={(extensions) =>
                          change({ ...form, entry: { ...entry, extensions } })
                        }
                      />
                    )}
                    {correction?.original_form && (
                      <ReceiptIdentifiers
                        value={entry.references}
                        notes={entry.notes}
                        original={correction.original_form.entry.references}
                        hasEvidence={sources.length > 0}
                        onChange={(references) =>
                          change({ ...form, entry: { ...entry, references } })
                        }
                      />
                    )}
                    {correction && (
                      <>
                        <label>
                          Reason (optional)
                          <textarea
                            className="field"
                            maxLength={10000}
                            value={reason}
                            onChange={(e) => {
                              setReason(e.target.value);
                              setBaseVersion(baseVersion);
                              clearCheck();
                            }}
                          />
                        </label>
                        {correction.sources.length > 0 && (
                          <section aria-label="Saved sources">
                            <h3>Sources</h3>
                            {correction.sources.map((source) => (
                              <label key={source}>
                                <input
                                  aria-label={source}
                                  {...fieldAttrs("sources." + source)}
                                  type="checkbox"
                                  checked={sources.includes(source)}
                                  onChange={(e) => {
                                    setSources(
                                      e.target.checked
                                        ? [...sources, source]
                                        : sources.filter((s) => s !== source),
                                    );
                                    setBaseVersion(baseVersion);
                                    clearCheck();
                                  }}
                                />
                                {source}
                                {fieldError("sources." + source)}
                              </label>
                            ))}
                          </section>
                        )}
                      </>
                    )}
                  </div>
                </details>
              )}
              {correction &&
                !issue?.unchanged &&
                !cancelChanged &&
                !["ready", "resolved"].includes(draft.ledger_fix?.state || "") && (
                  <p role="status">No changes yet</p>
                )}
              {issue && !issue.field && !refusal && (
                <p
                  className={
                    issue.unchanged ? "live-hint hand-form-error" : "live-error hand-form-error"
                  }
                  tabIndex={-1}
                >
                  {issue.message}
                </p>
              )}
              {!!offeredAccounts.length && (
                <section
                  className="hand-account-consent"
                  aria-label="These accounts will be created"
                >
                  <h3>These accounts will be created</h3>
                  {offeredAccounts.map((account) => {
                    const field = `account-metadata.${account}.kind`;
                    return (
                      <div key={account}>
                        {!["Expenses", "Income", "Equity"].includes(account.split(":")[0]) && (
                          <label>
                            Kind for {account}
                            <select
                              aria-label={`Kind for ${account}`}
                              {...fieldAttrs(field)}
                              className="field"
                              value={form["account-metadata"]?.[account]?.kind || ""}
                              onChange={(e) => {
                                const kind = e.target.value,
                                  metadata = { ...form["account-metadata"] };
                                if (kind)
                                  metadata[account] = {
                                    kind,
                                    currency:
                                      entry.postings.find((p) => p.account === account)
                                        ?.commodity || dashboard.meta.ledger.defaultCurrency,
                                  };
                                else delete metadata[account];
                                change({ ...form, "account-metadata": metadata });
                              }}
                            >
                              <option value="">Choose a kind if needed</option>
                              {[
                                "bank",
                                "card",
                                "cash",
                                "wallet",
                                "loan",
                                "investment",
                                "person",
                                "points",
                              ].map((kind) => (
                                <option key={kind}>{kind}</option>
                              ))}
                            </select>
                            {fieldError(field)}
                          </label>
                        )}
                        {createdAccounts.includes(account) ? (
                          <p>{account}</p>
                        ) : (
                          <label className="hand-create-account">
                            <input
                              type="checkbox"
                              data-consent
                              checked={ticks.includes(account)}
                              onChange={(e) =>
                                setTicks(
                                  e.target.checked
                                    ? [...ticks, account]
                                    : ticks.filter((value) => value !== account),
                                )
                              }
                            />
                            Create {account}
                          </label>
                        )}
                      </div>
                    );
                  })}
                </section>
              )}
              {forecastWarning && (
                <div role="alert" className="hand-form-error">
                  <strong>
                    {forecastWarning.status === "dropped"
                      ? "This will unlink the payment"
                      : "This will move the next payment earlier"}
                  </strong>
                  <p>
                    {forecastWarning.description} · Next due {dayLabel(forecastWarning.next_due)}
                    {forecastWarning.previous !== forecastWarning.next_due &&
                      ` (previously ${dayLabel(forecastWarning.previous)})`}
                    . This payment may appear in the forecast again. Check the rule before saving.
                  </p>
                </div>
              )}
              <footer className="detail-footer">
                <button
                  type="button"
                  className="button"
                  onClick={() =>
                    correction && !saved.current
                      ? cancelChanged
                        ? setConfirmCancel(true)
                        : void cancel()
                      : void back()
                  }
                  disabled={
                    correction
                      ? busy ||
                        directBusy ||
                        unknownWrite ||
                        !!uncertainCorrection.current ||
                        !token.current
                      : busy && !submitting.current
                  }
                >
                  {correction ? (cancelling.current ? "Cancelling…" : "Cancel") : backLabel}
                </button>
                <span className="footer-actions">
                  <button
                    type="submit"
                    className="button primary"
                    disabled={
                      busy ||
                      directBusy ||
                      saved.current ||
                      staleRecovery ||
                      changedUncertain ||
                      (unknownWrite && !matchesOfferedSave) ||
                      !token.current
                    }
                  >
                    <PendingLabel
                      pending={(busy || directBusy) && !cancelling.current}
                      text={error ? "Retry" : undefined}
                    >
                      {saveLabel}
                    </PendingLabel>
                  </button>
                </span>
              </footer>
            </fieldset>
          </form>
        )}
        {correction && (
          <div className="action-error-slot hand-save-status">
            <p className="correction-save-sizer" aria-hidden={true}>
              {unknownSaveText}
            </p>
            <p role="status" aria-live="polite">
              {unknownCorrection ? unknownSaveText : ""}
            </p>
            <ErrorText className="live-error">{error}</ErrorText>
          </div>
        )}
        {!correction && !saveFailure && <ErrorText className="live-error">{error}</ErrorText>}
        {refusal && (
          <BalanceNotice refusal={refusal}>
            <button
              type="button"
              className="button"
              disabled={busy}
              onClick={() => {
                setRefusal(undefined);
                document.getElementById(`hand-date-${draft.id}`)?.focus();
              }}
            >
              Change account or date
            </button>
            <button type="button" className="button" disabled={busy} onClick={() => void back()}>
              Keep in Queue
            </button>
            <button
              type="button"
              className="button destructive"
              disabled={busy || directBusy || unknownWrite}
              onClick={() => void discard()}
            >
              Discard
            </button>
          </BalanceNotice>
        )}
        {confirmCancel && (
          <Dialog
            title="Discard changes?"
            labelId="cancel-edit-title"
            role="alertdialog"
            onClose={() => {
              if (!cancelling.current) setConfirmCancel(false);
            }}
            initialFocus=".keep-editing"
          >
            <div className="alert-body">
              <p>Your unsaved changes will be discarded.</p>
            </div>
            <div className="alert-actions hand-cancel-actions">
              <button
                type="button"
                className="button keep-editing"
                disabled={busy}
                onClick={() => setConfirmCancel(false)}
              >
                Keep editing
              </button>
              <button
                type="button"
                className="button destructive"
                disabled={busy}
                onClick={() => void cancel()}
              >
                Discard changes
              </button>
            </div>
          </Dialog>
        )}
        <ActionFeedback
          notice={checkingSave ? "Accepted. Checking…" : undefined}
          retryAllowed={!changedUncertain && !busy && (matchesOfferedSave || !offeredSave.current)}
          scope="entry"
          path={writePath}
        />
        {!form && (
          <button className="button" onClick={() => void onDone()}>
            {backLabel}
          </button>
        )}
      </div>
    </article>
  );
}
