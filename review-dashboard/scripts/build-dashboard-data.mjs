import currencyMinorUnits from "../../schema/currency-minor-units.json" with { type: "json" };
import { dashboardDataPath, guardDashboardData } from "../../scripts/dashboard-data.mjs";
guardDashboardData();
import {
  paymentPosting as selectPayment,
  postingValue,
  chargedExpenses,
  fundedTransactions,
} from "./currency.mjs";
import { today } from "./date-time.mjs";
import { previousMonth } from "./month-summary.mjs";
import { auditProvenance } from "./audit-provenance.mjs";
import { accountLabel, accountKind, expenseCategory, hasSegment } from "./account-metadata.mjs";
import { compact, expandForecast, loadExpenseStore, sourceReference } from "./expense-store.mjs";
import { setBuildSnapshot, writeSnapshotFile } from "./build-snapshot.mjs";
import { mkdir } from "node:fs/promises";
import path from "node:path";

const outputPath = dashboardDataPath("app/data/dashboard.json");
import { hasExtension } from "./ledger-manifest.mjs";
const {
  transactions,
  rules,
  prices,
  manifest,
  accounts,
  extensions,
  confirmedBalances,
  cardStatements,
} = await loadExpenseStore();
const provenance = await auditProvenance();
const buildToday = today();
const currentMonth = buildToday.slice(0, 7);
const hasFuel = hasExtension(manifest, "fuel");

const NUMERIC_RE = /^\d+(?:\.\d+)?$/;
const FUEL_MATCH_RE = /user-confirmed.*match from fuel log/;
const FUEL_EXPENSE_RE = /user-confirmed fuel expense/;
const INSTALMENT_RE = /Amortization - <\d+\/\d+>/;
const INSTALMENT_KEY_RE = /^.*?Amortization - <\d+\/(\d+)>\s*/;
const MD_RE = /\.md$/i;
const USER_CONFIRMED_RE = /user-(?:provided|confirmed)/i;
const EMPTY_ALLOCATIONS = [];
const defaultCurrency = manifest.defaultCurrency;

function sourceKindFast(transaction, firstSource) {
  if (transaction.statement?.end) return "Statement";
  if (transaction.statement?.["source-row"]) return "Bank import";
  if (!firstSource) return "Derived";
  if (firstSource.startsWith("Bills/")) {
    if (firstSource.charCodeAt(firstSource.length - 3) === 46 && MD_RE.test(firstSource)) {
      return "User confirmed";
    }
    return USER_CONFIRMED_RE.test(firstSource) ? "User confirmed" : "Receipt";
  }
  return USER_CONFIRMED_RE.test(firstSource) ? "User confirmed" : "Derived";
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

const accountInfoCache = new Map();
function getAccountInfo(account) {
  let info = accountInfoCache.get(account);
  if (info !== undefined) return info;
  const meta = accounts[account];
  const kind = accountKind(account, accounts);
  const label = accountLabel(account, accounts);
  const short = meta?.kind ? label : account.replaceAll(":", " · ");
  const isExpense = account.startsWith("Expenses:");
  const isIncome = !isExpense && account.startsWith("Income:");
  const isEquity = !isExpense && !isIncome && account.startsWith("Equity:");
  const isFunding =
    !isExpense &&
    !isIncome &&
    account !== "Expenses" &&
    account !== "Income" &&
    kind !== "investment" &&
    kind !== "person";
  info = {
    kind,
    label,
    short,
    currency: meta?.currency,
    category: isExpense ? expenseCategory(account, accounts) : "",
    isExpense,
    isIncome,
    isEquity,
    isFunding,
    hasFuelSegment: hasFuel ? hasSegment(account, ["Fuel"]) : false,
  };
  accountInfoCache.set(account, info);
  return info;
}

function selectPaymentFast(transaction) {
  const postings = transaction.postings;
  let isPointsOnly = true;
  let pointsPosting;
  let fundingCount = 0;
  let firstFunding;
  for (let i = 0; i < postings.length; i++) {
    const p = postings[i];
    const info = getAccountInfo(p.account);
    if (!p.points || p.costCurrency) {
      isPointsOnly = false;
    } else if (pointsPosting === undefined && info.kind === "points") {
      pointsPosting = p;
    }
    if (info.isFunding && (!p.points || p.costCurrency)) {
      fundingCount++;
      if (fundingCount === 1) firstFunding = p;
    }
  }
  if (isPointsOnly) return { paymentPosting: pointsPosting, isPointsOnly: true };
  if (fundingCount === 1) return { paymentPosting: firstFunding, isPointsOnly: false };
  if (fundingCount === 0) return { paymentPosting: undefined, isPointsOnly: false };
  return { paymentPosting: selectPayment(transaction, accounts), isPointsOnly: false };
}

// Values are normalized to the funding account's currency before aggregation.
const expenseValues = new WeakMap();
const investmentValues = new WeakMap();
// Entries the store leaves out of the estimate (`excluded-from-estimate`), with the stated reason.
const variableExclusions = new WeakMap();

let lastRecDate = "";
let lastRecMonth = "";

function toRecord(transaction, sequence) {
  const postings = transaction.postings;
  const date = transaction.date;
  let month;
  if (date === lastRecDate) {
    month = lastRecMonth;
  } else {
    month = date.slice(0, 7);
    lastRecDate = date;
    lastRecMonth = month;
  }
  const firstSource = transaction.sources[0] || "";
  const source = firstSource || "Derived ledger entry";

  // Fast path: 2-posting simple Expense/Refund in a single funding account's currency (no points/FX/fuel).
  if (postings.length === 2 && !transaction.storeId) {
    const p0 = postings[0];
    const p1 = postings[1];
    if (
      !p0.points &&
      !p1.points &&
      p0.costCurrency === undefined &&
      p1.costCurrency === undefined &&
      p0.cost === undefined &&
      p1.cost === undefined
    ) {
      const info0 = getAccountInfo(p0.account);
      const info1 = getAccountInfo(p1.account);
      if (info0.isExpense && !info0.kind && info1.isFunding) {
        const currency = info1.currency || p1.currency || defaultCurrency;
        if (p0.currency === currency) {
          const amount0 = p0.amount;
          const kind = amount0 < 0 ? "Refund" : "Expense";
          const signedExpense = round2(amount0);
          const absAmount = round2(amount0 < 0 ? -amount0 : amount0);
          const sr = transaction.statement ? sourceReference(transaction) : "";
          const cls = transaction.classification ? compact(transaction.classification) : "";
          const fuelLitres = hasFuel ? transaction.extensions?.fuel?.litres || "" : "";
          const fuelLog =
            hasFuel && fuelLitres && NUMERIC_RE.test(fuelLitres)
              ? {
                  litres: Number(fuelLitres),
                  tripKm: NUMERIC_RE.test(transaction.extensions.fuel["trip-km"] || "")
                    ? Number(transaction.extensions.fuel["trip-km"])
                    : null,
                  confirmed:
                    (info0.hasFuelSegment || info1.hasFuelSegment) &&
                    (FUEL_MATCH_RE.test(transaction.classification || "") ||
                      (source === "user-provided fuel log" &&
                        FUEL_EXPENSE_RE.test(transaction.classification || ""))),
                }
              : null;
          const record = {
            id: transaction.id,
            provenance: provenance.get(transaction.id) || null,
            sequence,
            currency,
            date,
            originalDate: date,
            month,
            status: transaction.status === "confirmed" ? "Cleared" : "Pending",
            description: transaction.description,
            kind,
            displayType: kind,
            amount: absAmount,
            signedExpense,
            category: info0.category,
            ledgerAccount: p0.account,
            paymentAccount: p1.account,
            paymentLabel: info1.short,
            reimbursementGroup: transaction.reimbursement?.group || "",
            reimbursementLabel: transaction.reimbursement?.label || "",
            reimbursementParty: "",
            reimbursementAmount: 0,
            sources: transaction.sources,
            source,
            sourceKind: sourceKindFast(transaction, firstSource),
            sourceReference: sr ? compact(sr) : "",
            classification: cls,
            originalAmount: transaction["original-amount"]
              ? `${transaction["original-amount"].amount} ${transaction["original-amount"].commodity}`
              : "",
            fuelLog,
            postings: [
              { account: p0.account, amount: amount0, currency: p0.currency, label: info0.short },
              { account: p1.account, amount: p1.amount, currency: p1.currency, label: info1.short },
            ],
            extensions: transaction.extensions ?? {},
          };
          if (transaction["excluded-from-estimate"])
            variableExclusions.set(record, {
              reason:
                transaction["excluded-from-estimate"].reason.split(",")[0].trim() || "excluded",
            });
          expenseValues.set(record, [{ account: p0.account, amount: amount0 }]);
          investmentValues.set(record, 0);
          return record;
        }
      }
    }
  }

  const { paymentPosting, isPointsOnly } = selectPaymentFast(transaction);
  const currency =
    (paymentPosting?.points && paymentPosting.costCurrency) ||
    accounts[paymentPosting?.account]?.currency ||
    paymentPosting?.currency ||
    defaultCurrency;

  let firstExpense = null;
  let firstExpenseInfo = null;
  let expenseCount = 0;
  let hasForeignExpense = false;
  let nativeExpenseSum = 0;
  let firstIncome = null;
  let incomeAmount = 0;
  let firstInvestment = null;
  let investmentAmount = 0;
  let firstReimbursement = null;
  let firstReimbursementInfo = null;
  let reimbursementAmount = 0;
  let opening = false;
  let bankFunded = false;
  let walletFunded = false;
  let receivesCard = false;
  let receivesPerson = false;
  let receivesWallet = false;
  const labeledPostings = [];

  for (let i = 0; i < postings.length; i++) {
    const posting = postings[i];
    const acct = posting.account;
    const info = getAccountInfo(acct);
    const acctKind = info.kind;
    labeledPostings.push(
      posting.points === undefined &&
        posting.costCurrency === undefined &&
        posting.cost === undefined
        ? { account: acct, amount: posting.amount, currency: posting.currency, label: info.short }
        : { ...posting, label: info.short },
    );
    if (!posting.points) {
      if (info.isExpense) {
        if (!firstExpense) {
          firstExpense = posting;
          firstExpenseInfo = info;
        }
        expenseCount++;
        if (posting.currency !== currency) {
          hasForeignExpense = true;
        } else {
          nativeExpenseSum += posting.amount;
        }
      } else if (info.isIncome) {
        if (!firstIncome) firstIncome = posting;
        incomeAmount -= postingValue(posting, currency);
      }
    }
    if (acctKind === "investment") {
      if (!firstInvestment) firstInvestment = posting;
      investmentAmount += postingValue(posting, currency);
    }
    if (acctKind === "person" && posting.currency === currency) {
      if (!firstReimbursement) {
        firstReimbursement = posting;
        firstReimbursementInfo = info;
      }
      reimbursementAmount += posting.amount;
    }
    if (info.isEquity) opening = true;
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

  let allocations;
  let expenseAmount;
  if (expenseCount === 0) {
    allocations = EMPTY_ALLOCATIONS;
    expenseAmount = 0;
  } else if (!hasForeignExpense) {
    if (expenseCount === 1) {
      allocations = [{ account: firstExpense.account, amount: firstExpense.amount }];
    } else {
      allocations = [];
      for (let i = 0; i < postings.length; i++) {
        const p = postings[i];
        if (!p.points && p.account.startsWith("Expenses:")) {
          allocations.push({ account: p.account, amount: p.amount });
        }
      }
    }
    expenseAmount = nativeExpenseSum;
  } else {
    allocations = chargedExpenses(transaction, currency);
    expenseAmount = 0;
    for (let i = 0; i < allocations.length; i++) expenseAmount += allocations[i].amount;
  }

  const reimbursablePurchase = reimbursementAmount > 0;
  const reimbursementReceipt = reimbursementAmount < 0;
  // Holdings opened against equity were bought before the ledger began: a balance adjustment, not an investment.
  const kind = isPointsOnly
    ? "Points"
    : expenseCount
      ? expenseAmount < 0
        ? "Refund"
        : "Expense"
      : firstIncome
        ? "Income"
        : firstInvestment && !opening
          ? "Investment"
          : reimbursablePurchase
            ? "Reimbursable purchase"
            : reimbursementReceipt
              ? "Reimbursement"
              : "Transfer";

  // A transfer's headline is the sent side; its postings retain both amounts.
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
  const sr = transaction.statement ? sourceReference(transaction) : "";
  const cls = transaction.classification ? compact(transaction.classification) : "";
  const fuelLitres = hasFuel ? transaction.extensions?.fuel?.litres || "" : "";

  const record = {
    id: transaction.id,
    ...(transaction.storeId ? { storeId: transaction.storeId } : {}),
    provenance: provenance.get(transaction.storeId || transaction.id) || null,
    sequence,
    currency,
    date,
    originalDate: date,
    month,
    status: transaction.status === "confirmed" ? "Cleared" : "Pending",
    description: transaction.description,
    kind,
    displayType,
    amount: round2(
      Math.abs(
        kind === "Points"
          ? paymentPosting?.amount || 0
          : kind === "Transfer"
            ? transferAmount
            : expenseCount
              ? expenseAmount
              : incomeAmount || investmentAmount || reimbursementAmount || 0,
      ),
    ),
    signedExpense: round2(expenseAmount),
    category:
      kind === "Points"
        ? "Points"
        : firstExpense
          ? firstExpenseInfo.category
          : firstIncome
            ? "Income"
            : firstInvestment
              ? "Investments"
              : firstReimbursement
                ? "People"
                : "Transfers",
    ledgerAccount:
      firstExpense?.account ||
      firstIncome?.account ||
      firstInvestment?.account ||
      postings[0]?.account ||
      "",
    paymentAccount: paymentPosting?.account || "",
    paymentLabel: paymentPosting
      ? getAccountInfo(paymentPosting.account).short
      : "Multiple postings",
    reimbursementGroup: transaction.reimbursement?.group || "",
    reimbursementLabel: transaction.reimbursement?.label || "",
    reimbursementParty: firstReimbursement ? firstReimbursementInfo.label : "",
    reimbursementAmount: round2(reimbursementAmount),
    sources: transaction.sources,
    source,
    sourceKind: sourceKindFast(transaction, firstSource),
    sourceReference: sr ? compact(sr) : "",
    classification: cls,
    originalAmount: transaction["original-amount"]
      ? `${transaction["original-amount"].amount} ${transaction["original-amount"].commodity}`
      : "",
    // Physical readings and explicit fuel-log confirmation are evidence, not an amount/date guess.
    fuelLog:
      hasFuel && fuelLitres && NUMERIC_RE.test(fuelLitres)
        ? {
            litres: Number(fuelLitres),
            tripKm: NUMERIC_RE.test(transaction.extensions.fuel["trip-km"] || "")
              ? Number(transaction.extensions.fuel["trip-km"])
              : null,
            confirmed:
              postings.some((posting) => getAccountInfo(posting.account).hasFuelSegment) &&
              (FUEL_MATCH_RE.test(transaction.classification || "") ||
                (source === "user-provided fuel log" &&
                  FUEL_EXPENSE_RE.test(transaction.classification || ""))),
          }
        : null,
    postings: labeledPostings,
    // Each listed extension's values (null when the entry has none), shown by entry details.
    extensions: transaction.extensions ?? {},
  };
  if (transaction["excluded-from-estimate"])
    variableExclusions.set(record, {
      // Keep the existing short display label; the complete reason remains in the store.
      reason: transaction["excluded-from-estimate"].reason.split(",")[0].trim() || "excluded",
    });
  expenseValues.set(record, allocations);
  investmentValues.set(record, investmentAmount);
  return record;
}
const records = [];
for (let i = 0; i < transactions.length; i++) {
  const tx = transactions[i];
  if (tx.postings.length < 3) {
    records.push(toRecord(tx, records.length));
  } else {
    const funded = fundedTransactions(tx, accounts);
    for (let j = 0; j < funded.length; j++) {
      records.push(toRecord(funded[j], records.length));
    }
  }
}

const reimbursementByKey = new Map();
for (let i = 0; i < records.length; i++) {
  const record = records[i];
  if (!record.reimbursementGroup) continue;
  const key = `${record.reimbursementGroup}\0${record.currency}`;
  let group = reimbursementByKey.get(key);
  if (!group) {
    group = {
      id: record.reimbursementGroup,
      currency: record.currency,
      label: record.reimbursementLabel,
      purchases: 0,
      received: 0,
      paymentDate: "",
    };
    reimbursementByKey.set(key, group);
  }
  if (record.reimbursementAmount > 0) group.purchases += record.reimbursementAmount;
  else if (record.reimbursementAmount < 0) {
    group.received -= record.reimbursementAmount;
    group.paymentDate = record.date;
  }
}
const reimbursementGroups = [];
for (const group of reimbursementByKey.values()) {
  reimbursementGroups.push({
    id: group.id,
    currency: group.currency,
    label: group.label,
    purchases: round2(group.purchases),
    received: round2(group.received),
    outstanding: round2(group.purchases - group.received),
    paymentDate: group.paymentDate,
  });
}

// Forecast the current month and twelve following months. Each rule's own next
// date controls its remaining occurrences; unrelated actuals never consume one.
const isoDay = (date) => date.toISOString().slice(0, 10);
const forecastStart = `${currentMonth}-01`;
const forecastEnd = new Date(
  Date.UTC(Number(currentMonth.slice(0, 4)), Number(currentMonth.slice(5, 7)) + 12, 1),
);
const transactionsRule = new WeakMap();
const varyingForecast = new WeakMap();
const forecastRecords = [];
const expandedForecast = expandForecast(rules, forecastStart, isoDay(forecastEnd));
for (let i = 0; i < expandedForecast.length; i++) {
  const funded = fundedTransactions(expandedForecast[i], accounts);
  for (let j = 0; j < funded.length; j++) {
    const transaction = funded[j];
    const record = toRecord(transaction, records.length + forecastRecords.length);
    transactionsRule.set(record, transaction.rule);
    if (transaction.amount === "varies")
      varyingForecast.set(record, {
        bill: !!transaction.billOccurrence,
        min: transaction.varying?.min ?? null,
        max: transaction.varying?.max ?? null,
      });
    forecastRecords.push(record);
  }
}
const recurringAccounts = new Set();
for (let i = 0; i < forecastRecords.length; i++) {
  const allocs = expenseValues.get(forecastRecords[i]);
  for (let j = 0; j < allocs.length; j++) recurringAccounts.add(allocs[j].account);
}
function recurringSpend(record) {
  const allocs = expenseValues.get(record);
  let sum = 0;
  for (let i = 0; i < allocs.length; i++) {
    if (recurringAccounts.has(allocs[i].account)) sum += allocs[i].amount;
  }
  return sum;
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
      if (mask & (1 << (day - 1))) daily.push({ day, amount: round2(arr[day]) });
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

const todayDay = (buildToday.charCodeAt(8) - 48) * 10 + (buildToday.charCodeAt(9) - 48);
const prevOfCurrent = previousMonth(currentMonth);
const monthSet = new Set();
const currencySet = new Set([manifest.defaultCurrency]);
const forecastByCurrency = new Map();
for (let i = 0; i < forecastRecords.length; i++) {
  const record = forecastRecords[i];
  const cur = record.currency;
  currencySet.add(cur);
  let list = forecastByCurrency.get(cur);
  if (!list) {
    list = [];
    forecastByCurrency.set(cur, list);
  }
  list.push(record);
}

const moneyByCurrency = new Map();
const monthBuckets = new Map();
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
  let curList = moneyByCurrency.get(currency);
  if (!curList) {
    curList = [];
    moneyByCurrency.set(currency, curList);
  }
  curList.push(record);

  let bucket;
  if (month === lastMonth && currency === lastCurrency && lastBucket !== null) {
    bucket = lastBucket;
  } else {
    currencySet.add(currency);
    const key = `${month}\0${currency}`;
    bucket = monthBuckets.get(key);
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
      monthBuckets.set(key, bucket);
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
  if (bucket.full !== null && isExpense) addExpenseToSummary(bucket.full, record, day);
  if (bucket.toDate !== null && isExpense && day <= todayDay)
    addExpenseToSummary(bucket.toDate, record, day);
  if (month !== currentMonth || record.date <= buildToday) {
    bucket.hasEligible = true;
    if (isExpense) {
      addExpenseToSummary(bucket.eligible, record, day);
      bucket.recurring += recurringSpend(record);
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
    const bucket = monthBuckets.get(key);
    if (bucket === undefined || !bucket.hasEligible) continue;
    const summary = finalizeSummary(bucket.eligible);
    if (month !== currentMonth) finalizedFull.set(key, summary);

    const prevKey = `${before}\0${currency}`;
    const prevBucket = monthBuckets.get(prevKey);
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

// Variable spending by portion of the month: expenses outside the recurring rule accounts,
// averaged over every full recorded month. Card instalment plans (statement rows such as
// "Principal Amount Amortization - <2/6>") are fixed commitments, and entries the ledger tags
// `variable-estimate: excluded` (multi-year policies, creator memberships forecast separately)
// are not variable spending either.
const portions = [
  [1, 7],
  [8, 14],
  [15, 21],
  [22, 31],
];
const isInstalment = (record) => INSTALMENT_RE.test(record.description);
function forecastFor(currency) {
  const currencyRecords = moneyByCurrency.get(currency) || [];
  let currencyAsOf = "";
  let currencyFirstDate = "";
  let hasTodayRecord = false;
  const currencyMonthSet = new Set();
  const expenseRecords = [];
  for (let i = 0; i < currencyRecords.length; i++) {
    const record = currencyRecords[i];
    const d = record.date;
    if (d > currencyAsOf) currencyAsOf = d;
    if (!currencyFirstDate || d < currencyFirstDate) currencyFirstDate = d;
    if (d === buildToday) hasTodayRecord = true;
    currencyMonthSet.add(record.month);
    if (record.kind === "Expense" || record.kind === "Refund") expenseRecords.push(record);
  }
  const daysPassed =
    currencyAsOf.slice(0, 7) === currentMonth ? Number(currencyAsOf.slice(8, 10)) : 0;
  // Today's variable estimate remains until an actual in this currency is dated today.
  const variableAfterDay = Number(buildToday.slice(8, 10)) - (hasTodayRecord ? 0 : 1);
  const currencyForecastRecords = forecastByCurrency.get(currency) || [];
  const currencyMonths = [...currencyMonthSet].sort();
  const firstFullMonth = currencyFirstDate.endsWith("-01")
    ? currencyFirstDate.slice(0, 7)
    : currencyMonths[1] || currentMonth;
  const variableMonths = currencyMonths.filter(
    (month) => month >= firstFullMonth && month < currentMonth,
  );
  const variableMonthIndex = new Map(variableMonths.map((month, index) => [month, index]));
  const variableGrid = variableMonths.map(() => [0, 0, 0, 0]);
  const exclusions = new Map();
  for (let i = 0; i < expenseRecords.length; i++) {
    const record = expenseRecords[i];
    const row = variableMonthIndex.get(record.month);
    if (row === undefined) continue;
    const d = record.date;
    const day = (d.charCodeAt(8) - 48) * 10 + (d.charCodeAt(9) - 48);
    const amount = record.signedExpense - recurringSpend(record);
    const instalment = isInstalment(record);
    const tagged = variableExclusions.get(record);
    if (instalment || tagged) {
      const key = instalment
        ? record.description.replace(INSTALMENT_KEY_RE, "$1 instalments, ")
        : record.ledgerAccount;
      const entry = exclusions.get(key) || {
        reason: instalment ? "instalment plan" : tagged.reason,
        detail: instalment ? key : tagged.reason,
        amount: 0,
        months: new Set(),
        account: "",
      };
      entry.amount += amount;
      entry.months.add(record.month);
      // Name the plan from its principal posting's account rather than the card's merchant code.
      if (!record.ledgerAccount.startsWith("Expenses:Uncategorized"))
        entry.account = instalment
          ? record.ledgerAccount.split(":").slice(-2).join(" ")
          : record.ledgerAccount.split(":").slice(1).join(" · ");
      exclusions.set(key, entry);
      continue;
    }
    const portionIdx = day <= 7 ? 0 : day <= 14 ? 1 : day <= 21 ? 2 : 3;
    variableGrid[row][portionIdx] += amount;
  }
  const median = (values) => {
    const sorted = [...values].sort((a, b) => a - b);
    const middle = sorted.length / 2;
    return sorted.length % 2
      ? sorted[Math.floor(middle)]
      : (sorted[middle - 1] + sorted[middle]) / 2;
  };
  const variable = {
    months: variableMonths,
    portions: portions.map(([from, to], index) => {
      const values = variableGrid.map((row) => row[index]);
      return {
        from,
        to,
        average: round2(values.reduce((sum, value) => sum + value, 0) / (values.length || 1)),
        median: round2(values.length ? median(values) : 0),
        min: round2(values.length ? Math.min(...values) : 0),
        max: round2(values.length ? Math.max(...values) : 0),
        byMonth: values.map((value) => round2(value)),
      };
    }),
    excluded: [...exclusions.values()]
      .sort((a, b) => b.amount - a.amount)
      .map(({ reason, detail, amount, months: excludedMonths, account }) => {
        const sortedMonths = [...excludedMonths].sort();
        return {
          reason,
          description: account ? `${account} (${detail})` : detail,
          amount: round2(amount),
          from: sortedMonths[0],
          to: sortedMonths.at(-1),
        };
      }),
  };
  const forecast = {
    currency,
    asOf: currencyAsOf,
    currentMonth,
    daysPassed,
    variableAfterDay,
    start: forecastStart,
    end: isoDay(forecastEnd),
    // Months before this one are partial and excluded from comparison averages.
    firstFullMonth,
    recurringAccounts: [...recurringAccounts].sort(),
    variable,
    months: [...new Set([currentMonth, ...currencyForecastRecords.map((record) => record.month)])]
      .sort()
      .map((month) => {
        let committed = 0;
        let investments = 0;
        for (let i = 0; i < currencyForecastRecords.length; i++) {
          const record = currencyForecastRecords[i];
          if (record.month !== month) continue;
          if (record.kind === "Expense" || record.kind === "Refund") {
            committed += record.signedExpense;
          }
          const inv = investmentValues.get(record);
          if (inv > 0) investments += inv;
        }
        return {
          month,
          committed: round2(committed),
          investments: round2(investments),
        };
      }),
    items: currencyForecastRecords.map((record) => ({
      currency,
      date: record.date,
      month: record.month,
      description: record.description,
      rule: transactionsRule.get(record),
      kind: record.kind,
      category: record.category,
      account: record.ledgerAccount,
      amount: record.amount,
      signedExpense: record.signedExpense,
      // Direction is explicit: an absolute headline cannot turn a withdrawal into
      // a contribution. An income split contributes only its investment portion.
      setAside: round2(Math.max(0, investmentValues.get(record))),
      paymentLabel: record.paymentLabel,
      sources: record.sources,
      ...(varyingForecast.has(record) ? { varying: varyingForecast.get(record) } : {}),
    })),
  };

  return forecast;
}
const forecasts = currencies.map(forecastFor);
// The compatibility projection is explicitly a single currency, never a mixed sum.
const forecast = forecasts.find((item) => item.currency === manifest.defaultCurrency);

// An empty calendar month has no currency: never invent one zero per account currency.
if (!months.some((row) => row.month === currentMonth)) {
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
const calendarKeys = [...new Set([...monthKeys, currentMonth])].sort();
const payload = {
  meta: {
    currencyMinorUnits,
    ledger: manifest,
    accounts,
    // The listed extensions' definitions: entry details and Edit entry show their fields.
    extensions: extensions.map(({ name, ask, definition }) => ({
      name,
      ask,
      description: definition.description,
      fields: definition.fields,
    })),
    generatedAt: new Date().toISOString(),
    today: buildToday,
    defaultMonth: currentMonth,
    firstMonth: calendarKeys[0],
    lastMonth: calendarKeys.at(-1),
    transactionCount: records.length,
  },
  months,
  forecast,
  forecasts,
  prices,
  reimbursementGroups,
  // Filed statement facts for the Accounts group tables (exact decimal strings).
  confirmedBalances,
  cardStatements,
  transactions: records,
};

await mkdir(path.dirname(outputPath), { recursive: true });
setBuildSnapshot(outputPath, payload, { builtBy: "build-dashboard-data" });
await writeSnapshotFile(outputPath, `${JSON.stringify(payload, null, 2)}\n`);
console.log(
  `Wrote ${records.length} store transactions across ${months.length} months, and ${forecastRecords.length} forecast entries for ${forecast.start}..${forecast.end}, to ${outputPath}`,
);
