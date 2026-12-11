/** Shared account behavior. Paths are identities; metadata supplies their meaning. */
export const paymentKinds = ["bank", "card", "cash", "wallet", "loan", "person"];
const paymentKindSet = new Set(paymentKinds);
export const groupNames = {
  bank: "Banks",
  card: "Credit cards",
  wallet: "Prepaid",
  investment: "Investments",
  person: "People",
  loan: "Loans",
  cash: "Cash",
  points: "Points",
};

const EMPTY_ACCOUNTS = Object.freeze({});
const metadataCache = new WeakMap();
const cacheFor = (accounts) => {
  const key = accounts && typeof accounts === "object" ? accounts : EMPTY_ACCOUNTS;
  let entry = metadataCache.get(key);
  if (!entry) {
    entry = {
      points: null,
      payments: null,
      labels: new Map(),
      categories: new Map(),
    };
    metadataCache.set(key, entry);
  }
  return entry;
};

export const pointsCodes = (accounts = EMPTY_ACCOUNTS) => {
  const entry = cacheFor(accounts);
  if (entry.points) return entry.points;
  const codes = new Set();
  for (const account in accounts) {
    const meta = accounts[account];
    if (meta && meta.kind === "points") codes.add(meta.currency);
  }
  entry.points = codes;
  return codes;
};

export const accountLabel = (account, accounts = EMPTY_ACCOUNTS) => {
  const entry = cacheFor(accounts);
  const cached = entry.labels.get(account);
  if (cached !== undefined) return cached;
  let label = accounts[account]?.label;
  if (!label) {
    const colon = account.lastIndexOf(":");
    label = (colon === -1 ? account : account.slice(colon + 1)) || account;
  }
  if (entry.labels.size < 4096) entry.labels.set(account, label);
  return label;
};

export const accountKind = (account, accounts = EMPTY_ACCOUNTS) => accounts[account]?.kind;

export function expenseCategory(account, accounts = EMPTY_ACCOUNTS) {
  const entry = cacheFor(accounts);
  const cached = entry.categories.get(account);
  if (cached !== undefined) return cached;
  const parts = account.split(":");
  let result = null;
  if (parts[0] === "Expenses") {
    for (let length = parts.length; length > 0; length--) {
      const category = accounts[parts.slice(0, length).join(":")]?.category;
      if (category) {
        result = category;
        break;
      }
    }
  }
  if (result === null) {
    const first = parts[1] || "Other";
    result = first === "Food" ? "Food & dining" : first;
  }
  if (entry.categories.size < 4096) entry.categories.set(account, result);
  return result;
}

const segmentCache = new Map();
const lowerSegments = (account) => {
  let segments = segmentCache.get(account);
  if (!segments) {
    if (segmentCache.size >= 4096) segmentCache.clear();
    segments = account.toLowerCase().split(":");
    segmentCache.set(account, segments);
  }
  return segments;
};

export const hasSegment = (account, words) => {
  const segments = lowerSegments(account);
  for (let i = 0; i < segments.length; i++) {
    const segment = segments[i];
    for (let j = 0; j < words.length; j++) {
      if (segment === words[j].toLowerCase()) return true;
    }
  }
  return false;
};

/** @returns {Record<string, any>} */
export const paymentAccounts = (accounts = EMPTY_ACCOUNTS) => {
  const entry = cacheFor(accounts);
  if (entry.payments) return entry.payments;
  /** @type {Record<string, any>} */
  const result = {};
  for (const account in accounts) {
    const meta = accounts[account];
    if (meta && paymentKindSet.has(meta.kind)) result[account] = meta;
  }
  entry.payments = result;
  return result;
};
export const defaultAccount = (accounts = {}) =>
  Object.keys(accounts).find((account) => accounts[account].kind === "bank") ||
  Object.keys(accounts).find((account) => accounts[account].kind) ||
  "";
export function reviewKeys(ledger) {
  const legacy = ledger.review?.storageKey;
  const decisions = legacy || `agentexpense-review-v2:${ledger.id}`;
  return {
    decisions,
    drafts: legacy
      ? `${legacy.replace(/-v2$/, "")}-drafts-v1`
      : `agentexpense-review-drafts-v1:${ledger.id}`,
    exported: legacy
      ? `${legacy.replace(/-v2$/, "")}-exported-at`
      : `agentexpense-review-exported-at:${ledger.id}`,
  };
}

// A complete runtime snapshot publishes metadata together with the dashboard.
/** @type {Record<string, any>} */
let selectedAccounts = {};
let selectedPoints = new Set();
export const currentAccounts = () => selectedAccounts;
export const isPointsCurrency = (currency) => selectedPoints.has(currency);
export const setCurrentAccounts = (accounts) => {
  selectedAccounts = accounts || {};
  selectedPoints = pointsCodes(selectedAccounts);
};
