import defaultCurrencyMinorUnits from "../../schema/currency-minor-units.json" with { type: "json" };
import {
  paymentPosting as selectPayment,
  postingValue,
  chargedExpenses,
  pointsOnly,
} from "./currency.mjs";
import { accountLabel, accountKind, expenseCategory, hasSegment } from "./account-metadata.mjs";
import { sourceKind as deriveSourceKind } from "./source-labels.mjs";
import { previousMonth } from "./month-summary.mjs";
import { hasExtension } from "./ledger-modules.mjs";

export const DASHBOARD_WIRE_VERSION = 2;

const EMPTY_SOURCES = Object.freeze([]);

function sourceKindFromFirst(source) {
  if (!source) return "Derived";
  if (source.startsWith("Bills/")) {
    if (source.charCodeAt(source.length - 3) === 46 && /\.md$/i.test(source)) {
      return "User confirmed";
    }
    if (/user-(?:provided|confirmed)/i.test(source)) return "User confirmed";
    return "Receipt";
  }
  return /user-(?:provided|confirmed)/i.test(source) ? "User confirmed" : "Derived";
}

const round2 = (value) => {
  if (value === 0) return 0;
  if (Number.isInteger(value)) return value;
  const abs = value < 0 ? -value : value;
  if (abs < 1e8) {
    const scaled = abs * 100;
    const floored = Math.floor(scaled);
    const frac = scaled - floored;
    if (frac < 0.49999 || frac > 0.50001) {
      const rounded = (frac >= 0.5 ? floored + 1 : floored) / 100;
      return rounded === 0 ? 0 : value < 0 ? -rounded : rounded;
    }
  }
  const rounded = Number(value.toFixed(2));
  return rounded === 0 ? 0 : rounded;
};

function deepEqual(a, b) {
  if (Object.is(a, b)) return true;
  if (!a || !b || typeof a !== "object" || typeof b !== "object") return false;
  if (Array.isArray(a)) {
    if (!Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i++) {
      if (!deepEqual(a[i], b[i])) return false;
    }
    return true;
  }
  if (Array.isArray(b)) return false;
  const aKeys = Object.keys(a);
  const bKeys = Object.keys(b);
  if (aKeys.length !== bKeys.length) return false;
  for (let i = 0; i < aKeys.length; i++) {
    const key = aKeys[i];
    if (!Object.hasOwn(b, key) || !deepEqual(a[key], b[key])) return false;
  }
  return true;
}

function defaultExtensionNames(meta) {
  const list = meta?.extensions;
  if (!Array.isArray(list) || !list.length) return [];
  const names = [];
  for (let i = 0; i < list.length; i++) {
    const name = list[i]?.name;
    if (typeof name === "string") names.push(name);
  }
  return names;
}

function makeDefaultExtensions(names) {
  if (names.length === 0) return {};
  if (names.length === 1 && names[0] === "fuel") return { fuel: null };
  const result = {};
  for (let i = 0; i < names.length; i++) result[names[i]] = null;
  return result;
}

function buildContext(meta, accountTable, recurringAccounts) {
  const accounts = meta?.accounts || {};
  const manifest = meta?.ledger || {};
  const defaultCurrency = manifest.defaultCurrency || "";
  const extNames = defaultExtensionNames(meta);
  const defaultExtensions = Object.freeze(makeDefaultExtensions(extNames));
  const hasFuel = hasExtension(manifest, "fuel");

  const shortCache = new Map();
  const shortAccount = (account) => {
    let label = shortCache.get(account);
    if (label === undefined) {
      label = accounts[account]?.kind
        ? accountLabel(account, accounts)
        : account.replaceAll(":", " · ");
      shortCache.set(account, label);
    }
    return label;
  };

  const categoryCache = new Map();
  const getCategory = (account) => {
    let cat = categoryCache.get(account);
    if (cat === undefined) {
      cat = expenseCategory(account, accounts);
      categoryCache.set(account, cat);
    }
    return cat;
  };

  const count = accountTable.length;
  const acctLabels = [];
  const acctKinds = [];
  const acctCategories = [];
  const acctCurrencies = [];
  const acctIsExpense = new Uint8Array(count);
  const acctIsIncome = new Uint8Array(count);
  const acctIsEquity = new Uint8Array(count);
  const acctIsFunding = new Uint8Array(count);
  const acctIsRecurring = new Uint8Array(count);

  for (let i = 0; i < count; i++) {
    const acct = accountTable[i];
    const kind = accountKind(acct, accounts);
    acctLabels.push(shortAccount(acct));
    acctKinds.push(kind);
    acctCurrencies.push(accounts[acct]?.currency || defaultCurrency);
    const isExp = acct.startsWith("Expenses:");
    const isInc = !isExp && acct.startsWith("Income:");
    const isEq = !isExp && !isInc && acct.startsWith("Equity:");
    acctIsExpense[i] = isExp ? 1 : 0;
    acctIsIncome[i] = isInc ? 1 : 0;
    acctIsEquity[i] = isEq ? 1 : 0;
    acctIsFunding[i] =
      !isExp &&
      !isInc &&
      acct !== "Expenses" &&
      acct !== "Income" &&
      kind !== "investment" &&
      kind !== "person"
        ? 1
        : 0;
    acctIsRecurring[i] = recurringAccounts.has(acct) ? 1 : 0;
    acctCategories.push(isExp ? getCategory(acct) : "");
  }

  return {
    accounts,
    manifest,
    defaultCurrency,
    accountTable,
    extNames,
    defaultExtensions,
    hasFuel,
    shortAccount,
    getCategory,
    recurringAccounts,
    acctLabels,
    acctKinds,
    acctCategories,
    acctCurrencies,
    acctIsExpense,
    acctIsIncome,
    acctIsEquity,
    acctIsFunding,
    acctIsRecurring,
    lastDate: "",
    lastMonth: "",
  };
}

function computeFuelLog(hasFuel, extensions, postings, classification, source) {
  if (!hasFuel || !/^\d+(?:\.\d+)?$/.test(extensions?.fuel?.litres || "")) {
    return null;
  }
  return {
    litres: Number(extensions.fuel.litres),
    tripKm: /^\d+(?:\.\d+)?$/.test(extensions.fuel["trip-km"] || "")
      ? Number(extensions.fuel["trip-km"])
      : null,
    confirmed:
      postings.some((posting) => hasSegment(posting.account, ["Fuel"])) &&
      (/user-confirmed.*match from fuel log/.test(classification || "") ||
        (source === "user-provided fuel log" &&
          /user-confirmed fuel expense/.test(classification || ""))),
  };
}

function hydratePostings(rawPostings, ctx) {
  const { accountTable, defaultCurrency, shortAccount, acctLabels } = ctx;
  if (rawPostings.length === 3 && typeof rawPostings[0] === "number") {
    const idx0 = rawPostings[0];
    const idx1 = rawPostings[1];
    const amount0 = rawPostings[2];
    const amount1 = amount0 === 0 ? 0 : -amount0;
    return [
      {
        account: accountTable[idx0],
        amount: amount0,
        currency: defaultCurrency,
        label: acctLabels[idx0],
      },
      {
        account: accountTable[idx1],
        amount: amount1,
        currency: defaultCurrency,
        label: acctLabels[idx1],
      },
    ];
  }
  const result = [];
  for (let i = 0; i < rawPostings.length; i++) {
    const tuple = rawPostings[i];
    const rawAcct = tuple[0];
    const isIdx = typeof rawAcct === "number";
    const account = isIdx ? accountTable[rawAcct] : rawAcct;
    const label = isIdx ? acctLabels[rawAcct] : shortAccount(account);
    const amount = tuple[1];
    const currency = tuple.length >= 3 && tuple[2] !== undefined ? tuple[2] : defaultCurrency;
    if (tuple.length >= 4 && tuple[3]) {
      result.push({
        account,
        amount,
        currency,
        ...tuple[3],
        label,
      });
    } else {
      result.push({
        account,
        amount,
        currency,
        label,
      });
    }
  }
  return result;
}

function makeRecord(
  id,
  storeId,
  provenance,
  sequence,
  currency,
  date,
  month,
  status,
  description,
  kind,
  displayType,
  amount,
  signedExpense,
  category,
  ledgerAccount,
  paymentAccount,
  paymentLabel,
  reimbursementGroup,
  reimbursementLabel,
  reimbursementParty,
  reimbursementAmount,
  sources,
  source,
  sourceKind,
  sourceReference,
  classification,
  originalAmount,
  fuelLog,
  postings,
  extensions,
) {
  if (storeId) {
    return {
      id,
      storeId,
      provenance,
      sequence,
      currency,
      date,
      originalDate: date,
      month,
      status,
      description,
      kind,
      displayType,
      amount,
      signedExpense,
      category,
      ledgerAccount,
      paymentAccount,
      paymentLabel,
      reimbursementGroup,
      reimbursementLabel,
      reimbursementParty,
      reimbursementAmount,
      sources,
      source,
      sourceKind,
      sourceReference,
      classification,
      originalAmount,
      fuelLog,
      postings,
      extensions,
    };
  }
  return {
    id,
    provenance,
    sequence,
    currency,
    date,
    originalDate: date,
    month,
    status,
    description,
    kind,
    displayType,
    amount,
    signedExpense,
    category,
    ledgerAccount,
    paymentAccount,
    paymentLabel,
    reimbursementGroup,
    reimbursementLabel,
    reimbursementParty,
    reimbursementAmount,
    sources,
    source,
    sourceKind,
    sourceReference,
    classification,
    originalAmount,
    fuelLog,
    postings,
    extensions,
  };
}

function hydrateTransaction(packed, sequence, ctx, recurringOut) {
  const id = packed[0];
  const date = packed[1];
  let month;
  if (date === ctx.lastDate) {
    month = ctx.lastMonth;
  } else {
    month = date.slice(0, 7);
    ctx.lastDate = date;
    ctx.lastMonth = month;
  }
  const description = packed[2];
  const rawPostings = packed[3];
  const extras = packed.length >= 5 ? packed[4] : null;

  const sources = !extras?.s
    ? EMPTY_SOURCES
    : Array.isArray(extras.s)
      ? extras.s.slice()
      : [extras.s];
  const source = sources.length ? sources[0] : "Derived ledger entry";
  const classification = extras?.c || "";
  const hasCustomExt = extras !== null && extras.e !== undefined;
  const extensions = hasCustomExt ? extras.e : ctx.defaultExtensions;
  const status =
    extras !== null && extras.p !== undefined ? (extras.p === 1 ? "Pending" : extras.p) : "Cleared";
  const storeId = extras?.si || "";
  const provenance = extras !== null && extras.pr !== undefined ? extras.pr : null;
  const sourceRef = extras?.r || "";
  const origAmt = extras?.o || "";
  const reimbGroup = extras?.rg || "";
  const reimbLabel = extras?.rl || "";

  // Fast paths for balanced 2-posting default-currency transactions.
  if (rawPostings.length === 3 && typeof rawPostings[0] === "number") {
    const idx0 = rawPostings[0];
    const idx1 = rawPostings[1];
    const defaultCurrency = ctx.defaultCurrency;

    // Fast path 1: Expense / Refund paid from a single funding account.
    if (
      ctx.acctIsExpense[idx0] &&
      !ctx.acctKinds[idx0] &&
      ctx.acctIsFunding[idx1] &&
      ctx.acctCurrencies[idx1] === defaultCurrency
    ) {
      const amount0 = rawPostings[2];
      const amount1 = amount0 === 0 ? 0 : -amount0;
      const acct0 = ctx.accountTable[idx0];
      const acct1 = ctx.accountTable[idx1];
      const postings = [
        {
          account: acct0,
          amount: amount0,
          currency: defaultCurrency,
          label: ctx.acctLabels[idx0],
        },
        {
          account: acct1,
          amount: amount1,
          currency: defaultCurrency,
          label: ctx.acctLabels[idx1],
        },
      ];
      const kind = amount0 < 0 ? "Refund" : "Expense";
      const absAmt = round2(amount0 < 0 ? -amount0 : amount0);
      const signedExp = round2(amount0);
      const sk = extras?.k || (sources.length ? sourceKindFromFirst(source) : "Derived");
      const fuelLog = hasCustomExt
        ? computeFuelLog(ctx.hasFuel, extensions, postings, classification, source)
        : null;
      if (ctx.acctIsRecurring[idx0]) recurringOut[sequence] = amount0;

      const record = makeRecord(
        id,
        storeId,
        provenance,
        sequence,
        defaultCurrency,
        date,
        month,
        status,
        description,
        kind,
        kind,
        absAmt,
        signedExp,
        ctx.acctCategories[idx0],
        acct0,
        acct1,
        ctx.acctLabels[idx1],
        reimbGroup,
        reimbLabel,
        "",
        0,
        sources,
        source,
        sk,
        sourceRef,
        classification,
        origAmt,
        fuelLog,
        postings,
        extensions,
      );
      if (extras?.ov) Object.assign(record, extras.ov);
      return record;
    }

    // Fast path 2: Simple 2-posting Income into a default-currency funding account.
    if (
      (ctx.acctIsIncome[idx1] &&
        !ctx.acctKinds[idx1] &&
        ctx.acctIsFunding[idx0] &&
        ctx.acctCurrencies[idx0] === defaultCurrency) ||
      (ctx.acctIsIncome[idx0] &&
        !ctx.acctKinds[idx0] &&
        ctx.acctIsFunding[idx1] &&
        ctx.acctCurrencies[idx1] === defaultCurrency)
    ) {
      const amount0 = rawPostings[2];
      const amount1 = amount0 === 0 ? 0 : -amount0;
      const acct0 = ctx.accountTable[idx0];
      const acct1 = ctx.accountTable[idx1];
      const postings = [
        {
          account: acct0,
          amount: amount0,
          currency: defaultCurrency,
          label: ctx.acctLabels[idx0],
        },
        {
          account: acct1,
          amount: amount1,
          currency: defaultCurrency,
          label: ctx.acctLabels[idx1],
        },
      ];
      const incomeFirst = ctx.acctIsIncome[idx0] === 1;
      const ledgerAcct = incomeFirst ? acct0 : acct1;
      const payIdx = incomeFirst ? idx1 : idx0;
      const payAcct = incomeFirst ? acct1 : acct0;
      const absAmt = round2(amount0 < 0 ? -amount0 : amount0);
      const sk = extras?.k || (sources.length ? sourceKindFromFirst(source) : "Derived");
      const fuelLog = hasCustomExt
        ? computeFuelLog(ctx.hasFuel, extensions, postings, classification, source)
        : null;

      const record = makeRecord(
        id,
        storeId,
        provenance,
        sequence,
        defaultCurrency,
        date,
        month,
        status,
        description,
        "Income",
        "Income",
        absAmt,
        0,
        "Income",
        ledgerAcct,
        payAcct,
        ctx.acctLabels[payIdx],
        reimbGroup,
        reimbLabel,
        "",
        0,
        sources,
        source,
        sk,
        sourceRef,
        classification,
        origAmt,
        fuelLog,
        postings,
        extensions,
      );
      if (extras?.ov) Object.assign(record, extras.ov);
      return record;
    }

    // Fast path 3: Simple 2-posting Transfer between two default-currency funding accounts.
    if (
      ctx.acctIsFunding[idx0] &&
      ctx.acctIsFunding[idx1] &&
      !ctx.acctIsEquity[idx0] &&
      !ctx.acctIsEquity[idx1] &&
      ctx.acctCurrencies[idx0] === defaultCurrency &&
      ctx.acctCurrencies[idx1] === defaultCurrency
    ) {
      const amount0 = rawPostings[2];
      const amount1 = amount0 === 0 ? 0 : -amount0;
      const acct0 = ctx.accountTable[idx0];
      const acct1 = ctx.accountTable[idx1];
      const postings = [
        {
          account: acct0,
          amount: amount0,
          currency: defaultCurrency,
          label: ctx.acctLabels[idx0],
        },
        {
          account: acct1,
          amount: amount1,
          currency: defaultCurrency,
          label: ctx.acctLabels[idx1],
        },
      ];
      const payIdx = amount0 < 0 ? idx0 : amount0 > 0 ? idx1 : idx0;
      const negKind = amount0 < 0 ? ctx.acctKinds[idx0] : amount0 > 0 ? ctx.acctKinds[idx1] : "";
      const posKind = amount0 > 0 ? ctx.acctKinds[idx0] : amount0 < 0 ? ctx.acctKinds[idx1] : "";
      const displayType =
        negKind === "bank" && posKind === "card"
          ? "Card payment"
          : (negKind === "bank" || negKind === "card") && posKind === "wallet"
            ? "Balance top-up"
            : "Transfer";
      const absAmt = round2(amount0 < 0 ? -amount0 : amount0);
      const sk = extras?.k || (sources.length ? sourceKindFromFirst(source) : "Derived");
      const fuelLog = hasCustomExt
        ? computeFuelLog(ctx.hasFuel, extensions, postings, classification, source)
        : null;

      const record = makeRecord(
        id,
        storeId,
        provenance,
        sequence,
        defaultCurrency,
        date,
        month,
        status,
        description,
        "Transfer",
        displayType,
        absAmt,
        0,
        "Transfers",
        acct0,
        ctx.accountTable[payIdx],
        ctx.acctLabels[payIdx],
        reimbGroup,
        reimbLabel,
        "",
        0,
        sources,
        source,
        sk,
        sourceRef,
        classification,
        origAmt,
        fuelLog,
        postings,
        extensions,
      );
      if (extras?.ov) Object.assign(record, extras.ov);
      return record;
    }
  }

  const { accounts, defaultCurrency, shortAccount, getCategory, recurringAccounts } = ctx;
  const postings = hydratePostings(rawPostings, ctx);
  const txLike = { id, postings, sources };
  const paymentPosting = selectPayment(txLike, accounts);
  const currency =
    (paymentPosting?.points && paymentPosting.costCurrency) ||
    accounts[paymentPosting?.account]?.currency ||
    paymentPosting?.currency ||
    defaultCurrency;

  const expensePostings = [];
  const incomePostings = [];
  const investmentPostings = [];
  const reimbursementPostings = [];
  let reimbursementAmount = 0;
  let opening = false;
  let bankFunded = false;
  let walletFunded = false;
  let receivesCard = false;
  let receivesPerson = false;
  let receivesWallet = false;

  for (let i = 0; i < postings.length; i++) {
    const posting = postings[i];
    const acct = posting.account;
    const acctKind = accounts[acct]?.kind;
    if (!posting.points) {
      if (acct.startsWith("Expenses:")) expensePostings.push(posting);
      else if (acct.startsWith("Income:")) incomePostings.push(posting);
    }
    if (acctKind === "investment") investmentPostings.push(posting);
    if (acctKind === "person" && posting.currency === currency) {
      reimbursementPostings.push(posting);
      reimbursementAmount += posting.amount;
    }
    if (acct.startsWith("Equity:")) opening = true;
    if (posting.amount < 0) {
      if (acctKind === "bank") {
        bankFunded = true;
        walletFunded = true;
      } else if (acctKind === "card") {
        walletFunded = true;
      }
    } else if (posting.amount > 0) {
      if (acctKind === "card") receivesCard = true;
      else if (acctKind === "person") receivesPerson = true;
      else if (acctKind === "wallet") receivesWallet = true;
    }
  }

  const reimbursablePurchase = reimbursementAmount > 0;
  const reimbursementReceipt = reimbursementAmount < 0;

  let expenseAmount = 0;
  if (expensePostings.length) {
    const allocations = chargedExpenses(txLike, currency);
    let recSpend = 0;
    for (let i = 0; i < allocations.length; i++) {
      const alloc = allocations[i];
      expenseAmount += alloc.amount;
      if (recurringAccounts.size && recurringAccounts.has(alloc.account)) {
        recSpend += alloc.amount;
      }
    }
    recurringOut[sequence] = recSpend;
  }

  let incomeAmount = 0;
  for (let i = 0; i < incomePostings.length; i++) {
    incomeAmount -= postingValue(incomePostings[i], currency);
  }
  let investmentAmount = 0;
  for (let i = 0; i < investmentPostings.length; i++) {
    investmentAmount += postingValue(investmentPostings[i], currency);
  }

  const kind = pointsOnly(txLike)
    ? "Points"
    : expensePostings.length
      ? expenseAmount < 0
        ? "Refund"
        : "Expense"
      : incomePostings.length
        ? "Income"
        : investmentPostings.length && !opening
          ? "Investment"
          : reimbursablePurchase
            ? "Reimbursable purchase"
            : reimbursementReceipt
              ? "Reimbursement"
              : "Transfer";

  let transferAmount = 0;
  if (kind === "Transfer") {
    let received = 0;
    let outgoing = 0;
    for (let i = 0; i < postings.length; i++) {
      const posting = postings[i];
      if (
        posting.amount > 0 &&
        (posting.currency === currency || posting.costCurrency === currency)
      ) {
        received += postingValue(posting, currency);
      } else if (posting.amount < 0 && posting.currency === currency) {
        outgoing -= posting.amount;
      }
    }
    transferAmount = received || outgoing;
  }

  const displayType =
    kind === "Points"
      ? opening
        ? "Opening points"
        : paymentPosting?.amount < 0
          ? "Points expired"
          : "Points earned"
      : kind !== "Transfer"
        ? kind
        : opening
          ? "Balance adjustment"
          : bankFunded && receivesCard
            ? "Card payment"
            : bankFunded && receivesPerson
              ? "Bill payment"
              : walletFunded && receivesWallet
                ? "Balance top-up"
                : "Transfer";

  const record = makeRecord(
    id,
    storeId,
    provenance,
    sequence,
    currency,
    date,
    month,
    status,
    description,
    kind,
    displayType,
    round2(
      Math.abs(
        kind === "Points"
          ? paymentPosting?.amount || 0
          : kind === "Transfer"
            ? transferAmount
            : expensePostings.length
              ? expenseAmount
              : incomeAmount || investmentAmount || reimbursementAmount || 0,
      ),
    ),
    round2(expenseAmount),
    kind === "Points"
      ? "Points"
      : expensePostings.length
        ? getCategory(expensePostings[0].account)
        : incomePostings.length
          ? "Income"
          : investmentPostings.length
            ? "Investments"
            : reimbursementPostings.length
              ? "People"
              : "Transfers",
    expensePostings[0]?.account ||
      incomePostings[0]?.account ||
      investmentPostings[0]?.account ||
      postings[0]?.account ||
      "",
    paymentPosting?.account || "",
    paymentPosting ? shortAccount(paymentPosting.account) : "Multiple postings",
    reimbGroup,
    reimbLabel,
    reimbursementPostings[0] ? accountLabel(reimbursementPostings[0].account, accounts) : "",
    round2(reimbursementAmount),
    sources,
    source,
    extras?.k || (sources.length ? sourceKindFromFirst(source) : "Derived"),
    sourceRef,
    classification,
    origAmt,
    hasCustomExt ? computeFuelLog(ctx.hasFuel, extensions, postings, classification, source) : null,
    postings,
    extensions,
  );

  if (extras?.ov) {
    Object.assign(record, extras.ov);
  }

  return record;
}

function computeReimbursementGroups(records) {
  const byKey = new Map();
  for (let i = 0; i < records.length; i++) {
    const record = records[i];
    if (!record.reimbursementGroup) continue;
    const key = `${record.reimbursementGroup}\0${record.currency}`;
    let group = byKey.get(key);
    if (!group) {
      group = {
        id: record.reimbursementGroup,
        currency: record.currency,
        label: record.reimbursementLabel,
        purchases: 0,
        received: 0,
        paymentDate: "",
      };
      byKey.set(key, group);
    }
    if (record.reimbursementAmount > 0) group.purchases += record.reimbursementAmount;
    else if (record.reimbursementAmount < 0) {
      group.received -= record.reimbursementAmount;
      group.paymentDate = record.date;
    }
  }
  const result = [];
  for (const group of byKey.values()) {
    result.push({
      id: group.id,
      currency: group.currency,
      label: group.label,
      purchases: round2(group.purchases),
      received: round2(group.received),
      outstanding: round2(group.purchases - group.received),
      paymentDate: group.paymentDate,
    });
  }
  return result;
}

function cloneSummary(month, summary) {
  const srcCats = summary.categories;
  const categories = [];
  for (let i = 0; i < srcCats.length; i++) {
    const c = srcCats[i];
    categories.push({ category: c.category, amount: c.amount });
  }
  const srcDaily = summary.daily;
  const daily = [];
  for (let i = 0; i < srcDaily.length; i++) {
    const d = srcDaily[i];
    daily.push({ day: d.day, amount: d.amount });
  }
  return {
    month,
    total: summary.total,
    count: summary.count,
    pending: summary.pending,
    categories,
    daily,
  };
}

function createSummaryBucket() {
  return {
    total: 0,
    count: 0,
    pending: 0,
    categories: new Map(),
    daily: new Float64Array(32),
    dailyMask: 0,
  };
}

function addExpenseToSummary(summary, record, day) {
  const signed = record.signedExpense;
  summary.total += signed;
  summary.count++;
  if (record.status === "Pending") summary.pending++;
  const cat = record.category;
  summary.categories.set(cat, (summary.categories.get(cat) || 0) + signed);
  summary.daily[day] += signed;
  summary.dailyMask |= 1 << (day - 1);
}

function finalizeSummary(summary) {
  const categories = [];
  for (const [category, amount] of summary.categories) {
    categories.push({ category, amount: round2(amount) });
  }
  if (categories.length > 1) categories.sort((a, b) => b.amount - a.amount);

  const daily = [];
  const mask = summary.dailyMask;
  if (mask !== 0) {
    const arr = summary.daily;
    for (let day = 1; day <= 31; day++) {
      if (mask & (1 << (day - 1))) {
        daily.push({ day, amount: round2(arr[day]) });
      }
    }
  }

  return {
    total: round2(summary.total),
    count: summary.count,
    pending: summary.pending,
    categories,
    daily,
  };
}

function computeMonths(records, recurringByIndex, meta, forecasts) {
  const buildToday = meta?.today || "";
  const currentMonth = buildToday ? buildToday.slice(0, 7) : meta?.defaultMonth || "";
  const todayDay = buildToday
    ? (buildToday.charCodeAt(8) - 48) * 10 + (buildToday.charCodeAt(9) - 48)
    : 31;
  const prevOfCurrent = currentMonth ? previousMonth(currentMonth) : "";
  const defaultCurrency = meta?.ledger?.defaultCurrency;

  const monthSet = new Set();
  const currencySet = new Set();
  if (defaultCurrency) currencySet.add(defaultCurrency);
  if (Array.isArray(forecasts)) {
    for (let i = 0; i < forecasts.length; i++) {
      if (forecasts[i]?.currency) currencySet.add(forecasts[i].currency);
    }
  }

  const buckets = new Map();
  let lastMonth = "";
  let lastCurrency = "";
  let lastBucket = null;

  for (let i = 0; i < records.length; i++) {
    const record = records[i];
    const month = record.month;
    if (month !== lastMonth) monthSet.add(month);
    const kind = record.kind;
    if (kind === "Points") continue;
    const currency = record.currency;

    let bucket;
    if (month === lastMonth && currency === lastCurrency && lastBucket !== null) {
      bucket = lastBucket;
    } else {
      currencySet.add(currency);
      const key = `${month}\0${currency}`;
      bucket = buckets.get(key);
      if (bucket === undefined) {
        bucket = {
          hasEligible: false,
          income: 0,
          investments: 0,
          recurring: 0,
          eligible: createSummaryBucket(),
          toDate: month === prevOfCurrent ? createSummaryBucket() : null,
          full: month === currentMonth ? createSummaryBucket() : null,
        };
        buckets.set(key, bucket);
      }
      lastMonth = month;
      lastCurrency = currency;
      lastBucket = bucket;
    }

    const isExpense = kind === "Expense" || kind === "Refund";
    let day = 0;
    if (isExpense) {
      const d = record.date;
      day = (d.charCodeAt(8) - 48) * 10 + (d.charCodeAt(9) - 48);
    }

    if (bucket.full !== null && isExpense) {
      addExpenseToSummary(bucket.full, record, day);
    }
    if (bucket.toDate !== null && isExpense && day <= todayDay) {
      addExpenseToSummary(bucket.toDate, record, day);
    }

    if (month !== currentMonth || record.date <= buildToday) {
      bucket.hasEligible = true;
      if (isExpense) {
        addExpenseToSummary(bucket.eligible, record, day);
        bucket.recurring += recurringByIndex[i];
      } else if (kind === "Income") {
        bucket.income += record.amount;
      } else if (kind === "Investment") {
        bucket.investments += record.amount;
      }
    }
  }

  const monthKeys = [...monthSet].sort();
  const currencies = [...currencySet].sort();
  const months = [];
  const finalizedFull = new Map();

  for (let m = 0; m < monthKeys.length; m++) {
    const month = monthKeys[m];
    const before = previousMonth(month);
    for (let c = 0; c < currencies.length; c++) {
      const currency = currencies[c];
      const key = `${month}\0${currency}`;
      const bucket = buckets.get(key);
      if (bucket === undefined || !bucket.hasEligible) continue;

      const summary = finalizeSummary(bucket.eligible);
      if (month !== currentMonth) finalizedFull.set(key, summary);

      const prevKey = `${before}\0${currency}`;
      const prevBucket = buckets.get(prevKey);
      let comparison = null;
      if (prevBucket !== undefined) {
        if (month === currentMonth) {
          const toDateSummary = finalizeSummary(prevBucket.toDate);
          comparison = {
            month: before,
            total: toDateSummary.total,
            count: toDateSummary.count,
            pending: toDateSummary.pending,
            categories: toDateSummary.categories,
            daily: toDateSummary.daily,
          };
        } else {
          let prevSummary = finalizedFull.get(prevKey);
          if (prevSummary === undefined) {
            prevSummary = finalizeSummary(prevBucket.full ?? prevBucket.eligible);
            finalizedFull.set(prevKey, prevSummary);
          }
          comparison = cloneSummary(before, prevSummary);
        }
      }

      months.push({
        month,
        currency,
        total: summary.total,
        count: summary.count,
        pending: summary.pending,
        categories: summary.categories,
        daily: summary.daily,
        income: round2(bucket.income),
        investments: round2(bucket.investments),
        recurring: round2(bucket.recurring),
        comparison,
      });
    }
  }

  if (currentMonth && !months.some((row) => row.month === currentMonth)) {
    months.push({
      month: currentMonth,
      currency: "",
      total: 0,
      income: 0,
      investments: 0,
      recurring: 0,
      count: 0,
      pending: 0,
      categories: [],
      daily: [],
      comparison: null,
    });
    months.sort((a, b) => (a.month < b.month ? -1 : a.month > b.month ? 1 : 0));
  }

  return months;
}

const KNOWN_TOP_KEYS = new Set([
  "meta",
  "months",
  "forecast",
  "forecasts",
  "prices",
  "reimbursementGroups",
  "confirmedBalances",
  "cardStatements",
  "transactions",
]);

function isPostingStandard(posting) {
  for (const key in posting) {
    if (key !== "account" && key !== "amount" && key !== "currency" && key !== "label") {
      return false;
    }
  }
  return true;
}

export function packDashboard(data) {
  if (!data || typeof data !== "object" || !Array.isArray(data.transactions) || !data.meta) {
    return data;
  }

  const meta = data.meta;
  const manifest = meta.ledger || {};
  const defaultCurrency = manifest.defaultCurrency || "";
  const defaultExtensions = makeDefaultExtensions(defaultExtensionNames(meta));
  const recurringAccounts = new Set(data.forecasts?.[0]?.recurringAccounts || []);

  const packedMeta = { ...meta };
  if (deepEqual(meta.currencyMinorUnits, defaultCurrencyMinorUnits)) {
    delete packedMeta.currencyMinorUnits;
  }

  const accountIndex = new Map();
  const accountTable = [];
  const internAccount = (account) => {
    let idx = accountIndex.get(account);
    if (idx === undefined) {
      idx = accountTable.length;
      accountIndex.set(account, idx);
      accountTable.push(account);
    }
    return idx;
  };

  // Pre-intern all accounts so context lookup arrays are built once for verification.
  for (let i = 0; i < data.transactions.length; i++) {
    const postings = data.transactions[i].postings || [];
    for (let j = 0; j < postings.length; j++) {
      internAccount(postings[j].account);
    }
  }

  const ctx = buildContext(meta, accountTable, recurringAccounts);
  const packedTransactions = [];
  const hydratedRecords = [];
  const recurringByIndex = new Float64Array(data.transactions.length);

  for (let i = 0; i < data.transactions.length; i++) {
    const tx = data.transactions[i];
    const postings = tx.postings || [];

    let packedPostings;
    if (
      postings.length === 2 &&
      postings[0].currency === defaultCurrency &&
      postings[1].currency === defaultCurrency &&
      postings[1].amount === (postings[0].amount === 0 ? 0 : -postings[0].amount) &&
      isPostingStandard(postings[0]) &&
      isPostingStandard(postings[1])
    ) {
      packedPostings = [
        accountIndex.get(postings[0].account),
        accountIndex.get(postings[1].account),
        postings[0].amount,
      ];
    } else {
      packedPostings = [];
      for (let j = 0; j < postings.length; j++) {
        const posting = postings[j];
        const acctIdx = accountIndex.get(posting.account);
        let extra = null;
        for (const key of Object.keys(posting)) {
          if (key === "account" || key === "amount" || key === "currency" || key === "label") {
            continue;
          }
          if (!extra) extra = {};
          extra[key] = posting[key];
        }
        if (extra) {
          packedPostings.push([acctIdx, posting.amount, posting.currency, extra]);
        } else if (posting.currency !== defaultCurrency) {
          packedPostings.push([acctIdx, posting.amount, posting.currency]);
        } else {
          packedPostings.push([acctIdx, posting.amount]);
        }
      }
    }

    const extras = {};
    let hasExtras = false;
    const setExtra = (key, value) => {
      extras[key] = value;
      hasExtras = true;
    };

    if (tx.storeId) setExtra("si", tx.storeId);
    if (tx.status !== "Cleared") setExtra("p", tx.status === "Pending" ? 1 : tx.status);
    if (Array.isArray(tx.sources) && tx.sources.length) {
      setExtra("s", tx.sources.length === 1 ? tx.sources[0] : tx.sources);
    }
    const derivedKind = deriveSourceKind({ sources: tx.sources });
    if (tx.sourceKind !== derivedKind) setExtra("k", tx.sourceKind);
    if (tx.sourceReference) setExtra("r", tx.sourceReference);
    if (tx.classification) setExtra("c", tx.classification);
    if (tx.originalAmount) setExtra("o", tx.originalAmount);
    if (tx.reimbursementGroup) setExtra("rg", tx.reimbursementGroup);
    if (tx.reimbursementLabel) setExtra("rl", tx.reimbursementLabel);
    if (tx.provenance !== null && tx.provenance !== undefined) setExtra("pr", tx.provenance);
    if (!deepEqual(tx.extensions ?? {}, defaultExtensions)) setExtra("e", tx.extensions);

    const packedTx = hasExtras
      ? [tx.id, tx.date, tx.description, packedPostings, extras]
      : [tx.id, tx.date, tx.description, packedPostings];

    // Verify lossless hydration and capture any edge-case divergence as an explicit override.
    const hydrated = hydrateTransaction(packedTx, i, ctx, recurringByIndex);
    let overrides = null;
    for (const key of Object.keys(tx)) {
      if (!deepEqual(hydrated[key], tx[key])) {
        if (!overrides) overrides = {};
        overrides[key] = tx[key];
      }
    }
    if (overrides) {
      setExtra("ov", overrides);
      if (packedTx.length < 5) packedTx.push(extras);
      Object.assign(hydrated, overrides);
    }

    packedTransactions.push(packedTx);
    hydratedRecords.push(hydrated);
  }

  const wire = {
    v: DASHBOARD_WIRE_VERSION,
    meta: packedMeta,
  };

  const defaultForecast = Array.isArray(data.forecasts)
    ? data.forecasts.find((item) => item?.currency === defaultCurrency)
    : undefined;
  if (!deepEqual(data.forecast, defaultForecast)) {
    wire.forecast = data.forecast;
  }

  wire.forecasts = data.forecasts;
  wire.prices = data.prices;

  const computedGroups = computeReimbursementGroups(hydratedRecords);
  if (!deepEqual(computedGroups, data.reimbursementGroups)) {
    wire.reimbursementGroups = data.reimbursementGroups;
  }

  wire.confirmedBalances = data.confirmedBalances;
  wire.cardStatements = data.cardStatements;
  wire.a = accountTable;
  wire.transactions = packedTransactions;

  const computedMonths = computeMonths(hydratedRecords, recurringByIndex, meta, data.forecasts);
  if (!deepEqual(computedMonths, data.months)) {
    if (Array.isArray(data.months) && data.months.length === computedMonths.length) {
      const monthOverrides = {};
      for (let i = 0; i < data.months.length; i++) {
        if (!deepEqual(computedMonths[i], data.months[i])) {
          monthOverrides[i] = data.months[i];
        }
      }
      wire.monthOverrides = monthOverrides;
    } else {
      wire.months = data.months;
    }
  }

  for (const key of Object.keys(data)) {
    if (!KNOWN_TOP_KEYS.has(key)) wire[key] = data[key];
  }

  return wire;
}

const WIRE_ONLY_KEYS = new Set(["v", "a", "monthOverrides"]);

export function unpackDashboard(data) {
  if (!data || typeof data !== "object" || data.v !== DASHBOARD_WIRE_VERSION) {
    return data;
  }

  const rawMeta = data.meta || {};
  const meta = {
    currencyMinorUnits: Object.hasOwn(rawMeta, "currencyMinorUnits")
      ? rawMeta.currencyMinorUnits
      : defaultCurrencyMinorUnits,
    ...rawMeta,
  };

  const forecasts = data.forecasts;
  const recurringAccounts = new Set(forecasts?.[0]?.recurringAccounts || []);
  const accountTable = Array.isArray(data.a) ? data.a : [];
  const ctx = buildContext(meta, accountTable, recurringAccounts);

  const rawTransactions = Array.isArray(data.transactions) ? data.transactions : [];
  const transactions = [];
  const recurringByIndex = new Float64Array(rawTransactions.length);

  for (let i = 0; i < rawTransactions.length; i++) {
    transactions.push(hydrateTransaction(rawTransactions[i], i, ctx, recurringByIndex));
  }

  const forecast = Object.hasOwn(data, "forecast")
    ? data.forecast
    : Array.isArray(forecasts)
      ? forecasts.find((item) => item?.currency === ctx.defaultCurrency)
      : undefined;

  const reimbursementGroups = Object.hasOwn(data, "reimbursementGroups")
    ? data.reimbursementGroups
    : computeReimbursementGroups(transactions);

  let months;
  if (Object.hasOwn(data, "months")) {
    months = data.months;
  } else {
    months = computeMonths(transactions, recurringByIndex, meta, forecasts);
    if (data.monthOverrides && typeof data.monthOverrides === "object") {
      for (const [index, value] of Object.entries(data.monthOverrides)) {
        months[Number(index)] = value;
      }
    }
  }

  const result = {
    meta,
    months,
    forecast,
    forecasts,
    prices: data.prices,
    reimbursementGroups,
    confirmedBalances: data.confirmedBalances,
    cardStatements: data.cardStatements,
    transactions,
  };

  for (const key of Object.keys(data)) {
    if (!KNOWN_TOP_KEYS.has(key) && !WIRE_ONLY_KEYS.has(key)) {
      result[key] = data[key];
    }
  }

  return result;
}
