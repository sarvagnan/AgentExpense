import assert from "node:assert/strict";
import test from "node:test";
import { buildLedger } from "./build-data.mjs";
import { balanceAccounts } from "../app/account-balances.ts";
import * as store from "./store-fixtures.mjs";

// Builder arithmetic on foreign costs. Every store balances exactly, so a charge split over three lines carries total costs whose cents add up to the charge.
const posting = (account, amount, commodity, cost) =>
  store.posting(
    account,
    typeof amount === "number" ? amount.toFixed(2) : amount,
    commodity,
    cost ? { cost } : {},
  );
const cost = (amount, commodity) => ({ amount: String(amount), commodity, per: "total" });
const SHARES = ["83.33", "83.33", "83.34"];
const purchase = (currency = "INR", sign = 1) => [
  ...["Food", "Software", "Other"].map((category, index) =>
    posting(`Expenses:${category}`, sign, "USD", cost(SHARES[index], currency)),
  ),
  posting("Pocket", -250 * sign, currency),
];
const round = (value) => Number(value.toFixed(2));

const build = (postings, { accounts = {}, rules = [], extra = [] } = {}) =>
  buildLedger({
    locale: "en-IN",
    accounts: {
      Pocket: { kind: "card", currency: "INR" },
      Friend: { kind: "person", currency: "INR" },
      "Expenses:Food": {},
      "Expenses:Software": {},
      "Expenses:Other": {},
      ...accounts,
    },
    entries: [
      store.entry({
        id: "0000000000000001",
        date: "2026-10-10",
        status: "pending",
        description: "Fictional multi-line purchase",
        postings,
      }),
      ...extra,
    ],
    rules,
  });

test("dashboard_money_totals_exclude_points", async () => {
  const account = "Assets:Points:Fern Rewards";
  const code = "FERNPTS";
  const accounts = {
    [account]: { kind: "points", currency: code },
    "Income:Rewards": {},
    "Expenses:Points Expired": {},
  };
  const earning = [posting(account, 600, code), posting("Income:Rewards", -600, code)];
  const later = (id, day, postings) =>
    store.entry({ id, date: `2026-10-${day}`, status: "pending", postings });
  const { dashboard, review } = await build(
    [posting("Expenses:Food", 10, "INR"), posting("Pocket", -10, "INR"), ...earning],
    {
      accounts,
      extra: [
        later("0000000000000002", 11, [
          posting("Expenses:Food", 125, "INR"),
          posting(account, -500, code, cost("125.00", "INR")),
        ]),
        later("0000000000000003", 12, [
          posting(account, -40, code),
          posting("Expenses:Points Expired", 40, code),
        ]),
        later("0000000000000004", 13, earning),
      ],
    },
  );
  assert.deepEqual(
    dashboard.transactions.map((row) => [row.currency, row.amount, row.signedExpense, row.kind]),
    [
      ["INR", 10, 10, "Expense"],
      ["INR", 125, 125, "Expense"],
      [code, 40, 0, "Points"],
      [code, 600, 0, "Points"],
    ],
  );
  const october = dashboard.months.filter((row) => row.month === "2026-10");
  assert.deepEqual(
    october.map((row) => [row.currency, row.total, row.income, row.count]),
    [["INR", 135, 0, 2]],
  );
  assert.deepEqual(
    dashboard.forecasts.map((row) => [row.currency, row.asOf]),
    [["INR", "2026-10-11"]],
  );
  assert.deepEqual(review.meta.pendingNetAmount, { INR: 135 });
  assert.deepEqual(review.meta.pendingAbsoluteAmount, { INR: 135 });

  const only = await build(earning, { accounts });
  assert.deepEqual(
    only.dashboard.months.map((row) => [row.currency, row.income]),
    [["", 0]],
  );
  assert.deepEqual(
    only.dashboard.forecasts.map((row) => [row.currency, row.asOf]),
    [["INR", ""]],
  );
  assert.deepEqual(only.review.meta.pendingAbsoluteAmount, {});
});

function assertCharge(data, currency, charged) {
  const record = data.dashboard.transactions.find((row) => row.currency === currency);
  assert.equal(record.amount, Math.abs(charged));
  assert.equal(record.signedExpense, charged);
  const month = data.dashboard.months.find((row) => row.currency === currency);
  assert.equal(month.total, charged);
  assert.equal(round(month.categories.reduce((sum, row) => sum + row.amount, 0)), charged);
  assert.equal(round(month.daily.reduce((sum, row) => sum + row.amount, 0)), charged);
  const review = data.review.transactions.find((row) => row.currency === currency);
  assert.equal(review.amount, Math.abs(charged));
  assert.equal(review.signedAmount, charged);
  assert.equal(data.review.meta.pendingNetAmount[currency], charged);
  assert.equal(data.review.meta.pendingAbsoluteAmount[currency], Math.abs(charged));
}

test("foreign multi-line charges and refunds keep the charged amount and Review sums", async () => {
  for (const sign of [1, -1]) {
    const data = await build(purchase("INR", sign));
    const costs = data.dashboard.transactions[0].postings.slice(0, 3).map((row) => row.cost);
    assert.equal(round(costs.reduce((sum, value) => sum + value, 0)), sign * 250);
    assertCharge(data, "INR", sign * 250);
  }
});

test("charged amounts net all funding postings and same-currency non-expense allocations", async () => {
  const postings = purchase()
    .slice(0, 3)
    .concat([
      posting("Expenses:Food", 2, "INR"),
      posting("Friend", 3, "INR"),
      posting("Pocket", -120, "INR"),
      posting("Reserve", -135, "INR"),
    ]);
  assertCharge(
    await build(postings, { accounts: { Reserve: { kind: "bank", currency: "INR" } } }),
    "INR",
    252,
  );
});

test("separately funded currencies retain their own charge and allocations", async () => {
  const postings = [
    ...["Food", "Software", "Other"].map((category, index) =>
      posting(`Expenses:${category}`, 1, "USD", cost(["0.83", "0.83", "0.84"][index], "GBP")),
    ),
    ...["Food", "Software", "Other"].map((category, index) =>
      posting(`Expenses:${category}`, 1, "CHF", cost(["1.00", "1.00", "1.01"][index], "EUR")),
    ),
    posting("Pocket", -2.5, "GBP"),
    posting("Travel", -3.01, "EUR"),
  ];
  const data = await build(postings, {
    accounts: {
      Pocket: { kind: "card", currency: "GBP" },
      Travel: { kind: "card", currency: "EUR" },
    },
  });
  assertCharge(data, "GBP", 2.5);
  assertCharge(data, "EUR", 3.01);
  assert.equal(data.dashboard.transactions.length, 2);
  assert.equal(data.review.transactions.length, 2);
  assert.deepEqual(
    data.dashboard.transactions.map((row) => [row.id, row.storeId]),
    [
      ["0000000000000001-EUR", "0000000000000001"],
      ["0000000000000001-GBP", "0000000000000001"],
    ],
  );
  assert.equal(data.dashboard.transactions.flatMap((row) => row.postings).length, postings.length);
  assert.deepEqual(
    balanceAccounts(data.dashboard.transactions, "2026-10-31", data.dashboard.meta.accounts).map(
      (row) => [row.account, row.currency, row.balance],
    ),
    [
      ["Pocket", "GBP", -2.5],
      ["Travel", "EUR", -3.01],
    ],
  );
});

test("foreign forecast commitments and recurring shares allocate the actual charge", async () => {
  const rule = store.rule({
    id: "0000000000000002",
    date: "2026-11-01",
    description: "Fictional foreign commitment",
    postings: [
      posting("Expenses:Food", 1, "USD", cost("83.33", "INR")),
      posting("Expenses:Software", 1, "USD", cost("83.34", "INR")),
      posting("Pocket", -166.67, "INR"),
    ],
  });
  const data = await build(purchase(), { rules: [rule] });
  assertCharge(data, "INR", 250);
  assert.equal(data.dashboard.months[0].recurring, 166.67);
  assert.equal(data.dashboard.forecast.months[0].committed, 166.67);
  assert.equal(data.dashboard.forecast.items[0].amount, 166.67);
});

test("a single-line USD subscription keeps the amount charged to its INR card", async () => {
  const data = await build([
    posting("Expenses:Software", 1, "USD", { amount: "90.00", commodity: "INR", per: "total" }),
    posting("Pocket", -90, "INR"),
  ]);
  assertCharge(data, "INR", 90);
  assert.deepEqual(
    data.dashboard.transactions[0].postings.map((p) => [p.amount, p.currency]),
    [
      [1, "USD"],
      [-90, "INR"],
    ],
  );
});
