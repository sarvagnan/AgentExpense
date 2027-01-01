import "./test-isolation.mjs";
import assert from "node:assert/strict";
import test from "node:test";
import { createTestServer } from "./test-isolation.mjs";

const accounts = {
  "Assets:Bank:Rowan": { kind: "bank", currency: "INR", label: "Rowan Everyday" },
  "Liabilities:Credit Cards:Juniper 4821": { kind: "card", currency: "INR", label: "Juniper Card" },
};
const server = await createTestServer();
test.after(() => server.close());
const { setData } = await server.ssrLoadModule("/app/data.ts");
const { findEntries } = await server.ssrLoadModule("/app/explorer-search.ts");
setData({
  dashboard: {
    meta: { ledger: { defaultCurrency: "INR", locale: "en-IN" }, accounts },
    transactions: [],
  },
});

const bank = "Assets:Bank:Rowan",
  card = "Liabilities:Credit Cards:Juniper 4821";
const entry = (id, date, description, amount, more = {}) => ({
  id,
  date,
  description,
  amount,
  category: "Food & dining",
  notes: [],
  references: [],
  originalAmount: "",
  postings: [
    { account: "Expenses:Food:Dining", label: "Food · Dining", amount },
    { account: more.paid ?? bank, label: "", amount: -amount },
  ],
  ...more,
});
const entries = [
  entry("cafe", "2024-02-03", "Mira’s Café", 1299.5, { notes: ["Lunch with Theo"] }),
  entry("rail", "2025-06-10", "Northline Rail", 499, {
    category: "Transport",
    references: ["UPI 624999120077", "ORD-8812"],
    paid: card,
  }),
  entry("split", "2026-01-31", "Corner shop", 700, {
    postings: [
      { account: "Expenses:Food", label: "Food", amount: 201 },
      { account: "Expenses:Household", label: "Household", amount: 499 },
      { account: bank, label: "", amount: -700 },
    ],
  }),
  entry("near", "2026-02-01", "Market", 1499),
  entry("hotel", "2026-02-02", "Hotel", 8300, { originalAmount: "92.40 EUR" }),
];
const find = (text, limits = {}) =>
  findEntries(entries, { text, ...limits }, accounts).map((item) => item.id);

test("every word must match, in any field and order, whatever the case and accents", () => {
  assert.deepEqual(find("cafe"), ["cafe"]);
  assert.deepEqual(find("THEO café"), ["cafe"]);
  assert.deepEqual(find("mira's lunch dining"), ["cafe"]);
  assert.deepEqual(find("theo rail"), []);
  assert.deepEqual(find("transport northline"), ["rail"]);
  assert.deepEqual(find("  "), ["cafe", "rail", "split", "near", "hotel"]);
});

test("accounts match by their path and the name shown", () => {
  assert.deepEqual(find("juniper card"), ["rail"]);
  assert.deepEqual(find("credit cards"), ["rail"]);
  assert.deepEqual(find("rowan everyday corner"), ["split"]);
});

test("a number finds that exact amount, as typed with or without its sign and grouping", () => {
  for (const text of [
    "1299.5",
    "1,299.50",
    "₹1,299.50",
    "₹ 1299.50",
    "Rs 1299.50",
    "inr1299.5",
    "1299.50 cafe",
  ])
    assert.deepEqual(find(text), ["cafe"], text);
  // 499 is a whole payment and one part of another, not 1499 or the middle of a reference.
  assert.deepEqual(find("499"), ["rail", "split"]);
  assert.deepEqual(find("499."), ["rail", "split"], "while the decimals are still to come");
  assert.deepEqual(find("92.40"), ["hotel"]);
  assert.deepEqual(find("₹"), find(""));
});

test("references match whole, by word, and by their first or last digits", () => {
  for (const text of ["624999120077", "ord-8812", "8812", "0077", "6249"])
    assert.deepEqual(find(text), ["rail"], text);
  assert.deepEqual(find("4821"), ["rail"], "a card’s last digits");
  assert.deepEqual(find("9991"), []);
});

test("dates are inclusive, and an account includes the accounts inside it", () => {
  assert.deepEqual(find("", { from: "2025-06-10", to: "2026-01-31" }), ["rail", "split"]);
  assert.deepEqual(find("", { from: "2026-02-02" }), ["hotel"]);
  assert.deepEqual(find("499", { account: card }), ["rail"]);
  assert.deepEqual(find("", { account: "Liabilities:Credit Cards" }), ["rail"]);
  assert.deepEqual(find("", { account: "Liabilities:Credit" }), []);
  assert.deepEqual(find("", { category: "Transport" }), ["rail"]);
});
