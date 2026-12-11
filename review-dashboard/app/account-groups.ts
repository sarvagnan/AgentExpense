import { minorUnits, isCurrency } from "../scripts/formatting.mjs";
import { groupNames } from "../scripts/account-metadata.mjs";
import type { Entry } from "./account-balances";
import type { Accounts } from "./account-metadata";

/**
 * One kind of account seen together: the running total from a period's start to the as-of
 * date, a row of figures per account and the combined activity. Every sum is in whole minor
 * units of its currency (the schema's minor-unit table), and currencies are never added.
 */
export type ConfirmedBalance = {
  account: string;
  date: string;
  amount: string;
  currency: string;
  entryId: string;
};
export type CardStatement = {
  account: string;
  start: string;
  end: string;
  totalDue: string;
  currency: string;
};
export type GroupRow = {
  key: string;
  account: string;
  currency: string;
  /** In the group's own sign: cards and loans owed are positive. */
  opening: number;
  balance: number;
  /** Money into and out of the account in the period, as positive ledger amounts. */
  inflow: number;
  outflow: number;
  lastConfirmed: { date: string; amount: number } | null;
  lastStatement: { end: string; totalDue: number } | null;
  /** The last payment from the account (Prepaid, Cash) on or before the as-of date. */
  lastUsed: string | null;
  /** The last day a balance returned to zero (People, Loans). */
  lastSettled: string | null;
};
export type GroupActivity<T extends Entry = Entry> = {
  entry: T;
  date: string;
  /** The entry's change to the group, per currency, in the group's sign. */
  changes: Record<string, number>;
  accounts: string[];
  /** Every posting is in the group and each currency nets to zero: a transfer within it. */
  internal: boolean;
};
export type GroupTotal = {
  currency: string;
  opening: number;
  closing: number;
  increase: number;
  decrease: number;
  points: { date: string; total: number }[];
};

const scale = (currency: string) => 10 ** (isCurrency(currency) ? minorUnits(currency) : 3);
export const toMinor = (amount: number | string, currency: string) =>
  Math.round(Number(amount) * scale(currency));
export const fromMinor = (value: number, currency: string) => value / scale(currency) || 0;
/** Cards, and loans you owe, read as the amount owed. */
export const groupSign = (group: string, account: string) =>
  group === "Credit cards" || (group === "Loans" && account.startsWith("Liabilities:")) ? -1 : 1;
/** An entry belongs to the group's activity only through postings that move money. */
const moving = (amount: number) => amount !== 0;

export function groupView<T extends Entry>({
  entries,
  group,
  start,
  asOf,
  metadata,
  confirmedBalances = [],
  cardStatements = [],
}: {
  entries: readonly T[];
  group: string;
  start: string;
  asOf: string;
  metadata: Accounts;
  confirmedBalances?: readonly ConfirmedBalance[];
  cardStatements?: readonly CardStatement[];
}) {
  const pointsGroup = group === "Points";
  const scaleCache = new Map<string, number>();
  const getScale = (currency: string) => {
    let factor = scaleCache.get(currency);
    if (factor === undefined) {
      factor = scale(currency);
      scaleCache.set(currency, factor);
    }
    return factor;
  };
  const toMinorFast = (amount: number | string, currency: string) =>
    Math.round(Number(amount) * getScale(currency));
  const fromMinorFast = (value: number, currency: string) => value / getScale(currency) || 0;
  const shownAmount = (amount: number, currency: string) =>
    pointsGroup ? amount : fromMinorFast(amount, currency);
  const inGroup = new Map<string, boolean>();
  const member = (account: string) => {
    let result = inGroup.get(account);
    if (result === undefined) {
      result =
        !account.startsWith("Expenses:") &&
        !account.startsWith("Income:") &&
        !account.startsWith("Equity:") &&
        (groupNames[metadata[account]?.kind as keyof typeof groupNames] || "Other accounts") ===
          group;
      inGroup.set(account, result);
    }
    return result;
  };
  let isSorted = true;
  let prevDate = "";
  let prevSeq = -Infinity;
  for (let i = 0; i < entries.length; i++) {
    const entry = entries[i];
    if (entry.date < prevDate || (entry.date === prevDate && entry.sequence < prevSeq)) {
      isSorted = false;
      break;
    }
    prevDate = entry.date;
    prevSeq = entry.sequence;
  }
  let ordered: readonly T[];
  if (isSorted) {
    ordered = entries;
  } else {
    const filtered: T[] = [];
    for (let i = 0; i < entries.length; i++) {
      const entry = entries[i];
      if (entry.date <= asOf) filtered.push(entry);
    }
    filtered.sort((a, b) => (a.date < b.date ? -1 : a.date > b.date ? 1 : a.sequence - b.sequence));
    ordered = filtered;
  }
  type Running = {
    key: string;
    account: string;
    currency: string;
    sign: number;
    factor: number;
    opening: number;
    balance: number;
    inflow: number;
    outflow: number;
    lastUsed: string | null;
    lastSettled: string | null;
  };
  const rowsByAccount = new Map<string, Running>();
  let extraRowsByKey: Map<string, Running> | null = null;
  const allRows: Running[] = [];
  const createRow = (acct: string, currency: string) => {
    const row: Running = {
      key: `${acct}\0${currency}`,
      account: acct,
      currency,
      sign: groupSign(group, acct),
      factor: pointsGroup ? 1 : getScale(currency),
      opening: 0,
      balance: 0,
      inflow: 0,
      outflow: 0,
      lastUsed: null,
      lastSettled: null,
    };
    allRows.push(row);
    if (!rowsByAccount.has(acct)) {
      rowsByAccount.set(acct, row);
    } else {
      if (extraRowsByKey === null) extraRowsByKey = new Map();
      extraRowsByKey.set(row.key, row);
    }
    return row;
  };
  const getOrCreateRow = (acct: string, currency: string) => {
    let row = rowsByAccount.get(acct);
    if (row === undefined) return createRow(acct, currency);
    if (row.currency === currency) return row;
    const key = `${acct}\0${currency}`;
    let multi = extraRowsByKey?.get(key);
    if (multi === undefined) multi = createRow(acct, currency);
    return multi;
  };
  if (pointsGroup)
    for (const [account, meta] of Object.entries(metadata)) {
      if (meta.kind !== "points" || !meta.currency) continue;
      createRow(account, meta.currency);
    }
  type TotalAcc = {
    opening: number;
    balance: number;
    increase: number;
    decrease: number;
    points: { date: string; total: number }[];
  };
  const totals = new Map<string, TotalAcc>();
  const updateTotal = (currency: string, change: number, period: boolean, date: string) => {
    let total = totals.get(currency);
    if (total === undefined) {
      total = {
        opening: 0,
        balance: 0,
        increase: 0,
        decrease: 0,
        points: [],
      };
      totals.set(currency, total);
    }
    total.balance += change;
    if (!period) total.opening = total.balance;
    else if (change > 0) total.increase += change;
    else total.decrease -= change;
    if (period) {
      const pts = total.points;
      const last = pts.length ? pts[pts.length - 1] : undefined;
      if (last?.date === date) last.total = total.balance;
      else pts.push({ date, total: total.balance });
    }
  };
  const activity: GroupActivity<T>[] = [];
  for (let i = 0; i < ordered.length; i++) {
    const entry = ordered[i];
    if (entry.date > asOf) {
      if (isSorted) break;
      continue;
    }
    const postings = entry.postings;
    let firstMatch = -1;
    let matchCount = 0;
    for (let j = 0; j < postings.length; j++) {
      if (member(postings[j].account)) {
        if (firstMatch < 0) firstMatch = j;
        matchCount++;
      }
    }
    if (matchCount === 0) continue;
    const period = entry.date >= start;
    // Fast path: single posting in the group (most common case).
    if (matchCount === 1) {
      const posting = postings[firstMatch];
      const acct = posting.account;
      const currency = posting.currency;
      const row = getOrCreateRow(acct, currency);
      const amount = pointsGroup ? posting.amount : Math.round(posting.amount * row.factor);
      const before = row.balance;
      row.balance += amount;
      if (!period) row.opening = row.balance;
      else if (amount > 0) row.inflow += amount;
      else row.outflow -= amount;
      if (amount < 0) row.lastUsed = entry.date;
      if (moving(amount) && before !== 0 && row.balance === 0) row.lastSettled = entry.date;
      const change = row.sign * amount;
      if (!pointsGroup) updateTotal(currency, change, period, entry.date);
      if (period && moving(posting.amount)) {
        activity.push({
          entry,
          date: entry.date,
          changes: { [currency]: pointsGroup ? change : change / row.factor || 0 },
          accounts: [acct],
          internal: false,
        });
      }
      continue;
    }
    const changes: Record<string, number> = {};
    let hasMoving = false;
    const accountsList: string[] = [];
    for (let j = firstMatch; j < postings.length; j++) {
      const posting = postings[j];
      const acct = posting.account;
      if (j !== firstMatch && !member(acct)) continue;
      const currency = posting.currency;
      const row = getOrCreateRow(acct, currency);
      const amount = pointsGroup ? posting.amount : Math.round(posting.amount * row.factor);
      if (moving(posting.amount)) hasMoving = true;
      if (accountsList.length === 0 || !accountsList.includes(acct)) {
        accountsList.push(acct);
      }
      const before = row.balance;
      row.balance += amount;
      if (!period) row.opening = row.balance;
      else if (amount > 0) row.inflow += amount;
      else row.outflow -= amount;
      if (amount < 0) row.lastUsed = entry.date;
      if (moving(amount) && before !== 0 && row.balance === 0) row.lastSettled = entry.date;
      changes[currency] = (changes[currency] || 0) + row.sign * amount;
    }
    if (!pointsGroup) {
      for (const currency in changes) {
        updateTotal(currency, changes[currency], period, entry.date);
      }
    }
    if (!period || !hasMoving) continue;
    let allZero = true;
    const shownChanges: Record<string, number> = {};
    for (const currency in changes) {
      const value = changes[currency];
      if (value !== 0) allZero = false;
      shownChanges[currency] = shownAmount(value, currency);
    }
    const internal = matchCount === postings.length && allZero && accountsList.length > 1;
    activity.push({
      entry,
      date: entry.date,
      changes: shownChanges,
      accounts: accountsList,
      internal,
    });
  }
  const latest = <F extends { account: string; currency: string }>(
    facts: readonly F[],
    row: Running,
    date: (fact: F) => string,
  ) => {
    let last: F | null = null;
    let lastDate = "";
    for (let i = 0; i < facts.length; i++) {
      const fact = facts[i];
      if (fact.account !== row.account || fact.currency !== row.currency) continue;
      const factDate = date(fact);
      if (factDate > asOf) continue;
      if (!last || factDate >= lastDate) {
        last = fact;
        lastDate = factDate;
      }
    }
    return last;
  };
  const accounts: GroupRow[] = allRows
    .sort((a, b) => a.account.localeCompare(b.account) || a.currency.localeCompare(b.currency))
    .map((row) => {
      const sign = row.sign;
      const confirmed = latest(confirmedBalances, row, (fact) => fact.date);
      const statement = latest(cardStatements, row, (fact) => fact.end);
      return {
        key: row.key,
        account: row.account,
        currency: row.currency,
        opening: shownAmount(sign * row.opening, row.currency),
        balance: shownAmount(sign * row.balance, row.currency),
        inflow: shownAmount(row.inflow, row.currency),
        outflow: shownAmount(row.outflow, row.currency),
        lastConfirmed: confirmed
          ? {
              date: confirmed.date,
              amount: fromMinorFast(
                sign * toMinorFast(confirmed.amount, row.currency),
                row.currency,
              ),
            }
          : null,
        lastStatement: statement
          ? {
              end: statement.end,
              totalDue: fromMinorFast(toMinorFast(statement.totalDue, row.currency), row.currency),
            }
          : null,
        lastUsed: row.lastUsed,
        lastSettled: row.lastSettled,
      };
    });
  const groupTotals: GroupTotal[] = [...totals.entries()].map(([currency, total]) => ({
    currency,
    opening: fromMinorFast(total.opening, currency),
    closing: fromMinorFast(total.balance, currency),
    increase: fromMinorFast(total.increase, currency),
    decrease: fromMinorFast(total.decrease, currency),
    // A step chart: the opening total at the start, each day's closing total, then the as-of date.
    points: [
      { date: start, total: fromMinorFast(total.opening, currency) },
      ...total.points.map((point) => ({
        date: point.date,
        total: fromMinorFast(point.total, currency),
      })),
      { date: asOf, total: fromMinorFast(total.balance, currency) },
    ],
  }));
  return { group, totals: groupTotals, accounts, activity: activity.reverse() };
}
