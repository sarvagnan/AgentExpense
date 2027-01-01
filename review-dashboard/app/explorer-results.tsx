import { useEffect, useLayoutEffect, useRef } from "react";
import { accountFieldLabel } from "./account-labels";
import { AccountPicker } from "./account-picker";
import type { DashboardTransaction as Transaction } from "./data-types";
import {
  dayLabel,
  moneyTotal,
  monthLong,
  plural,
  sessionRead,
  sessionWrite,
  sumCurrencies,
  useWideOpen,
} from "./ui";

/** Explorer's search. Only a search through every month has an account and dates. */
export type ExplorerSearch = {
  text: string;
  everywhere?: boolean;
  account?: string;
  from?: string;
  to?: string;
};
type Limits = { account: string; from: string; to: string };

export function SearchLimits({
  account,
  from,
  to,
  onChange,
}: Limits & { onChange: (name: keyof Limits, value: string) => void }) {
  const date = (name: "from" | "to", label: string) => (
    <label className="search-limit-date">
      <span>{label}</span>
      <input
        type="date"
        className="field"
        value={name === "from" ? from : to}
        onChange={(event) => onChange(name, event.target.value)}
      />
    </label>
  );
  const chosen = [
    account && accountFieldLabel(account),
    from && `from ${dayLabel(from)}`,
    to && `to ${dayLabel(to)}`,
  ].filter(Boolean);
  return (
    <details className="search-filters" {...useWideOpen("(min-width: 761px)")}>
      <summary>{["Account and dates", ...chosen].join(" · ")}</summary>
      <div className="search-limits" role="group" aria-label="Limit the search">
        <AccountPicker
          label="Account"
          value={account}
          onChange={(value) => onChange("account", value)}
          placeholder="Any account"
          existing
          required={false}
        />
        {date("from", "From")}
        {date("to", "To")}
      </div>
    </details>
  );
}

/** How many entries match, and what they cost in each currency. */
export function MatchingTotal({ entries }: { entries: Transaction[] }) {
  const money = entries.filter((item) => item.kind !== "Points");
  const costs = money.filter((item) => item.kind !== "Transfer");
  const spent = costs.length ? costs : money;
  const counts = sumCurrencies(spent, () => 1);
  const totals = sumCurrencies(spent, (item: Transaction) => item.signedExpense);
  const currencies = Object.keys(totals);
  return (
    <p className="matching-total" role="status">
      {entries.length} matching ·{" "}
      {currencies.length > 1 ? (
        currencies.map((currency) => (
          <span key={currency}>
            <strong>{moneyTotal({ [currency]: totals[currency] })}</strong> in{" "}
            {plural(counts[currency], "entry", "entries")} ·{" "}
          </span>
        ))
      ) : (
        <strong>{moneyTotal(totals)}</strong>
      )}{" "}
      net expenses <span>· transfers excluded</span>
    </p>
  );
}

/** What was searched, and the likeliest way to find more. */
export function NothingFound({
  search,
  month,
  category,
  onEverywhere,
  onRemoveLimits,
  onShowAll,
}: {
  search: ExplorerSearch;
  month: string;
  category: string;
  onEverywhere: () => void;
  onRemoveLimits: () => void;
  onShowAll: () => void;
}) {
  const { everywhere, account, from, to } = search;
  const text = search.text.trim();
  const limits = [
    category && `in ${category}`,
    account && `in ${accountFieldLabel(account)}`,
    from && `from ${dayLabel(from)}`,
    to && `to ${dayLabel(to)}`,
  ].filter(Boolean);
  const next = !everywhere
    ? text && { label: "Search All Months", action: onEverywhere }
    : limits.length > 0 && text && { label: "Remove Filters", action: onRemoveLimits };
  return (
    <div className="empty">
      <strong>
        {text ? `Nothing matches “${text}”` : "No matching entries"}{" "}
        {everywhere ? "in any month" : `in ${monthLong(month)}`}
      </strong>
      <span>
        {text && "Searched descriptions, notes, accounts, categories, references and exact amounts"}
        {limits.length > 0 && `${text ? ", " : "Looked "}${limits.join(", ")}`}
        {(text || limits.length > 0) && "."}
      </span>
      {next && (
        <button type="button" className="button primary" onClick={next.action}>
          {next.label}
        </button>
      )}
      <button type="button" className="button" onClick={onShowAll}>
        {everywhere ? "Clear Search" : "Show All"}
      </button>
    </div>
  );
}

const PLACE = "ledger-explorer-results";
type Place = { search: string; count: number; scroll: number };
export function readResultsPlace(search: string): Place | null {
  try {
    const place: Place | null = JSON.parse(sessionRead(PLACE) || "null");
    return place?.search === search ? place : null;
  } catch {
    return null;
  }
}

/** Remembers how far down the current results the person is, so a reload, Edit and Back return
 * there. A new search starts at its top. Goes before the entry's details, which hold the page still. */
export function ResultsPlace({ search, count }: { search: string; count: number }) {
  const place = useRef<Place>(null);
  useLayoutEffect(() => {
    const before = place.current ?? readResultsPlace(search);
    const scroll = before?.search === search ? before.scroll : 0;
    if (!place.current) {
      if (scroll) window.scrollTo(0, scroll);
      else
        document
          .querySelector('.entries-table tr[data-selected="true"]')
          ?.scrollIntoView({ block: "center" });
    }
    place.current = { search, count, scroll };
    sessionWrite(PLACE, JSON.stringify(place.current));
  }, [search, count]);
  useEffect(() => {
    let frame = 0;
    const save = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        // Open details hold the page at its place and report no scroll of their own.
        if (!place.current || document.body.style.position === "fixed") return;
        place.current.scroll = Math.round(window.scrollY);
        sessionWrite(PLACE, JSON.stringify(place.current));
      });
    };
    window.addEventListener("scroll", save, { passive: true });
    return () => {
      window.removeEventListener("scroll", save);
      cancelAnimationFrame(frame);
    };
  }, []);
  return null;
}

/** Draws more rows shortly before the person reaches the end of those shown. */
export function MoreResults({ left, onMore }: { left: number; onMore: () => void }) {
  const button = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    const observer = new IntersectionObserver(
      ([entry]) => {
        if (entry.isIntersecting) onMore();
      },
      { rootMargin: "800px" },
    );
    observer.observe(button.current!);
    return () => observer.disconnect();
  }, [onMore]);
  return (
    <button type="button" className="button plain more-results" ref={button} onClick={onMore}>
      Show more ({left} left)
    </button>
  );
}
