import { dashboard } from "./data";
import { minorUnits } from "../scripts/formatting.mjs";

const ledgerLocale = () => dashboard.meta.ledger.locale || navigator.language;
const sign = (type: "group" | "decimal", locale?: string) =>
  new Intl.NumberFormat(locale).formatToParts(12345678.5).find((part) => part.type === type)?.value;
export const decimalSign = (locale?: string) => sign("decimal", locale) ?? ".";

/** A number as typed in the ledger's locale, in plain digits, or null for other text. */
export function readNumber(text: string, locale = ledgerLocale()) {
  const decimal = decimalSign(locale),
    group = sign("group", locale);
  const [whole, fraction, ...extra] = text.trim().replace(/^−/, "-").split(decimal);
  // Spaces group digits in every locale. A comma or point does only where the locale says so.
  const groups = whole.split(/\s/).flatMap((part) => (group ? part.split(group) : [part]));
  const grouped = groups.join(",");
  const plain = groups.join("") + (fraction === undefined ? "" : "." + fraction);
  return extra.length ||
    (groups.length > 1 && !/^-?(\d{1,3}(,\d{3})+|\d{1,2}(,\d{2})+,\d{3})$/.test(grouped)) ||
    !/^-?\d+(\.\d+)?$/.test(plain)
    ? null
    : plain;
}

/** Reads an amount as typed in the ledger's locale, checked against the currency's minor units. */
export function parseAmount(text: string, currency: string, locale = ledgerLocale()) {
  if (!text.trim()) return { value: null as string | null, error: "" };
  const plain = readNumber(text, locale);
  if (plain === null)
    return { value: null, error: `Enter a number, such as 1840${decimalSign(locale)}25.` };
  const allowed = minorUnits(currency);
  if ((plain.split(".")[1]?.length ?? 0) > allowed)
    return {
      value: null,
      error: allowed
        ? `${currency} amounts have at most ${allowed} decimal places.`
        : `${currency} amounts have no decimal places.`,
    };
  return { value: plain, error: "" };
}

/** A stored amount as a person would type it, without zeros the currency has no place for. */
export function typedAmount(stored: string, currency: string, locale = ledgerLocale()) {
  const [whole, fraction = ""] = stored.split(".");
  const shown =
    fraction.slice(0, minorUnits(currency)) +
    fraction.slice(minorUnits(currency)).replace(/0+$/, "");
  return shown ? whole + decimalSign(locale) + shown : whole;
}

/** A valid typed balance with the currency's full decimal places (75 → 75.00), in the typed locale's decimal sign. */
export function fullAmount(text: string, currency: string, locale = ledgerLocale()) {
  const { value } = parseAmount(text, currency, locale);
  const allowed = minorUnits(currency);
  if (value === null || !allowed) return text;
  const [whole, fraction = ""] = value.split(".");
  return `${whole}${decimalSign(locale)}${fraction.padEnd(allowed, "0")}`;
}
