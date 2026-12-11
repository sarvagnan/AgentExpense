import { Icon } from "../ui";

/** hledger's background second check of each commit (server `ledger_check.py`). */
export type LedgerCheckItem = {
  id: "ledger-check";
  commit: string;
  checked_at: string;
  kind: string;
  title: string;
  summary: string;
  details: string;
  app_problem: boolean;
  explanation: string | null;
  /** guess: hledger didn't name it (the newest changed entry, or one posting to an asserted account). */
  entry: { id: string; date: string | null; description: string | null; guess: boolean } | null;
  /** changes: known since the last good check; first (no check has passed); missing (that commit left the history). */
  entries: { id: string; date: string; description: string; added: boolean }[];
  more: number;
  since: string | null;
  changes: "known" | "first" | "missing";
  changes_known: boolean;
  accounts: string[] | null;
  block: { accounts: string[] | null; reason: string };
  fix: {
    draft_id: string;
    state: "queued" | "working" | "ready" | "question" | "failed" | "resolved" | null;
    question: string | null;
    message: string | null;
  } | null;
};

export type LedgerCheckStatus = {
  available: boolean;
  checking: boolean;
  outcome?: "pass" | "fail" | null;
  checked_at?: string | null;
  item: LedgerCheckItem | null;
};

export const LEDGER_CHECK_HREF = `${import.meta.env.BASE_URL}queue/?check=ledger`;

/** The persistent banner on every screen. It sits in its own fixed strip at the foot of the
 *  window, so its arrival never moves a heading, an input or the page's main action. */
export function LedgerCheckBanner({ status }: { status: LedgerCheckStatus | null }) {
  const item = status?.item;
  if (!item) return null;
  return (
    <aside
      className="live-notice failure ledger-check-banner"
      role="alert"
      aria-label="Ledger check problem"
    >
      <Icon name="alert" />
      <p>
        <strong>The second ledger check found a problem.</strong>{" "}
        <span className="ledger-check-banner-title">{item.title}.</span>
      </p>
      <a className="button" href={LEDGER_CHECK_HREF}>
        Open Ledger check
      </a>
    </aside>
  );
}
