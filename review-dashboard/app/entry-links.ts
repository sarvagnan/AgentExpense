import { useMemo, useSyncExternalStore } from "react";
import { dashboard, subscribeData } from "./data";
import type { DashboardTransaction } from "./data-types";
import { localDate } from "./date-time";
import type { Rule } from "./live/rules-api";

/** A rule's row (and its saved bill) on Forecast › Rules. */
export const ruleHref = (id: string) =>
  `${import.meta.env.BASE_URL}forecast/?section=rules#rule-${encodeURIComponent(id)}`;

const explorerHref = (id: string, row?: DashboardTransaction) =>
  `${import.meta.env.BASE_URL}explorer/?month=${row?.date.slice(0, 7) || localDate().slice(0, 7)}&entry=${encodeURIComponent(row?.id || id)}`;

export const entryHref = (id: string) =>
  explorerHref(
    id,
    dashboard.transactions.find((e) => e.id === id || e.storeId === id),
  );

const getTransactions = () => dashboard.transactions;

/** Resolve just the displayed payments. Removing each ID on its first match
 * preserves find's ordering even when an entry ID is another row's store ID. */
export function useLastPaymentLinks(rules: Rule[]) {
  const transactions = useSyncExternalStore(subscribeData, getTransactions, getTransactions);
  return useMemo(() => {
    const ids = rules.flatMap((rule) => (rule.last_payment ? [rule.last_payment.id] : []));
    if (ids.length < 2) return entryHref;
    const pending = new Set(ids);
    const found = new Map<string, DashboardTransaction>();
    for (const row of transactions) {
      if (pending.delete(row.id)) found.set(row.id, row);
      if (row.storeId !== undefined && pending.delete(row.storeId)) found.set(row.storeId, row);
      if (!pending.size) break;
    }
    return (id: string) => explorerHref(id, found.get(id));
  }, [rules, transactions]);
}
