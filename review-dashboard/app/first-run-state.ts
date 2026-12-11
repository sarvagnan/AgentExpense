import { dashboard, dataStatus } from "./data";

export type Step = "about" | "start" | "today" | "import";
export type FirstRunDone = {
  path: "today" | "import";
  entries?: number;
  review?: number;
  unsaved?: number;
  unread?: number;
};

export const FLAG = "ledger-first-run";

let done: FirstRunDone | null = null;
/** What Add shows once, after the first run lands there. */
export const firstRunDone = () => done;
export const setFirstRunDone = (value: FirstRunDone | null) => {
  done = value;
};
export const clearFirstRunDone = () => {
  done = null;
};

export function flagged() {
  try {
    return localStorage.getItem(FLAG) === dashboard.meta.ledger.id;
  } catch {
    return false;
  }
}

export function setFlag(on: boolean) {
  try {
    if (on) localStorage.setItem(FLAG, dashboard.meta.ledger.id);
    else localStorage.removeItem(FLAG);
  } catch {
    /* the server state still decides */
  }
}

const steps = new Set<Step>(["about", "start", "today", "import"]);
export const readStep = (): Step | null => {
  const value = new URLSearchParams(window.location.search).get("setup");
  return steps.has(value as Step) ? (value as Step) : null;
};

/** A ledger with no entries opens the first run while it has no accounts, or while
 * this browser is bringing in statements (which creates accounts before any entry). */
export function needsFirstRun(active = false) {
  if (dataStatus?.data_stale && !active) return false;
  const accounts = Object.values(dashboard.meta.accounts).some((meta) => meta.kind);
  // An address naming a setup step (Accounts’ “Set up opening balances”) opens it while the ledger is fresh.
  return dashboard.transactions.length === 0 && (!accounts || flagged() || readStep() !== null);
}

/** The first sentence of a reader's message, and the technical rest. */
export const plainReason = (text: string): [string, string] => {
  const end = text.search(/[.!?] /);
  return end > 0 ? [text.slice(0, end + 1), text.slice(end + 2).trim()] : [text, ""];
};
