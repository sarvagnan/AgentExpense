import { dashboardDataPath } from "../../scripts/dashboard-data.mjs";
import "./test-isolation.mjs";
import path from "node:path";
import { ledgerRoot } from "../../scripts/project-paths.mjs";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { execFileSync } from "node:child_process";
import { test } from "node:test";
import {
  accountGroup,
  accountActivity,
  balanceAccounts,
  holdingActivities,
  valueSeries,
} from "../app/account-balances.ts";
const transaction = (id, date, sequence, amount, currency = "INR") => ({
  id,
  date,
  sequence,
  description: id,
  postings: [{ account: "Assets:Bank:Savings Account", currency, amount }],
});
test("account balances and activity retain three-decimal currency postings", () => {
  const entries = [
    transaction("opening", "2026-09-01", 0, 1.334, "KWD"),
    transaction("purchase", "2026-09-02", 1, -0.1, "KWD"),
  ];
  const asOf = "2026-09-30";
  assert.equal(balanceAccounts(entries, asOf)[0].balance, 1.234);
  assert.deepEqual(
    accountActivity(entries, entries[0].postings[0].account, "KWD", asOf).map(
      ({ change, balance }) => [change, balance],
    ),
    [
      [1.334, 1.334],
      [-0.1, 1.234],
    ],
  );
});
test("split postings in a whole-unit currency add up before rounding", () => {
  const entries = [
    transaction("first half", "2026-09-01", 0, 0.5, "JPY"),
    transaction("second half", "2026-09-02", 1, 0.5, "JPY"),
  ];
  assert.equal(balanceAccounts(entries, "2026-09-30")[0].balance, 1);
});
test("balances include opening entries, exclude future postings and separate currencies", () => {
  const entries = [
    transaction("opening", "2026-08-01", 0, 100),
    transaction("debit", "2026-09-01", 1, -20),
    transaction("future", "2026-10-01", 2, -90),
    transaction("usd", "2026-09-01", 3, 5, "USD"),
  ];
  const balances = balanceAccounts(entries, "2026-09-30");
  assert.equal(balances.find((row) => row.currency === "INR").balance, 80);
  assert.equal(balances.find((row) => row.currency === "USD").balance, 5);
  assert.equal(balanceAccounts(entries, "2026-07-31").length, 0);
});
test("running balances retain earlier history and stable same-day order; repeated postings aggregate once", () => {
  const entries = [
    transaction("late", "2026-09-02", 3, -10),
    transaction("early", "2026-09-02", 2, 0.1),
    transaction("opening", "2026-08-01", 1, 100),
  ];
  entries[1].postings.push({
    account: "Assets:Bank:Savings Account",
    currency: "INR",
    amount: 0.2,
  });
  assert.deepEqual(
    accountActivity(entries, "Assets:Bank:Savings Account", "INR", "2026-09-02").map((row) => [
      row.entry.id,
      row.balance,
    ]),
    [
      ["opening", 100],
      ["early", 100.3],
      ["late", 90.3],
    ],
  );
});
test("holding activity preserves each entry occurrence and infers cost across dates and commodities", () => {
  const funds = [
    { account: "Broker", currency: "ALPHA" },
    { account: "Broker", currency: "BETA" },
    { account: "Savings", currency: "GAMMA" },
  ];
  const purchase = {
    ...transaction("purchase", "2026-08-01", 1),
    postings: [
      { ...funds[0], amount: 2, cost: 30 },
      { ...funds[2], amount: 1, cost: 10, costCurrency: "USD" },
      { ...funds[0], amount: 1, cost: 15 },
      { ...funds[1], amount: 1, cost: 20 },
    ],
  };
  const entries = [
    {
      ...transaction("future", "2026-09-01", 3),
      postings: [{ ...funds[1], amount: 5, cost: 100, costCurrency: "EUR" }],
    },
    {
      ...transaction("sale", "2026-08-01", 2),
      postings: [{ ...funds[0], amount: -2, costCurrency: "INR" }],
    },
    transaction("unrelated", "2026-07-31", 0, 15),
    purchase,
    purchase,
  ];
  const asOf = "2026-08-31";
  for (const count of [0, 1, 2, 3]) {
    const selected = funds.slice(0, count);
    assert.deepEqual(
      holdingActivities(entries, selected, asOf),
      selected.map((account) => ({
        account,
        activity: accountActivity(entries, account.account, account.currency, asOf),
      })),
    );
  }
  const [alpha] = holdingActivities(entries, funds, asOf);
  assert.deepEqual(
    alpha.activity.map((row) => [row.entry.id, row.balance, row.costs]),
    [
      ["purchase", 3, { EUR: 45 }],
      ["purchase", 6, { EUR: 90 }],
      ["sale", 4, { EUR: 60 }],
    ],
  );
});
test("many holdings scan unrelated postings only once", () => {
  const funds = Array.from({ length: 40 }, (_, i) => ({ account: `Fund ${i}`, currency: "UNITS" }));
  let scans = 0;
  const expense = transaction("expense", "2026-08-01", 1, -10);
  const entries = [
    {
      ...expense,
      get postings() {
        scans++;
        return expense.postings;
      },
    },
    {
      ...transaction("purchase", "2026-08-02", 2),
      postings: funds.map((fund) => ({ ...fund, amount: 1, cost: 10, costCurrency: "INR" })),
    },
  ];
  const holdings = holdingActivities(entries, funds, "2026-08-31");
  assert.equal(holdings.length, funds.length);
  assert.ok(holdings.every(({ activity }) => activity.length === 1));
  assert.equal(scans, 1);
});
test("card liabilities and their activity use the entry date", () => {
  const purchase = {
    ...transaction("purchase", "2026-08-28", 0),
    postings: [
      { account: "Expenses:Subscriptions:Test", currency: "INR", amount: 100 },
      { account: "Liabilities:Credit Cards:Rewards Card", currency: "INR", amount: -100 },
    ],
  };
  assert.equal(balanceAccounts([purchase], "2026-08-27").length, 0);
  assert.equal(balanceAccounts([purchase], "2026-08-28")[0].balance, -100);
  assert.deepEqual(
    accountActivity([purchase], "Liabilities:Credit Cards:Rewards Card", "INR", "2026-08-28").map(
      (row) => [row.entry.date, row.date, row.change, row.balance],
    ),
    [["2026-08-28", "2026-08-28", -100, -100]],
  );
});
test("position values use the entry date", () => {
  const holdings = [
    {
      prices: {
        commodity: "FUND",
        dates: ["2026-01-30", "2026-02-01", "2026-02-02"],
        navs: [10, 11, 12],
      },
      activity: [{ entry: { date: "2026-02-01" }, balance: 2, cost: 20 }],
    },
  ];
  assert.deepEqual(valueSeries(holdings, "2026-01-30", "2026-02-02"), [
    { day: "2026-01-30", value: 0, cost: 0 },
    { day: "2026-02-01", value: 22, cost: 20 },
    { day: "2026-02-02", value: 24, cost: 20 },
  ]);
});
const position = (date, balance, cost) => ({ entry: { date }, balance, cost });
test("portfolio values use the final same-day balance after ordering transactions", () => {
  const entries = [
    transaction("sale", "2026-02-02", 3, -1, "FUND"),
    transaction("opening", "2026-01-31", 1, 2, "FUND"),
    transaction("purchase", "2026-02-02", 2, 3, "FUND"),
  ];
  entries[1].postings[0].cost = 20;
  entries[2].postings[0].cost = 40;
  const activity = accountActivity(entries, "Assets:Bank:Savings Account", "FUND", "2026-02-03");
  const prices = { commodity: "FUND", dates: ["2026-01-31", "2026-02-02"], navs: [11, 13] };
  assert.deepEqual(valueSeries([{ activity, prices }], "2026-02-01", "2026-02-03"), [
    { day: "2026-02-01", value: 22, cost: 20 },
    { day: "2026-02-02", value: 52, cost: 48 },
    { day: "2026-02-03", value: 52, cost: 48 },
  ]);
});
test("portfolio values carry sparse prices and costs across the union of NAV dates", () => {
  const holdings = [
    {
      prices: { commodity: "A", dates: ["2026-01-01", "2026-01-04"], navs: [10, 12] },
      activity: [position("2026-01-03", 2, 20), position("2026-01-06", 0, 0)],
    },
    {
      prices: { commodity: "B", dates: ["2026-01-05", "2026-01-08"], navs: [7, 8] },
      activity: [position("2026-01-01", 3, 18), position("2026-01-09", 4, 25)],
    },
    { activity: [position("2026-01-05", 1, 5)], prices: undefined },
  ];
  assert.deepEqual(valueSeries(holdings, "2026-01-02", "2026-01-07"), [
    { day: "2026-01-02", value: 0, cost: 18 },
    { day: "2026-01-04", value: 24, cost: 38 },
    { day: "2026-01-05", value: 45, cost: 43 },
    { day: "2026-01-07", value: 21, cost: 23 },
  ]);
});
test("portfolio values keep the last eligible input row even for unordered activity", () => {
  const dates = ["2026-01-01", "2026-01-02", "2026-01-03"];
  const prices = { commodity: "A", dates, navs: [2, 3, 4] };
  const activity = [position(dates[1], 2, 4), position(dates[0], 1, 2), position(dates[2], 3, 6)];
  assert.deepEqual(valueSeries([{ activity, prices }], dates[0], dates[2]), [
    { day: dates[0], value: 2, cost: 2 },
    { day: dates[1], value: 3, cost: 2 },
    { day: dates[2], value: 12, cost: 6 },
  ]);
});
test("portfolio ranges include each endpoint once and reject mixed quotes", () => {
  const dates = ["2026-01-01", "2026-01-02", "2026-01-03"];
  const prices = { commodity: "A", currency: "INR", dates, navs: [1, 2, 3] };
  const holding = { prices, activity: [] };
  assert.deepEqual(valueSeries([], dates[0], dates[0]), [{ day: dates[0], value: 0, cost: 0 }]);
  assert.deepEqual(valueSeries([holding], dates[2], dates[0]), [
    { day: dates[0], value: 0, cost: 0 },
    { day: dates[2], value: 0, cost: 0 },
  ]);
  assert.throws(
    () =>
      valueSeries(
        [holding, { prices: { ...prices, currency: "USD" }, activity: [] }],
        dates[0],
        dates[2],
      ),
    /one quote currency/,
  );
});
test("every selected account balance reconciles to hledger at historical and current cutoffs", () => {
  const data = JSON.parse(readFileSync(dashboardDataPath("app/data/dashboard.json"), "utf8"));
  const ledger = path.join(ledgerRoot(), "expense_ledger.ledger");
  for (const asOf of [...new Set(data.transactions.map((row) => row.date))]) {
    const end = new Date(Date.parse(asOf) + 86400000).toISOString().slice(0, 10);
    for (const row of balanceAccounts(data.transactions, asOf)) {
      const exact = "^" + row.account.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "$";
      const output = execFileSync(
        process.env.HLEDGER_BIN || "hledger",
        [
          "-f",
          ledger,
          "balance",
          `acct:${exact}`,
          "-e",
          end,
          "--flat",
          "--no-total",
          "-O",
          "json",
          "--empty",
        ],
        { encoding: "utf8" },
      ).trim();
      const amounts = JSON.parse(output)[0].flatMap((account) => account[3]);
      const commodity = amounts.filter((amount) => amount.acommodity === row.currency);
      assert.ok(commodity.length, `${row.account} retains commodity ${row.currency}`);
      const scale = Math.max(...commodity.map((amount) => amount.aquantity.decimalPlaces));
      const expected =
        commodity.reduce(
          (sum, amount) =>
            sum +
            Number(amount.aquantity.decimalMantissa) *
              10 ** (scale - amount.aquantity.decimalPlaces),
          0,
        ) /
        10 ** scale;
      assert.equal(row.balance, expected, `${row.account} at ${asOf}`);
      assert.equal(
        accountActivity(data.transactions, row.account, row.currency, asOf).at(-1).balance,
        expected,
      );
    }
  }
});

test("all account groups follow kinds rather than account path grammar", () => {
  const accounts = {
    Vault: { kind: "bank" },
    Plastic: { kind: "card" },
    Stored: { kind: "wallet" },
    Units: { kind: "investment" },
    Friend: { kind: "person" },
    Borrowed: { kind: "loan" },
    Pocket: { kind: "cash" },
  };
  for (const [account, group] of Object.entries({
    Vault: "Banks",
    Plastic: "Credit cards",
    Stored: "Prepaid",
    Units: "Investments",
    Friend: "People",
    Borrowed: "Loans",
    Pocket: "Cash",
  }))
    assert.equal(accountGroup(account, accounts), group);
  assert.equal(accountGroup("Assets:Wallets:Unknown", accounts), "Other accounts");
});
