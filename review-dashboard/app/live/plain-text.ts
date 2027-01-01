import { commodityAmount } from "../../scripts/formatting.mjs";
import { formatCalendarDate } from "../date-time";

/** Dates such as 2026-03-15 in saved text, as the page writes them. */
export const readableDates = (text: string) =>
  text.replace(/\b\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])\b/g, (date) =>
    formatCalendarDate(date),
  );

/** A saved question about updating a rule, with its dates and amounts as the page writes them. */
export function ruleQuestionText(question: string) {
  if (!question.startsWith("Update the rule from this payment?")) return question;
  return readableDates(question).replace(
    /(-?\d+(?:\.\d+)?) ([A-Z][A-Z0-9_-]*)\b/g,
    (_, amount, currency) => commodityAmount(Number(amount), currency),
  );
}

/** Why an item failed, or nothing when the agent left only its exit code. */
export const failureText = (error?: string | null) =>
  error && !/^Agent exited -?\d+\b/i.test(error) ? error : "";
