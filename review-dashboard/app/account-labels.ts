import type { Accounts } from "./account-metadata";
import { currentAccounts as accountMetadata } from "../scripts/account-metadata.mjs";
import { accountLabel } from "../scripts/account-metadata.mjs";
/** Compact list labels only. Full account paths remain in data, search and details. */
export function displayAccountLabel(account: string, metadata: Accounts = accountMetadata()) {
  if (metadata[account]?.kind) return accountLabel(account, metadata);
  return account.split(/:| · /).slice(-2).join(" · ");
}

const separator = " › ";
// A person's own accounts: `Mira:Accounts Payable:Me:Dinner`.
const personPath =
  /^(?!(?:Assets|Liabilities|Equity|Income|Expenses):)([^:]+):Accounts (?:Payable|Receivable):(?:[^:]+:)*([^:]+)$/;

function fieldLabel(account: string, metadata: Accounts) {
  const person = personPath.exec(account);
  const own = metadata[account]?.kind && metadata[account].label;
  if (person && (!own || own === person[2])) return [person[1], person[2]].join(separator);
  if (metadata[account]?.kind) return accountLabel(account, metadata);
  const parts = account.split(":");
  return (
    parts.length > 1 && (parts[0] === "Expenses" || parts[0] === "Income") ? parts.slice(1) : parts
  ).join(separator);
}

/** Expand only colliding labels, keeping paths independent of their display names. */
export function accountFieldLabels(
  metadata: Accounts,
  paths: Iterable<string> = Object.keys(metadata),
) {
  const labels = new Map(Array.from(paths, (path) => [path, fieldLabel(path, metadata)]));
  const alternatives = new Map<string, string[]>();
  let changed = true;
  while (changed) {
    changed = false;
    const counts = new Map<string, number>();
    for (const label of labels.values()) counts.set(label, (counts.get(label) ?? 0) + 1);
    for (const [path, label] of labels) {
      if (counts.get(label) === 1) continue;
      let names = alternatives.get(path);
      if (!names) {
        const parts = path.split(":");
        const visible = label.split(separator);
        const parents = parts.slice(0, -1).filter((part) => !visible.includes(part));
        names = parents.map((_, index) => [...parents.slice(-(index + 1)), label].join(separator));
        // A display name hides the account's own last segment, which tells it apart best.
        const leaf = parts.at(-1)!;
        if (!visible.includes(leaf)) names.unshift([leaf, label].join(separator));
        names.push(path);
        alternatives.set(path, names);
      }
      const next = names.shift();
      if (next !== undefined) {
        labels.set(path, next);
        changed = true;
      }
    }
  }
  return labels;
}

const declaredLabels = new WeakMap<Accounts, Map<string, string>>();
/** The name forms and cards show for an account: its own label, its category path
 * (`Rule Workflow › Hawthorn dues`) or `Mira › Dinner`, longer only when two accounts share it.
 * Field values stay full ledger paths. */
export function accountFieldLabel(account: string, metadata: Accounts = accountMetadata()) {
  let labels = declaredLabels.get(metadata);
  if (!labels) {
    labels = accountFieldLabels(metadata);
    declaredLabels.set(metadata, labels);
  }
  return labels.get(account) ?? fieldLabel(account, metadata);
}

export const searchText = (text: string) =>
  text.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase();
const searchWords = (text: string) => searchText(text).match(/[\p{L}\p{N}]+/gu) ?? [];
const descriptionWords = (text: string) =>
  new Set(searchWords(text).filter((word) => word.length > 1));

type AccountEntry = {
  date: string;
  description: string;
  postings: { account: string; amount?: number }[];
};
type Group = { key: string; label: string; order: number };
export type IndexedAccount = {
  path: string;
  label: string;
  group: Group;
  starts: string[];
  /** The account's own last name and other names, without the groups it is in. */
  own: string[];
  search: string;
  uses: number;
  /** Position by name, so lists sort without comparing text again. */
  order: number;
};

function accountGroup(path: string, kind: string | undefined): Group {
  const [root, parent] = path.split(":");
  if (kind === "person" || personPath.test(path))
    return { key: "people", label: "People", order: 1 };
  if (kind || root === "Assets" || root === "Liabilities")
    return { key: "accounts", label: "Accounts", order: 0 };
  if (root === "Income") return { key: "income", label: "Income", order: 2 };
  if (root === "Expenses" && parent) return { key: "expense:" + parent, label: parent, order: 3 };
  return { key: "other", label: "Other", order: 4 };
}

/** What an entry was for and what paid it: its largest account on each side. Fees and taxes
 * itemised on a receipt would otherwise outnumber the categories people choose. */
function leadingAccounts(postings: AccountEntry["postings"]) {
  const totals = new Map<string, number>();
  for (const { account, amount = 0 } of postings)
    totals.set(account, (totals.get(account) ?? 0) + amount);
  const most = Math.max(...totals.values()),
    least = Math.min(...totals.values());
  return [...totals].filter(([, total]) => total === most || total === least).map(([path]) => path);
}

const names = new Intl.Collator();
export function createAccountIndex(metadata: Accounts, entries: AccountEntry[], today: string) {
  const paths = new Set(Object.keys(metadata));
  const uses = new Map<string, number>();
  const mentions = new Map<string, { entries: number; accounts: Map<string, number> }>();
  const recent = new Date(Date.parse(today) - 89 * 86_400_000).toISOString().slice(0, 10);
  for (const entry of entries) {
    for (const { account } of entry.postings) paths.add(account);
    const accounts = leadingAccounts(entry.postings);
    for (const path of accounts) {
      if (entry.date >= recent && entry.date <= today) uses.set(path, (uses.get(path) ?? 0) + 1);
    }
    for (const word of descriptionWords(entry.description)) {
      let mention = mentions.get(word);
      if (!mention) mentions.set(word, (mention = { entries: 0, accounts: new Map() }));
      mention.entries++;
      for (const path of accounts)
        mention.accounts.set(path, (mention.accounts.get(path) ?? 0) + 1);
    }
  }
  const labels = accountFieldLabels(metadata, paths);
  // “— SBI UPI” says what paid, not what it was for.
  const payers = new Set(
    Object.keys(metadata)
      .filter((path) => metadata[path].kind)
      .flatMap((path) => searchWords([path.split(":").at(-1), labels.get(path)].join(" "))),
  );
  const accounts: IndexedAccount[] = Array.from(labels, ([path, label]) => {
    const meta = metadata[path];
    const starts = [...path.split(":"), ...label.split(separator), ...(meta?.aliases ?? [])].map(
      searchText,
    );
    return {
      path,
      label,
      starts,
      own: [path.split(":").at(-1)!, label.split(separator).at(-1)!, ...(meta?.aliases ?? [])].map(
        searchText,
      ),
      search: starts.join("\n"),
      group: accountGroup(path, meta?.kind),
      uses: uses.get(path) ?? 0,
      order: 0,
    };
  });
  accounts.sort((a, b) => names.compare(a.label, b.label) || names.compare(a.path, b.path));
  accounts.forEach((account, order) => (account.order = order));
  const byName = (a: IndexedAccount, b: IndexedAccount) => a.order - b.order;
  const byUse = (a: IndexedAccount, b: IndexedAccount) => b.uses - a.uses || byName(a, b);
  accounts.sort(byUse);
  return {
    accounts,
    labels,
    byName,
    suggest(choices: IndexedAccount[], hint = "") {
      const scores = new Map<string, number>();
      for (const word of descriptionWords(hint)) {
        const mention = mentions.get(word);
        // A word in many entries, such as “at”, says little about any one account.
        for (const [path, count] of mention?.accounts ?? [])
          scores.set(path, (scores.get(path) ?? 0) + count / mention!.entries);
        for (const { own, path } of choices)
          if (own.includes(word) && (metadata[path]?.kind || !payers.has(word)))
            scores.set(path, (scores.get(path) ?? 0) + 1);
      }
      const similar = choices
        .filter((a) => scores.has(a.path))
        .sort((a, b) => scores.get(b.path)! - scores.get(a.path)! || byUse(a, b))
        .slice(0, 6);
      for (const account of choices) {
        if (similar.length === 6 || !account.uses) break;
        if (!similar.includes(account)) similar.push(account);
      }
      return similar;
    },
  };
}

/** Matches that start a word's own name come first, and an account named by the words comes
 * before the accounts inside it. Each rank keeps the use/name order, and undisplayed results
 * are counted too. */
export function searchAccounts(accounts: IndexedAccount[], query: string) {
  const words = searchWords(query);
  const ranks = Array.from({ length: 2 * words.length + 2 }, (): IndexedAccount[] => []);
  let count = 0;
  for (const account of accounts) {
    if (!words.every((word) => account.search.includes(word))) continue;
    count++;
    let leading = 0;
    for (const word of words) if (account.starts.some((part) => part.startsWith(word))) leading++;
    const own = words.some((word) => account.own.some((part) => part.startsWith(word)));
    const rank = ranks[2 * leading + Number(own)];
    if (rank.length < 50) rank.push(account);
  }
  return { count, matches: ranks.reverse().flat().slice(0, 50) };
}

export const accountKindParents = {
  bank: "Assets:Bank",
  card: "Liabilities:Credit Cards",
  cash: "Assets:Cash",
  wallet: "Assets:Wallets",
  loan: "Liabilities:Loans",
  investment: "Assets:Investments",
  person: "Assets:People",
  points: "Assets:Points",
};

export function newAccountPath(name: string, parent: string, kind = "", customPaths = false) {
  name = name.trim();
  if (!name) return "";
  const full = name.includes(":");
  const path = full ? name : parent.trim() + ":" + name;
  const parts = path.split(":");
  const roots = kind ? ["Assets", "Liabilities"] : ["Expenses", "Income", "Equity"];
  // Finish accepts the ledger’s existing naming conventions. Settings also checks the root.
  if (
    (!(customPaths && full) && !roots.includes(parts[0])) ||
    parts.some((part) => !part || part !== part.trim()) ||
    /^[([*!;]/.test(path) ||
    /[;\p{Cc}]|  /u.test(path) ||
    /\s|\p{Z}/u.test(path.replaceAll(" ", ""))
  )
    return "";
  if (!kind && /^(Assets|Liabilities):/.test(path)) return "";
  return path;
}

type Posting = { account: string; amount: number; label: string };
/** Combine repeated item postings before choosing the largest account on a side. */
export function summarizeAccounts(postings: Posting[], metadata: Accounts = accountMetadata()) {
  const amounts = new Map<string, number>();
  for (const posting of postings)
    amounts.set(posting.account, (amounts.get(posting.account) || 0) + Math.abs(posting.amount));
  const accounts = [...amounts].sort((a, b) => b[1] - a[1]).map(([account]) => account);
  return {
    short: accounts.length
      ? `${displayAccountLabel(accounts[0], metadata)}${accounts.length > 1 ? ` + ${accounts.length - 1} more` : ""}`
      : "—",
    full: accounts.join(" + ") || "—",
  };
}
