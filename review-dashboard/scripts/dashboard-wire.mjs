import defaultCurrencyMinorUnits from "../../schema/currency-minor-units.json" with { type: "json" };
import {
  paymentPosting as selectPayment,
  transactionCurrency,
  postingValue,
  chargedExpenses,
  pointsOnly,
} from "./currency.mjs";
import { accountLabel, accountKind, expenseCategory, hasSegment } from "./account-metadata.mjs";
import { sourceKind as deriveSourceKind } from "./source-labels.mjs";
import { expenseSummary, previousMonth } from "./month-summary.mjs";
import { hasExtension } from "./ledger-modules.mjs";

export const DASHBOARD_WIRE_VERSION = 2;

const round2 = (value) => {
  if (value === 0) return 0;
  if (Number.isInteger(value)) return value;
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
    acctIsExpense[i] = isExp ? 1 : 0;
    acctIsIncome[i] = isInc ? 1 : 0;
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
    acctIsFunding,
    acctIsRecurring,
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
      month: date.slice(0, 7),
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
    month: date.slice(0, 7),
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
  const description = packed[2];
  const rawPostings = packed[3];
  const extras = packed.length >= 5 ? packed[4] : null;

  const sources = !extras?.s ? [] : Array.isArray(extras.s) ? extras.s.slice() : [extras.s];
  const source = sources[0] || "Derived ledger entry";
  const classification = extras?.c || "";
  const hasCustomExt = extras !== null && Object.hasOwn(extras, "e");
  const extensions = hasCustomExt ? extras.e : makeDefaultExtensions(ctx.extNames);
  const status =
    extras !== null && Object.hasOwn(extras, "p")
      ? extras.p === 1
        ? "Pending"
        : extras.p
      : "Cleared";
  const storeId = extras?.si || "";
  const provenance = extras !== null && Object.hasOwn(extras, "pr") ? extras.pr : null;
  const sourceRef = extras?.r || "";
  const origAmt = extras?.o || "";
  const reimbGroup = extras?.rg || "";
  const reimbLabel = extras?.rl || "";

  // Fast path: balanced 2-posting default-currency expense/refund paid from a single funding account.
  if (rawPostings.length === 3 && typeof rawPostings[0] === "number") {
    const idx0 = rawPostings[0];
    const idx1 = rawPostings[1];
    if (
      ctx.acctIsExpense[idx0] &&
      !ctx.acctKinds[idx0] &&
      ctx.acctIsFunding[idx1] &&
      ctx.acctCurrencies[idx1] === ctx.defaultCurrency
    ) {
      const amount0 = rawPostings[2];
      const amount1 = amount0 === 0 ? 0 : -amount0;
      const acct0 = ctx.accountTable[idx0];
      const acct1 = ctx.accountTable[idx1];
      const postings = [
        {
          account: acct0,
          amount: amount0,
          currency: ctx.defaultCurrency,
          label: ctx.acctLabels[idx0],
        },
        {
          account: acct1,
          amount: amount1,
          currency: ctx.defaultCurrency,
          label: ctx.acctLabels[idx1],
        },
      ];
      const kind = amount0 < 0 ? "Refund" : "Expense";
      const absAmt = round2(Math.abs(amount0));
      const signedExp = round2(amount0);
      const sk = extras?.k || (sources.length ? deriveSourceKind({ sources }) : "Derived");
      const fuelLog = hasCustomExt
        ? computeFuelLog(ctx.hasFuel, extensions, postings, classification, source)
        : null;
      if (ctx.acctIsRecurring[idx0]) recurringOut[sequence] = amount0;

      const record = makeRecord(
        id,
        storeId,
        provenance,
        sequence,
        ctx.defaultCurrency,
        date,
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
  }

  const { accounts, defaultCurrency, shortAccount, getCategory, recurringAccounts } = ctx;
  const postings = hydratePostings(rawPostings, ctx);
  const txLike = { id, postings, sources };
  const currency = transactionCurrency(txLike, accounts, defaultCurrency);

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
    const acctKind = accountKind(acct, accounts);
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

  const paymentPosting = selectPayment(txLike, accounts);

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
    extras?.k || deriveSourceKind(txLike),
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
  return {
    month,
    total: summary.total,
    count: summary.count,
    pending: summary.pending,
    categories: summary.categories.map((c) => ({ category: c.category, amount: c.amount })),
    daily: summary.daily.map((d) => ({ day: d.day, amount: d.amount })),
  };
}

function computeMonths(records, recurringByIndex, meta, forecasts) {
  const buildToday = meta?.today || "";
  const currentMonth = buildToday ? buildToday.slice(0, 7) : meta?.defaultMonth || "";
  const todayDay = buildToday ? Number(buildToday.slice(8, 10)) : 31;
  const defaultCurrency = meta?.ledger?.defaultCurrency;

  const monthSet = new Set();
  const currencySet = new Set();
  if (defaultCurrency) currencySet.add(defaultCurrency);
  if (Array.isArray(forecasts)) {
    for (let i = 0; i < forecasts.length; i++) {
      if (forecasts[i]?.currency) currencySet.add(forecasts[i].currency);
    }
  }

  const allByMonthCurrency = new Map();
  const eligibleByMonthCurrency = new Map();

  for (let i = 0; i < records.length; i++) {
    const record = records[i];
    monthSet.add(record.month);
    if (record.kind === "Points") continue;
    currencySet.add(record.currency);

    const key = `${record.month}\0${record.currency}`;
    let allList = allByMonthCurrency.get(key);
    if (!allList) {
      allList = [];
      allByMonthCurrency.set(key, allList);
    }
    allList.push(record);

    if (record.month !== currentMonth || record.date <= buildToday) {
      let eligibleList = eligibleByMonthCurrency.get(key);
      if (!eligibleList) {
        eligibleList = [];
        eligibleByMonthCurrency.set(key, eligibleList);
      }
      eligibleList.push(i);
    }
  }

  const monthKeys = [...monthSet].sort();
  const currencies = [...currencySet].sort();
  const months = [];
  const fullSummaries = new Map();

  for (let m = 0; m < monthKeys.length; m++) {
    const month = monthKeys[m];
    const before = previousMonth(month);
    for (let c = 0; c < currencies.length; c++) {
      const currency = currencies[c];
      const key = `${month}\0${currency}`;
      const eligibleIndices = eligibleByMonthCurrency.get(key);
      if (!eligibleIndices || !eligibleIndices.length) continue;

      const rows = [];
      let income = 0;
      let investments = 0;
      let recurring = 0;

      for (let k = 0; k < eligibleIndices.length; k++) {
        const idx = eligibleIndices[k];
        const record = records[idx];
        if (record.kind === "Expense" || record.kind === "Refund") {
          rows.push(record);
          recurring += recurringByIndex[idx];
        } else if (record.kind === "Income") {
          income += record.amount;
        } else if (record.kind === "Investment") {
          investments += record.amount;
        }
      }

      const summary = expenseSummary(rows);
      if (month !== currentMonth) fullSummaries.set(key, summary);

      const prevKey = `${before}\0${currency}`;
      const previousRecords = allByMonthCurrency.get(prevKey);
      let comparison = null;
      if (previousRecords?.length) {
        if (month !== currentMonth && fullSummaries.has(prevKey)) {
          comparison = cloneSummary(before, fullSummaries.get(prevKey));
        } else {
          comparison = {
            month: before,
            ...expenseSummary(
              month !== currentMonth
                ? previousRecords
                : previousRecords.filter((record) => Number(record.date.slice(8, 10)) <= todayDay),
            ),
          };
        }
      }

      months.push({
        month,
        currency,
        ...summary,
        income: round2(income),
        investments: round2(investments),
        recurring: round2(recurring),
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
    months.sort((a, b) => a.month.localeCompare(b.month));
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
