import { useRef, useState } from "react";
import type { Draft } from "./live/api";
import { requestId } from "./review/api";
import { reviewPost } from "./review/weekly-api";
import { clientTime } from "./date-time";

/** The most a request holds (fix_in_words.WORDS_LENGTH). */
const WORDS_LENGTH = 2000;

/** Send a request to the agent, then open it in Queue. A repeated send makes one item. */
export function useWordsRequest(records: string[]) {
  const [busy, setBusy] = useState(false),
    [error, setError] = useState("");
  const operation = useRef({ text: "", id: "" });
  async function send(text: string) {
    if (busy) return;
    if (operation.current.text !== text) operation.current = { text, id: requestId() };
    setBusy(true);
    setError("");
    try {
      const { id } = await reviewPost<Draft>("changes/words", {
        text,
        records,
        operation: operation.current.id,
        ...clientTime(),
      });
      // A full load: Queue closes an item that its current list doesn't have yet.
      window.location.assign(`${import.meta.env.BASE_URL}queue/?draft=${id}`);
    } catch (e) {
      setError((e as Error).message);
      setBusy(false);
    }
  }
  return { busy, error, send };
}

export function WordsField({
  id,
  label,
  value,
  onChange,
  placeholder,
}: {
  id?: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  placeholder?: string;
}) {
  return (
    <label className="change-field">
      {label}
      <textarea
        id={id}
        className="field"
        rows={4}
        maxLength={WORDS_LENGTH}
        required
        value={value}
        placeholder={placeholder}
        onChange={(e) => onChange(e.target.value)}
      />
    </label>
  );
}
