import { hasExtension } from "../../scripts/ledger-modules.mjs";
import {
  money,
  currencySymbol,
  isTypedCurrencyCode,
  moneySettings,
} from "../../scripts/formatting.mjs";
import {
  amountSeparators,
  explicitCurrencies,
  stripAmountDates,
} from "../../scripts/recurring-ui.mjs";
import type { Accounts } from "../account-metadata";
import { formatCalendarDate, localDate } from "../../scripts/date-time.mjs";
import {
  accountLabel,
  isPointsCurrency,
  paymentAccounts,
  expenseCategory,
} from "../../scripts/account-metadata.mjs";
import { guessFrom, usualPayer, type PastEntry } from "./guess.ts";
/** Pure sentence builder. Values are suggestions for the draft agent, never ledger writes. */
export type Source = "typed" | "usual" | "agent" | "missing";
export type Piece = { value: string; source: Source; shown: string };
export type PatternData = {
  extensions?: Record<string, unknown>;
  people: string[];
  payments?: Accounts;
  history?: PastEntry[];
};
export const LABELS: Record<string, string> = {
  amount: "Amount",
  currency: "Currency",
  litres: "Litres",
  km: "Trip",
  outlet: "Outlet",
  pay: "Paid with",
  date: "Date",
  vehicle: "Vehicle",
  service: "Service",
  route: "Route",
  plan: "Plan",
  charged: "Charged amount",
  items: "Items",
  place: "Place",
  person: "From",
  purpose: "For",
  what: "What",
  category: "Category",
};
const UPLOAD_READS: Record<string, string> = {
  what: "description",
  pay: "payment account",
  amount: "amount",
  place: "place",
  outlet: "outlet",
  service: "service",
  purpose: "purpose",
  items: "items",
  person: "person",
  plan: "plan",
  route: "route",
  km: "distance",
};
export const SOURCES: Record<Source, string> = {
  typed: "You typed it",
  usual: "Usual for this",
  agent: "The agent reads it",
  missing: "Missing",
};
export const payLabel = (value: string, accounts: Accounts = {}) => accountLabel(value, accounts);
type Pattern = { id: string; keys?: string[]; pieces: string[] };
export const PATTERN_DEFS: Pattern[] = [
  {
    id: "fuel",
    keys: ["petrol", "fuel", "diesel", "bunk"],
    pieces: ["amount", "litres", "km", "outlet", "pay", "date", "vehicle"],
  },
  {
    id: "ride",
    keys: ["auto", "cab", "taxi", "ride"],
    pieces: ["amount", "service", "route", "pay", "date"],
  },
  {
    id: "sub",
    keys: ["renewed", "renewal", "subscription"],
    pieces: ["service", "amount", "plan", "pay", "charged", "date"],
  },
  {
    id: "dining",
    keys: ["dinner", "lunch", "breakfast", "snacks", "coffee"],
    pieces: ["amount", "place", "pay", "date"],
  },
  {
    id: "payback",
    keys: [
      "payment from",
      "repayment",
      "paid me",
      "my share",
      "paid back",
      "paid me back",
      "repaid",
      "sent me",
      "returned",
      "reimbursement from",
      "refund from",
      "pays me",
      "pays for",
    ],
    pieces: ["person", "amount", "purpose", "pay", "date"],
  },
  {
    id: "cardbill",
    keys: ["card bill", "bill payment", "paid my card", "credit card bill"],
    pieces: ["amount", "pay", "date"],
  },
  {
    id: "rewards",
    keys: ["cashback", "rewards", "reward"],
    pieces: ["amount", "pay", "date"],
  },
];
export const availablePatterns = (manifest: { extensions?: unknown }) =>
  PATTERN_DEFS.filter((p) => p.id !== "fuel" || hasExtension(manifest, "fuel"));
const NEW: Pattern = {
  id: "new",
  pieces: ["what", "amount", "pay", "date"],
};
const escape = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
const words = (s: string) =>
  new RegExp(`(?<![\\p{L}\\p{N}_])${escape(s)}(?![\\p{L}\\p{N}_])`, "iu");
function hasNonAsciiCase(text: string) {
  const nonAscii = text.replace(/[\x00-\x7F]/g, "");
  return nonAscii.toUpperCase() !== nonAscii.toLowerCase();
}
const currencies = Intl.supportedValuesOf("currency");
const amountMatchers = new Map<
  string,
  { code: string; symbol: string; hint: string; matcher?: RegExp }
>();
let amountLocale: string | undefined;
const amountNumber = "\\d(?:[\\d.,]*\\d)?";
function amountMatcher(code: string, low: string) {
  let amount = amountMatchers.get(code);
  if (!amount) {
    const symbol = currencySymbol(code);
    // Let the regex handle locale-specific case folding for symbols with non-ASCII letters.
    const hint = hasNonAsciiCase(symbol) ? "" : symbol.toLowerCase();
    amount = { code: code.toLowerCase(), symbol, hint };
    amountMatchers.set(code, amount);
  }
  if (!low.includes(amount.code) && !(amount.symbol && low.includes(amount.hint))) return;
  if (amount.matcher) return amount.matcher;
  const marker = `(?:(?<![a-z])${escape(code)}(?![a-z])${amount.symbol && amount.symbol !== code ? `|${escape(amount.symbol)}` : ""})`;
  return (amount.matcher = new RegExp(
    `(?=((${marker})\\s*(${amountNumber})(?![.,]?\\d)|\\b(?<!\\d[.,])(${amountNumber})(?![.,]?\\d)\\s*(${marker})(?![a-z])))`,
    "gi",
  ));
}
const namedMonth =
  "jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?";
// Month first needs "on" or a year: "paid June 20" and "gave Jan 50" are amounts.
const yearAfter = "(?:\\s*,\\s*|\\s+)\\d{4}(?![.,]?\\d)";
const namedDay = `\\b(?:(\\d{1,2})\\s+(${namedMonth})|(?:on\\s+(${namedMonth})|(${namedMonth})(?=\\s+\\d{1,2}${yearAfter}))\\s+(\\d{1,2}))(${yearAfter})?\\b`;

/** The day named in the words, and the words that name it. */
function readNamedDay(text: string, today: string) {
  const m = text.match(new RegExp(namedDay, "i"));
  if (!m) return undefined;
  const dayOfMonth = m[1] || m[5];
  const month = (m[2] || m[3] || m[4]).slice(0, 3).toLowerCase();
  const n = "janfebmaraprmayjunjulaugsepoctnovdec".indexOf(month) / 3 + 1;
  const suffix = `-${String(n).padStart(2, "0")}-${dayOfMonth.padStart(2, "0")}`;
  const year = Number(today.slice(0, 4));
  // A number after the day is its year, unless it can only be the amount: "petrol 28 Dec 2000".
  const after = Number(m[6]?.match(/\d+/)?.[0]);
  const typedYear =
    Math.abs(after - year) <= 10 ||
    (after >= 1900 && after < 2100 && /\d/.test(text.replace(m[0], "")));
  const early = Date.UTC(year, n - 1, Number(dayOfMonth)) - Date.parse(today) > 31 * 86400000;
  const day = `${typedYear ? after : early ? year - 1 : year}${suffix}`;
  const named = m[6] && !typedYear ? m[0].slice(0, -m[6].length) : m[0];
  if (validDay(day)) return { day, named };
  return m[1] ? { day: "", named } : undefined;
}

/** How the ledger's locale writes amounts. An unclear one reads as "", so that it is asked for. */
function amountReading(locale = moneySettings().locale) {
  const comma = amountSeparators(locale).decimal === ",";
  return {
    joinGroups: (text: string) =>
      comma
        ? text.replace(
            /(?<![\p{L}\d.,])\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?![\p{L}\d])/gu,
            (number) => number.replace(/\s/g, ""),
          )
        : text,
    normalize: (value: string) => {
      if (!comma)
        return /^(?:\d+|\d{1,3}(?:,\d{3})+|\d{1,2}(?:,\d{2})+,\d{3})(?:\.\d+)?$/.test(value)
          ? value.replaceAll(",", "")
          : "";
      // Phones often type a dot for the decimals; before three digits it is a group.
      if (/^\d+\.(?:\d{1,2}|\d{4,})$/.test(value)) return value;
      return /^(?:\d+(?:,(?:\d{1,2}|\d{4,}))?|\d{1,3}(?:\.\d{3})+(?:,\d+)?)$/.test(value)
        ? value.replaceAll(".", "").replace(",", ".")
        : "";
    },
  };
}

function* currencyAmounts(
  text: string,
  codes: Iterable<string | undefined>,
  ledgerCodes: Set<string | undefined>,
  reading: ReturnType<typeof amountReading>,
) {
  const { locale } = moneySettings();
  if (locale !== amountLocale) {
    amountMatchers.clear();
    amountLocale = locale;
  }
  const low = text.toLowerCase();
  for (const code of codes) {
    if (!code || !/^[A-Z]{3}$/.test(code)) continue;
    const matcher = amountMatcher(code, low);
    if (!matcher) continue;
    for (const match of text.matchAll(matcher)) {
      const marker = match[2] || match[5];
      if (marker.toUpperCase() === code && !isTypedCurrencyCode(marker, ledgerCodes)) continue;
      const raw = match[3] || match[4];
      const at = match.index + (match[2] ? match[1].lastIndexOf(raw) : 0);
      yield { code, fragment: match[1], at, value: reading.normalize(raw) };
    }
  }
}

export function typedRuleAmount(
  text: string,
  code: string,
  currency: string,
  locale: string,
  accounts: Accounts,
) {
  const ledgerCodes = new Set(Object.values(accounts).map((meta) => meta.currency));
  const reading = amountReading(locale);
  const withoutDates = reading.joinGroups(
    stripAmountDates(text.replace(new RegExp(namedDay, "gi"), " "), locale),
  );
  const matches = [
    ...currencyAmounts(
      withoutDates,
      new Set([code, ...ledgerCodes, ...currencies]),
      ledgerCodes,
      reading,
    ),
  ];
  if (
    matches.length ||
    /\p{Sc}/u.test(withoutDates) ||
    explicitCurrencies(withoutDates, accounts).size
  ) {
    const values = new Set<number>();
    for (const match of matches) {
      if (match.code !== code) continue;
      if (
        matches.some(
          (other) =>
            other.code !== code &&
            other.at === match.at &&
            other.fragment.length >= match.fragment.length,
        )
      )
        continue;
      if (!match.value) return undefined;
      values.add(Number(match.value));
    }
    return values.size === 1 ? [...values][0] : undefined;
  }
  const bare =
    code === currency &&
    withoutDates.match(
      new RegExp(`(?<![\\p{L}\\p{N}_./,-])${amountNumber}(?![\\p{L}\\p{N}_/-])`, "u"),
    );
  if (!bare) return undefined;
  const value = reading.normalize(bare[0]);
  return value ? Number(value) : undefined;
}

/** A ride's service as typed: "Cedar Taxi" rather than the matched key "taxi"; the key alone keeps its typed case. */
function rideService(text: string, rest: string, hit?: string) {
  if (!hit) return "";
  const named = rest
    ? text.match(
        new RegExp(
          `(?<![\\p{L}\\p{N}_])(?:${escape(rest)}\\s+${escape(hit)}|${escape(hit)}\\s+${escape(rest)})(?![\\p{L}\\p{N}_])`,
          "iu",
        ),
      )?.[0]
    : undefined;
  return named ?? text.match(words(hit))?.[0] ?? hit;
}
/** Plurals that name one purchase rather than count things: "5 snacks" cost 5. */
const PURCHASES = new Set(
  "charges drinks fees fuels groceries meds medicines rewards snacks taxes".split(" "),
);
/** What a currency word can mean, the usual one first. "Bucks" is slang for whichever is spent. */
const CURRENCY_NAMES: Record<string, string[]> = {
  rupee: ["INR", "LKR", "NPR", "PKR"],
  dollar: ["USD", "AUD", "CAD", "HKD", "NZD", "SGD"],
  euro: ["EUR"],
  pound: ["GBP", "EGP"],
  franc: ["CHF"],
  dirham: ["AED", "MAD"],
  riyal: ["SAR", "OMR", "QAR"],
  ringgit: ["MYR"],
  peso: ["MXN", "PHP"],
  buck: [],
};
const LINKING = /^(?:for|on|at|to|from|with|via|by|in|and|of|paid)$/i;
const CURRENCY_WORDS = new RegExp(`^(${Object.keys(CURRENCY_NAMES).join("|")})s?$`, "i");
/** The thing after a currency word: "3 pound cakes", but not "12 dollars for lunch". */
const countedNoun = (after: string) => {
  const noun = after.match(/^\s*\p{L}+\s+(\p{L}+)/u)?.[1];
  return !!noun && !LINKING.test(noun);
};
/** "12 dollars": the ledger's own dollars, if it has some. "2 pounds of flour 90" is a weight. */
function namedCurrency(before: string, after: string, own: (string | undefined)[]) {
  const word = after
    .match(/^\s*(\p{L}+)/u)?.[1]
    .match(CURRENCY_WORDS)?.[1]
    .toLowerCase();
  // "5 pounds potatoes" is a weight too.
  if (!word || (word === "pound" && (/\d/.test(before + after) || countedNoun(after)))) return "";
  const codes = CURRENCY_NAMES[word];
  return own.find((code) => code && codes.includes(code)) || codes[0] || "";
}
/** A small number can say how many, or be part of a name: "2 park tickets", "order 3", "at 24 Oaks".
 * A larger one before a plural counts only beside another number: "24 eggs 180", but "80 tolls". */
function countsThings(text: string, at: number, number: string) {
  if (!/^\d{1,2}$/.test(number)) return false;
  const before = text.slice(0, at);
  const after = text.slice(at + number.length).match(/^\s*([\p{L}]+)(?:\s+([\p{L}]+))?/u);
  if (
    /(?:\b(?:order|part|number|no\.?|season|episode|volume|vol\.?|flat|room)|#)\s*$/i.test(before)
  )
    return true;
  // "at Cafe 24 90": the place has a number of its own, and the larger one after it was paid.
  const next = text.slice(at + number.length).match(/^[\s,]+(?:\p{Sc}\s*)?(\d[\d.,]*)/u);
  if (
    next &&
    Number(next[1].replace(/\D/g, "")) > Number(number) &&
    /\bat\s+(?:[\p{L}'&.-]+\s+){1,3}$/iu.test(before)
  )
    return true;
  // "dinner for 4 at Juniper 5200": people, not the price.
  const later = Math.max(
    0,
    ...[...text.slice(at + number.length).matchAll(/\d[\d.,]*/g)].map((found) =>
      Number(found[0].replace(/\D/g, "")),
    ),
  );
  // "3 pound cakes 250", "2 pounds of flour 90" and "2 buck converters 350": the larger number
  // was paid. Other currency words only name the money: "50 rupee auto to sector 62" cost 50.
  if (after && CURRENCY_WORDS.test(after[1])) {
    const thing = !!after[2] && (!LINKING.test(after[2]) || /^of$/i.test(after[2]));
    return later > Number(number) && thing && /^(?:pounds?|buck)$/i.test(after[1]);
  }
  // "coffee at 9 120": the hour.
  if (/\b(?:for|at)\s*$/i.test(before) && later >= Number(number) * (Number(number) > 12 ? 10 : 2))
    return true;
  if (!after) return false;
  const alone = !/\d/.test(text.slice(0, at) + text.slice(at + number.length));
  if (/\bat\s+$/i.test(before) && !/^(?:for|on|with|via|from|per)$/i.test(after[1])) return true;
  return after
    .slice(1)
    .some(
      (word, index, both) =>
        word &&
        (index === 0 || !LINKING.test(both[0])) &&
        (/^(?:years?|months?|weeks?|days?|kg|pack|pair|dozen)$/i.test(word) ||
          (!(alone && Number(number) > 12) &&
            /[^s]s$/i.test(word) &&
            word.length > 3 &&
            !PURCHASES.has(word.toLowerCase()))),
    );
}
/** "Casey repaid 640" came in, and "repaid Casey 640" or "my share 640" went out. */
function paysBack(text: string, people: string[]) {
  if (/\b(?:me|from|by)\b/i.test(text)) return false;
  const back = text.match(/\b(?:repaid|paid back|returned|repayment to|my share)\b/i);
  if (!back)
    return people.some((person) =>
      new RegExp(`^\\s*(?:I\\s+)?paid ${escape(person)} back\\b`, "iu").test(text),
    );
  if (/my share/i.test(back[0])) return true;
  const before = text.slice(0, back.index).replace(/^\s*(?:I|We|Loan|EMI|Rent)\b/i, "");
  return !/^\s*\p{Lu}/u.test(before) && !people.some((person) => words(person).test(before));
}
const validDay = (s: string) =>
  /^\d{4}-\d{2}-\d{2}$/.test(s) &&
  !Number.isNaN(Date.parse(s)) &&
  new Date(s).toISOString().slice(0, 10) === s;
export const mentionsPoints = (text: string) =>
  /\bpoints?\b/i.test(text) ||
  (text.match(/\b[a-z]+pts\b/gi) || []).some((code) => isPointsCurrency(code.toUpperCase()));
/** What the typed words call an account. "Casey:Accounts Payable:Flat" is Casey, not Flat. */
const calledAs = (account: string, payments: ReturnType<typeof paymentAccounts>) =>
  payments[account].kind === "person" &&
  !payments[account].label &&
  !/^(?:Assets|Liabilities|Income|Expenses|Equity):/.test(account)
    ? account.split(":")[0]
    : accountLabel(account, payments);
export function buildSentence(
  text: string,
  data: PatternData,
  edits: Record<string, string> = {},
  hasFiles = false,
  today = localDate(),
) {
  const low = text.toLowerCase().replace(/’/g, "'");
  const nonAsciiCase = hasNonAsciiCase(low);
  // Avoid running Unicode boundary regexes for every name in the history.
  const mayMatch = (value: string, word: string) =>
    value.includes(word.toLowerCase()) || nonAsciiCase || hasNonAsciiCase(word);
  const matchesWord = (value: string, word: string) =>
    mayMatch(value, word) && words(word).test(value);
  const points = mentionsPoints(text);
  // A repayment mentioning coffee is still a repayment; specific financial patterns win.
  const definitions = availablePatterns(data);
  const priority = [
    ...definitions.filter((p) => ["payback", "cardbill", "rewards"].includes(p.id)),
    ...definitions.filter((p) => !["payback", "cardbill", "rewards"].includes(p.id)),
  ];
  const payments = paymentAccounts(data.payments);
  // Remove specific payment names before looking for category trigger words.
  let patternText = low;
  let guessText = low;
  // "Cedar card bill" pays the card, although "Cedar card" is also how a payment was made.
  let cardBill = "";
  for (const [account, meta] of Object.entries(payments))
    for (const word of [account, calledAs(account, payments), ...(meta.aliases || [])]) {
      if (["bank", "card", "cash", "wallet", "loan", "person"].includes(word.toLowerCase()))
        continue;
      if (
        meta.kind === "card" &&
        [`${word} bill`, `${word} card bill`].some((name) => matchesWord(low, name))
      )
        cardBill = account;
      if (mayMatch(patternText, word)) patternText = patternText.replace(words(word), " ");
      if (meta.kind !== "person" && mayMatch(guessText, word))
        guessText = guessText.replace(words(word), " ");
    }
  const incoming = (row: PastEntry) => row.pattern === "payback" || row.pattern === "rewards";
  // "from Robin's Hardware" names a shop, not Robin.
  const fromPerson = (data.people || []).some(
    (person) => matchesWord(low, `from ${person}`) && !matchesWord(low, `from ${person}'s`),
  );
  // "350 from Casey for dinner" is money that came in; "1299 from Fablemart" is a purchase.
  const received =
    fromPerson && /^\s*(?:(?:got|received)\s+)?(?:\p{Sc}\s*)?[\d.,]*\s*from\s/u.test(low);
  const payback = priority.find((p) => p.id === "payback");
  const isFinancial = (id: string) => ["payback", "cardbill", "rewards"].includes(id);
  const repays = paysBack(text, data.people || []);
  const typedKind = priority.find(
    (p) =>
      !(repays && p === payback) &&
      ((cardBill && p.id === "cardbill") || p.keys?.some((k) => matchesWord(patternText, k))),
  );
  const keyed =
    received && !(typedKind && isFinancial(typedKind.id))
      ? payback
      : typedKind || (fromPerson ? payback : undefined);
  const financial = !!keyed && isFinancial(keyed.id);
  const kindred = (row: PastEntry) =>
    financial ? row.pattern === keyed.id : !incoming(row) && row.pattern !== "cardbill";
  const namedDate = readNamedDay(guessText, today)?.named;
  const history = data.history;
  const guess = guessFrom(
    history,
    namedDate ? guessText.replace(namedDate, " ") : guessText,
    kindred,
    keyed?.id,
  );
  const pattern = keyed || priority.find((p) => p.id === guess?.pattern) || NEW;
  const known = guess?.payee;
  let rest = text.replace(/’/g, "'");
  const typed: Record<string, string> = {};
  const take = (re: RegExp, key: string, value: (m: RegExpMatchArray) => string = (m) => m[1]) => {
    const m = rest.match(re);
    if (!m) return false;
    typed[key] = value(m);
    rest = rest.replace(m[0], " ");
    return true;
  };
  const takeNamedDay = () => {
    const found = readNamedDay(rest, today);
    if (!found) return;
    typed.date = found.day;
    rest = rest.replace(found.named, " ");
  };
  take(/\b\d{4}-\d{2}-\d{2}\b/, "date", (m) => (validDay(m[0]) ? m[0] : "")) ||
    take(/\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b/, "date", (m) => {
      const day = `${m[3]}-${m[2].padStart(2, "0")}-${m[1].padStart(2, "0")}`;
      return validDay(day) ? day : "";
    }) ||
    take(/\byesterday\b/i, "date", () =>
      new Date(Date.parse(today) - 86400000).toISOString().slice(0, 10),
    ) ||
    take(/\btoday\b/i, "date", () => today) ||
    takeNamedDay();
  if (hasExtension(data, "fuel")) {
    take(/\b(\d+(?:\.\d+)?)\s*(?:litres?|liters?|ltr|l)\b/i, "litres");
    take(/\b(\d+(?:\.\d+)?)\s*km\b/i, "km");
  }
  // Explicit ISO codes and recognizable currency symbols are evidence. An
  // unmarked amount inherits its selected payment account's currency below.
  const { defaultCurrency } = moneySettings();
  const ledgerCodes = new Set(Object.values(data.payments || {}).map((meta) => meta.currency));
  const codes = new Set([defaultCurrency, ...ledgerCodes, ...currencies]);
  const reading = amountReading();
  rest = reading.joinGroups(rest);
  const match = currencyAmounts(rest, codes, ledgerCodes, reading).next().value;
  if (match) typed.currency = match.code;
  if (match?.value) {
    typed.amount = match.value;
    rest = rest.replace(match.fragment, " ");
  }
  rest = rest.toLowerCase();
  if (!match && !points) {
    const number = [
      ...rest.matchAll(new RegExp(`(?<!\\d[.,])(?<!\\d)(${amountNumber})(?![.,]?\\d)`, "g")),
    ].find((found) => !countsThings(rest, found.index, found[1]));
    if (number) {
      typed.amount = reading.normalize(number[1]);
      const after = rest.slice(number.index + number[1].length);
      const own = [defaultCurrency, ...ledgerCodes];
      const code = namedCurrency(rest.slice(0, number.index), after, own);
      if (code) {
        typed.currency = code;
        rest = rest.slice(0, -after.length) + after.replace(/\p{L}+/u, " ");
      }
      rest = `${rest.slice(0, number.index)} ${rest.slice(number.index + number[1].length)}`;
    }
  }
  const generic = new Set(["card", "bank", "cash", "wallet", "loan", "person"]);
  const matches = new Set<string>();
  let ambiguousPay = false;
  const cards = Object.keys(payments).filter((account) => payments[account].kind === "card");
  let receives = pattern.id === "cardbill" ? cardBill || (cards.length === 1 ? cards[0] : "") : "";
  let payKind = "";
  // A person pays only when the words say so.
  const personPays = (word: string) =>
    matchesWord(low, `paid by ${word}`) || matchesWord(low, `${word} paid`);
  const named = Object.entries(payments).flatMap(([account, meta]) =>
    [account, calledAs(account, payments), ...(meta.aliases || [])]
      .filter(
        (word) =>
          !generic.has(word.toLowerCase()) &&
          (pattern.id !== "cardbill" || meta.kind !== "card") &&
          (meta.kind !== "person" || (pattern.id !== "payback" && personPays(word))),
      )
      .map((word) => ({ account, word })),
  );
  const longest = named
    .filter(({ word }) => matchesWord(rest, word))
    .sort((a, b) => b.word.length - a.word.length);
  // Prefer a full label over a shorter alias contained in it.
  for (const { account, word } of longest)
    if (words(word).test(rest)) {
      // "2,000 to the travel wallet" adds money there: another account paid.
      if (
        new RegExp(
          `(?<![\\p{L}\\p{N}_])to\\s+(?:my\\s+|the\\s+)?${escape(word)}(?![\\p{L}\\p{N}_])`,
          "iu",
        ).test(rest)
      ) {
        receives = account;
        rest = rest.replace(words(word), " ");
        continue;
      }
      for (const hit of named.filter((hit) => hit.word.toLowerCase() === word.toLowerCase()))
        matches.add(hit.account);
      rest = rest.replace(words(word), " ");
    }
  if (matches.size === 1) typed.pay = [...matches][0];
  else if (matches.size > 1) ambiguousPay = true;
  // The card in "credit card bill" is what was paid, not what paid.
  if (!matches.size && pattern.id !== "cardbill")
    for (const kind of generic) {
      const phrase =
        kind === "bank"
          ? /\bbank(?: transfer)?\b/i
          : kind === "card"
            ? /\b(?:credit )?card\b/i
            : words(kind);
      if (!phrase.test(rest)) continue;
      const candidates = Object.keys(payments).filter((account) => payments[account].kind === kind);
      if (candidates.length === 1) typed.pay = candidates[0];
      else {
        ambiguousPay = true;
        payKind = kind;
      }
      rest = rest.replace(phrase, " ");
      break;
    }
  // Several accounts can fit "card": the one these payments usually use is a fair guess.
  const usual = [
    guess?.pay,
    keyed && usualPayer(history, (row) => row.pattern === keyed.id, 3),
    usualPayer(history, kindred, 10),
  ].find(
    (account) =>
      account &&
      payments[account] &&
      payments[account].kind !== "person" &&
      account !== receives &&
      (!payKind || payments[account].kind === payKind),
  );
  const pay = (!ambiguousPay || payKind) && usual ? usual : "";
  if (hasExtension(data, "fuel"))
    take(/\b(?:other vehicle|rental|rented|scooter)\b/, "vehicle", () => "another vehicle");
  for (const person of data.people || [])
    if (mayMatch(rest, person) && take(words(person), "person", () => person)) break;
  if (pattern.id === "payback" && !typed.person)
    take(
      /^\s*([\p{L}][\p{L}'-]*(?:\s+[\p{L}'-]+)?)(?=\s+(?:paid|repaid|sent|returned)\b)/u,
      "person",
    );
  const hit = "keys" in pattern ? pattern.keys?.find((k) => words(k).test(rest)) : undefined;
  if (hit) rest = rest.replace(words(hit), " ");
  if (known) rest = rest.replace(words(known), " ");
  if (pattern.id === "ride") take(/\b((?:from\s+.+?\s+)?to\s+.+?)\s*$/, "route");
  // "with receipt" refers to the attached file, never to what was bought.
  rest = rest.replace(/\b(?:with\s+(?:a\s+|the\s+)?)?receipts?\b/gi, " ");
  rest = rest
    .replace(/\b(for|on|via|with|paid|the|a|an|at|my|i|just|got|bought|and|of|in|from)\b/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  // Taken pieces leave their separators behind ("café, , ,"): keep only the words, in the case they were typed.
  rest = rest
    .split(/\s*[,;]\s*/)
    .map((part) => part.replace(/^[\s.:·–—-]+|[\s.:·–—-]+$/g, ""))
    .filter(Boolean)
    .join(", ")
    .split(" ")
    .map((word) => text.match(words(word))?.[0] ?? word)
    .join(" ")
    .replace(/^(?:to\s+)+|(?:\s+to)+$/gi, "");
  const fields: Record<string, Piece> = {};
  const set = (key: string, value: string, source: Source, shown = value) => {
    fields[key] = { value, source, shown };
  };
  // Pieces the agent will read from a file name what they are, so several never read as one repeated chip.
  const vary = (key: string, value = "") =>
    value
      ? set(key, value, "typed")
      : set(
          key,
          "",
          hasFiles ? "agent" : "missing",
          hasFiles
            ? `${UPLOAD_READS[key] || LABELS[key].toLowerCase()} from your upload`
            : `${LABELS[key].toLowerCase()}?`,
        );
  for (const key of [...pattern.pieces, "currency", "category"]) {
    if (typed[key]) set(key, typed[key], "typed");
    // An impossible day, such as "31 Apr", is asked for instead of read as today.
    else if (key === "date" && typed.date === undefined) set(key, today, "usual", "today");
    else if (key === "currency")
      set(
        key,
        (!typed.amount && guess?.currency) ||
          payments[edits.pay || typed.pay || pay]?.currency ||
          moneySettings().defaultCurrency ||
          Object.values(payments)[0]?.currency ||
          "",
        "usual",
      );
    else if (key === "pay" && pay) set(key, pay, "usual");
    else if (key === "category" && receives) set(key, receives, "typed");
    // What a repayment settled is not known from the person's name.
    else if (key === "category" && guess?.account && !(repays && !keyed))
      set(key, guess.account, "usual");
    // A file holds the real amount, and a usual one beside it is mostly wrong.
    else if (
      key === "amount" &&
      guess?.amount &&
      !hasFiles &&
      !points &&
      typed.amount === undefined
    )
      set(key, guess.amount, "usual");
    else if (key === "category") set(key, "", "agent", "the agent works it out");
    else if (key === "outlet" || key === "place") vary(key, known || rest);
    else if (key === "service")
      vary(key, known || (pattern.id === "ride" ? rideService(text, rest, hit) : rest));
    else if (key === "what" || key === "purpose" || key === "items") vary(key, rest);
    else if (key === "charged" && !typed.currency)
      set(key, typed.amount || "", typed.amount ? "typed" : "agent");
    else vary(key);
  }
  for (const [key, value] of Object.entries({
    ...edits,
    ...(edits.inr && !edits.charged ? { charged: edits.inr } : {}),
  }))
    if (fields[key]) set(key, value, value ? "typed" : hasFiles ? "agent" : "missing");
  for (const [key, piece] of Object.entries(fields))
    if (piece.value) {
      piece.shown =
        key === "amount"
          ? fields.currency.value
            ? money(Number(piece.value), fields.currency.value)
            : piece.value
          : key === "charged" && payments[fields.pay?.value]?.currency
            ? money(Number(piece.value), payments[fields.pay.value].currency)
            : key === "litres"
              ? `${piece.value} L`
              : key === "km"
                ? `${piece.value} km`
                : key === "pay"
                  ? payLabel(piece.value, payments)
                  : piece.value;
      if (key === "date") piece.shown = formatCalendarDate(piece.value);
      if (key === "category" && !edits.category)
        piece.shown = piece.value.startsWith("Expenses:")
          ? expenseCategory(piece.value, data.payments)
          : accountLabel(piece.value, data.payments);
      if (key === "date" && piece.source === "usual" && piece.value === today)
        piece.shown = "today";
    }
  return {
    pattern: pattern.id,
    fields,
  };
}
export type BuiltSentence = ReturnType<typeof buildSentence>;
export function draftPieces(b: BuiltSentence, edits?: Record<string, string>) {
  return {
    ...(edits
      ? {
          edits: Object.fromEntries(
            Object.entries(edits).filter(
              ([key]) => !["litres", "km", "vehicle", "outlet"].includes(key) || key in b.fields,
            ),
          ),
        }
      : {}),
    pattern: b.pattern,
    fields: Object.fromEntries(
      Object.entries(b.fields).map(([k, { value, source }]) => [k, { value, source }]),
    ),
  };
}

export function buildDraftPieces(
  text: string,
  patterns: PatternData,
  { accounts, ledger }: { accounts: Accounts; ledger: { extensions?: PatternData["extensions"] } },
  edits: Record<string, string>,
  hasFiles: boolean,
) {
  return draftPieces(
    buildSentence(
      text,
      { ...patterns, extensions: ledger.extensions, payments: accounts },
      edits,
      hasFiles,
    ),
    edits,
  );
}
