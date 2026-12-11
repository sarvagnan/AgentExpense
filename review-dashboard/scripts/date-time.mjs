/** Calendar dates stay local; instants display in the viewer's zone. */
/** @type {string | undefined} */
let currentLocale;

const DEFAULT_TIMESTAMP_OPTIONS = {
  day: "numeric",
  month: "short",
  year: "numeric",
  hour: "numeric",
  minute: "2-digit",
};
const DEFAULT_CALENDAR_OPTIONS = {
  day: "numeric",
  month: "short",
  year: "numeric",
};

const MAX_CALENDAR_CACHE = 8192;
/** @type {Map<string, Intl.DateTimeFormat>} */
const dateTimeFormats = new Map();
/** @type {Map<string, string>} */
const defaultCalendarCache = new Map();
/** @type {Map<string, string>} */
const calendarDateCache = new Map();

/** @param {string | undefined} [locale] */
export const setDateLocale = (locale) => {
  currentLocale = locale;
  dateTimeFormats.clear();
  defaultCalendarCache.clear();
  calendarDateCache.clear();
};

const DATE_TIME_COMPONENT_KEYS = [
  "dateStyle",
  "timeStyle",
  "year",
  "month",
  "day",
  "weekday",
  "era",
  "hour",
  "minute",
  "second",
  "dayPeriod",
  "fractionalSecondDigits",
  "timeZoneName",
];

/** @param {Intl.DateTimeFormatOptions} options */
function hasDateTimeComponents(options) {
  for (let i = 0; i < DATE_TIME_COMPONENT_KEYS.length; i++) {
    if (options[DATE_TIME_COMPONENT_KEYS[i]] !== undefined) return true;
  }
  return false;
}

/** @param {Intl.DateTimeFormatOptions} options */
function optionsKey(options) {
  let key = "";
  let count = 0;
  for (const prop in options) {
    if (count++) key += "|";
    key += `${prop}:${options[prop]}`;
  }
  return key;
}

let cachedEnvTz;
let cachedDefaultZone = "";

function defaultTimeZone() {
  const envTz = typeof process !== "undefined" && process.env ? (process.env.TZ ?? "") : null;
  if (cachedDefaultZone && envTz === cachedEnvTz) return cachedDefaultZone;
  cachedEnvTz = envTz;
  cachedDefaultZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
  return cachedDefaultZone;
}

/** @param {string | undefined} locale @param {Intl.DateTimeFormatOptions} options @param {string} optKey */
function getDateTimeFormat(locale, options, optKey) {
  const zone = options.timeZone ?? defaultTimeZone();
  const key = `${locale ?? ""}\0${zone}\0${optKey}`;
  let formatter = dateTimeFormats.get(key);
  if (formatter === undefined) {
    formatter = new Intl.DateTimeFormat(locale, options);
    dateTimeFormats.set(key, formatter);
  }
  return formatter;
}

/** @param {number} value */
const pad = (value) => String(value).padStart(2, "0");
export const localDate = (now = new Date()) =>
  `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;

export function clientTime(now = new Date()) {
  const minutes = -now.getTimezoneOffset();
  const offset = `${minutes < 0 ? "-" : "+"}${pad(Math.floor(Math.abs(minutes) / 60))}:${pad(Math.abs(minutes) % 60)}`;
  return {
    client_time: `${localDate(now)}T${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}${offset}`,
    client_zone: Intl.DateTimeFormat().resolvedOptions().timeZone,
  };
}

/** @param {string} value @param {Intl.DateTimeFormatOptions} [options] @param {string} [locale] */
export function formatTimestamp(value, options, locale = currentLocale) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "Invalid Date";
  if (options === undefined) {
    return getDateTimeFormat(locale, DEFAULT_TIMESTAMP_OPTIONS, "ts").format(date);
  }
  if (!hasDateTimeComponents(options)) return date.toLocaleString(locale, options);
  return getDateTimeFormat(locale, options, optionsKey(options)).format(date);
}

/** @param {string} value @param {Intl.DateTimeFormatOptions} [options] @param {string} [locale] */
export function formatCalendarDate(value, options, locale = currentLocale) {
  if (options === undefined && locale === currentLocale) {
    const cached = defaultCalendarCache.get(value);
    if (cached !== undefined) return cached;
    const [year, month, day = 1] = value.split("-").map(Number);
    const date = new Date(0);
    date.setFullYear(year, month - 1, day);
    date.setHours(12, 0, 0, 0);
    const formatted = Number.isNaN(date.getTime())
      ? "Invalid Date"
      : getDateTimeFormat(locale, DEFAULT_CALENDAR_OPTIONS, "cal").format(date);
    if (defaultCalendarCache.size >= MAX_CALENDAR_CACHE) defaultCalendarCache.clear();
    defaultCalendarCache.set(value, formatted);
    return formatted;
  }

  const effectiveOptions = options === undefined ? DEFAULT_CALENDAR_OPTIONS : options;
  const optKey = options === undefined ? "cal" : optionsKey(options);
  const cacheKey = `${locale ?? ""}\0${optKey}\0${value}`;
  const cached = calendarDateCache.get(cacheKey);
  if (cached !== undefined) return cached;

  const [year, month, day = 1] = value.split("-").map(Number);
  const date = new Date(0);
  date.setFullYear(year, month - 1, day);
  date.setHours(12, 0, 0, 0);
  const formatted = Number.isNaN(date.getTime())
    ? "Invalid Date"
    : getDateTimeFormat(locale, effectiveOptions, optKey).format(date);
  if (calendarDateCache.size >= MAX_CALENDAR_CACHE) calendarDateCache.clear();
  calendarDateCache.set(cacheKey, formatted);
  return formatted;
}

/** Today's local calendar date, shared by the builder and the page. */
export function today(now = new Date()) {
  const pinned =
    (typeof process !== "undefined" ? process.env.DASHBOARD_TODAY : "") ||
    import.meta.env?.DASHBOARD_TODAY;
  if (!pinned) return localDate(now);
  const date = new Date(`${pinned}T12:00:00`);
  if (
    !/^\d{4}-\d{2}-\d{2}$/.test(pinned) ||
    Number.isNaN(date.getTime()) ||
    localDate(date) !== pinned
  ) {
    throw new Error("DASHBOARD_TODAY must be a calendar date (YYYY-MM-DD)");
  }
  return pinned;
}

/** Month navigation includes today's month and its immediate predecessor. */
export function calendarMonths(months, current = today().slice(0, 7)) {
  const date = new Date(`${current}-01T12:00:00`);
  date.setMonth(date.getMonth() - 1);
  return [...new Set([...months, current, localDate(date).slice(0, 7)])].sort();
}
