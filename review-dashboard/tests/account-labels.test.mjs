import "./test-isolation.mjs";
import { bank, card, person, metadata } from "./metadata-fixture.mjs";
import assert from "node:assert/strict";
import test from "node:test";
import {
  accountFieldLabel,
  accountFieldLabels,
  createAccountIndex,
  newAccountPath,
  searchAccounts,
  displayAccountLabel,
  summarizeAccounts,
} from "../app/account-labels.ts";
test("metadata supplies compact labels regardless of path or owner grammar", () => {
  for (const account of [bank, card, person, "Holdings:Index"])
    assert.equal(displayAccountLabel(account, metadata), metadata[account].label);
  assert.equal(
    displayAccountLabel("Expenses:Clothes:Willow Cloth:Coat", metadata),
    "Willow Cloth · Coat",
  );
  assert.equal(displayAccountLabel("Undeclared", metadata), "Undeclared");
});
test("side summaries aggregate repeated accounts, keep metadata labels and preserve full paths", () => {
  assert.deepEqual(
    summarizeAccounts(
      [
        { account: bank, amount: -100 },
        { account: person, amount: -60 },
        { account: person, amount: -60 },
      ],
      metadata,
    ),
    { short: "Casey + 1 more", full: `${person} + ${bank}` },
  );
  assert.deepEqual(summarizeAccounts([], metadata), { short: "—", full: "—" });
});
test("form and card account names: an account’s own label, or its category path; never a raw ledger path", () => {
  for (const account of [bank, card, person])
    assert.equal(accountFieldLabel(account, metadata), metadata[account].label);
  assert.equal(
    accountFieldLabel("Expenses:Rule Workflow:Hawthorn dues", metadata),
    "Rule Workflow › Hawthorn dues",
  );
  assert.equal(accountFieldLabel("Expenses:Groceries", metadata), "Groceries");
  assert.equal(accountFieldLabel("Income:Salary", metadata), "Salary");
  assert.equal(accountFieldLabel("Equity:Opening Balances", metadata), "Equity › Opening Balances");
});

test("field labels disambiguate people and accounts with the same display name", () => {
  const mira = "Mira:Accounts Payable:Me:Dinner";
  const theo = "Theo:Accounts Payable:Me:Dinner";
  const same = {
    "Assets:Bank:North": { kind: "bank", label: "Everyday" },
    "Assets:Bank:South": { kind: "bank", label: "Everyday" },
    "Liabilities:Card:Main": { kind: "card", label: "Everyday" },
    "Income:Dinner": {},
    "Expenses:Dinner": {},
  };
  const labels = accountFieldLabels(same, [...Object.keys(same), mira, theo]);
  assert.equal(labels.get(mira), "Mira › Dinner");
  assert.equal(labels.get(theo), "Theo › Dinner");
  assert.equal(labels.get("Assets:Bank:North"), "North › Everyday");
  assert.equal(new Set(labels.values()).size, labels.size);
  assert.equal(accountFieldLabel("Liabilities:Card:Main", same), "Main › Everyday");
  const cards = {
    "Liabilities:Cards:Mosaic Card": { kind: "card", label: "Mosaic Card" },
    "Liabilities:Cards:Second": { kind: "card", label: "Mosaic Card" },
  };
  assert.deepEqual(
    [...accountFieldLabels(cards).values()],
    ["Cards › Mosaic Card", "Second › Mosaic Card"],
  );
  // A display name the person set wins, and a ledger's own payable accounts are not people.
  assert.equal(
    accountFieldLabel(mira, { [mira]: { kind: "person", label: "Dinners with Mira" } }),
    "Dinners with Mira",
  );
  assert.equal(
    accountFieldLabel("Assets:Accounts Receivable:Deposit", {}),
    "Assets › Accounts Receivable › Deposit",
  );
});

test("account search ranks segment starts before recent use, and searches every word and alias", () => {
  const names = {
    "Expenses:Food:Café": { aliases: ["morning stop"] },
    "Expenses:Food:Cafeteria": {},
    "Expenses:Food:Decaf": {},
    "Expenses:Travel:Café": { aliases: ["morning stop"] },
  };
  const entries = [
    {
      date: "2026-12-30",
      description: "Willow breakfast",
      postings: [{ account: "Expenses:Food:Cafeteria" }],
    },
    {
      date: "2026-12-30",
      description: "Willow breakfast",
      postings: [{ account: "Expenses:Food:Cafeteria" }],
    },
    {
      date: "2026-06-30",
      description: "Lumen pastries",
      postings: [{ account: "Expenses:Food:Café" }],
    },
    { date: "2026-12-30", description: "Tea", postings: [{ account: "Expenses:Food:Decaf" }] },
  ];
  const index = createAccountIndex(names, entries, "2026-12-31");
  const search = (query) => searchAccounts(index.accounts, query).matches.map((a) => a.path);
  assert.deepEqual(search("cafe FOOD"), ["Expenses:Food:Cafeteria", "Expenses:Food:Café"]);
  assert.deepEqual(search("STOP Café morning"), ["Expenses:Food:Café", "Expenses:Travel:Café"]);
  assert.deepEqual(search("caf food"), [
    "Expenses:Food:Cafeteria",
    "Expenses:Food:Café",
    "Expenses:Food:Decaf",
  ]);
  assert.deepEqual(
    index
      .suggest(index.accounts, "Lumen bakery")
      .slice(0, 2)
      .map((a) => a.path),
    ["Expenses:Food:Café", "Expenses:Food:Cafeteria"],
  );
});

test("suggestions follow the telling word of a description, not the common ones", () => {
  const entry = (description, account) => ({
    date: "2026-12-30",
    description,
    postings: [{ account }],
  });
  const index = createAccountIndex(
    { "Expenses:Food": {}, "Expenses:Books": {} },
    [
      ...Array.from({ length: 9 }, () => entry("Lunch at the corner", "Expenses:Food")),
      entry("Reading at the Willow", "Expenses:Books"),
    ],
    "2026-12-31",
  );
  assert.equal(index.suggest(index.accounts, "Willow")[0].path, "Expenses:Books");
  assert.equal(index.suggest(index.accounts, "Reading at Willow")[0].path, "Expenses:Books");
});

test("fees on a receipt don't crowd out the categories people choose", () => {
  const order = (description, category, ...fees) => ({
    date: "2026-12-30",
    description,
    postings: [
      { account: category, amount: 300 },
      ...fees.map((account, i) => ({ account, amount: 10 + i })),
      { account: "Assets:Cash", amount: -300 - fees.length },
    ],
  });
  const fees = ["Expenses:Food:Takeaway:Packing", "Expenses:Food:Takeaway:Rounding"];
  const index = createAccountIndex(
    {
      "Expenses:Fuel": {},
      "Expenses:Interest:Harbour": {},
      "Assets:Bank:Harbour": { kind: "bank" },
    },
    [
      order("Willow noodles", "Expenses:Food:Takeaway", ...fees),
      order("Willow noodles", "Expenses:Food:Takeaway", ...fees),
      order("Copper books", "Expenses:Books", fees[0]),
    ],
    "2026-12-31",
  );
  const categories = index.accounts.filter((a) => a.path.startsWith("Expenses:"));
  const suggest = (hint) => index.suggest(categories, hint).map((a) => a.path);
  assert.deepEqual(suggest(""), ["Expenses:Food:Takeaway", "Expenses:Books"]);
  assert.equal(suggest("Fuel for the trip")[0], "Expenses:Fuel");
  // The bank's name says what paid, so it only suggests the bank itself.
  assert.equal(suggest("Willow lunch — Harbour")[0], "Expenses:Food:Takeaway");
  assert.equal(index.suggest(index.accounts, "Harbour")[0].path, "Assets:Bank:Harbour");
  // An account named by the words comes before the ones inside it.
  const found = searchAccounts(categories, "take").matches.map((a) => a.path);
  assert.deepEqual(found, ["Expenses:Food:Takeaway", ...fees]);
});

test("5,000 indexed accounts return the first 50 matches within a frame", () => {
  const names = Object.fromEntries(
    Array.from({ length: 5000 }, (_, i) => [
      "Expenses:Food:Market " + i,
      { aliases: ["groceries"] },
    ]),
  );
  const index = createAccountIndex(names, [], "2026-12-31");
  // Warm the search as a person types successive queries.
  for (const query of ["m", "ma", "mar"]) searchAccounts(index.accounts, query);
  // A time budget on purpose: the median of seven runs, for a busy machine.
  /* oxlint-disable clock/no-wall-clock-in-tests */
  const timings = Array.from({ length: 7 }, () => {
    const start = performance.now();
    const result = searchAccounts(index.accounts, "groceries MARKET food");
    const elapsed = performance.now() - start;
    assert.equal(result.matches.length, 50);
    assert.equal(result.count, 5000);
    return elapsed;
  }).sort((a, b) => a - b);
  /* oxlint-enable clock/no-wall-clock-in-tests */
  assert.ok(timings[3] < 16, `median search took ${timings[3]} ms`);
});

test("new names accept full paths and reject invalid segments", () => {
  assert.equal(newAccountPath("Tea", "Expenses:Food"), "Expenses:Food:Tea");
  assert.equal(newAccountPath("Income:Interest", "Expenses:Food"), "Income:Interest");
  assert.equal(newAccountPath("Spring ", "Expenses:Food"), "Expenses:Food:Spring");
  for (const path of [
    "Expenses::Tea",
    "Expenses: Tea",
    "Expenses:Two  spaces",
    "Expenses:Note; text",
    "Expenses:Odd\u00a0space",
    "Assets:Bank:Tea",
  ]) {
    assert.equal(newAccountPath(path, "Expenses"), "");
  }
  assert.equal(newAccountPath("Tea", "Assets:Bank", "bank"), "Assets:Bank:Tea");
  assert.equal(newAccountPath("Expenses:Tea", "Assets:Bank", "bank"), "");
});
