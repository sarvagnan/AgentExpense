export type SortKey = "date" | "description" | "category" | "paymentLabel" | "status" | "amount";
export type SortDirection = "asc" | "desc";

type SortableTransaction = {
  date: string;
  description: string;
  category: string;
  paymentLabel: string;
  status: string;
  currency?: string;
  amount: number;
  sequence: number;
};

const textCollator = new Intl.Collator("en", { numeric: true, sensitivity: "base" });

const compareIsoDate = (a: string, b: string) => (a < b ? -1 : a > b ? 1 : 0);

export function sortTransactions<T extends SortableTransaction>(
  rows: readonly T[],
  key: SortKey,
  direction: SortDirection,
  valueOf?: (item: T) => string | number,
): T[] {
  const factor = direction === "asc" ? 1 : -1;
  if (key === "date" && !valueOf) {
    return [...rows].sort(
      (a, b) => factor * (compareIsoDate(a.date, b.date) || a.sequence - b.sequence),
    );
  }
  if (key === "amount") {
    return [...rows].sort((a, b) => {
      const ca = a.currency || "";
      const cb = b.currency || "";
      const primary = ca === cb ? a.amount - b.amount : ca < cb ? -1 : 1;
      return factor * (primary || compareIsoDate(a.date, b.date) || a.sequence - b.sequence);
    });
  }
  if (valueOf) {
    return [...rows].sort((a, b) => {
      const av = String(valueOf(a));
      const bv = String(valueOf(b));
      const primary = av === bv ? 0 : textCollator.compare(av, bv);
      return factor * (primary || compareIsoDate(a.date, b.date) || a.sequence - b.sequence);
    });
  }
  return [...rows].sort((a, b) => {
    const av = a[key];
    const bv = b[key];
    const primary = av === bv ? 0 : textCollator.compare(String(av), String(bv));
    return factor * (primary || compareIsoDate(a.date, b.date) || a.sequence - b.sequence);
  });
}
