import calendars from "../../schema/recurring-locales.json" with { type: "json" };
import { pointsCodes } from "./account-metadata.mjs";
// Instant display only. The live matcher and checked server own every decision.
const generic = new Set([
  "subscription",
  "membership",
  "renewal",
  "monthly",
  "yearly",
  "annual",
  "payment",
  "paid",
  "the",
  "a",
  "by",
  "on",
  "for",
]);
const ancillary = new Set(["fee", "fees", "tax", "taxes", "discount", "discounts", "rounding"]);
// Words that name a kind of account (and its group) never identify one usual payment.
const kindWords = new Set([
  "bank",
  "banks",
  "card",
  "cards",
  "credit",
  "cash",
  "wallet",
  "wallets",
  "prepaid",
  "loan",
  "loans",
  "investment",
  "investments",
  "person",
  "people",
  "account",
  "accounts",
]);
export const tokens = (text) => new Set(text.toLowerCase().match(/[^\P{L}\d_]+/gu) || []);
const moneyPostings = (entry, points) =>
  entry.postings.filter((p) => !points.has(p.commodity || p.currency));
export const mainPostings = (rule, accounts = {}) =>
  moneyPostings(rule, pointsCodes(accounts)).filter(
    (p) =>
      Number(p.amount) > 0 &&
      (accounts[p.account]?.kind === "investment" ||
        (p.account.startsWith("Expenses:") &&
          ![...tokens(p.account.split(":").slice(1).join(":"))].some((w) => ancillary.has(w)))),
  );
export const ruleDestinations = (accounts) =>
  Object.keys(accounts).filter(
    (a) => a.startsWith("Expenses:") || accounts[a]?.kind === "investment",
  );
export const payer = (rule, accounts) => {
  const ps = rule.postings.filter(
    (p) =>
      ["bank", "card", "cash", "wallet"].includes(accounts[p.account]?.kind) &&
      Number(p.amount) < 0,
  );
  return ps.length === 1 ? ps[0] : null;
};
export function ruleAmounts(rule, accounts = {}) {
  const totals = /** @type {Record<string,number>} */ ({});
  for (const p of mainPostings(rule, accounts)) {
    const cost = accounts[p.account]?.kind === "investment" ? p.cost : null;
    const commodity = cost ? cost.commodity : p.commodity,
      amount = cost
        ? Number(cost.amount) * (cost.per === "unit" ? Number(p.amount) : 1)
        : Number(p.amount);
    totals[commodity] = (totals[commodity] || 0) + amount;
  }
  return totals;
}
const escape = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
export function textAmounts(text, locale = "en", calendar) {
  calendar ||= calendars[locale.split("-")[0]] || calendars.en;
  text = text
    .replace(/\b\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}\b/g, " ")
    .replace(/\b\d{1,2}\/\d{1,2}\b/g, " ");
  const english =
    "jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?";
  text = text.replace(
    new RegExp(
      `\\b(?:\\d{1,2}(?:st|nd|rd|th)?[\\s-]+(?:${english})(?:[\\s-]+\\d{4})?|(?:${english})[\\s-]+\\d{1,2}(?:st|nd|rd|th)?(?:,?[\\s-]+\\d{4})?)\\b`,
      "gi",
    ),
    " ",
  );
  const names = (
    calendar?.months ||
    Array.from({ length: 12 }, (_, i) =>
      ["long", "short"].map((month) =>
        new Intl.DateTimeFormat(locale, { month, timeZone: "UTC" })
          .format(new Date(Date.UTC(2026, i, 1)))
          .replace(/\.$/, ""),
      ),
    ).flat()
  )
    .sort((a, b) => b.length - a.length)
    .map(escape)
    .join("|");
  text = text
    .replace(
      new RegExp(
        `(?<![\\p{L}\\p{N}_])(?:\\d{1,2}[.\\s-]+(?:${names})\\.?|(?:${names})\\.?[\\s-]+\\d{1,2})(?:[,\\s-]+\\d{4})?(?![\\p{L}\\p{N}_])`,
        "giu",
      ),
      " ",
    )
    .replace(/\d{4}年\d{1,2}月\d{1,2}日/g, " ");
  const parts = new Intl.NumberFormat(locale).formatToParts(1234.5),
    decimal = calendar?.decimal || parts.find((p) => p.type === "decimal")?.value,
    group = calendar?.group ?? parts.find((p) => p.type === "group")?.value;
  if (decimal === ",") {
    if (group) text = text.replaceAll(group, "");
    return (text.match(/(?<![\p{L}\p{N}_./-])\d+(?:,\d+)?(?![\p{L}\p{N}_./-])/gu) || []).map((n) =>
      Number(n.replace(",", ".")),
    );
  }
  return (
    text.match(/(?<![\p{L}\p{N}_./-])\d+(?:,\d{2,3})*(?:\.\d+)?(?![\p{L}\p{N}_./-])/gu) || []
  ).map((n) => Number(n.replaceAll(",", "")));
}
/** The words that name a rule: its description and its category's own (last) name. */
const ruleNames = (rule, accounts) =>
  new Set(
    [
      ...tokens(rule.description),
      ...mainPostings(rule, accounts).flatMap((p) => [...tokens(p.account.split(":").at(-1))]),
    ].filter((w) => !generic.has(w)),
  );
/** Words of category groups: every Expenses segment that has accounts under it. */
const categoryWords = (rules, accounts) =>
  new Set(
    [
      ...new Set([
        ...Object.keys(accounts),
        ...rules.flatMap((r) => r.postings.map((p) => p.account)),
      ]),
    ]
      .filter((path) => path.split(":")[0] === "Expenses")
      .flatMap((path) =>
        path
          .split(":")
          .slice(1, -1)
          .flatMap((segment) => [...tokens(segment)]),
      ),
  );
export function matchRules(rules, text, accounts, today, currency, locale = "en", calendar) {
  const words = tokens(text),
    quantities = textAmounts(text, locale, calendar),
    codes = new Set([
      ...Intl.supportedValuesOf("currency"),
      ...rules.flatMap((r) => r.postings.map((p) => p.commodity)),
    ]);
  const explicit = new Set(
    (text.match(/\b[A-Za-z]{3}\b/g) || []).map((c) => c.toUpperCase()).filter((c) => codes.has(c)),
  );
  const paymentWords = new Set(
    Object.values(accounts)
      .filter((m) => ["bank", "card", "cash", "wallet"].includes(m.kind))
      .flatMap((m) => [m.kind, m.label || "", ...(m.aliases || [])].flatMap((x) => [...tokens(x)])),
  );
  const current = rules.filter((r) => (r.lifecycle || "active") === "active");
  // A word is distinctive when at most two rules' names use it and it names no category group, account kind or paying account; shared words only rank.
  const named = new Map();
  for (const r of current)
    for (const w of ruleNames(r, accounts)) named.set(w, (named.get(w) || 0) + 1);
  const common = new Set([
    ...categoryWords(current, accounts),
    ...kindWords,
    ...Object.values(accounts).map((m) => m.kind || ""),
    ...paymentWords,
  ]);
  const matches = [],
    suggestions = [];
  for (const r of current) {
    const names = [...ruleNames(r, accounts)].filter((w) => !paymentWords.has(w));
    let distinctive = names.filter((w) => named.get(w) <= 2 && !common.has(w));
    // A rule named only by shared words (two or more) is found by its whole name, which counts as one word.
    const whole = !distinctive.length && names.length > 1 && names.every((w) => words.has(w));
    if (whole) distinctive = names;
    const matched_words = distinctive.filter((w) => words.has(w)).sort();
    if (!matched_words.length) continue;
    let score =
      4 * matched_words.length +
      names.filter((w) => !distinctive.includes(w) && words.has(w)).length;
    const pay = payer(r, accounts),
      meta = pay ? accounts[pay.account] : null;
    const matched_alias = meta
      ? [meta.label || "", ...(meta.aliases || [])].find(
          (a) => a && [...tokens(a)].every((w) => words.has(w)),
        ) || null
      : null;
    if (matched_alias) score += 3;
    const compared = ruleAmounts(r, accounts);
    if (pay && compared[pay.commodity] === undefined)
      compared[pay.commodity] = Math.abs(Number(pay.amount));
    const matched_amounts = [];
    for (const [code, value] of Object.entries(compared))
      if (explicit.size ? explicit.has(code) : code === currency) {
        const amount = quantities.find((q) => Math.abs(q - value) <= Math.abs(value) * 0.1 + 1e-9);
        if (amount !== undefined) {
          score += 2;
          matched_amounts.push({ amount: String(amount), currency: code });
        }
      }
    score += Math.max(0, 1 - Math.abs(Date.parse(r.date) - Date.parse(today)) / 86400000 / 40);
    // One distinctive word alone is a quiet suggestion; a proposal needs two, or one with the rule's amount. The paying account only ranks.
    ((matched_words.length > 1 && !whole) || matched_amounts.length ? matches : suggestions).push({
      id: r.id,
      description: r.description,
      score,
      next_due: r.date,
      matched_words,
      matched_alias,
      matched_amounts,
    });
  }
  const order = (a, b) => b.score - a.score || a.id.localeCompare(b.id);
  matches.sort(order);
  suggestions.sort(order);
  const pick_list = matches.length > 1 && matches[0].score - matches[1].score < 2;
  return {
    matches,
    suggestions,
    pick_list,
    rule_id: matches.length && !pick_list ? matches[0].id : null,
  };
}
// Always offset from the original anchor: Jan 30 -> Feb 28 -> Mar 30, without drift.
export function occurrenceDate(from, months, anchorDay) {
  const [year, month, fromDay] = from.split("-").map(Number);
  const target = new Date(`${from}T00:00:00Z`);
  target.setUTCDate(1);
  target.setUTCFullYear(year, month - 1 + months, 1);
  const end = new Date(target);
  end.setUTCMonth(end.getUTCMonth() + 1, 0);
  target.setUTCDate(Math.min(anchorDay ?? fromDay, end.getUTCDate()));
  return target.toISOString().slice(0, 10);
}
const scheduleStep = (schedule) => (schedule.interval || 1) * (schedule.every === "year" ? 12 : 1);
export function periodFor(rule, day) {
  const { from, "anchor-day": anchor } = rule.schedule;
  const [year, month] = day.split("-").map(Number),
    [startYear, startMonth] = from.split("-").map(Number);
  const step = scheduleStep(rule.schedule),
    firstMonth = (startYear - 1) * 12 + startMonth - 1;
  const offset = Math.floor(((year - startYear) * 12 + month - startMonth) / step) * step;
  if (firstMonth + offset < 0) return occurrenceDate(from, offset + step, anchor);
  const bucket = occurrenceDate(from, offset, anchor);
  if (day >= from || day === bucket) return bucket;
  const previousOffset = day < bucket ? offset - step : offset;
  const following = occurrenceDate(from, previousOffset + step, anchor);
  if (firstMonth + previousOffset < 0) return following;
  const previous = occurrenceDate(from, previousOffset, anchor);
  const untilDue = Date.parse(following) - Date.parse(day);
  return untilDue <= 3 * 86400000 || untilDue < Date.parse(day) - Date.parse(previous)
    ? following
    : previous;
}
export const paymentInPeriod = (rule, day) =>
  !/^\d{4}-\d{2}-\d{2}$/.test(day) || !Number.isFinite(Date.parse(day))
    ? undefined
    : (rule.payments || [rule.last_payment].filter(Boolean)).find((p) =>
        p.rule?.id === rule.id
          ? p.rule.occurrence === periodFor(rule, day)
          : periodFor(rule, p.date) === periodFor(rule, day),
      );
export const complexRule = (rule, accounts = {}) =>
  rule.postings.length !== 2 ||
  rule.postings.some((p) => p.cost) ||
  mainPostings(rule, accounts).length !== 1;
export function varyingPayments(rule, actual, accounts) {
  const main = mainPostings(rule, accounts)[0],
    pay = payer(rule, accounts),
    code = main.commodity || main.currency;
  const points = pointsCodes(accounts);
  return [...actual]
    .reverse()
    .filter((e) => {
      const m = mainPostings(e, accounts),
        p = payer(e, accounts);
      return (
        (e.status === "confirmed" || e.rule?.id === rule.id) &&
        moneyPostings(e, points).length === 2 &&
        m.length === 1 &&
        p &&
        !e.postings.some(
          (p) => p.cost || p.costCurrency || (p.assert && !points.has(p.commodity || p.currency)),
        ) &&
        (m[0].commodity || m[0].currency) === code &&
        (p.commodity || p.currency) === code &&
        Number(m[0].amount) === -Number(p.amount) &&
        (e.rule
          ? e.rule.id === rule.id
          : m[0].account === main.account &&
            p.account === pay?.account &&
            [...tokens(e.description)].some(
              (w) => !generic.has(w) && tokens(rule.description).has(w),
            ))
      );
    })
    .sort((a, b) => b.date.localeCompare(a.date));
}
export function varyingDetails(rule, actual, accounts) {
  const history = varyingPayments(rule, actual, accounts)
      .slice(0, 12)
      .map((e) => ({
        id: e.id,
        date: e.date,
        amount: String(mainPostings(e, accounts)[0].amount),
      })),
    last = history.slice(0, 3).map((e) => Number(e.amount));
  return {
    history,
    min: last.length ? String(Math.min(...last)) : null,
    max: last.length ? String(Math.max(...last)) : null,
  };
}
export function varyingAmountCheck(rule, value) {
  const values = (rule.varying?.history || []).slice(0, 6).map((p) => Number(p.amount));
  return values.length && (value > 2 * Math.max(...values) || value < Math.min(...values) / 2)
    ? { min: Math.min(...values), max: Math.max(...values) }
    : null;
}
export function ruleStatus(rule, today) {
  const paid = (rule.payments || [rule.last_payment].filter(Boolean)).some(
    (p) =>
      (p.rule?.id === rule.id && p.rule.occurrence > p.date ? p.rule.occurrence : p.date) >=
      rule.date,
  );
  return rule.lifecycle && rule.lifecycle !== "active"
    ? rule.lifecycle
    : rule.bill
      ? "bill-received"
      : paid
        ? "stale"
        : rule.date < today
          ? "overdue"
          : rule.date === today
            ? "due"
            : "on-track";
}
export const statusLabel = (status) =>
  ({
    "on-track": "On track",
    "bill-received": "Bill received",
    due: "Due",
    overdue: "Overdue",
    stale: "Stale",
    paused: "Paused",
    ended: "Ended",
    removed: "Removed",
  })[status] || status;
export const originReason = (origin) =>
  ({
    "subscription-words": "From payment words or attached evidence.",
    "monthly-history": "Two consecutive monthly payments.",
    "history-pass": "Two consecutive monthly payments found in history.",
  })[origin?.kind] || "Made by you.";
export function cadenceLabel({ every, interval = 1 }) {
  if (interval === 1) return every === "month" ? "Monthly" : "Yearly";
  if (every === "month" && interval === 3) return "Quarterly";
  return `Every ${interval} ${every}s`;
}

/** First due date after this chosen payment. */
export function nextDueForPayment(rule, day, reanchor = false) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(day) || !Number.isFinite(Date.parse(day)))
    return rule.next_due || rule.date;
  const latest = (rule.payments || []).reduce((last, p) => (p.date > last ? p.date : last), "");
  if (!reanchor && latest && day < latest) return rule.next_due || rule.date;
  const bucket = periodFor(rule, day),
    through = day > bucket ? day : bucket;
  if (!reanchor && through < rule.date) return rule.date;
  const { from, "anchor-day": anchor } = rule.schedule;
  const step = scheduleStep(rule.schedule),
    selected = reanchor ? Number(day.slice(8)) : (anchor ?? Number(from.slice(8)));
  const next =
    through < rule.date || day < latest
      ? occurrenceDate(rule.date, 0, selected)
      : occurrenceDate(bucket, step, selected);
  return reanchor && next <= day ? occurrenceDate(next, step, selected) : next;
}

export function changedPaymentDay(rule, day) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(day) || !Number.isFinite(Date.parse(day))) return "";
  const period = rule.bill?.occurrence || periodFor(rule, day);
  return day.slice(8) !== period.slice(8) && Date.parse(day) - Date.parse(period) > 3 * 86400000
    ? period
    : "";
}
