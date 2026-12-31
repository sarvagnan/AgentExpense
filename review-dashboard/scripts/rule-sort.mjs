import { accountLabel } from "./account-metadata.mjs";
import { ruleAmounts, payer } from "./recurring-ui.mjs";
/** Sort only the saved rules; currency groups are ordered before native amounts. */
export function sortRules(rules, key, direction, accounts) {
  const compare = (a, b) =>
    String(a).localeCompare(String(b), undefined, { numeric: true, sensitivity: "base" });
  const amounts = (rule) =>
    Object.entries(ruleAmounts(rule, accounts))
      .sort(([a], [b]) => compare(a, b))
      .map(([currency, amount]) => ({ currency, amount: Number(rule.bill?.amount ?? amount) }));
  const account = (rule) => {
    const p = payer(rule, accounts) || rule.postings.find((p) => Number(p.amount) < 0);
    return p ? accountLabel(p.account, accounts) : "";
  };
  const months = ({ schedule: { every, interval } }) =>
    (every === "year" ? 12 : 1) * (interval || 1);
  const day = (rule) => rule.schedule["anchor-day"] || Number(rule.date.slice(8));
  return [...rules].sort((a, b) => {
    let order = 0;
    // A rule with no payment has no place in either order, so it comes last in both.
    if (key === "paid" && !a.last_payment !== !b.last_payment) return a.last_payment ? -1 : 1;
    if (key === "amount") {
      const left = amounts(a),
        right = amounts(b);
      // Compare all currency codes before any amount, including split rules.
      order = compare(
        left.map((one) => one.currency).join(","),
        right.map((one) => one.currency).join(","),
      );
      for (let i = 0; !order && i < left.length; i++) order = left[i].amount - right[i].amount;
    } else if (key === "name") order = compare(a.description, b.description);
    else if (key === "account") order = compare(account(a), account(b));
    else if (key === "schedule") order = months(a) - months(b) || day(a) - day(b);
    else if (key === "paid")
      order = compare(a.last_payment?.date ?? "", b.last_payment?.date ?? "");
    else order = compare(a.next_due || a.date, b.next_due || b.date);
    return (
      (direction === "desc" ? -1 : 1) *
      (order || compare(a.description, b.description) || compare(a.id, b.id))
    );
  });
}
