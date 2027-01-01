import "./test-isolation.mjs";
import assert from "node:assert/strict";
import test from "node:test";
import { defaultAccount, expenseCategory, reviewKeys } from "../scripts/account-metadata.mjs";
import { buildLedger } from "./build-data.mjs";
import * as store from "./store-fixtures.mjs";
import { bank, card, metadata, person } from "./metadata-fixture.mjs";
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
test("two ledgers share a browser without sharing decisions or draft edits; overrides retain legacy keys", () => {
  const one = reviewKeys({ id: "one", review: { storageKey: null } }),
    two = reviewKeys({ id: "two" });
  const browser = new Map(Object.values(one).map((key) => [key, "saved work"]));
  assert.equal(one.decisions, "agentexpense-review-v2:one");
  for (const key of Object.values(two)) assert.equal(browser.has(key), false);
  assert.deepEqual(reviewKeys({ id: "two", review: { storageKey: "agentexpense-review-v2" } }), {
    decisions: "agentexpense-review-v2",
    drafts: "agentexpense-review-drafts-v1",
  });
  const override = reviewKeys({ id: "one", review: { storageKey: "custom" } });
  assert.deepEqual(override, {
    decisions: "custom",
    drafts: "custom-drafts-v1",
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
test("merchant suggestions classify expense account segments and mixed settlements", async () => {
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
  ];
  const settlements = [
    [
      "Card payment with fee",
      "cardbill",
      [
        [bank, "-110.00"],
        [card, "100.00"],
      ],
    ],
    [
      "Repayment with fee",
      "payback",
      [
        [person, "-100.00"],
        [bank, "100.00"],
        ["Pocket", "-10.00"],
      ],
    ],
  ];
  const fee = "Expenses:Fees";
  const merchantEntry = (index, description, postings) =>
    store.entry({
      id: (index + 1).toString(16).padStart(16, "0"),
      description,
      extensions: { fuel: null },
      postings: postings.map(([account, amount]) => store.posting(account, amount)),
    });
  const { patterns } = await buildLedger({
    extensions: { fuel: { ask: true } },
    accounts: {
      ...metadata,
      ...Object.fromEntries(cases.map(([account]) => [account, {}])),
      [fee]: {},
    },
    entries: [
      ...cases.map(([account], index) =>
        merchantEntry(index, `Merchant ${index}`, [
          [account, "10.00"],
          [card, "-10.00"],
        ]),
      ),
      ...settlements.map(([name, , postings], index) =>
        merchantEntry(cases.length + index, name, [...postings, [fee, "10.00"]]),
      ),
    ],
  });
  for (const [index, [account, pattern]] of cases.entries()) {
    const past = patterns.history.find((row) => row.name === `Merchant ${index}`);
    assert.equal(past.account, account);
    assert.equal(past.pattern, pattern);
  }
  for (const [name, pattern] of settlements) {
    const past = patterns.history.find((row) => row.name === name);
    assert.equal(past.account, fee);
    assert.equal(past.pattern, pattern, name);
  }
});
test("Add suggestions list declared payers and people without payment history", async () => {
  const { patterns: noHistory } = await buildLedger({ accounts: metadata });
  assert.deepEqual(noHistory.payments[bank], store.metadata(bank, metadata[bank]));
  assert.deepEqual(noHistory.people, ["Casey"]);
  assert.deepEqual(noHistory.patterns, {});
});
