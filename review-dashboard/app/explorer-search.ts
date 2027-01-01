import { readNumber } from "./amount-input";
import { accountFieldLabel, displayAccountLabel, searchText } from "./account-labels";
import type { Accounts } from "./account-metadata";
import type { DashboardTransaction as Transaction } from "./data-types";

/** One typed word. A number also finds the amount it states. */
type Word = { text: string; number?: { amount: number; inText: RegExp } };
type Searchable = { text: string; amounts: number[] };
export type EntryFilters = {
  text: string;
  category?: string;
  account?: string;
  /** Calendar dates, inclusive. */
  from?: string;
  to?: string;
};

const plain = (text: string) => searchText(text).replaceAll("’", "'");

// Other currency codes stay words, because "top 10" and "pen 20" are words too.
const beforeAmount = /(?<![\p{L}\p{N}])(?:rs\.?|inr|usd|eur|gbp)\s*(?=\d)/giu;

/** Reads “₹1,299.50” and “Rs 1299.50” as an amount, and every other word as text. A currency sign
 * alone is no word. */
function readWords(query: string): Word[] {
  return query
    .replace(beforeAmount, "")
    .trim()
    .split(/\s+/)
    .map((word) => word.replace(/\p{Sc}/gu, "").replace(/(?<=\d)[.,]$/, ""))
    .filter(Boolean)
    .map((word) => {
      const text = plain(word);
      const value = readNumber(word);
      if (value === null) return { text };
      // In text, a number is a reference, a house number or a card's last digits. Its first or
      // last digits find it; 499 in the middle of a long reference is chance.
      const digits = text.replace(/\D/g, "\\$&");
      return {
        text,
        number: {
          amount: Math.abs(Number(value)),
          inText: new RegExp(`(?<!\\d)${digits}|${digits}(?!\\d)`),
        },
      };
    });
}

const accountTexts = new WeakMap<Accounts, Map<string, string>>();
/** An account's path and each name the page shows for it. */
function accountText(path: string, label: string, accounts: Accounts) {
  let texts = accountTexts.get(accounts);
  if (!texts) accountTexts.set(accounts, (texts = new Map()));
  let names = texts.get(path);
  if (names === undefined) {
    names = plain(
      [
        ...new Set([
          path,
          label,
          displayAccountLabel(path, accounts),
          accountFieldLabel(path, accounts),
        ]),
      ].join("\n"),
    );
    texts.set(path, names);
  }
  return names;
}

// An entry is read once per snapshot, when a search first reaches it.
const searchables = new WeakMap<Transaction, Searchable>();
function searchable(item: Transaction, accounts: Accounts) {
  let found = searchables.get(item);
  if (!found) {
    const amounts = [item.amount];
    for (const { amount, cost } of item.postings) {
      amounts.push(Math.abs(amount));
      if (cost !== undefined) amounts.push(Math.abs(cost));
    }
    if (item.originalAmount) amounts.push(Math.abs(parseFloat(item.originalAmount)));
    found = {
      text: [
        plain([item.description, item.category, ...item.notes, ...item.references].join("\n")),
        ...item.postings.map(({ account, label }) => accountText(account, label, accounts)),
      ].join("\n"),
      amounts,
    };
    searchables.set(item, found);
  }
  return found;
}

const within = (path: string, account: string) =>
  path === account || path.startsWith(account + ":");

/** The entries that hold every typed word, in any field and order, and pass each filter. */
export function findEntries(
  entries: readonly Transaction[],
  { text, category, account, from, to }: EntryFilters,
  accounts: Accounts,
) {
  const words = readWords(text);
  return entries.filter((item) => {
    if (category && item.category !== category) return false;
    if ((from && item.date < from) || (to && item.date > to)) return false;
    if (account && !item.postings.some((posting) => within(posting.account, account))) return false;
    if (!words.length) return true;
    const entry = searchable(item, accounts);
    return words.every(({ text: word, number }) =>
      number
        ? entry.amounts.some((amount) => Math.abs(amount - number.amount) < 1e-6) ||
          (entry.text.includes(word) && number.inText.test(entry.text))
        : entry.text.includes(word),
    );
  });
}
