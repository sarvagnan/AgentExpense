import { commodityAmount } from "../../scripts/formatting.mjs";
import { formatCalendarDate } from "../date-time";

/** A saved question about updating a rule, with its dates and amounts as the page writes them. */
export function ruleQuestionText(question: string) {
  if (!question.startsWith("Update the rule from this payment?")) return question;
  return question
    .replace(/\b\d{4}-\d{2}-\d{2}\b/g, (date) => formatCalendarDate(date))
    .replace(/(-?\d+(?:\.\d+)?) ([A-Z][A-Z0-9_-]*)\b/g, (_, amount, currency) =>
      commodityAmount(Number(amount), currency),
    );
}

/** Why an item failed, or nothing when the agent left only its exit code. */
export const failureText = (error?: string | null) =>
  error && !/^Agent exited -?\d+\b/i.test(error) ? error : "";
