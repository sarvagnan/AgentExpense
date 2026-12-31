import test from "node:test";
import assert from "node:assert/strict";
import { sortRules } from "../scripts/rule-sort.mjs";
const rule = (id, name, currency, amount, date = "2026-11-01", pay = "Assets:Purse") => ({
  id,
  description: name,
  date,
  postings: [
    { account: "Expenses:Dues", amount, commodity: currency },
    { account: pay, amount: String(-Number(amount)), commodity: currency },
  ],
});
test("rule sorting keeps currencies separate, uses bills and estimates, and never mutates suggestions", () => {
  const rules = [
    rule("a", "Willow", "USD", "2"),
    rule("b", "Birch", "EUR", "100"),
    { ...rule("c", "Maple", "EUR", "50"), amount: "varies" },
    { ...rule("d", "Ash", "EUR", "80"), bill: { amount: "4" } },
  ];
  assert.deepEqual(
    sortRules(rules, "amount", "asc", {}).map((r) => r.id),
    ["d", "c", "b", "a"],
  );
  assert.deepEqual(
    sortRules(rules, "amount", "desc", {}).map((r) => r.id),
    ["a", "b", "c", "d"],
  );
  assert.deepEqual(
    sortRules(rules, "name", "asc", {}).map((r) => r.id),
    ["d", "b", "c", "a"],
  );
  const dated = [
    rule("e", "Later", "EUR", "2", "2026-12-01"),
    rule("f", "Soon", "EUR", "2", "2026-11-02"),
  ];
  assert.deepEqual(
    sortRules(dated, "due", "asc", {}).map((r) => r.id),
    ["f", "e"],
  );
  const payers = [
    rule("g", "First", "EUR", "2", undefined, "Assets:Z"),
    rule("h", "Second", "EUR", "2", undefined, "Assets:A"),
  ];
  assert.deepEqual(
    sortRules(payers, "account", "asc", {
      "Assets:Z": { kind: "cash", label: "Birch" },
      "Assets:A": { kind: "bank", label: "Willow" },
    }).map((r) => r.id),
    ["g", "h"],
  );
  assert.deepEqual(
    sortRules(
      [
        rule("i", "First", "EUR", "2", undefined, "Assets:Bank:Willow"),
        rule("j", "Second", "EUR", "2", undefined, "Liabilities:Card:Birch"),
      ],
      "account",
      "asc",
      {},
    ).map((r) => r.id),
    ["j", "i"],
    "An account without a label sorts by the name on screen",
  );
  assert.deepEqual(
    rules.map((r) => r.id),
    ["a", "b", "c", "d"],
  );
});
test("rules sort by how often they repeat and by their last payment, with unpaid rules last", () => {
  const repeats = (id, every, interval, anchor) => ({
    ...rule(id, id, "EUR", "2"),
    schedule: { every, interval, "anchor-day": anchor },
  });
  const schedules = [
    repeats("yearly", "year", 1, 1),
    repeats("late", "month", 1, 28),
    repeats("quarterly", "month", 3, 1),
    repeats("early", "month", undefined, 2),
  ];
  assert.deepEqual(
    sortRules(schedules, "schedule", "asc", {}).map((r) => r.id),
    ["early", "late", "quarterly", "yearly"],
  );
  const paid = (id, date) => ({ ...rule(id, id, "EUR", "2"), last_payment: date && { date } });
  const payments = [paid("never"), paid("old", "2026-01-05"), paid("new", "2026-10-05")];
  for (const [direction, order] of [
    ["asc", ["old", "new", "never"]],
    ["desc", ["new", "old", "never"]],
  ])
    assert.deepEqual(
      sortRules(payments, "paid", direction, {}).map((r) => r.id),
      order,
    );
});
