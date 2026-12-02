import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type Dispatch,
  type SetStateAction,
} from "react";
import { dashboard } from "../data";
const pending = new Map<string, { value: unknown; timer: ReturnType<typeof setTimeout> }>();
function takePending(key: string) {
  const queued = pending.get(key);
  if (queued) {
    clearTimeout(queued.timer);
    pending.delete(key);
  }
  return queued;
}
function store(key: string, value: unknown) {
  try {
    sessionStorage.setItem(key, JSON.stringify(value));
  } catch {}
}
function flush(key: string) {
  const queued = takePending(key);
  if (queued) store(key, queued.value);
}

/** Fast-changing fields can defer local recovery to the next task. */
export function useRetainedState<T>(
  name: string,
  initial: T | (() => T),
  defer = false,
): [T, Dispatch<SetStateAction<T>>, Dispatch<SetStateAction<T>>] {
  const key = `ledger-form-${dashboard.meta.ledger.id}-${name}`;
  const [value, setValue] = useState<T>(() => {
    const queued = pending.get(key);
    if (queued) return queued.value as T;
    try {
      const saved = sessionStorage.getItem(key);
      if (saved !== null) return JSON.parse(saved) as T;
    } catch {}
    return typeof initial === "function" ? (initial as () => T)() : initial;
  });
  const current = useRef(value);
  current.current = value;
  const initialize: Dispatch<SetStateAction<T>> = useCallback(
    (next) => {
      const result = typeof next === "function" ? (next as (old: T) => T)(current.current) : next;
      current.current = result;
      setValue(result);
    },
    [setValue],
  );
  useEffect(() => {
    if (!defer) return;
    const save = () => flush(key);
    window.addEventListener("pagehide", save);
    return () => {
      window.removeEventListener("pagehide", save);
      save();
    };
  }, [key, defer]);
  const update: Dispatch<SetStateAction<T>> = useCallback(
    (next) => {
      const result = typeof next === "function" ? (next as (old: T) => T)(current.current) : next;
      current.current = result;
      if (defer) {
        const queued = pending.get(key);
        if (queued) queued.value = result;
        else pending.set(key, { value: result, timer: setTimeout(() => flush(key), 0) });
      } else store(key, result);
      setValue(result);
    },
    [key, defer],
  );
  return [value, update, initialize];
}
export function clearRetained(names: string[]) {
  for (const name of names) {
    const key = `ledger-form-${dashboard.meta.ledger.id}-${name}`;
    takePending(key);
    try {
      sessionStorage.removeItem(key);
    } catch {}
  }
}

/** Frozen storage bytes, attached to the write rather than a component lifetime. */
export function retainedSnapshot(names: string[]) {
  const result: Record<string, string | null> = {};
  for (const name of names) {
    const key = `ledger-form-${dashboard.meta.ledger.id}-${name}`;
    flush(key);
    try {
      const value = sessionStorage.getItem(key);
      result[key] = value;
    } catch {}
  }
  return result;
}
export function clearRetainedPrefix(prefix: string) {
  const names: string[] = [];
  try {
    const start = `ledger-form-${dashboard.meta.ledger.id}-${prefix}`;
    for (let i = 0; i < sessionStorage.length; i++) {
      const key = sessionStorage.key(i);
      if (key?.startsWith(start)) names.push(key);
    }
    names.forEach((key) => sessionStorage.removeItem(key));
  } catch {}
}

export function hasRetained(names: string[]) {
  return Object.values(retainedSnapshot(names)).some((value) => value !== null);
}
