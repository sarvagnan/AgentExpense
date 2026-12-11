import { dashboard } from "./data";
import { localDate } from "./date-time";

/** A rule's row (and its saved bill) on Forecast › Rules. */
export const ruleHref = (id: string) =>
  `${import.meta.env.BASE_URL}forecast/?section=rules#rule-${encodeURIComponent(id)}`;

export const entryHref = (id: string) => {
  const row = dashboard.transactions.find((e) => e.id === id || e.storeId === id);
  return `${import.meta.env.BASE_URL}explorer/?month=${row?.date.slice(0, 7) || localDate().slice(0, 7)}&entry=${encodeURIComponent(row?.id || id)}`;
};
