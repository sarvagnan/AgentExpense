import { canUseForPayment, useAddInterpretation, type FileChoice } from "./add-intake";
import { rememberResults } from "./add-visit";
import type { StatementSession } from "./statements-api";
import { clientTime, localDate } from "../date-time";
import { dashboard } from "../data";
import { useDeferredValue, useEffect, useMemo, useRef, useState } from "react";
import { fetchAddPatterns } from "./add-patterns";
import { announce } from "../ui";
import {
  json,
  api,
  isRemoved,
  isRemovalPending,
  ApiError,
  staleRuleCard,
  DAY_CHANGED,
  request,
  requestWithStage,
  upload,
  type AddPage,
  type Attachment,
  type Draft,
} from "./api";
import { buildDraftPieces, buildSentence, type PatternData } from "./builder";
import { readTabStored, writeTabStored, findRecoveryDraft, restorePieceEdits } from "./persistence";
import { draftsChanged } from "./use-drafts";
const KEY = "ledger-add-v1";
type UsualRequest = {
  rule_id: string;
  version?: string;
  stamp?: string;
  date: string;
  amount?: string;
  update_rule?: boolean;
  account?: string;
  remember_account?: boolean;
  another_anyway?: boolean;
  amount_anyway?: boolean;
  bill_only?: boolean;
  pay_by?: string;
};
type Recovery = {
  updatedAt?: number;
  id: string | null;
  text: string;
  edits: Record<string, string>;
  declined_rules?: string[];
  fileChoices?: Record<string, FileChoice>;
  uploads?: { key: string; name: string; error: string; cancelled?: boolean }[];
  /** The page that kept these words, whether the server had them, and the words and choices it sent last. */
  page?: AddPage & { saved: boolean; sent?: string };
};
export type Pending = {
  key: string;
  name: string;
  file?: File;
  progress: number;
  error: string;
  busy: boolean;
  cancelled?: boolean;
  controller?: AbortController;
};
const blank = (): Recovery => ({ id: null, text: "", edits: {}, declined_rules: [] });
function recover(): Recovery {
  const x = readTabStored<Recovery>(KEY);
  return x &&
    typeof x.text === "string" &&
    (!x.id || /^[a-f0-9]{32}$/.test(x.id)) &&
    (!x.declined_rules ||
      (Array.isArray(x.declined_rules) &&
        x.declined_rules.every((v) => typeof v === "string" && /^[a-f0-9]{16}$/.test(v)))) &&
    x.edits &&
    typeof x.edits === "object" &&
    Object.values(x.edits).every((v) => typeof v === "string")
    ? x
    : blank();
}
const fingerprint = (f: Recovery) =>
  JSON.stringify([f.text, f.edits, f.declined_rules || [], f.fileChoices || {}]);
type UsualPayload = UsualRequest &
  ReturnType<typeof clientTime> & {
    file_kinds: Record<string, "receipt">;
    page: AddPage;
  };
type UsualAttempt = { id: string; signature: string; body: UsualPayload; submitted: Recovery };
const EMPTY: PatternData = { people: [] };
/** This open page. */
const tab = crypto.randomUUID().replaceAll("-", "");
const editsKey = (edits: Record<string, string> = {}) =>
  JSON.stringify(Object.entries(edits).sort());
/** An item's words with the choices made for them. */
const wordsKey = (text: string, pieces: Parameters<typeof restorePieceEdits>[0]) =>
  JSON.stringify([text, editsKey(restorePieceEdits(pieces))]);
const SENT = "The earlier words were already sent.",
  CHANGED = "This item was changed in another tab.",
  APART = "The words here are now a separate item.";
const movedOn = (e: unknown) => e instanceof ApiError && !!e.otherPage;
/** Mounted across routes so requests, File objects and recovery outlive Add's page. */
export function useComposer(active: boolean) {
  const [form, setForm] = useState(recover),
    [draft, setDraft] = useState<Draft | null>(null),
    [patterns, setPatterns] = useState(EMPTY);
  const [pending, setPending] = useState<Pending[]>(() =>
    (form.uploads || []).map((p) => ({
      ...p,
      progress: 0,
      busy: false,
      error: p.error || "Upload interrupted. Choose this file again.",
    })),
  );
  const [localOK, setLocalOK] = useState(true),
    [synced, setSynced] = useState(() => (form.page?.saved ? fingerprint(form) : "")),
    [syncError, setSyncError] = useState("");
  const [patternError, setPatternError] = useState(""),
    [error, setError] = useState(""),
    [notice, setNotice] = useState(""),
    [saving, setSaving] = useState(false),
    [savingStage, setSavingStage] = useState(""),
    [lastSavedId, setLastSavedId] = useState(""),
    [recovering, setRecovering] = useState(!!form.id);
  const [passwords, setPasswords] = useState<Record<string, string>>({});
  const interpretation = useAddInterpretation(
    form.id,
    form.text,
    draft?.files.map((f) => f.id).join(",") || "",
    form.fileChoices || {},
    passwords,
    active && !recovering,
    saving,
  );
  const current = useRef(form),
    draftRef = useRef(draft),
    syncedRef = useRef(synced),
    lastPatched = useRef<{
      id: string;
      pieces: string;
      declined_rules: string;
      file_choices: string;
    } | null>(null),
    uploads = useRef(pending),
    creation = useRef<Promise<Draft> | null>(null),
    syncing = useRef<Promise<void> | null>(null),
    savingRef = useRef(false),
    generation = useRef(0),
    fileRequest = useRef(0),
    removalEpoch = useRef(0),
    restoration = useRef<Promise<void> | null>(null);
  // Two open pages can hold one unfinished item. The server refuses a page that has not
  // seen the other's newer words, and `settle` decides what happens to the words here.
  const earlier = useRef(form.page),
    seen = useRef(form.page?.seen),
    sentWords = useRef(form.page?.sent);
  const page = (): AddPage => ({ tab, seen: seen.current });
  // A save whose reply a reload cut off is still this page's: the words and
  // choices are the ones it sent.
  const mine = (d: Draft) =>
    !d.edited_by ||
    d.edited_by === tab ||
    (d.edited_by === earlier.current?.tab && wordsKey(d.text, d.pieces) === earlier.current.sent);
  /** The server took a change of this page. */
  function took(d: Draft) {
    if (d.updated_at && d.updated_at > (seen.current || "")) seen.current = d.updated_at;
    return d;
  }
  function sending(...words: Parameters<typeof wordsKey>) {
    sentWords.current = wordsKey(...words);
    persist();
  }
  current.current = form;
  draftRef.current = draft;
  syncedRef.current = synced;
  uploads.current = pending;
  function setDraftNow(next: Draft | null | ((old: Draft | null) => Draft | null)) {
    const value = typeof next === "function" ? next(draftRef.current) : next;
    draftRef.current = value;
    if (!value) lastPatched.current = null;
    setDraft(value);
  }
  function setSyncedNow(value: string) {
    syncedRef.current = value;
    setSynced(value);
  }
  const { accounts, ledger } = dashboard.meta;
  const patternData = useMemo(
    () => ({ ...patterns, extensions: ledger.extensions, payments: accounts }),
    [patterns, ledger.extensions, accounts],
  );
  const previewText = useDeferredValue(form.text),
    hasFiles = !!draft?.files.length;
  const sentence = useMemo(
    () => buildSentence(previewText, patternData, form.edits, hasFiles),
    [previewText, patternData, form.edits, hasFiles],
  );
  // After midnight "today" is the new day. A date from the words or a choice stays.
  const today = localDate(),
    date = sentence.fields.date;
  const built = useMemo(
    () =>
      date?.source === "usual" && date.value !== today
        ? { ...sentence, fields: { ...sentence.fields, date: { ...date, value: today } } }
        : sentence,
    [sentence, date, today],
  );
  function pieces(value: Recovery, files: boolean) {
    return buildDraftPieces(value.text, patterns, dashboard.meta, value.edits, files);
  }
  const localTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  function persist(next = current.current, items = uploads.current) {
    if (localTimer.current !== null) {
      clearTimeout(localTimer.current);
      localTimer.current = null;
    }
    const ok = writeTabStored(KEY, {
      ...next,
      uploads: items.map((p) => ({
        key: p.key,
        name: p.name,
        error: p.error,
        cancelled: p.cancelled,
      })),
      page: { ...page(), saved: fingerprint(next) === syncedRef.current, sent: sentWords.current },
    });
    setLocalOK(ok);
    return ok;
  }
  /** Pass a function to change fields: a form drawn before a save replied can lack the draft's id. */
  function update(change: Recovery | ((form: Recovery) => Recovery), deferLocal = false) {
    const previous = current.current;
    let next = typeof change === "function" ? change(previous) : change;
    if (next.text !== previous.text && (!next.id || next.id !== previous.id)) setDirectPath(null);
    if (
      next.id &&
      (isRemovalPending(next.id) ||
        (next.id === usualRetry.current?.id &&
          fingerprint(next) !== fingerprint(usualRetry.current.submitted)))
    ) {
      next = { ...next, id: null };
      setDraftNow(null);
      setSyncedNow("");
      setDirectPath(null);
    }
    if (next.id && next.id === previous.id && next.declined_rules !== previous.declined_rules) {
      next = {
        ...next,
        declined_rules: [
          ...new Set([...(previous.declined_rules || []), ...(next.declined_rules || [])]),
        ],
      };
    }
    if (
      next.text !== previous.text ||
      JSON.stringify(next.edits) !== JSON.stringify(previous.edits) ||
      JSON.stringify(next.declined_rules) !== JSON.stringify(previous.declined_rules) ||
      next.fileChoices !== previous.fileChoices
    ) {
      next = { ...next, updatedAt: Math.max(Date.now(), (previous.updatedAt || 0) + 1) };
    }
    current.current = next;
    setForm(next);
    if (!deferLocal) persist(next);
    else if (localTimer.current === null) localTimer.current = setTimeout(() => persist(), 0);
  }
  const sameWords = (d: Draft, value: Recovery) =>
    wordsKey(d.text, d.pieces) === wordsKey(value.text, pieces(value, !!d.files.length));
  /** The words here become an item of their own. Files already in the other item stay there. */
  function separate(why: string) {
    const files = !!draftRef.current?.files.length;
    update({ ...current.current, id: null, fileChoices: {} });
    setDraftNow(null);
    setPasswords({});
    setSyncedNow("");
    setSyncError("");
    seen.current = undefined;
    setNotice(
      `${why} ${APART}${files ? " Its files stayed with it. Attach them here again if you need them." : ""}`,
    );
  }
  /** After another page, or a lost reply, moved this item on: the same words are already sent
   * or carry on here, and other words become an item of their own. */
  function settle(d: Draft, value: Recovery): "sent" | "open" | "apart" {
    const sent = d.state !== "editing" || !!d.intake_complete,
      same = sameWords(d, value);
    if (same && sent) return "sent";
    if (same || (!sent && (mine(d) || d.updated_at === seen.current))) {
      seen.current = d.updated_at;
      lastPatched.current = null;
      if (current.current.id === d.id) setDraftNow(d);
      return "open";
    }
    separate(sent ? SENT : CHANGED);
    return "apart";
  }
  function changeUploads(fn: (xs: Pending[]) => Pending[]) {
    const next = fn(uploads.current);
    uploads.current = next;
    setPending(next);
    persist(current.current, next);
  }
  useEffect(() => {
    if (!active) return;
    let alive = true;
    void fetchAddPatterns().then(
      (x) => {
        if (alive) setPatterns(x);
      },
      () => {
        if (alive)
          setPatternError(
            "History suggestions are unavailable. You can still describe the expense.",
          );
      },
    );
    return () => {
      alive = false;
    };
  }, [active]);
  async function ensureDraft(): Promise<Draft> {
    await restoration.current;
    const draftId = current.current.id;
    if (draftId) {
      const cached = draftRef.current;
      if (
        cached &&
        cached.id === draftId &&
        cached.state === "editing" &&
        !cached.trashed_at &&
        !isRemoved(draftId)
      )
        return cached;
      const d = await api.get(draftId);
      if (d.trashed_at) {
        if (current.current.id === d.id && !sameWords(d, current.current)) {
          separate("The earlier item moved to Trash.");
          return ensureDraft();
        }
        forgetDiscarded(d.id);
        throw Error("This item moved to Trash.");
      }
      if (current.current.id === d.id) setDraftNow(d);
      return d;
    }
    const value = current.current;
    if (!creation.current) {
      const createdPieces = pieces(value, hasFiles);
      sending(value.text, createdPieces);
      creation.current = api
        .create(value.text, createdPieces, value.updatedAt || 0, value.declined_rules, page())
        .then((d) => {
          took(d);
          update({ ...current.current, id: d.id });
          setDraftNow(d);
          lastPatched.current = {
            id: d.id,
            pieces: JSON.stringify(createdPieces),
            declined_rules: JSON.stringify(d.declined_rules ?? value.declined_rules ?? []),
            file_choices: JSON.stringify(d.file_choices || {}),
          };
          if (!Object.keys(value.fileChoices || {}).length && Boolean(d.files?.length) === hasFiles)
            setSyncedNow(fingerprint(value));
          draftsChanged();
          return d;
        })
        .finally(() => {
          creation.current = null;
        });
    }
    return creation.current;
  }
  async function patchDraft(d: Draft, copy: Recovery) {
    const prev = lastPatched.current?.id === d.id ? lastPatched.current : null;
    const nextPieces = pieces(copy, !!d.files.length);
    const piecesKey = JSON.stringify(nextPieces);
    const sendPieces = prev && prev.pieces === piecesKey ? undefined : nextPieces;
    const declined = copy.declined_rules || [];
    const declinedKey = JSON.stringify(declined);
    const sendDeclined =
      declined.length && (!prev || prev.declined_rules !== declinedKey) ? declined : undefined;
    const choices = copy.fileChoices || {};
    const choicesKey = JSON.stringify(choices);
    const prevChoices = prev ? prev.file_choices : JSON.stringify(d.file_choices || {});
    const sendChoices =
      choicesKey !== prevChoices && (Object.keys(choices).length > 0 || prevChoices !== "{}")
        ? choices
        : undefined;
    sending(copy.text, nextPieces);
    const saved = await api.edit(
      d.id,
      copy.text,
      sendPieces,
      copy.updatedAt || 0,
      sendDeclined,
      sendChoices,
      page(),
    );
    took(saved);
    lastPatched.current = {
      id: d.id,
      pieces: piecesKey,
      declined_rules: JSON.stringify(saved.declined_rules ?? declined),
      file_choices: choicesKey,
    };
    return saved;
  }
  async function sync() {
    await restoration.current;
    if (savingRef.current) return;
    if (syncing.current) return syncing.current;
    if (!current.current.id && !current.current.text.trim()) return;
    if (current.current.id && usualRetry.current?.id === current.current.id) return;
    if (
      current.current.id &&
      fingerprint(current.current) === syncedRef.current &&
      lastPatched.current?.id === current.current.id
    )
      return;
    const run = generation.current;
    let again = false;
    syncing.current = (async () => {
      try {
        const d = await ensureDraft();
        // A retry or newer composer may take ownership while the draft read is in flight.
        // Its words must never be written back to the earlier payment. A failed usual
        // request also owns its submitted draft until its explicit Retry completes.
        if (
          run !== generation.current ||
          savingRef.current ||
          current.current.id !== d.id ||
          usualRetry.current?.id === d.id
        )
          return;
        if (d.state !== "editing") {
          settle(d, current.current);
          return;
        }
        if (
          fingerprint(current.current) === syncedRef.current &&
          lastPatched.current?.id === d.id
        ) {
          setSyncError("");
          return;
        }
        let copy: Recovery;
        do {
          copy = current.current;
          // oxlint-disable-next-line no-await-in-loop -- Serialize autosave edits.
          const saved = await patchDraft(d, copy);
          if (isRemoved(d.id) || current.current.id !== d.id) return;
          if (
            saved.declined_rules?.some(
              (ruleId) => !current.current.declined_rules?.includes(ruleId),
            )
          )
            update({ ...current.current, declined_rules: saved.declined_rules });
          setSyncedNow(fingerprint(copy));
          persist();
          setSyncError("");
          setDraftNow((old) => (old?.id === saved.id ? { ...saved, files: old.files } : saved));
        } while (fingerprint(copy) !== fingerprint(current.current) && !savingRef.current);
      } catch (e) {
        if (movedOn(e)) {
          const id = current.current.id,
            d = id && (await api.get(id).catch(() => null));
          // Words that are already sent wait for Continue, or for the next change to them.
          if (d && current.current.id === id) again = settle(d, current.current) === "open";
        } else if (run === generation.current && (e as Error).name !== "AbortError")
          setSyncError(`Could not save to Queue. ${(e as Error).message}`);
      } finally {
        syncing.current = null;
        if (again) void sync();
      }
    })();
    return syncing.current;
  }
  useEffect(() => {
    if (recovering || saving) return;
    const timer = setTimeout(() => void sync(), 350);
    return () => clearTimeout(timer);
  }, [
    form.text,
    form.edits,
    form.id,
    form.declined_rules,
    form.fileChoices,
    patterns,
    recovering,
    saving,
  ]);
  function restore(requested?: string | null): Promise<void> {
    if (restoration.current)
      return restoration.current.then(() =>
        requested && requested !== current.current.id ? restore(requested) : undefined,
      );
    const task = restoreSnapshot(requested).finally(() => {
      restoration.current = null;
    });
    restoration.current = task;
    return task;
  }
  async function restoreSnapshot(requested?: string | null): Promise<void> {
    const run = ++generation.current,
      started = current.current,
      unsaved =
        !!(started.text.trim() || Object.keys(started.edits).length) &&
        fingerprint(started) !== syncedRef.current;
    let id = requested || current.current.id;
    try {
      if (!id) {
        const list = await api.list();
        if (run !== generation.current || current.current.id || current.current !== started) return;
        id = findRecoveryDraft(current.current, list)?.id || null;
      }
      if (!id) return;
      setRecovering(true);
      const ticket = ++fileRequest.current;
      const d = await api.get(id);
      if (run !== generation.current) return;
      const edited = current.current !== started;
      if (d.state === "editing" && !d.intake_complete && !d.trashed_at) {
        // Words typed while this loaded never replace the ones that wait in the item.
        if (edited && !current.current.id && d.text.trim() && !sameWords(d, current.current))
          return;
        if (
          !edited &&
          unsaved &&
          !mine(d) &&
          d.updated_at !== seen.current &&
          !sameWords(d, started)
        ) {
          if (started.id === id) separate(CHANGED);
          return;
        }
        if (!edited || mine(d) || !started.id) seen.current = d.updated_at;
        if (edited && !current.current.id && (!started.id || started.id === id))
          update({
            ...current.current,
            id,
            fileChoices: current.current.fileChoices ?? d.file_choices,
          });
        if (
          (ticket === fileRequest.current && current.current.id === id) ||
          (!edited && ticket === fileRequest.current)
        )
          setDraftNow(d);
        lastPatched.current = {
          id,
          pieces: JSON.stringify(d.pieces ?? null),
          declined_rules: JSON.stringify(d.declined_rules || []),
          file_choices: JSON.stringify(d.file_choices || {}),
        };
        if (
          !edited &&
          (id !== current.current.id ||
            (d.client_updated_at || 0) > (current.current.updatedAt || 0) ||
            (!current.current.text && !Object.keys(current.current.edits).length))
        ) {
          const next = {
            id,
            updatedAt: d.client_updated_at || 0,
            text: d.text,
            edits: restorePieceEdits(d.pieces),
            fileChoices: d.file_choices ?? (started.id === id ? started.fileChoices : undefined),
            declined_rules: d.declined_rules || [],
          };
          current.current = next;
          setForm(next);
          persist(next);
          setSyncedNow(fingerprint(next));
        }
        if (d.declined_rules?.some((id) => !current.current.declined_rules?.includes(id)))
          update({
            ...current.current,
            declined_rules: [
              ...new Set([...(current.current.declined_rules || []), ...d.declined_rules]),
            ],
          });
        changeUploads((xs) => xs.filter((p) => !d.files.some((f) => f.id === p.key)));
      } else {
        if (d.result) rememberResults([{ id: d.id, type: "draft" }]);
        if (d.intake_result)
          rememberResults(
            [
              ...d.intake_result.statements.map((s) => ({ id: s.id, type: "statement" as const })),
              ...d.intake_result.drafts.map((x) => ({ id: x.id, type: "draft" as const })),
            ].reverse(),
          );
        if (unsaved && current.current === started && !sameWords(d, started)) {
          if (started.id === id) separate(d.trashed_at ? "The earlier item moved to Trash." : SENT);
          return;
        }
        if (!requested && current.current === started) {
          const list = await api.list();
          if (run !== generation.current) return;
          if (current.current === started) {
            const latest = findRecoveryDraft(started, list);
            if (latest && latest.id !== id) return restoreSnapshot(latest.id);
          }
        }
        if (current.current === started) {
          update(blank());
          setDraftNow(null);
          setSyncedNow("");
        } else if (current.current.id === id) {
          update({ ...current.current, id: null });
          setDraftNow(null);
          setSyncedNow("");
        }
      }
    } catch (e) {
      if (run !== generation.current) return;
      if (e instanceof ApiError && e.status === 404) {
        if (!requested && current.current === started) {
          const list = await api.list().catch(() => []);
          if (run !== generation.current) return;
          if (current.current === started) {
            const latest = findRecoveryDraft(started, list);
            if (latest) return restoreSnapshot(latest.id);
          }
        }
        if (current.current.id === id) {
          update({ ...current.current, id: null });
          setDraftNow(null);
          setSyncedNow("");
        }
        setError(
          "Your previous item is no longer available. Your words are kept; choose any files again.",
        );
      } else if (id) setSyncError(`Could not restore Queue. ${(e as Error).message}`);
    } finally {
      if (run === generation.current) setRecovering(false);
    }
  }
  async function refreshFiles(id: string) {
    const ticket = ++fileRequest.current;
    const d = await api.get(id);
    if (current.current.id === id && ticket === fileRequest.current) setDraftNow(d);
    draftsChanged();
  }
  function applyFileReply(id: string, ticket: number, updated: Draft) {
    if (current.current.id === id && ticket === fileRequest.current) setDraftNow(updated);
    draftsChanged();
  }
  function applyUploadedDraft(id: string, updated: Draft) {
    if (current.current.id === id)
      setDraftNow((old) => {
        if (!old || old.id !== updated.id) return updated;
        if (updated.updated_at && old.updated_at) {
          if (updated.updated_at < old.updated_at) return old;
          if (updated.updated_at === old.updated_at && updated.files.length < old.files.length)
            return old;
          return updated;
        }
        return updated.files.length >= old.files.length ? updated : old;
      });
    draftsChanged();
  }
  // Three requests keep uploads moving without starting the two-minute XHR clock
  // for every waiting file. The server serializes staging under the draft mutex.
  const uploadQueue = useRef<{ item: Pending; target: Promise<Draft> }[]>([]),
    activeUploads = useRef(0);
  function pumpUploads() {
    while (activeUploads.current < 3 && uploadQueue.current.length) {
      const { item, target } = uploadQueue.current.shift()!;
      if (item.controller?.signal.aborted) continue;
      activeUploads.current++;
      void sendFile(item, target).finally(() => {
        activeUploads.current--;
        pumpUploads();
      });
    }
  }
  async function sendFile(item: Pending, target: Promise<Draft>, retried = false): Promise<void> {
    changeUploads((xs) =>
      xs.map((p) => (p.key === item.key ? { ...p, busy: true, error: "" } : p)),
    );
    try {
      const d = await target;
      if (item.controller?.signal.aborted) return;
      const epoch = removalEpoch.current;
      const uploaded = await upload(
        d.id,
        item.file!,
        (progress) =>
          changeUploads((xs) => xs.map((p) => (p.key === item.key ? { ...p, progress } : p))),
        item.controller?.signal,
        item.key,
        undefined,
        page(),
      );
      took(uploaded);
      if (item.controller?.signal.aborted) {
        const ticket = ++fileRequest.current;
        removalEpoch.current++;
        applyFileReply(d.id, ticket, await api.cancelUpload(d.id, item.key));
      } else {
        const racedWithRemoval =
          removalEpoch.current !== epoch &&
          (!uploaded.updated_at ||
            !draftRef.current?.updated_at ||
            uploaded.updated_at <= draftRef.current.updated_at);
        if (racedWithRemoval) await refreshFiles(d.id);
        else applyUploadedDraft(d.id, uploaded);
      }
      changeUploads((xs) => xs.filter((p) => p.key !== item.key));
    } catch (e) {
      if (movedOn(e) && !retried && !item.controller?.signal.aborted) {
        const { id } = await target;
        const d = current.current.id === id && (await api.get(id).catch(() => null));
        // A sent item takes no more files, so this file starts another one with the words here.
        if (d && current.current.id === id && settle(d, current.current) === "sent") separate(SENT);
        return sendFile(item, ensureDraft(), true);
      }
      if (!item.controller?.signal.aborted)
        changeUploads((xs) =>
          xs.map((p) =>
            p.key === item.key ? { ...p, busy: false, error: (e as Error).message } : p,
          ),
        );
    }
  }
  function pick(files: File[]) {
    if (savingRef.current || recovering) return;
    const items = files.map((file) => ({
      key: crypto.randomUUID().replaceAll("-", ""),
      name: file.name,
      file,
      progress: 0,
      error: "",
      busy: true,
      controller: new AbortController(),
    }));
    changeUploads((xs) => [...xs, ...items]);
    if (items.length) {
      const target = ensureDraft();
      uploadQueue.current.push(...items.map((item) => ({ item, target })));
      pumpUploads();
    }
  }
  async function cancel(item: Pending) {
    item.cancelled = true;
    item.controller?.abort();
    changeUploads((xs) =>
      xs.map((p) => (p.key === item.key ? { ...p, busy: true, cancelled: true } : p)),
    );
    try {
      const d = await ensureDraft();
      const ticket = ++fileRequest.current;
      removalEpoch.current++;
      applyFileReply(d.id, ticket, await api.cancelUpload(d.id, item.key));
      changeUploads((xs) => xs.filter((p) => p.key !== item.key));
    } catch (e) {
      changeUploads((xs) =>
        xs.map((p) =>
          p.key === item.key
            ? {
                ...p,
                busy: false,
                error: `Could not confirm cancellation. ${(e as Error).message}`,
              }
            : p,
        ),
      );
    }
  }
  function retry(item: Pending) {
    if (item.cancelled) {
      void cancel(item);
      return;
    }
    if (!item.file) return;
    changeUploads((xs) => xs.filter((p) => p.key !== item.key));
    pick([item.file]);
  }
  const removeQueues = useRef<Map<string, Promise<void>>>(new Map());
  function remove(file: Attachment) {
    const id = current.current.id;
    if (!id) return Promise.resolve();
    const prev = removeQueues.current.get(id) ?? Promise.resolve();
    const mutation = prev.then(async () => {
      if (current.current.id !== id) return;
      const ticket = ++fileRequest.current;
      removalEpoch.current++;
      const updated = await api.remove(id, file.id, undefined, page()).catch(async (e) => {
        if (movedOn(e)) settle(await api.get(id), current.current);
        throw e;
      });
      took(updated);
      if (current.current.id === id && current.current.fileChoices?.[file.id]) {
        const fileChoices = { ...current.current.fileChoices };
        delete fileChoices[file.id];
        update({ ...current.current, fileChoices }, true);
      }
      applyFileReply(id, ticket, updated);
    });
    const cleanup = mutation
      .then(
        () => {},
        () => {},
      )
      .then(() => {
        if (removeQueues.current.get(id) === cleanup) removeQueues.current.delete(id);
      });
    removeQueues.current.set(id, cleanup);
    return mutation;
  }
  // The usual-payment card on show: a fixed card offers Add as usual first; a varying card needs a choice before anything is sent.
  const [directPath, setDirectPath] = useState<string | null>(null);
  const [ruleSaveRefusals, setRuleSaveRefusals] = useState(0);
  const [usualCard, setUsualCard] = useState<"" | "fixed" | "varies">("");
  const usualRetry = useRef<UsualAttempt | null>(null);
  const completedUsual = useRef(new Set<string>());
  function finishUsual(id: string, submitted: Recovery) {
    if (completedUsual.current.has(id)) return;
    completedUsual.current.add(id);
    rememberResults([{ id, type: "draft" }]);
    if (current.current.id === id) {
      update(
        fingerprint(current.current) === fingerprint(submitted)
          ? blank()
          : { ...current.current, id: null },
      );
      setDraftNow(null);
      setPasswords({});
      changeUploads(() => []);
      setSyncedNow("");
    }
    setError("");
    setNotice("");
    setLastSavedId(id);
  }
  /** An accepted payment could not be saved: its words and files come back, unless the next
   * ones are here already. Queue has the item either way. */
  function giveBack(attempt: UsualAttempt, d: Draft) {
    completedUsual.current.delete(attempt.id);
    const { text, id } = current.current;
    if (id || text || uploads.current.length) return false;
    usualRetry.current = attempt;
    update({ ...attempt.submitted, id: attempt.id });
    setDraftNow(d);
    setSyncedNow(fingerprint(current.current));
    lastPatched.current = {
      id: d.id,
      pieces: JSON.stringify(pieces(attempt.submitted, !!d.files.length)),
      declined_rules: JSON.stringify(attempt.submitted.declined_rules || []),
      file_choices: JSON.stringify(attempt.submitted.fileChoices || {}),
    };
    setDirectPath(`drafts/${attempt.id}/${attempt.body.bill_only ? "bill" : "usual"}`);
    setLastSavedId("");
    return true;
  }
  useEffect(() => {
    const saved = (event: Event) => {
      const detail = (event as CustomEvent<{ path: string; result: Draft }>).detail,
        match = detail?.path.match(/^drafts\/([^/]+)\/(bill|usual)$/);
      if (!match) return;
      const attempt = usualRetry.current;
      if (attempt?.id === match[1]) finishUsual(attempt.id, attempt.submitted);
      else if (current.current.id === match[1] && detail.result.state === "added")
        finishUsual(match[1], {
          ...current.current,
          text: detail.result.text,
          edits: restorePieceEdits(detail.result.pieces),
        });
    };
    const failed = (event: Event) => {
      const {
        path,
        body,
        error: failure,
      } = (event as CustomEvent<{ path: string; body: string; error: unknown }>).detail;
      if (!(failure instanceof ApiError && failure.status === 409)) return;
      const dayChanged = failure.message === DAY_CHANGED;
      if (!dayChanged && !staleRuleCard(failure.message)) return;
      const id = path.match(/^drafts\/([^/]+)\/(bill|usual)$/)?.[1];
      if (!id || current.current.id !== id) return;
      const attempt = usualRetry.current;
      if (attempt) {
        const { bill_only, ...payload } = attempt.body;
        if (
          path !== `drafts/${attempt.id}/${bill_only ? "bill" : "usual"}` ||
          body !== JSON.stringify(payload)
        )
          return;
      }
      usualRetry.current = null;
      // A new day keeps the card, with any date chosen on it. A changed rule draws it again.
      if (!dayChanged) setRuleSaveRefusals((count) => count + 1);
      setError(`Could not save. ${failure.message}`);
      draftsChanged();
    };
    window.addEventListener("direct-write-saved", saved);
    window.addEventListener("direct-write-failed", failed);
    return () => {
      window.removeEventListener("direct-write-saved", saved);
      window.removeEventListener("direct-write-failed", failed);
    };
  }, []);
  /** Resolves when the server has the payment, as other saves do. It is in the ledger later. */
  function saveUsual(attempt: UsualAttempt, d: Draft) {
    const { bill_only, ...payload } = attempt.body;
    const path = `drafts/${attempt.id}/${bill_only ? "bill" : "usual"}`;
    setDirectPath(path);
    return new Promise<void>((resolve, reject) => {
      let accepted = false;
      const onAccepted = () => {
        accepted = true;
        resolve();
      };
      request<Draft>(path, { ...json("POST", payload), onAccepted }, 120000).then(
        () => resolve(),
        (e) => {
          if (!accepted) reject(e);
          // Only a definite answer: an unknown one may have been saved.
          else if ((e as { terminal?: boolean }).terminal) {
            if (giveBack(attempt, d) && !(e as ApiError).refusal)
              setError(`Could not save. ${(e as Error).message}`);
            draftsChanged();
          }
        },
      );
    });
  }
  async function save(usual?: UsualRequest) {
    if (savingRef.current || uploads.current.some((p) => p.busy)) return;
    const fileKinds: UsualPayload["file_kinds"] = {};
    if (usual && draft?.files.length) {
      const preview = interpretation.value?.files;
      if (
        interpretation.busy ||
        interpretation.error ||
        !preview ||
        preview.length !== draft.files.length ||
        !preview.every(canUseForPayment)
      )
        return false;
      const questions = preview.filter((f) => f.kind === "ambiguous");
      if (questions.length > 1) return false;
      if (questions.length === 1) {
        const fileChoices = interpretation.chooseReceiptFile(questions[0].id);
        if (!fileChoices) return false;
        update({ ...current.current, fileChoices }, true);
      }
      for (const file of preview) fileKinds[file.id] = "receipt";
    }
    savingRef.current = true;
    setSaving(true);
    setError("");
    setNotice("");
    let submitted = current.current,
      sentId = "";
    async function send() {
      const d = await ensureDraft();
      sentId = d.id;
      const again = usual && usualRetry.current?.id === d.id;
      if (d.state !== "editing" && !again) return d;
      if (d.state === "editing") {
        const stale =
          !again &&
          lastPatched.current?.pieces !== JSON.stringify(pieces(submitted, !!d.files.length));
        if (
          fingerprint(submitted) !== syncedRef.current ||
          lastPatched.current?.id !== d.id ||
          stale
        ) {
          const saved = await patchDraft(d, submitted);
          setSyncedNow(fingerprint(submitted));
          if (current.current.id === d.id)
            setDraftNow((old) => (old?.id === saved.id ? { ...saved, files: old.files } : saved));
        }
      }
      if (usual) {
        const signature = JSON.stringify(usual);
        if (
          d.state === "editing" &&
          (usualRetry.current?.id !== d.id || usualRetry.current.signature !== signature)
        )
          usualRetry.current = {
            id: d.id,
            signature,
            body: { ...usual, ...clientTime(), file_kinds: fileKinds, page: page() },
            submitted,
          };
        const attempt = usualRetry.current!;
        // The day and the answers stay as first sent; what this page has seen may be newer.
        attempt.body = { ...attempt.body, page: page() };
        await saveUsual(attempt, d);
      } else if (d.files.length) {
        type Continued = { blocked: boolean; statements: StatementSession[]; drafts: Draft[] };
        const path = `drafts/${d.id}/continue`,
          options = json("POST", {
            choices: submitted.fileChoices || {},
            passwords,
            page: page(),
            ...clientTime(),
          });
        // Only a new statement account waits for earlier ledger work; show that wait.
        const result = Object.values(submitted.fileChoices || {}).some((c) => c?.new_account)
          ? await requestWithStage<Continued>(path, options, 120000, setSavingStage)
          : await request<Continued>(path, options, 120000);
        if (result.blocked)
          throw Error("Check the file choices, account and password before continuing.");
        rememberResults(
          [
            ...result.statements.map((s) => ({ id: s.id, type: "statement" as const })),
            ...result.drafts.map((x) => ({ id: x.id, type: "draft" as const })),
          ].reverse(),
        );
        setPasswords({});
      } else {
        await api.save(d.id, page());
        rememberResults([{ id: d.id, type: "draft" }]);
      }
    }
    try {
      await syncing.current;
      let moved = await send().catch(async (e) => {
        if (movedOn(e) || (!usual && e instanceof ApiError && e.status === 409 && !e.refusal)) {
          const d = await api.get(sentId);
          if (movedOn(e) || d.state !== "editing" || d.intake_complete) return d;
        }
        throw e;
      });
      if (moved) {
        const elsewhere = !mine(moved),
          files = !!draftRef.current?.files.length,
          outcome = settle(moved, submitted);
        // Another tab's item leaves these words to be sent as their own. After a lost reply
        // here, or without the files, the owner decides.
        if (outcome === "apart" && (!elsewhere || files)) return false;
        if (outcome === "sent") {
          if (!moved.intake_complete) rememberResults([{ id: moved.id, type: "draft" }]);
        } else {
          submitted = current.current;
          moved = await send();
          if (moved) throw Error("This item changed again in another tab. Try again.");
        }
      }
      if (usual) {
        finishUsual(sentId, submitted);
        draftsChanged();
        return true;
      }
      if (current.current.id === sentId)
        update(
          fingerprint(current.current) === fingerprint(submitted)
            ? blank()
            : { ...current.current, id: null },
        );
      setDraftNow(null);
      setPasswords({});
      changeUploads(() => []);
      setSyncedNow("");
      setNotice("");
      setLastSavedId(sentId);
      draftsChanged();
      announce("Saved to Queue. Ready for the next expense.");
      return true;
    } catch (e) {
      if (e instanceof ApiError && e.refusal) draftsChanged();
      else setError(`Could not save. ${(e as Error).message}`);
      return false;
    } finally {
      savingRef.current = false;
      setSaving(false);
      setSavingStage("");
    }
  }
  const serverSaved = !!form.id && fingerprint(form) === synced;
  useEffect(() => {
    const flush = () => (localTimer.current === null ? localOK : persist());
    const guard = (e: BeforeUnloadEvent) => {
      if (
        (!flush() &&
          !!current.current.text &&
          (!current.current.id || fingerprint(current.current) !== synced)) ||
        uploads.current.some((p) => p.busy)
      ) {
        e.preventDefault();
        e.returnValue = "";
      }
    };
    window.addEventListener("beforeunload", guard);
    window.addEventListener("pagehide", flush);
    return () => {
      window.removeEventListener("beforeunload", guard);
      window.removeEventListener("pagehide", flush);
    };
  }, [localOK, synced]);
  function forgetDiscarded(id: string) {
    if (current.current.id !== id) return;
    for (const item of uploads.current) item.controller?.abort();
    uploadQueue.current = [];
    changeUploads(() => []);
    generation.current++;
    fileRequest.current++;
    setRecovering(false);
    update(blank());
    setDraftNow(null);
    setPasswords({});
    setError("");
    setSyncError("");
    setSyncedNow("");
  }
  function retryStorage() {
    persist();
    void sync();
  }
  return {
    directPath,
    ruleSaveRefusals,
    usualCard,
    setUsualCard,
    form,
    draft,
    interpretation,
    passwords,
    setPasswords,
    patterns: patternData,
    pending,
    patternError,
    error,
    notice,
    saving,
    savingStage,
    forgetDiscarded,
    lastSavedId,
    recovering,
    built,
    previewText,
    localOK,
    serverSaved,
    syncError,
    update,
    pick,
    cancel,
    retry,
    remove,
    save,
    restore,
    retryStorage,
    forgetUpload: (key: string) => changeUploads((xs) => xs.filter((p) => p.key !== key)),
  };
}
export type Composer = ReturnType<typeof useComposer>;
