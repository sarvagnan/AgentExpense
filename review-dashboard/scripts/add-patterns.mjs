import { mainPostings, payer as rulePayer, varyingPayments } from "./recurring-ui.mjs";
import { hasExtension } from "./ledger-modules.mjs";
import { accountLabel, expenseCategory, hasSegment, paymentAccounts } from "./account-metadata.mjs";
// Category/pattern words describe an expense, not the merchant that chose a payment.
const GENERIC_NAMES = new Set([
  "fuel",
  "fuels",
  "petrol",
  "diesel",
  "bunk",
  "taxi",
  "cab",
  "auto",
  "ride",
  "transport",
  "subscriptions",
  "subscription",
  "renewal",
  "dining",
  "restaurants",
  "eating out",
  "dinner",
  "lunch",
  "breakfast",
  "snacks",
  "coffee",
  "food",
  "groceries",
  "rent",
  "home",
  "housing",
  "utilities",
  "bills",
]);
const ALIAS_SPLIT_RE = /\s+[—–·]\s+/;
const PAT_REWARDS = 1;
const PAT_FUEL = 2;
const PAT_RIDE = 4;
const PAT_SUB = 8;
const PAT_DINING = 16;
const accountPatternCache = new Map();
function accountPatternBits(account) {
  let bits = accountPatternCache.get(account);
  if (bits !== undefined) return bits;
  bits = 0;
  if (account === "Income" || account.startsWith("Income:")) {
    if (hasSegment(account, ["Reward", "Rewards", "Cashback"])) bits |= PAT_REWARDS;
  } else if (account === "Expenses" || account.startsWith("Expenses:")) {
    if (hasSegment(account, ["Fuel"])) bits |= PAT_FUEL;
    if (hasSegment(account, ["Taxi", "Cab", "Auto", "Ride"])) bits |= PAT_RIDE;
    if (hasSegment(account, ["Subscriptions"])) bits |= PAT_SUB;
    if (hasSegment(account, ["Dining", "Restaurants", "Eating Out"])) bits |= PAT_DINING;
  }
  accountPatternCache.set(account, bits);
  return bits;
}
/** Historical suggestions use account meanings and generic category segments. */
export function patternOf(entry, metadata = {}) {
  let bankNeg = false;
  let cardPos = false;
  let personNeg = false;
  let bankOrCashPos = false;
  let bits = 0;
  const postings = entry.postings;
  for (let i = 0; i < postings.length; i++) {
    const p = postings[i];
    if (p.points) continue;
    const kind = metadata[p.account]?.kind;
    const amt = Number(p.amount);
    if (amt < 0) {
      if (kind === "bank") bankNeg = true;
      else if (kind === "person") personNeg = true;
    } else if (amt > 0) {
      if (kind === "card") cardPos = true;
      else if (kind === "bank" || kind === "cash") bankOrCashPos = true;
    }
    bits |= accountPatternBits(p.account);
  }
  if (bankNeg && cardPos) return "cardbill";
  if (personNeg && bankOrCashPos) return "payback";
  if (bits & PAT_REWARDS) return "rewards";
  if (bits & PAT_FUEL) return "fuel";
  if (bits & PAT_RIDE) return "ride";
  if (bits & PAT_SUB) return "sub";
  if (bits & PAT_DINING) return "dining";
  return null;
}

function varyingDetailsFromPaid(paid, metadata) {
  const history = [];
  const limit = Math.min(paid.length, 12);
  for (let i = 0; i < limit; i++) {
    const e = paid[i];
    history.push({
      id: e.id,
      date: e.date,
      amount: String(mainPostings(e, metadata)[0].amount),
    });
  }
  let min = null;
  let max = null;
  const lastLimit = Math.min(history.length, 3);
  if (lastLimit > 0) {
    let minVal = Number(history[0].amount);
    let maxVal = minVal;
    for (let i = 1; i < lastLimit; i++) {
      const v = Number(history[i].amount);
      if (v < minVal) minVal = v;
      if (v > maxVal) maxVal = v;
    }
    min = String(minVal);
    max = String(maxVal);
  }
  return { history, min, max };
}

function mergeByIndex(a, b) {
  if (!a) return b ? b.map((item) => item.entry) : [];
  if (!b) return a.map((item) => item.entry);
  const merged = [];
  let i = 0;
  let j = 0;
  while (i < a.length && j < b.length) {
    if (a[i].idx < b[j].idx) {
      merged.push(a[i++].entry);
    } else if (b[j].idx < a[i].idx) {
      merged.push(b[j++].entry);
    } else {
      merged.push(a[i++].entry);
      j++;
    }
  }
  while (i < a.length) merged.push(a[i++].entry);
  while (j < b.length) merged.push(b[j++].entry);
  return merged;
}

export function buildPatterns(
  transactions,
  metadata = {},
  manifest = {},
  forecasts = [],
  rawRules = [],
  audit = [],
) {
  forecasts = forecasts.filter((rule) => rule.lifecycle === "active");
  const patterns = {},
    accounts = Object.keys(metadata);
  const people = Object.entries(metadata)
    .filter(([, m]) => m.kind === "person")
    .map(([a]) => accountLabel(a, metadata));
  const payments = paymentAccounts(metadata);
  const hasFuel = hasExtension(manifest, "fuel");
  const categoryCache = new Map();
  const categoryOf = (account) => {
    let cat = categoryCache.get(account);
    if (cat === undefined) {
      cat = expenseCategory(account, metadata);
      categoryCache.set(account, cat);
    }
    return cat;
  };
  const top = (counts) =>
    [...counts].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))[0] || [null, 0];
  const patternByEntry = new Map();
  for (let i = 0; i < transactions.length; i++) {
    const entry = transactions[i];
    const id = patternOf(entry, metadata);
    patternByEntry.set(entry, id);
    if (!id || (id === "fuel" && !hasFuel)) continue;
    const st = (patterns[id] ||= {
      count: 0,
      last: [],
      pays: new Map(),
      expenses: new Map(),
      names: new Map(),
    });
    let payNegNonPerson = null;
    let payNonPerson = null;
    let payFirst = null;
    let expense = null;
    const postings = entry.postings;
    for (let j = 0; j < postings.length; j++) {
      const p = postings[j];
      if (payments[p.account]) {
        if (!payFirst) payFirst = p;
        if (metadata[p.account].kind !== "person") {
          if (!payNonPerson) payNonPerson = p;
          if (!payNegNonPerson && p.amount < 0) payNegNonPerson = p;
        }
      }
      if (!expense && !p.points && p.account.startsWith("Expenses:") && p.amount > 0) {
        expense = p;
      }
    }
    const pay = payNegNonPerson || payNonPerson || payFirst;
    st.count++;
    if (pay) st.pays.set(pay.account, (st.pays.get(pay.account) || 0) + 1);
    if (expense) st.expenses.set(expense.account, (st.expenses.get(expense.account) || 0) + 1);
    st.names.set(entry.description, (st.names.get(entry.description) || 0) + 1);
    st.last.push({
      date: entry.date,
      description: entry.description,
      currency: pay ? metadata[pay.account]?.currency || pay.currency : null,
      amount: pay ? String(Math.abs(pay.amount)) : "",
      ...(hasFuel && entry.extensions?.fuel?.litres
        ? { litres: entry.extensions.fuel.litres }
        : {}),
    });
  }
  for (const st of Object.values(patterns)) {
    [st.usualPay, st.usualShare] = top(st.pays);
    [st.usualExpense] = top(st.expenses);
    st.usualCategory = st.usualExpense ? categoryOf(st.usualExpense) : null;
    st.known = [...st.names]
      .sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]))
      .slice(0, 10)
      .map(([name]) => name);
    st.last = st.last
      .sort((a, b) => (a.date === b.date ? 0 : a.date < b.date ? 1 : -1))
      .slice(0, 3);
    delete st.pays;
    delete st.expenses;
    delete st.names;
  }
  // Actual history always wins over forecasts, even when a forecast is newer.
  const merchants = {};
  const indexed = transactions.map((entry, index) => ({ entry, index }));
  indexed.sort((a, b) =>
    a.entry.date === b.entry.date ? b.index - a.index : a.entry.date < b.entry.date ? 1 : -1,
  );
  const candidates = indexed.map((item) => item.entry);
  for (const [source, entries] of [
    ["history", candidates],
    ["forecast", forecasts],
  ])
    for (let i = 0; i < entries.length; i++) {
      const entry = entries[i];
      let expense = null;
      let pay = null;
      const postings = entry.postings;
      for (let j = 0; j < postings.length; j++) {
        const p = postings[j];
        if (!expense && !p.points && p.account.startsWith("Expenses:") && p.amount > 0) {
          expense = p;
        }
        if (!pay && payments[p.account] && p.amount < 0 && metadata[p.account].kind !== "person") {
          pay = p;
        }
        if (expense && pay) break;
      }
      if (!expense || !pay) continue;
      const firstPart = entry.description.split(ALIAS_SPLIT_RE)[0];
      const lastSeg = expense.account.split(":").at(-1);
      const aliases = [entry.description, firstPart, lastSeg];
      let cachedPattern;
      let hasPattern = false;
      for (let a = 0; a < aliases.length; a++) {
        const alias = aliases[a];
        if (!alias) continue;
        const key = alias.toLocaleLowerCase();
        if (GENERIC_NAMES.has(key)) continue;
        if (!merchants[key]) {
          if (!hasPattern) {
            cachedPattern =
              source === "history" ? patternByEntry.get(entry) : patternOf(entry, metadata);
            hasPattern = true;
          }
          merchants[key] = {
            name: alias,
            source,
            date: entry.date,
            expense: expense.account,
            category: categoryOf(expense.account),
            pay: pay.account,
            amount: String(Math.abs(pay.amount)),
            currency: pay.currency || metadata[pay.account].currency,
            pattern: cachedPattern,
          };
        }
      }
    }
  const undone = new Set();
  for (let i = 0; i < audit.length; i++) {
    const r = audit[i];
    if (r.kind === "rule" && r.rule_action === "undone") undone.add(r.undoes);
  }
  const combined = new Map();
  const ignored = new Set();
  const reviews = {},
    reviewStates = {};
  for (let i = 0; i < audit.length; i++) {
    const line = audit[i];
    if (line.kind === "change")
      for (const edit of line.entries || []) {
        const field = edit.changed_fields?.rule;
        if (!field) continue;
        combined.delete(edit.id);
        const link = field.after;
        if (line.note !== "Combined recurring payment" || !link) continue;
        for (const rule of line.rules || []) {
          if (rule.id !== link.id && rule.changed_fields?.date?.before === link.occurrence)
            combined.set(edit.id, { primary: link.id, id: rule.id, occurrence: link.occurrence });
        }
      }
    if (undone.has(line.id)) ignored.add(line.entry_id);
    if (line.kind === "rule" && line.rule_action === "undone") ignored.add(line.reversal_id);
    if (line.kind === "rule-review") {
      reviews[line.rule_id] = line;
      reviewStates[line.rule_id] = line.rule_verdict;
    }
    if (line.kind === "rule" && (line.rule_action === "removed" || line.rule_action === "kept"))
      for (const id of new Set(
        [line.rule_id, ...line.rule_changes.map((c) => c.id)].filter(Boolean),
      )) {
        delete reviews[id];
        reviewStates[id] = line.rule_action === "kept" ? "owner-kept" : "owner-removed";
      }
  }
  const mainAccounts = (entry) => {
    const posts = mainPostings(entry, metadata);
    if (posts.length === 0) return "";
    if (posts.length === 1) return posts[0].account;
    return [...new Set(posts.map((p) => p.account))].sort().join();
  };
  const actual = [];
  const byRuleId = new Map();
  const byMain = new Map();
  const byMainPayer = new Map();
  for (let i = 0; i < transactions.length; i++) {
    const entry = transactions[i];
    if (ignored.has(entry.id)) continue;
    const idx = actual.length;
    actual.push(entry);
    const item = { entry, idx };
    if (entry.rule?.id) {
      let list = byRuleId.get(entry.rule.id);
      if (!list) {
        list = [];
        byRuleId.set(entry.rule.id, list);
      }
      list.push(item);
      const pair = combined.get(entry.id);
      if (pair && pair.primary === entry.rule.id && pair.occurrence === entry.rule.occurrence) {
        if (!byRuleId.has(pair.id)) byRuleId.set(pair.id, []);
        byRuleId
          .get(pair.id)
          .push({ idx, entry: { ...entry, rule: { id: pair.id, occurrence: pair.occurrence } } });
      }
    }
    const main = mainAccounts(entry);
    if (main) {
      const p = rulePayer(entry, metadata);
      if (p) {
        let mainList = byMain.get(main);
        if (!mainList) {
          mainList = [];
          byMain.set(main, mainList);
        }
        mainList.push(item);
        const mpKey = `${main}\0${p.account}`;
        let mpList = byMainPayer.get(mpKey);
        if (!mpList) {
          mpList = [];
          byMainPayer.set(mpKey, mpList);
        }
        mpList.push(item);
      }
    }
  }
  const rules = rawRules.map((rule) => {
    let paid;
    if (rule.amount === "varies") {
      paid = varyingPayments(rule, actual, metadata);
    } else {
      const main = mainAccounts(rule);
      const payer = rulePayer(rule, metadata);
      const ruleMatches = byRuleId.get(rule.id);
      const keyMatches = !main
        ? undefined
        : payer
          ? byMainPayer.get(`${main}\0${payer.account}`)
          : byMain.get(main);
      paid = mergeByIndex(ruleMatches, keyMatches);
    }
    let last_payment = null;
    for (let i = 0; i < paid.length; i++) {
      if (!last_payment || paid[i].date > last_payment.date) last_payment = paid[i];
    }
    return {
      ...rule,
      next_due: rule.bill?.["pay-by"] || rule.date,
      last_payment,
      review: reviews[rule.id] || null,
      review_state: reviewStates[rule.id] || "waiting",
      payments: paid.map((e) => ({ id: e.id, date: e.date, ...(e.rule ? { rule: e.rule } : {}) })),
      ...(rule.amount === "varies" ? { varying: varyingDetailsFromPaid(paid, metadata) } : {}),
    };
  });
  return { patterns, people, accounts, payments, merchants, rules };
}
