/** What earlier entries suggest for the words typed in Add: the closest ones vote. */

/** An earlier payment or receipt, or an active rule. The newest entry comes first, rules last. */
export type PastEntry = {
  name: string;
  /** What was typed in Add for it. */
  typed?: string;
  /** What the money was for. An order of many items has the account they share. */
  account: string;
  /** The account that paid, or that received the money. */
  pay: string;
  amount: string;
  currency: string;
  pattern: string | null;
  /** A rule's own amount, which is always the usual one. */
  rule?: true;
};
export type Guess = {
  /** Who was paid, when the typed words name them. */
  payee: string;
  account: string;
  pay: string;
  amount: string;
  currency: string;
  pattern: string | null;
};
type Indexed = {
  rows: PastEntry[];
  /** The rows that hold a word, and how much the word says about each. */
  words: Map<string, [row: number, weight: number][]>;
  vocabulary: string[];
  /** Accounts with others under them: a shop's shelf, never one item. */
  groups: Set<string>;
};

/** Entries that agree less than this with the typed words suggest nothing. */
const CLOSE_ENOUGH = 0.45;
/** An amount or a pattern is taken only from an entry the words clearly name. */
const CLEARLY_NAMED = 0.7;
const VOTERS = 8;
const MONEY_WORDS =
  "account amount bill card cash credit debit inr money order paid pay paying payment pays rs upi wallet";
const FILLERS = new Set(
  `a an and at been bought by for from got has have her him his i in is it its just me my new of on the their this to today via was with yesterday ${MONEY_WORDS}`.split(
    " ",
  ),
);
/** Words for a kind of spending say less than a name does. */
const KINDS = new Set(
  "breakfast cab coffee dinner drinks food groceries lunch membership monthly petrol renew renewal renewed month months plan snacks subscription taxi year yearly years".split(
    " ",
  ),
);
const SEPARATOR = / [—–·] /;

const wordsOf = (text: string) =>
  text
    .toLowerCase()
    .normalize("NFKD")
    .replace(/\p{M}/gu, "")
    .replace(/['’]s?(?![\p{L}\p{N}])|['’]/gu, "")
    .match(/[\p{L}\p{N}]+/gu)
    ?.filter((word) => /\p{L}/u.test(word) && word.length > 1 && !FILLERS.has(word)) || [];
/** "Pocket Casts" is also found as "PocketCasts". */
const joined = (words: string[]) => words.slice(1).map((word, index) => words[index] + word);
const payeeOf = (name: string) => name.split(SEPARATOR, 1)[0].trim();

function indexEntries(rows: PastEntry[]): Indexed {
  const words: Indexed["words"] = new Map();
  rows.forEach((row, index) => {
    const own = new Map<string, number>();
    const add = (text: string, weight: number) => {
      const list = wordsOf(text);
      for (const word of [...list, ...joined(list)])
        if ((own.get(word) || 0) < weight) own.set(word, weight);
    };
    const payee = payeeOf(row.name);
    add(payee, 1);
    add(row.name.slice(payee.length), 0.6);
    add(row.account.split(":").slice(1).join(" "), 0.8);
    if (row.typed) add(row.typed, 1);
    for (const [word, weight] of own) {
      const found = words.get(word);
      if (found) found.push([index, weight]);
      else words.set(word, [[index, weight]]);
    }
  });
  const groups = new Set<string>();
  for (const { account } of rows)
    for (let end = account.lastIndexOf(":"); end > 0; end = account.lastIndexOf(":", end - 1))
      groups.add(account.slice(0, end));
  return { rows, words, vocabulary: [...words.keys()], groups };
}

const indexes = new WeakMap<PastEntry[], Indexed>();
function indexOf(rows: PastEntry[]) {
  let index = indexes.get(rows);
  if (!index) indexes.set(rows, (index = indexEntries(rows)));
  return index;
}

/** How much of the typed words each entry has: all of them is 1. Rare words count for more. */
function closeness({ rows, words, vocabulary }: Indexed, typed: string[]) {
  const rarity = (word: string) =>
    Math.log(1 + rows.length / (1 + (words.get(word)?.length || 0))) * (KINDS.has(word) ? 0.4 : 1);
  const shares = new Map<number, Map<string, number>>();
  const share = (row: number, word: string, value: number) => {
    let own = shares.get(row);
    if (!own) shares.set(row, (own = new Map()));
    if ((own.get(word) || 0) < value) own.set(word, value);
  };
  const unique = [...new Set(typed)];
  for (const word of unique) {
    const exact = words.get(word);
    if (exact) for (const [row, weight] of exact) share(row, word, rarity(word) * weight);
    else if (word.length > 2)
      for (const longer of vocabulary.filter((known) => known.startsWith(word)).slice(0, 8))
        for (const [row, weight] of words.get(longer)!)
          share(row, word, Math.min(rarity(word), rarity(longer)) * weight * 0.8);
  }
  joined(typed).forEach((pair, index) => {
    for (const [row, weight] of words.get(pair) || [])
      for (const word of [typed[index], typed[index + 1]]) share(row, word, rarity(word) * weight);
  });
  // A name that no entry has says that this is something new.
  const total = unique.reduce(
    (sum, word) => sum + rarity(word) * (words.has(word) ? 1 : UNKNOWN),
    0,
  );
  return new Map(
    [...shares].map(([row, own]) => [row, [...own.values()].reduce((a, b) => a + b, 0) / total]),
  );
}
const UNKNOWN = 0.7;

/** The value that most of the entries have, the newest counting for more. */
function majority<T>(rows: T[], value: (row: T) => string, needed: number) {
  const votes = new Map<string, number>();
  let all = 0;
  rows.forEach((row, index) => {
    const vote = 1 / (1 + index / 4);
    all += vote;
    votes.set(value(row), (votes.get(value(row)) || 0) + vote);
  });
  const [winner, count] = [...votes].reduce((a, b) => (b[1] > a[1] ? b : a), ["", 0]);
  return count >= all * needed ? winner : "";
}

/** The most exact account that most of the entries share. */
function sharedAccount(accounts: string[]) {
  const depth = Math.max(...accounts.map((account) => account.split(":").length));
  for (let length = depth; length > 1; length--) {
    const shared = majority(accounts, (a) => a.split(":").slice(0, length).join(":"), 0.6);
    if (shared.includes(":")) return shared;
  }
  return "";
}

/** "Fablemart:Books:The Long Way" is one book: another order from Fablemart gets "Fablemart:Books". */
function withoutItem(row: PastEntry, typed: Set<string>, groups: Set<string>) {
  const parts = row.account.split(":");
  const payee = wordsOf(payeeOf(row.name));
  const named = parts.findIndex(
    (part, index) =>
      (index > 0 || row.pattern === "payback") &&
      payee.some((word) => wordsOf(part).includes(word)),
  );
  if (named < 0) return row.account;
  while (
    parts.length > Math.max(named + 1, 2) &&
    !groups.has(parts.join(":")) &&
    !wordsOf(parts[parts.length - 1]).some((word) => typed.has(word))
  )
    parts.pop();
  return parts.join(":");
}

export function guessFrom(
  history: PastEntry[] | undefined,
  text: string,
  only: (row: PastEntry) => boolean = () => true,
  pattern?: string,
): Guess | undefined {
  if (!history?.length) return undefined;
  const index = indexOf(history);
  const words = wordsOf(text);
  if (!words.length) return undefined;
  const scores = [...closeness(index, words)]
    .filter(([row]) => only(history[row]))
    // A cab to a café is no guide to dinner there.
    .map(([row, score]) => {
      const other = pattern && history[row].pattern && history[row].pattern !== pattern;
      return [row, other ? score * 0.6 : score] as const;
    });
  const best = Math.max(0, ...scores.map(([, score]) => score));
  if (best < CLOSE_ENOUGH) return undefined;
  const close = scores
    .filter(([, score]) => score >= best * 0.85)
    .sort(([a], [b]) => a - b)
    .map(([row]) => history[row]);
  // A rule is only a plan: real payments, when there are any, say more.
  const paid = close.filter((row) => !row.rule);
  const rows = (paid.length ? paid : close).slice(0, VOTERS);
  const typed = new Set(words);
  const clear = best >= CLEARLY_NAMED;
  const payee = payeeOf(rows[0].name);
  const [last, before] = rows;
  const plan = close.find((row) => row.rule);
  const repeated =
    (plan && plan.amount === last.amount && plan.currency === last.currency) ||
    (before && last.amount === before.amount && last.currency === before.currency);
  return {
    payee: wordsOf(payee).every((word) => typed.has(word)) ? payee : "",
    account: sharedAccount(rows.map((row) => withoutItem(row, typed, index.groups))),
    // Two payments in a row from another account mean a change of habit.
    pay: before && last.pay === before.pay ? last.pay : majority(rows, (row) => row.pay, 0.55),
    ...(clear && repeated
      ? { amount: last.amount, currency: last.currency }
      : { amount: "", currency: "" }),
    pattern: clear ? majority(rows, (row) => row.pattern || "", 0.55) || null : null,
  };
}

/** The account that nearly every recent payment of this kind used. */
export function usualPayer(
  history: PastEntry[] | undefined,
  only: (row: PastEntry) => boolean,
  enough: number,
) {
  const recent = (history || []).filter((row) => !row.rule && only(row)).slice(0, 40);
  return recent.length < enough ? "" : majority(recent, (row) => row.pay, 0.75);
}
