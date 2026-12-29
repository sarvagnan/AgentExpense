import { isCurrency, minorUnits } from "../scripts/formatting.mjs";
import type { Accounts } from "./account-metadata";
import { currentAccounts as accountMetadata } from "../scripts/account-metadata.mjs";
import { groupNames, isPointsCurrency } from "../scripts/account-metadata.mjs";
export type Posting = {
  account: string;
  currency: string;
  amount: number;
  cost?: number;
  costCurrency?: string;
  points?: boolean;
};
export type Entry = {
  id: string;
  date: string;
  sequence: number;
  description: string;
  postings: Posting[];
};
export type PriceSeries = { commodity: string; currency?: string; dates: string[]; navs: number[] };
export const groups = Object.values(groupNames);
export function accountGroup(account: string, metadata: Accounts = accountMetadata()) {
  return groupNames[metadata[account]?.kind as keyof typeof groupNames] || "Other accounts";
}
/** Mutual fund units are a ledger commodity such as DEMOFUND, not an ISO currency code. */
export const isFund = (currency: string) => !isCurrency(currency) && !isPointsCurrency(currency);
// Balances are summed in whole hundredths, or thousandths where the unit has them, to avoid float drift.
const scale = (currency: string) =>
  isPointsCurrency(currency)
    ? 1
    : isFund(currency)
      ? 1000
      : 10 ** Math.max(2, minorUnits(currency));
const isNominalAccount = (account: string) =>
  account.startsWith("Expenses:") || account.startsWith("Income:") || account.startsWith("Equity:");
export function balanceAccounts(
  entries: Entry[],
  asOf: string,
  metadata: Accounts = accountMetadata(),
) {
  type Acc = {
    key: string;
    account: string;
    currency: string;
    balance: number;
    group: string;
    factor: number;
    isPoints: boolean;
  };
  const byAccount = new Map<string, Acc>();
  const extraByKey = new Map<string, Acc>();
  const allAccounts: Acc[] = [];
  const scaleCache = new Map<string, number>();
  const getScale = (currency: string) => {
    let factor = scaleCache.get(currency);
    if (factor === undefined) {
      factor = scale(currency);
      scaleCache.set(currency, factor);
    }
    return factor;
  };
  const addAccount = (acct: string, currency: string, group: string) => {
    const isPoints = group === "Points";
    const acc: Acc = {
      key: `${acct}\0${currency}`,
      account: acct,
      currency,
      balance: 0,
      group,
      factor: isPoints ? 1 : getScale(currency),
      isPoints,
    };
    allAccounts.push(acc);
    if (!byAccount.has(acct)) {
      byAccount.set(acct, acc);
    } else {
      extraByKey.set(acc.key, acc);
    }
    return acc;
  };
  for (const [account, meta] of Object.entries(metadata)) {
    if (meta.kind !== "points" || !meta.currency) continue;
    addAccount(account, meta.currency, "Points");
  }
  for (let i = 0; i < entries.length; i++) {
    const entry = entries[i];
    if (entry.date > asOf) continue;
    const postings = entry.postings;
    for (let j = 0; j < postings.length; j++) {
      const posting = postings[j];
      const acct = posting.account;
      if (isNominalAccount(acct)) continue;
      const currency = posting.currency;
      let acc = byAccount.get(acct);
      if (acc === undefined) {
        acc = addAccount(acct, currency, accountGroup(acct, metadata));
      } else if (acc.currency !== currency) {
        const key = `${acct}\0${currency}`;
        let multi = extraByKey.get(key);
        if (multi === undefined) {
          multi = addAccount(acct, currency, acc.group);
        }
        acc = multi;
      }
      acc.balance += acc.isPoints ? posting.amount : Math.round(posting.amount * acc.factor);
    }
  }
  const result = [];
  for (let i = 0; i < allAccounts.length; i++) {
    const value = allAccounts[i];
    result.push({
      key: value.key,
      account: value.account,
      currency: value.currency,
      balance: value.isPoints ? value.balance : value.balance / value.factor,
      group: value.group,
    });
  }
  return result.sort(
    (a, b) => a.account.localeCompare(b.account) || a.currency.localeCompare(b.currency),
  );
}
/**
 * An account's entries with the running balance. For fund units, `cost` is the account-currency cost of the units
 * still held: a purchase adds what it cost, and a sale removes its share of the average cost.
 */
export function accountActivity<T extends Entry>(
  entries: T[],
  account: string,
  currency: string,
  asOf: string,
) {
  const factor = scale(currency);
  let held = 0;
  let paise = 0;
  const declaredCurrency = accountMetadata()[account]?.currency;
  let costCurrency = isCurrency(declaredCurrency) ? declaredCurrency : undefined;
  if (!costCurrency) {
    outer: for (let i = 0; i < entries.length; i++) {
      const postings = entries[i].postings;
      for (let j = 0; j < postings.length; j++) {
        const posting = postings[j];
        if (posting.account === account && posting.costCurrency) {
          costCurrency = posting.costCurrency;
          break outer;
        }
      }
    }
  }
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
      if (entries[i].date <= asOf) filtered.push(entries[i]);
    }
    filtered.sort((a, b) => (a.date < b.date ? -1 : a.date > b.date ? 1 : a.sequence - b.sequence));
    ordered = filtered;
  }
  const costs: Record<string, number> = {};
  const costKeys: string[] = [];
  const beforeVals: number[] = [];
  const result = [];
  for (let i = 0; i < ordered.length; i++) {
    const entry = ordered[i];
    if (entry.date > asOf) {
      if (isSorted) break;
      continue;
    }
    const rawPostings = entry.postings;
    let firstMatch = -1;
    for (let j = 0; j < rawPostings.length; j++) {
      const posting = rawPostings[j];
      if (posting.account === account && posting.currency === currency) {
        firstMatch = j;
        break;
      }
    }
    if (firstMatch < 0) continue;
    const beforeHeld = held;
    const beforePaise = paise;
    const prevKeyCount = costKeys.length;
    for (let k = 0; k < prevKeyCount; k++) {
      beforeVals[k] = costs[costKeys[k]];
    }
    for (let j = firstMatch; j < rawPostings.length; j++) {
      const posting = rawPostings[j];
      if (j !== firstMatch && (posting.account !== account || posting.currency !== currency)) {
        continue;
      }
      if (posting.amount === 0) continue;
      const change = Math.round(posting.amount * factor);
      const code = posting.costCurrency || costCurrency || currency;
      if (change >= 0) {
        const existing = costs[code];
        if (existing === undefined) {
          costKeys.push(code);
          costs[code] = Math.round((posting.cost || 0) * 100);
        } else {
          costs[code] = existing + Math.round((posting.cost || 0) * 100);
        }
      } else if (held) {
        for (let k = 0; k < costKeys.length; k++) {
          const key = costKeys[k];
          costs[key] += Math.round((costs[key] * change) / held);
        }
      }
      paise = costs[costCurrency || code] || 0;
      held += change;
    }
    const outCosts: Record<string, number> = {};
    const outCostChanges: Record<string, number> = {};
    for (let k = 0; k < costKeys.length; k++) {
      const code = costKeys[k];
      const amount = costs[code];
      outCosts[code] = amount / 100;
      outCostChanges[code] = (amount - (k < prevKeyCount ? beforeVals[k] : 0)) / 100;
    }
    result.push({
      entry,
      date: entry.date,
      change: (held - beforeHeld) / factor,
      balance: held / factor,
      costChange: (paise - beforePaise) / 100,
      cost: paise / 100,
      costs: outCosts,
      costChanges: outCostChanges,
    });
  }
  return result;
}
/** Calculate each holding's activity without scanning the entire ledger for every fund. */
export function holdingActivities<T extends Entry, A extends { account: string; currency: string }>(
  entries: T[],
  funds: A[],
  asOf: string,
) {
  const activityFor = (account: A, rows: T[]) => ({
    account,
    activity: accountActivity(rows, account.account, account.currency, asOf),
  });
  if (funds.length <= 2) return funds.map((account) => activityFor(account, entries));

  // Keep input order, future entries and other commodities: the first cost currency
  // anywhere in the account supplies the default, even for earlier purchases.
  const byAccount = new Map<string, { rows: T[]; lastIndex: number }>();
  for (const { account } of funds) byAccount.set(account, { rows: [], lastIndex: -1 });
  for (let i = 0; i < entries.length; i++) {
    const entry = entries[i];
    for (const posting of entry.postings) {
      const group = byAccount.get(posting.account);
      // accountActivity handles all matching postings together, once per entry.
      if (group && group.lastIndex !== i) {
        group.rows.push(entry);
        group.lastIndex = i;
      }
    }
  }
  return funds.map((account) => activityFor(account, byAccount.get(account.account)!.rows));
}
/** The latest NAV on or before a day. */
export function priceOn(series: PriceSeries | undefined, day: string) {
  if (!series) return null;
  let low = 0;
  let high = series.dates.length - 1;
  let found = -1;
  while (low <= high) {
    const middle = (low + high) >> 1;
    if (series.dates[middle] <= day) {
      found = middle;
      low = middle + 1;
    } else high = middle - 1;
  }
  return found < 0
    ? null
    : { currency: series.currency, date: series.dates[found], nav: series.navs[found] };
}
// Statements value a holding to the smallest currency unit, units times NAV.
export const marketValue = (units: number, nav: number) => Math.round(units * nav * 100) / 100;
/**
 * Market value and cost of fund holdings on each NAV date from start to asOf, plus both ends.
 * Each holding is its activity (from accountActivity) and the fund's prices.
 */
export function valueSeries(
  holdings: {
    activity: { entry: { date: string }; balance: number; cost: number }[];
    prices: PriceSeries | undefined;
  }[],
  start: string,
  asOf: string,
) {
  const currencies = new Set(holdings.map((item) => item.prices?.currency).filter(Boolean));
  if (currencies.size > 1) throw new Error("Value series must contain one quote currency");
  const days = [
    ...new Set([
      start,
      ...holdings.flatMap(
        ({ prices }) => prices?.dates.filter((day) => day > start && day < asOf) || [],
      ),
      asOf,
    ]),
  ].sort();
  const points = days.map((day) => ({ day, value: 0, cost: 0 }));
  for (const { activity, prices } of holdings) {
    // A row too late for this day is also too late for every earlier day.
    // Walk back once, keeping the last eligible row even for same-day trades.
    let k = activity.length - 1;
    for (let i = points.length - 1; i >= 0; i--) {
      const point = points[i];
      while (k >= 0 && activity[k].entry.date > point.day) k--;
      if (k < 0) break;
      const row = activity[k];
      const price = priceOn(prices, point.day);
      if (price) point.value += marketValue(row.balance, price.nav);
      point.cost += row.cost;
    }
  }
  return points;
}
