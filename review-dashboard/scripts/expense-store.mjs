import { readFile, readdir } from "node:fs/promises";
import path from "node:path";
import { applicationRoot, ledgerRoot } from "../../scripts/project-paths.mjs";
import {
  moduleSettings,
  parseStoreJson,
  readManifest,
  storeSchema,
  validateDocument,
} from "./ledger-manifest.mjs";
import {
  complexRule,
  indexVaryingTransactions,
  mainPostings,
  payer,
  varyingDetails,
  varyingPayments,
  periodFor,
  occurrenceDate,
} from "./recurring-ui.mjs";
import { pointsCodes } from "./account-metadata.mjs";
import { isCurrency } from "./formatting.mjs";
export { occurrenceDate } from "./recurring-ui.mjs";

const storeRoot = ledgerRoot();
const RE_NEEDS_COMPACT =
  /^\s|\s$|[\t\r\n\f\v\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]| {2}/;
export const compact = (value) => {
  const text = String(value ?? "");
  return RE_NEEDS_COMPACT.test(text) ? text.replace(/\s+/g, " ").trim() : text;
};
const isoDay = (date) => date.toISOString().slice(0, 10);
const RE_DECIMAL = /^-?(0|[1-9]\d*)(?:\.\d+)?$/;
const RE_ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;
const validDates = new Set();

// Match the old hledger quantity conversion, including its floating-point rounding.
export function decimalNumber(text) {
  if (typeof text !== "string" || !RE_DECIMAL.test(text)) {
    throw new Error(`Expected a decimal string: ${JSON.stringify(text)}`);
  }
  const dot = text.indexOf(".");
  const value =
    dot === -1
      ? Number(text)
      : Number(text.slice(0, dot) + text.slice(dot + 1)) / 10 ** (text.length - dot - 1);
  if (!Number.isFinite(value)) throw new Error(`Non-finite decimal: ${text}`);
  return value === 0 ? 0 : value;
}

function checkDate(day) {
  if (typeof day === "string" && validDates.has(day)) return;
  if (
    typeof day !== "string" ||
    !RE_ISO_DATE.test(day) ||
    Number.isNaN(Date.parse(`${day}T00:00:00Z`)) ||
    isoDay(new Date(`${day}T00:00:00Z`)) !== day
  ) {
    throw new Error(`Invalid store date: ${day}`);
  }
  if (validDates.size < 8192) validDates.add(day);
}

// A real zero-value entry without assertions still belongs in the dashboard.
export function isAssertionOnly(entry) {
  return (
    entry.postings.length > 0 &&
    entry.postings.every((posting) => posting.assert != null && decimalNumber(posting.amount) === 0)
  );
}

/** The labelled identifiers the dashboard shows as an entry's source reference, in format 1 priority order. */
export function sourceReference(entry) {
  const row = entry.statement || {};
  return row.serial || row["source-row"] || row.page || row["source-page"] || "";
}

export function toTransaction(entry, accounts = {}, points = pointsCodes(accounts)) {
  checkDate(entry.date);
  if (!["confirmed", "pending"].includes(entry.status))
    throw new Error(`Invalid status for ${entry.id}: ${entry.status}`);
  if (!Array.isArray(entry.evidence)) throw new Error(`Invalid evidence for ${entry.id}`);
  if (!Array.isArray(entry.postings) || !entry.postings.length)
    throw new Error(`Missing postings for ${entry.id}`);
  // Builders read the format 2 groups; `sources` is the dashboard's name for the evidence list.
  return {
    ...entry,
    sources: entry.evidence,
    description: compact(entry.description),
    postings: entry.postings.map((posting) => {
      const isPoints = points.has(posting.commodity);
      const meta = accounts[posting.account];
      if (isPoints) {
        if (
          !/^-?\d+\.0+$/.test(posting.amount) ||
          (posting.assert && !/^-?\d+\.0+$/.test(posting.assert.amount))
        )
          throw new Error("Points postings and balances must use whole points");
        if (
          meta?.kind !== "points" &&
          !["Income:Rewards", "Expenses:Points Expired", "Equity:Opening Balances"].includes(
            posting.account,
          )
        )
          throw new Error(
            "Points must use a points account or its rewards, expiry or opening counterpart",
          );
        if (
          posting.cost &&
          (meta?.kind !== "points" ||
            Number(posting.amount) >= 0 ||
            !isCurrency(posting.cost.commodity))
        )
          throw new Error("Only outgoing points can have a cost in money");
      }
      if (points.has(posting.cost?.commodity)) throw new Error("Points cannot be a cost currency");
      if (
        meta?.kind === "points" &&
        (posting.commodity !== meta.currency ||
          (posting.assert && posting.assert.commodity !== meta.currency))
      )
        throw new Error("The posting must use its programme’s points code");
      const quantity = decimalNumber(posting.amount);
      const result = {
        account: compact(posting.account),
        amount: quantity,
        currency: posting.commodity,
      };
      if (isPoints) result.points = true;
      // Costs retain their quote currency, signed like the posting quantity.
      if (posting.cost) {
        const value = decimalNumber(posting.cost.amount);
        result.costCurrency = posting.cost.commodity;
        result.cost = Number(
          (
            Math.sign(quantity) * Math.abs(posting.cost.per === "total" ? value : value * quantity)
          ).toFixed(2),
        );
      }
      return result;
    }),
  };
}

export function parsePrices(text) {
  const priceMap = new Map();
  for (const line of text.split(/\r?\n/).filter((line) => line.trim() && !/^\s*;/.test(line))) {
    const match = line.match(/^P (\d{4}-\d{2}-\d{2}) "?([^" ]+)"? (\d+(?:\.\d+)?) ([A-Z]{3})$/);
    if (!match) throw new Error(`Unexpected price line: ${line}`);
    const series = priceMap.get(`${match[2]}\0${match[4]}`) || {
      commodity: match[2],
      currency: match[4],
      dates: [],
      navs: [],
    };
    series.dates.push(match[1]);
    series.navs.push(Number(match[3]));
    priceMap.set(`${match[2]}\0${match[4]}`, series);
  }
  const prices = [...priceMap.values()].sort((a, b) => a.commodity.localeCompare(b.commodity));
  for (const series of prices) {
    if (series.dates.some((day, index) => index && day <= series.dates[index - 1]))
      throw new Error(`Prices for ${series.commodity} are not in date order`);
  }
  return prices;
}

export function scheduleText({ every, interval, from }) {
  interval ??= 1;
  if (!["month", "year"].includes(every) || !Number.isSafeInteger(interval) || interval < 1) {
    throw new Error(`Unsupported forecast schedule: ${JSON.stringify({ every, interval, from })}`);
  }
  checkDate(from);
  return `${interval === 1 ? (every === "month" ? "monthly" : "yearly") : `every ${interval} ${every}s`} from ${from}`;
}

/** Expand [start, end), retaining input rule order for occurrences on the same date. */
export function expandForecast(rules, start, end) {
  checkDate(start);
  checkDate(end);
  if (end <= start) throw new Error(`Invalid forecast window: ${start}..${end}`);
  const occurrences = rules.flatMap((rule) => {
    if (rule.lifecycle !== "active") return [];
    const text = scheduleText(rule.schedule);
    const { every, from } = rule.schedule,
      interval = rule.schedule.interval ?? 1;
    const step = interval * (every === "year" ? 12 : 1);
    const monthDifference =
      (Number(start.slice(0, 4)) - Number(from.slice(0, 4))) * 12 +
      Number(start.slice(5, 7)) -
      Number(from.slice(5, 7));
    const result = [];
    if (rule.bill) {
      const date = rule.bill["pay-by"] || rule.bill.occurrence;
      if (date >= start && date < end)
        result.push({
          ...rule,
          date,
          rule: text,
          sources: rule.bill.evidence,
          billOccurrence: true,
          postings: rule.postings.map((p) => ({
            ...p,
            amount: Math.sign(p.amount) * Number(rule.bill.amount),
          })),
        });
    }
    for (let index = Math.max(0, Math.floor(monthDifference / step)); ; index++) {
      const date = occurrenceDate(from, index * step, rule.schedule["anchor-day"]);
      if (date >= end) break;
      if (date >= start && (!rule.bill || date > rule.bill.occurrence))
        result.push({ ...rule, date, rule: text, ...(rule.bill ? { billOccurrence: false } : {}) });
    }
    return result;
  });
  return occurrences.sort((a, b) => a.date.localeCompare(b.date));
}

/** Read the JSON source once for both dashboard and review builders. Never read generated ledger text.
 * Every store document is validated against the ledger's composed format 2 schema (docs/STORE.md). */
const snapshotStores = new Map();
export function loadExpenseStore(root = storeRoot) {
  if (process.env.EXPENSES_BUILD_SNAPSHOT !== "1") return readExpenseStore(root);
  if (!snapshotStores.has(root)) snapshotStores.set(root, readExpenseStore(root));
  return snapshotStores.get(root);
}
async function readExpenseStore(root) {
  const manifest = await readManifest(root);
  const { schema, extensions } = await storeSchema(root, manifest);
  const expenseDir = path.join(root, "data", "expenses");
  const files = (
    await readdir(expenseDir).catch((error) => {
      if (error.code === "ENOENT") return [];
      throw error;
    })
  )
    .filter((name) => name.endsWith(".json"))
    .sort();
  const readJson = async (file) =>
    parseStoreJson(await readFile(file, "utf8"), path.relative(root, file));
  const optional = (file, fallback) =>
    readJson(path.join(root, "data", file)).catch((error) => {
      if (error.code === "ENOENT") return fallback;
      throw error;
    });
  const [years, rawRules, priceText, declarations, recurringSettings, trash, statements] =
    await Promise.all([
      Promise.all(files.map((name) => readJson(path.join(expenseDir, name)))),
      readJson(path.join(root, "data", "forecast.json")),
      moduleSettings(manifest).investments !== false
        ? readFile(path.join(root, "data", "prices", "mutual-funds.prices"), "utf8").catch(
            (error) => {
              if (error.code === "ENOENT") return "";
              throw error;
            },
          )
        : "",
      readJson(path.join(root, "data", "accounts.json")),
      optional("recurring-settings.json", { "never-automatic": [] }),
      optional("trash.json", []),
      optional("card-statements.json", []),
    ]);
  years.forEach((year, index) =>
    validateDocument(year, schema, "data/expenses/<year>.json", `data/expenses/${files[index]}`),
  );
  validateDocument(rawRules, schema, "data/forecast.json");
  validateDocument(declarations, schema, "data/accounts.json");
  validateDocument(recurringSettings, schema, "data/recurring-settings.json");
  validateDocument(trash, schema, "data/trash.json");
  validateDocument(statements, schema, "data/card-statements.json");
  const points = pointsCodes(declarations.accounts);
  if (
    Object.values(declarations.accounts).some(
      (meta) => meta.kind !== "points" && points.has(meta.currency),
    )
  )
    throw new Error("A points code must be distinct from other account commodities");
  const trashedIds = new Set(trash.map((item) => item.entry.id));
  if (
    trashedIds.size !== trash.length ||
    new Set(trash.map((item) => item.id)).size !== trash.length
  )
    throw new Error("Trash IDs must be unique");
  const storedPaths = new Set();
  for (const item of trash) {
    const originals = [
      ...item.files.map((file) => file.original),
      ...item.kept.map((file) => file.path),
    ];
    const sources = item.entry.evidence.filter((source) => source.startsWith("Bills/"));
    if (
      new Set(originals).size !== originals.length ||
      originals.length !== sources.length ||
      sources.some((source) => !originals.includes(source)) ||
      originals.some((source) => source.split("/").includes(".."))
    )
      throw new Error("Trash evidence must map every Bills source exactly once");
    for (const file of item.files) {
      if (!file.stored.startsWith(`data/trash-files/${item.id}/`) || storedPaths.has(file.stored))
        throw new Error("Trash files must stay inside their operation folder");
      storedPaths.add(file.stored);
    }
  }
  for (const rule of rawRules) {
    if (rule.postings.some((p) => points.has(p.commodity)))
      throw new Error("Recurring rules cannot include points");
    if (rule.lifecycle === "removed" && rule.removal === null)
      throw new Error("A removed rule needs removal");
    if (rule.amount === "varies") {
      const main = mainPostings(rule, declarations.accounts)[0],
        pay = payer(rule, declarations.accounts);
      if (
        complexRule(rule, declarations.accounts) ||
        !pay ||
        rule.postings.some((p) => p.assert) ||
        main.commodity !== pay.commodity ||
        decimalNumber(main.amount) !== -decimalNumber(pay.amount)
      )
        throw new Error("Only simple two-posting payments in one currency can vary");
    }
    if (
      rule.bill &&
      (rule.amount !== "varies" ||
        decimalNumber(rule.bill.amount) <= 0 ||
        rule.bill.occurrence !== rule.date ||
        periodFor(rule, rule.bill.occurrence) !== rule.bill.occurrence)
    )
      throw new Error("Bill must name the current occurrence of a varying rule");
  }
  const actuals = years.flat();
  const ids = new Set();
  const actualIds = new Set();
  for (let i = 0; i < actuals.length; i++) {
    const id = actuals[i].id;
    if (ids.has(id)) throw new Error(`Duplicate store ID: ${id}`);
    ids.add(id);
    actualIds.add(id);
  }
  const ruleIds = new Set();
  for (let i = 0; i < rawRules.length; i++) {
    const id = rawRules[i].id;
    if (ids.has(id)) throw new Error(`Duplicate store ID: ${id}`);
    ids.add(id);
    ruleIds.add(id);
  }
  for (const id of trashedIds) {
    if (actualIds.has(id)) throw new Error("Trash entries must be absent from the ledger");
  }
  for (let i = 0; i < actuals.length; i++) {
    const entry = actuals[i];
    if (entry.rule && !ruleIds.has(entry.rule.id)) throw new Error("Unknown rule link");
    const dups = entry["possible-duplicate-of"];
    if (dups.length > 0) {
      const targets = dups.map((link) => link.id);
      if (
        new Set(targets).size !== targets.length ||
        targets.join() !== [...targets].sort().join() ||
        targets.some((id) => !actualIds.has(id) || id <= entry.id)
      )
        throw new Error("Duplicate links must name unique, sorted, greater actual entry IDs");
    }
  }
  for (let i = 1; i < actuals.length; i++) {
    if (actuals[i].date < actuals[i - 1].date) throw new Error("Expenses are not in date order");
  }
  // Normalize before filtering so bad assertion entries cannot silently bypass input checks.
  const transactions = [];
  for (let i = 0; i < actuals.length; i++) {
    const entry = actuals[i];
    const tx = toTransaction(entry, declarations.accounts, points);
    if (!isAssertionOnly(entry)) transactions.push(tx);
  }
  const hasVarying = rawRules.some((rule) => rule.amount === "varies");
  const varyingIndex = hasVarying ? indexVaryingTransactions(actuals, declarations.accounts) : null;
  const rules = rawRules.map((rule) => {
    scheduleText(rule.schedule);
    if (occurrenceDate(rule.schedule.from, 0, rule.schedule["anchor-day"]) !== rule.date)
      throw new Error("Rule anchor and date disagree");
    if (
      [...(rule.origin?.["entry-ids"] ?? []), ...(rule.removal?.["entry-ids"] ?? [])].some(
        (id) => !actualIds.has(id) && !trashedIds.has(id),
      )
    )
      throw new Error("Unknown rule evidence");
    return {
      ...toTransaction(rule, declarations.accounts, points),
      ...(rule.amount === "varies"
        ? {
            varying: varyingDetails(
              rule,
              actuals,
              declarations.accounts,
              varyingPayments(rule, actuals, declarations.accounts, varyingIndex),
            ),
          }
        : {}),
    };
  });
  return {
    transactions,
    rules,
    rawRules,
    recurringSettings,
    prices: parsePrices(priceText),
    accounts: declarations.accounts,
    manifest,
    extensions,
    ...statementFacts(actuals, statements, declarations.accounts),
  };
}

/**
 * Filed statement facts for the Accounts group tables. A bank statement confirms its
 * account's closing balance with an assertion entry; a card statement (or a card's
 * debt-style balance statement) prints the total due at its period end. Amounts keep
 * the store's exact decimal strings; readers sum them in minor units.
 */
export function statementFacts(actuals, statements, accounts = {}) {
  const byId = new Map(actuals.map((entry) => [entry.id, entry]));
  const confirmedBalances = [],
    cardStatements = [];
  for (const summary of statements) {
    const debt = summary["source-balance-style"] === "debt";
    if (summary.kind !== "bank" || debt) {
      cardStatements.push({
        account: summary.account,
        start: summary.start,
        end: summary.end,
        totalDue: debt ? negate(summary["closing-balance"]) : summary["total-due"],
        currency: accounts[summary.account]?.currency,
      });
      continue;
    }
    const entry = byId.get(summary["assertion-id"]);
    const posting = entry?.postings.find((item) => item.account === summary.account && item.assert);
    if (!posting) throw new Error(`Statement ${summary.id} has no closing balance assertion`);
    confirmedBalances.push({
      account: summary.account,
      date: entry.date,
      amount: posting.assert.amount,
      currency: posting.assert.commodity,
      entryId: entry.id,
    });
  }
  const order = (a, b) =>
    a.account.localeCompare(b.account) || a.currency.localeCompare(b.currency);
  confirmedBalances.sort((a, b) => a.date.localeCompare(b.date) || order(a, b));
  cardStatements.sort((a, b) => a.end.localeCompare(b.end) || order(a, b));
  return { confirmedBalances, cardStatements };
}
const negate = (text) =>
  text.startsWith("-") ? text.slice(1) : /^0(\.0+)?$/.test(text) ? text : `-${text}`;
