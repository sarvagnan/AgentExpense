import "./test-isolation.mjs";
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  axisMoney,
  compactMoney,
  count,
  currencyNumberFormat,
  currencySymbol,
  money,
  moneyCode,
  setMoneySettings,
  units,
} from "../scripts/formatting.mjs";
import { formatCalendarDate, formatTimestamp, setDateLocale } from "../scripts/date-time.mjs";
import { sortTransactions } from "../app/transaction-sort.ts";
import { accountActivity, balanceAccounts } from "../app/account-balances.ts";
import { groupView } from "../app/account-groups.ts";
import { currentAccounts, setCurrentAccounts } from "../scripts/account-metadata.mjs";

test("formatting caches invalidate completely on setMoneySettings", (t) => {
  t.after(() => setMoneySettings());

  // Warm en-IN / INR caches (lakhLocale = true, symbol = ₹)
  setMoneySettings({ locale: "en-IN", defaultCurrency: "INR" });
  assert.equal(currencySymbol("INR"), "₹");
  assert.equal(currencySymbol("USD"), "$");
  assert.equal(money(123456.78, "INR"), "₹1,23,456.78");
  assert.equal(compactMoney(150000, "INR"), "₹1.5L");
  assert.equal(axisMoney(150000, 150000, "INR"), "₹1.5L");
  assert.equal(moneyCode(1234.5, "INR"), "1,234.50 INR");
  assert.equal(count(100000), "1,00,000");
  assert.equal(units(1234.5), "1,234.500");

  // Switch to de-DE / EUR (lakhLocale = false, different decimal/group separators & compact suffix)
  setMoneySettings({ locale: "de-DE", defaultCurrency: "EUR" });
  assert.equal(currencySymbol("EUR"), "€");
  assert.equal(money(123456.78, "EUR"), currencyNumberFormat("EUR").format(123456.78));
  assert.equal(moneyCode(1234.5, "EUR"), "1.234,50 EUR");
  assert.equal(count(100000), "100.000");
  assert.equal(units(1234.5), "1.234,500");
  assert.ok(!compactMoney(150000, "EUR").includes("L"), "lakhLocale cache must clear");
  assert.ok(!axisMoney(150000, 150000, "EUR").includes("L"), "axisMoney lakh cache must clear");

  // Switch to en-US / USD with custom minor units table
  setMoneySettings({ locale: "en-US", defaultCurrency: "USD" }, { USD: 3, EUR: 0 });
  assert.equal(currencyNumberFormat("USD").resolvedOptions().minimumFractionDigits, 3);
  assert.equal(money(12.345, "USD"), "$12.345");
  assert.equal(money(1234.5, "USD", 2), "$1,234.50");
  assert.equal(money(12.34, "EUR"), "€12");
  assert.equal(compactMoney(150000, "USD"), "$150K");
  assert.equal(axisMoney(50000, 150000, "USD"), "$50K");

  // Switch to en-GB / GBP (lowercase k suffix vs en-US uppercase K)
  setMoneySettings({ locale: "en-GB", defaultCurrency: "GBP" });
  assert.equal(money(1234.5, "GBP"), "£1,234.50");
  assert.equal(compactMoney(150000, "GBP"), "£150k");
  assert.equal(axisMoney(50000, 150000, "GBP"), "£50k");
  assert.equal(currencySymbol("USD"), "US$");
  assert.equal(money(12.34, "USD"), "US$12.34");
});

test("date-time caches invalidate completely on setDateLocale and respect option/locale overrides", (t) => {
  t.after(() => setDateLocale());

  const day = "2026-10-30";
  const month = "2026-10";
  const ts = "2026-10-30T00:30:00+05:30";

  setDateLocale("en-US");
  assert.equal(formatCalendarDate(day), "Oct 30, 2026");
  assert.equal(formatCalendarDate(day), "Oct 30, 2026"); // cache hit
  assert.equal(formatCalendarDate(day, { day: "numeric", month: "short" }), "Oct 30");
  assert.equal(formatCalendarDate(month, { month: "long", year: "numeric" }), "October 2026");
  assert.equal(formatCalendarDate(month, { month: "short", year: "numeric" }), "Oct 2026");
  // Explicit locale override does not poison default locale cache
  assert.equal(formatCalendarDate(day, undefined, "de-DE"), "30. Okt. 2026");
  assert.equal(formatCalendarDate(day), "Oct 30, 2026");

  // Switching locale must invalidate all cached calendar strings and formatters
  setDateLocale("de-DE");
  assert.equal(formatCalendarDate(day), "30. Okt. 2026");
  assert.equal(formatCalendarDate(month, { month: "long", year: "numeric" }), "Oktober 2026");
  assert.equal(formatCalendarDate(month, { month: "short", year: "numeric" }), "Okt. 2026");
  assert.equal(
    formatTimestamp(ts),
    new Date(ts).toLocaleString("de-DE", {
      day: "numeric",
      month: "short",
      year: "numeric",
      hour: "numeric",
      minute: "2-digit",
    }),
  );

  setDateLocale("en-GB");
  assert.equal(formatCalendarDate(day), "30 Oct 2026");
  assert.equal(formatCalendarDate(month, { month: "long", year: "numeric" }), "October 2026");
  // Invalid date strings match toLocaleDateString / toLocaleString rather than throwing
  assert.equal(formatCalendarDate("manual"), "Invalid Date");
  assert.equal(formatCalendarDate("manual", { month: "short" }), "Invalid Date");
  assert.equal(formatTimestamp("not-a-timestamp"), "Invalid Date");
});

test("sortTransactions matches reference localeCompare ordering across all keys and directions", () => {
  const rows = [
    {
      id: "a",
      date: "2026-10-02",
      description: "Order 10",
      category: "Food & dining",
      paymentLabel: "Blue Card",
      status: "Cleared",
      currency: "USD",
      amount: 25,
      sequence: 2,
    },
    {
      id: "b",
      date: "2026-10-02",
      description: "order 2",
      category: "food & dining",
      paymentLabel: "Alpha Bank",
      status: "Pending",
      currency: "EUR",
      amount: 100,
      sequence: 1,
    },
    {
      id: "c",
      date: "2026-09-30",
      description: "Order 2",
      category: "Travel",
      paymentLabel: "Blue Card",
      status: "Cleared",
      currency: "USD",
      amount: 10,
      sequence: 0,
    },
    {
      id: "d",
      date: "2026-10-15",
      description: "cafe",
      category: "Bills",
      paymentLabel: "Cash",
      status: "Cleared",
      currency: "USD",
      amount: 25,
      sequence: 3,
    },
    {
      id: "e",
      date: "2026-10-15",
      description: "Café",
      category: "Bills",
      paymentLabel: "Cash",
      status: "Pending",
      currency: "GBP",
      amount: 5,
      sequence: 4,
    },
  ];

  const initialOrder = rows.map((row) => row.id);
  assert.deepEqual(sortTransactions([], "amount", "asc"), []);
  const referenceSort = (items, key, direction, valueOf) => {
    const factor = direction === "asc" ? 1 : -1;
    return [...items].sort((a, b) => {
      const primary =
        key === "amount"
          ? (a.currency || "").localeCompare(b.currency || "") || a.amount - b.amount
          : String(valueOf ? valueOf(a) : a[key]).localeCompare(
              String(valueOf ? valueOf(b) : b[key]),
              "en",
              { numeric: true, sensitivity: "base" },
            );
      return factor * (primary || a.date.localeCompare(b.date) || a.sequence - b.sequence);
    });
  };

  for (const key of ["date", "description", "category", "paymentLabel", "status", "amount"]) {
    for (const dir of ["asc", "desc"]) {
      assert.deepEqual(
        sortTransactions(rows, key, dir).map((r) => r.id),
        referenceSort(rows, key, dir).map((r) => r.id),
        `${key} ${dir}`,
      );
      assert.deepEqual(
        rows.map((row) => row.id),
        initialOrder,
        "Sorting preserves the source order",
      );
      if (key !== "amount") {
        const valueOf = (r) => `${r[key]}-${r.sequence}`;
        assert.deepEqual(
          sortTransactions(rows, key, dir, valueOf).map((r) => r.id),
          referenceSort(rows, key, dir, valueOf).map((r) => r.id),
          `${key} ${dir} with valueOf`,
        );
      }
    }
  }
});

test("balanceAccounts, accountActivity, and groupView produce identical results for sorted and unsorted entries", (t) => {
  const metadata = {
    "Assets:Bank:Main": { kind: "bank", currency: "USD" },
    "Assets:Bank:Side": { kind: "bank", currency: "USD" },
    "Liabilities:Card:Blue": { kind: "card", currency: "USD" },
    "Assets:Invest:Fund": { kind: "investment", currency: "FUND" },
    "Assets:Points:Rewards": { kind: "points", currency: "PTS" },
    "Expenses:Food": {},
    "Income:Salary": {},
    "Equity:Opening Balances": {},
  };
  const previous = currentAccounts();
  setCurrentAccounts(metadata);
  t.after(() => setCurrentAccounts(previous));

  const sorted = [
    {
      id: "e0",
      date: "2026-09-30",
      sequence: 0,
      description: "Open",
      postings: [
        { account: "Assets:Bank:Main", amount: 1000, currency: "USD" },
        { account: "Assets:Bank:Main", amount: 200, currency: "EUR" },
        { account: "Assets:Points:Rewards", amount: 500, currency: "PTS" },
        { account: "Equity:Opening Balances", amount: -1000, currency: "USD" },
        { account: "Equity:Opening Balances", amount: -200, currency: "EUR" },
      ],
    },
    {
      id: "e1",
      date: "2026-10-02",
      sequence: 1,
      description: "Dinner",
      postings: [
        { account: "Expenses:Food", amount: 45.67, currency: "USD" },
        { account: "Liabilities:Card:Blue", amount: -45.67, currency: "USD" },
      ],
    },
    {
      id: "e2",
      date: "2026-10-02",
      sequence: 2,
      description: "Internal transfer",
      postings: [
        { account: "Assets:Bank:Side", amount: 150, currency: "USD" },
        { account: "Assets:Bank:Main", amount: -150, currency: "USD" },
      ],
    },
    {
      id: "e3",
      date: "2026-10-05",
      sequence: 3,
      description: "Buy fund",
      postings: [
        {
          account: "Assets:Invest:Fund",
          amount: 10.5,
          currency: "FUND",
          cost: 210,
          costCurrency: "USD",
        },
        { account: "Assets:Bank:Main", amount: -210, currency: "USD" },
      ],
    },
    {
      id: "e4",
      date: "2026-10-10",
      sequence: 4,
      description: "Sell half fund",
      postings: [
        {
          account: "Assets:Invest:Fund",
          amount: -5.25,
          currency: "FUND",
          cost: 120,
          costCurrency: "USD",
        },
        { account: "Assets:Bank:Main", amount: 120, currency: "USD" },
      ],
    },
    {
      id: "e5",
      date: "2026-11-01",
      sequence: 5,
      description: "Future",
      postings: [
        { account: "Expenses:Food", amount: 99, currency: "USD" },
        { account: "Assets:Bank:Main", amount: -99, currency: "USD" },
      ],
    },
  ];

  // Reverse/shuffle order to check that both calculations preserve ledger order
  const shuffled = [sorted[5], sorted[2], sorted[4], sorted[0], sorted[3], sorted[1]];

  assert.deepStrictEqual(
    balanceAccounts(shuffled, "2026-10-31", metadata),
    balanceAccounts(sorted, "2026-10-31", metadata),
  );
  assert.deepStrictEqual(
    accountActivity(shuffled, "Assets:Bank:Main", "USD", "2026-10-31"),
    accountActivity(sorted, "Assets:Bank:Main", "USD", "2026-10-31"),
  );
  assert.deepStrictEqual(
    accountActivity(shuffled, "Assets:Invest:Fund", "FUND", "2026-10-31"),
    accountActivity(sorted, "Assets:Invest:Fund", "FUND", "2026-10-31"),
  );
  for (const group of ["Banks", "Credit cards", "Points"]) {
    assert.deepStrictEqual(
      groupView({
        entries: shuffled,
        group,
        start: "2026-10-01",
        asOf: "2026-10-31",
        metadata,
      }),
      groupView({
        entries: sorted,
        group,
        start: "2026-10-01",
        asOf: "2026-10-31",
        metadata,
      }),
      `groupView(${group}) matches for sorted vs unsorted`,
    );
  }
});
