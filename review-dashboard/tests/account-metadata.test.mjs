import "./test-isolation.mjs";
import assert from "node:assert/strict";
import test from "node:test";
import { defaultAccount, expenseCategory, reviewKeys } from "../scripts/account-metadata.mjs";
import { buildLedger } from "./build-data.mjs";
import * as store from "./store-fixtures.mjs";
import { bank, card, person, metadata } from "./metadata-fixture.mjs";
test("display categories inherit from the nearest Expenses ancestor and retain the existing fallback", () => {
  const accounts = {
    Expenses: { category: "Everyday" },
    "Expenses:Market": { category: "Groceries" },
    "Expenses:Market:Dining": { category: "Meals" },
    "Expenses:Market:Produce": {},
  };
  assert.equal(expenseCategory("Expenses:Market:Produce", accounts), "Groceries");
  assert.equal(expenseCategory("Expenses:Market:Produce:Fruit", accounts), "Groceries");
  assert.equal(expenseCategory("Expenses:Market:Dining", accounts), "Meals");
  assert.equal(expenseCategory("Expenses:Market:Dining:Corner Store", accounts), "Meals");
  assert.equal(expenseCategory("Expenses:Marketplace", accounts), "Everyday");
  assert.equal(expenseCategory("Expenses:Food:Dining"), "Food & dining");
  assert.equal(expenseCategory("Expenses:Transport:Fuel"), "Transport");
  assert.equal(expenseCategory("Expenses:Corner Store"), "Corner Store");
  assert.equal(expenseCategory("Expenses"), "Other");
});
test("two ledgers share a browser without sharing decisions, draft edits or export reminders; overrides retain legacy keys", () => {
  const one = reviewKeys({ id: "one", review: { storageKey: null } }),
    two = reviewKeys({ id: "two" });
  const browser = new Map(Object.values(one).map((key) => [key, "saved work"]));
  assert.equal(one.decisions, "agentexpense-review-v2:one");
  for (const key of Object.values(two)) assert.equal(browser.has(key), false);
  assert.deepEqual(reviewKeys({ id: "two", review: { storageKey: "agentexpense-review-v2" } }), {
    decisions: "agentexpense-review-v2",
    drafts: "agentexpense-review-drafts-v1",
    exported: "agentexpense-review-exported-at",
  });
  const override = reviewKeys({ id: "one", review: { storageKey: "custom" } });
  assert.deepEqual(override, {
    decisions: "custom",
    drafts: "custom-drafts-v1",
    exported: "custom-exported-at",
  });
});
test("default account follows declaration order and falls back to the first metadata account or empty", () => {
  assert.equal(
    defaultAccount({ [card]: metadata[card], [bank]: metadata[bank], Other: { kind: "bank" } }),
    bank,
  );
  assert.equal(defaultAccount({ Expense: {}, [card]: metadata[card] }), card);
  assert.equal(defaultAccount({ Expense: {} }), "");
});
test("history classification uses case-insensitive category segments and metadata settlement directions", async () => {
  const cases = [
    ["Expenses:Motoring:fUeL", "fuel"],
    ["Expenses:Travel:Taxi", "ride"],
    ["Expenses:Travel:Cab", "ride"],
    ["Expenses:Travel:Auto", "ride"],
    ["Expenses:Travel:Ride", "ride"],
    ["Expenses:Monthly:subscriptions", "sub"],
    ["Expenses:Food:Dining", "dining"],
    ["Expenses:Food:Restaurants", "dining"],
    ["Expenses:Food:Eating Out", "dining"],
    ["Income:Rewards", "rewards"],
    ["Income:Reward", "rewards"],
    ["Income:Cashback", "rewards"],
  ];
  const movements = [
    ...cases.map(([account]) => [account, card]),
    [card, bank], // a card bill
    [bank, person], // a repayment
    [person, bank], // money lent has no pattern
  ];
  const documents = {
    extensions: { fuel: { ask: true } },
    accounts: { ...metadata, ...Object.fromEntries(cases.map(([account]) => [account, {}])) },
  };
  const { patterns } = await buildLedger({
    ...documents,
    entries: movements.map(([to, from], index) =>
      store.entry({
        id: (index + 1).toString(16).padStart(16, "0"),
        description: "An unfamiliar outlet",
        extensions: { fuel: null },
        postings: [store.posting(to, "10.00"), store.posting(from, "-10.00")],
      }),
    ),
  });
  const counts = { cardbill: 1, payback: 1 };
  for (const [, id] of cases) counts[id] = (counts[id] ?? 0) + 1;
  assert.deepEqual(
    Object.fromEntries(Object.entries(patterns.patterns).map(([id, row]) => [id, row.count])),
    counts,
  );
  assert.equal(patterns.patterns.payback.usualPay, bank);
  const { patterns: noHistory } = await buildLedger(documents);
  assert.deepEqual(noHistory.payments[bank], store.metadata(bank, metadata[bank]));
  assert.deepEqual(noHistory.people, ["Casey"]);
  assert.deepEqual(noHistory.patterns, {});
});
