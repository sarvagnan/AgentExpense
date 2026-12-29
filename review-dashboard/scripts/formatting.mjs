import currencyCodes from "../../schema/currencies.json" with { type: "json" };
import currencyMinorUnits from "../../schema/currency-minor-units.json" with { type: "json" };
import { isPointsCurrency } from "./account-metadata.mjs";
let minorUnitTable = currencyMinorUnits;
let locale;
let defaultCurrency;

const currencyFormats = new Map();
const decimalFormats = new Map();
const symbolCache = new Map();
const compactSuffixCache = new Map();
let countFormat;
let unitsFormat;
let compactNumberFormat;
let cachedLakhLocale;

const COMPACT_CURRENCY_OPTIONS = { notation: "compact", minimumFractionDigits: 0 };

function optionsKey(options) {
  let key = "";
  const keys = Object.keys(options);
  if (keys.length === 0) return "";
  if (keys.length > 1) keys.sort();
  for (let i = 0; i < keys.length; i++) {
    const k = keys[i];
    if (i) key += "|";
    key += `${k}:${options[k]}`;
  }
  return key;
}

export const minorUnits = (currency) => minorUnitTable[currency] ?? 2;
export const currencyNumberFormat = (currency, digits = minorUnits(currency), options) => {
  const optKey =
    options === undefined
      ? ""
      : options === COMPACT_CURRENCY_OPTIONS
        ? "compact:0"
        : optionsKey(options);
  const key = optKey ? `${currency}\0${digits}\0${optKey}` : `${currency}\0${digits}`;
  let formatter = currencyFormats.get(key);
  if (formatter === undefined) {
    formatter = new Intl.NumberFormat(locale, {
      style: "currency",
      currency,
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
      ...options,
    });
    currencyFormats.set(key, formatter);
  }
  return formatter;
};
/** @param {Record<string, number>} [minorUnitOverrides] */
export function setMoneySettings(settings = {}, minorUnitOverrides = currencyMinorUnits) {
  minorUnitTable = minorUnitOverrides;
  locale = settings.locale || undefined;
  defaultCurrency = settings.defaultCurrency;
  currencyFormats.clear();
  decimalFormats.clear();
  symbolCache.clear();
  compactSuffixCache.clear();
  countFormat = undefined;
  unitsFormat = undefined;
  compactNumberFormat = undefined;
  cachedLakhLocale = undefined;
}
export const moneySettings = () => ({ locale, defaultCurrency });
const currencies = new Set(currencyCodes);
export const isCurrency = (currency) => currencies.has(currency);
// Codes that are also words: "hair gel 45" and "coffee cup 120" name no currency.
const wordCodes = new Set("all bob cop cup gel mad mop pen ron sos top try".split(" "));
export const isTypedCurrencyCode = (token, ledgerCodes) =>
  token === token.toUpperCase() ||
  !wordCodes.has(token.toLowerCase()) ||
  ledgerCodes.has(token.toUpperCase());
const minus = (text) => text.replace(/^-/, "−");
const getCountFormat = () => {
  if (countFormat === undefined) countFormat = new Intl.NumberFormat(locale);
  return countFormat;
};
const getUnitsFormat = () => {
  if (unitsFormat === undefined) {
    unitsFormat = new Intl.NumberFormat(locale, {
      minimumFractionDigits: 3,
      maximumFractionDigits: 3,
    });
  }
  return unitsFormat;
};
const getDecimalFormat = (digits) => {
  let formatter = decimalFormats.get(digits);
  if (formatter === undefined) {
    formatter = new Intl.NumberFormat(locale, {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
    decimalFormats.set(digits, formatter);
  }
  return formatter;
};
export const count = (value) => getCountFormat().format(value);
export const units = (value) =>
  minus(getUnitsFormat().format(Math.abs(value) < 0.0005 ? 0 : value));
export function currencySymbol(currency = defaultCurrency) {
  if (!currency || !isCurrency(currency)) return "";
  let symbol = symbolCache.get(currency);
  if (symbol === undefined) {
    symbol =
      currencyNumberFormat(currency)
        .formatToParts(0)
        .find((part) => part.type === "currency")?.value || currency;
    symbolCache.set(currency, symbol);
  }
  return symbol;
}
export function money(value, currency = defaultCurrency, digits = minorUnits(currency)) {
  if (!currency) throw new Error("A monetary amount needs a currency");
  if (!isCurrency(currency)) return `${units(value)} units`;
  return minus(
    currencyNumberFormat(currency, digits).format(
      Math.abs(value) < 0.5 * 10 ** -digits ? 0 : value,
    ),
  );
}
export const moneyWhole = (value, currency) => money(value, currency, 0);
export function commodityAmount(value, currency = defaultCurrency, digits = minorUnits(currency)) {
  if (!isPointsCurrency(currency)) return money(value, currency, digits);
  return minus(count(value)) + (Math.abs(value) === 1 ? " point" : " points");
}
/** An amount with its currency code after it, for lists where the main currency has no code: `120.00 USD`. */
export function moneyCode(value, currency) {
  if (!isCurrency(currency)) return `${units(value)} ${currency}`;
  const digits = minorUnits(currency);
  return `${minus(getDecimalFormat(digits).format(Math.abs(value) < 0.5 * 10 ** -digits ? 0 : value))} ${currency}`;
}
const lakhLocale = () => {
  if (cachedLakhLocale === undefined) {
    const sample = getCountFormat().format(100000);
    cachedLakhLocale =
      sample.replace(/\D/g, "").length === 6 && sample.replace(/\d/g, "").length === 2;
  }
  return cachedLakhLocale;
};
export function compactMoney(value, currency = defaultCurrency) {
  const size = Math.abs(value);
  // Intl's Indian compact notation says T/L instead of the existing K/L. Preserve
  // whole-thousand rounding, tenths of a lakh, and the boundary at 99,950.
  if (lakhLocale()) {
    const prefix = `${value < 0 && Math.round(size) !== 0 ? "−" : ""}${currencySymbol(currency)}`;
    if (size >= 99950) return `${prefix}${(Math.round(size / 10000) / 10).toFixed(1)}L`;
    if (size >= 999.5) return `${prefix}${Math.round(size / 1000)}K`;
    return `${prefix}${Math.round(size)}`;
  }
  return minus(
    currencyNumberFormat(currency, 1, COMPACT_CURRENCY_OPTIONS).format(
      Math.abs(value) < 0.5 ? 0 : value,
    ),
  );
}
const compactSuffix = (divisor) => {
  let suffix = compactSuffixCache.get(divisor);
  if (suffix === undefined) {
    if (compactNumberFormat === undefined) {
      compactNumberFormat = new Intl.NumberFormat(locale, { notation: "compact" });
    }
    suffix =
      compactNumberFormat.formatToParts(divisor).find((part) => part.type === "compact")?.value ||
      "";
    compactSuffixCache.set(divisor, suffix);
  }
  return suffix;
};
export function axisMoney(value, max, currency = defaultCurrency) {
  const symbol = currencySymbol(currency);
  const size = Math.abs(max);
  if (lakhLocale()) {
    if (size >= 100000)
      return value === 0
        ? `${symbol}0`
        : `${value < 0 ? "−" : ""}${symbol}${(Math.round(Math.abs(value) / 10000) / 10).toFixed(value % 100000 ? 1 : 0)}L`;
    if (size >= 1000)
      return `${value < 0 ? "−" : ""}${symbol}${Math.round(Math.abs(value) / 1000)}K`.replace(
        `${symbol}0K`,
        `${symbol}0`,
      );
    return moneyWhole(value, currency);
  }
  // All ticks use the unit selected by the largest tick.
  const divisor = size >= 1e9 ? 1e9 : size >= 1e6 ? 1e6 : size >= 1e3 ? 1e3 : 1;
  const suffix = divisor === 1 ? "" : compactSuffix(divisor);
  // Whole units print without a decimal (`€0`, `€1k`, `€1.5k`), so nice ticks read cleanly.
  const scaled = value / divisor;
  return `${money(scaled, currency, Number.isInteger(Number(scaled.toFixed(6))) ? 0 : 1)}${value ? suffix : ""}`;
}
export function currencyOrder(codes, preferred = defaultCurrency) {
  return [...new Set(codes)].sort((a, b) =>
    a === preferred ? -1 : b === preferred ? 1 : a.localeCompare(b),
  );
}
export function moneyTotal(totals, digits) {
  const codes = currencyOrder(Object.keys(totals));
  return codes.length
    ? codes.map((code) => money(totals[code], code, digits)).join(" + ")
    : money(0);
}
