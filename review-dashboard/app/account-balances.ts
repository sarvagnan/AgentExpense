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
  const accounts = new Map<
    string,
    {
      key: string;
      account: string;
      currency: string;
      balance: number;
      group: string;
      factor: number;
    }
  >();
  for (const [account, { kind, currency }] of Object.entries(metadata)) {
    if (kind !== "points" || !currency) continue;
    const key = `${account}\0${currency}`;
    accounts.set(key, { key, account, currency, balance: 0, group: "Points", factor: 1 });
  }
  for (const entry of entries) {
    if (entry.date > asOf) continue;
    for (const { account, currency, amount } of entry.postings) {
      if (isNominalAccount(account)) continue;
      const key = `${account}\0${currency}`;
      let row = accounts.get(key);
      if (!row) {
        const group = accountGroup(account, metadata);
        row = {
          key,
          account,
          currency,
          balance: 0,
          group,
          factor: group === "Points" ? 1 : scale(currency),
        };
        accounts.set(key, row);
      }
      row.balance += row.group === "Points" ? amount : Math.round(amount * row.factor);
    }
  }
  return [...accounts.values()]
    .map(({ key, account, currency, balance, group, factor }) => ({
      key,
      account,
      currency,
      balance: balance / factor,
      group,
    }))
    .sort((a, b) => a.account.localeCompare(b.account) || a.currency.localeCompare(b.currency));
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
  const ordered = entries
    .filter((entry) => entry.date <= asOf)
    .sort((a, b) => (a.date < b.date ? -1 : a.date > b.date ? 1 : a.sequence - b.sequence));
  const costs: Record<string, number> = {};
  const result = [];
  for (const entry of ordered) {
    const postings = entry.postings.filter(
      (posting) => posting.account === account && posting.currency === currency,
    );
    if (!postings.length) continue;
    const beforeHeld = held;
    const beforePaise = paise;
    const beforeCosts = { ...costs };
    for (const posting of postings) {
      if (posting.amount === 0) continue;
      const change = Math.round(posting.amount * factor);
      const code = posting.costCurrency || costCurrency || currency;
      if (change >= 0) {
        const amount = Math.round((posting.cost || 0) * 100);
        costs[code] = costs[code] === undefined ? amount : costs[code] + amount;
      } else if (held) {
        for (const key of Object.keys(costs))
          costs[key] += Math.round((costs[key] * change) / held);
      }
      paise = costs[costCurrency || code] || 0;
      held += change;
    }
    const outCosts: Record<string, number> = {};
    const outCostChanges: Record<string, number> = {};
    for (const [code, amount] of Object.entries(costs)) {
      outCosts[code] = amount / 100;
      outCostChanges[code] = (amount - (beforeCosts[code] ?? 0)) / 100;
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
