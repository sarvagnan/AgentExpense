import { useEffect, useRef, useState } from "react";
import { request } from "./api";
export type FileChoice = {
  kind?: "statement" | "receipt";
  account?: string;
  new_account?: { name: string; kind: string };
};
export type InterpretedFile = {
  id: string;
  name: string;
  kind: "statement" | "receipt" | "ambiguous";
  account?: string;
  account_label?: string;
  account_currency?: string;
  currency?: string;
  start?: string;
  end?: string;
  reader?: string;
  reader_name?: string;
  builtin?: boolean;
  locked: boolean;
  recognised_statement?: boolean;
  explicit_choice_required?: boolean;
  password_required?: boolean;
  can_choose_kind?: boolean;
  mismatch?: boolean;
  checks: string[];
  candidates?: string[];
  error?: string;
  password_error?: boolean;
  new_account?: { name: string; kind: string; currency: string };
};
export function canUseForPayment(file: InterpretedFile) {
  return (
    !file.locked &&
    !file.password_required &&
    !file.recognised_statement &&
    !file.explicit_choice_required &&
    file.kind !== "statement"
  );
}
export type Interpretation = {
  words: { kind: "statement" | "expense" | "ambiguous"; account?: string };
  files: InterpretedFile[];
  expense_words?: boolean;
};
export function intakeView(
  interpretation: ReturnType<typeof useAddInterpretation>,
  attachments: { id: string }[],
  pending: number,
) {
  const words = interpretation.value?.words;
  const ids = new Set(attachments.map((attachment) => attachment.id));
  const files = (interpretation.preview?.files || []).filter((f) => ids.has(f.id));
  const wordsOnlyStatement = words?.kind === "statement" && !attachments.length && !pending;
  const statement = files.some((f) => f.kind === "statement") || wordsOnlyStatement;
  const checking =
    !!attachments.length &&
    (interpretation.busy || (!interpretation.value && !interpretation.error));
  const expenseWords = (interpretation.value ?? interpretation.preview)?.expense_words;
  return { words, files, statement, wordsOnlyStatement, checking, expenseWords };
}
const EMPTY_INTERPRETATION: Interpretation = { words: { kind: "expense" }, files: [] };
export function useAddInterpretation(
  id: string | null,
  text: string,
  files: string,
  choices: Record<string, FileChoice>,
  passwords: Record<string, string>,
  active: boolean,
  paused = false,
) {
  const [result, setResult] = useState<{
      value: Interpretation;
      sourceId: string | null;
      signature: string;
    } | null>(null),
    [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  const generation = useRef(0),
    checked = useRef<string | null>(null);
  // Autosave assigning an ID does not change words-only recognition. Keeping
  // that reading stable also keeps Continue enabled during a pointer click.
  const sourceId = files ? id : null;
  const empty = !sourceId && !text.trim();
  const input = [sourceId, text, files];
  const signature = JSON.stringify([...input, choices, passwords]);
  function chooseReceiptFile(fileId: string) {
    if (!result || result.signature !== signature || checked.current !== signature) return;
    const file = result.value.files.find((f) => f.id === fileId);
    if (file?.kind !== "ambiguous" || !canUseForPayment(file) || choices[fileId]?.kind) return;
    const nextChoices = { ...choices, [fileId]: { ...choices[fileId], kind: "receipt" as const } };
    // The save checks this specific choice. Keep the preview settled until its
    // response, including when a refused payment returns the draft to Add.
    checked.current = JSON.stringify([...input, nextChoices, passwords]);
    setResult({
      ...result,
      signature: checked.current,
      value: {
        ...result.value,
        files: result.value.files.map((f) => (f === file ? { ...f, kind: "receipt" } : f)),
      },
    });
    return nextChoices;
  }
  useEffect(() => {
    const run = ++generation.current;
    if (!active) {
      checked.current = null;
      return;
    }
    // Resuming after a save must keep the settled layout for unchanged input.
    if (paused) return;
    if (empty) {
      checked.current = signature;
      return;
    }
    if (checked.current === signature) {
      setBusy(false);
      return;
    }
    checked.current = null;
    setBusy(true);
    const controller = new AbortController(),
      timer = setTimeout(() => {
        // Read the debounced request from its stable signature so equivalent
        // choice and password objects do not restart a pending interpretation.
        const [draftId, typedText, , fileChoices, filePasswords]: [
          string | null,
          string,
          string,
          Record<string, FileChoice>,
          Record<string, string>,
        ] = JSON.parse(signature);
        const operation = draftId
          ? request<Interpretation>(
              `drafts/${draftId}/interpret`,
              {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                  text: typedText,
                  choices: fileChoices,
                  passwords: filePasswords,
                }),
                signal: controller.signal,
              },
              120000,
            )
          : request<Interpretation["words"]>("add/interpret", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ text: typedText }),
              signal: controller.signal,
            }).then((words) => ({ words, files: [] }));
        void operation
          .then(
            (next) => {
              if (run === generation.current) {
                checked.current = signature;
                setResult({ value: next, sourceId: draftId, signature });
                setError("");
              }
            },
            (e) => {
              if (run === generation.current && !controller.signal.aborted)
                setError((e as Error).message);
            },
          )
          .finally(() => {
            if (run === generation.current) setBusy(false);
          });
      }, 250);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [signature, active, paused, empty]);
  return {
    value: empty ? EMPTY_INTERPRETATION : result?.signature === signature ? result.value : null,
    preview: sourceId && result?.sourceId === sourceId ? result.value : null,
    busy: empty ? false : busy,
    error: empty ? "" : error,
    chooseReceiptFile,
  };
}
