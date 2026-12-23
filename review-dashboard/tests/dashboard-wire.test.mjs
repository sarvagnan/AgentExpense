import assert from "node:assert/strict";
import { test } from "node:test";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { brotliDecompressSync, gunzipSync } from "node:zlib";
import { DASHBOARD_WIRE_VERSION, unpackDashboard } from "../scripts/dashboard-wire.mjs";
import { sourceApplication, temporaryDirectory } from "./test-isolation.mjs";
import { buildData, writeLedger } from "./build-data.mjs";
import * as store from "./store-fixtures.mjs";

// The core writes both the complete document and the one the browser fetches; the browser must get
// the complete one back.
async function check(ledger, options) {
  const output = await temporaryDirectory("dashboard-wire-");
  const { dashboard } = await buildData(ledger, { ...options, output });
  const published = (suffix) => readFile(join(output, "public/data", `dashboard.json.${suffix}`));
  const text = gunzipSync(await published("gz")).toString("utf8");
  assert.equal(brotliDecompressSync(await published("br")).toString("utf8"), text);
  const wire = JSON.parse(text);
  assert.equal(wire.v, DASHBOARD_WIRE_VERSION);
  for (const name of ["months", "forecast", "reimbursementGroups"])
    assert.equal(Object.hasOwn(wire, name), false, `${name} is worked out by the browser`);
  assert.deepStrictEqual(unpackDashboard(wire), dashboard);
  return dashboard;
}

for (const name of [
  "ledgers/asha",
  "ledgers/sam",
  "ledgers/jordan",
  "ledgers/empty",
  "page-data/ledger",
])
  test(`the browser unpacks the complete dashboard of ${name}`, async () => {
    for (const today of ["2026-10-15", "2026-11-04"])
      await check(join(sourceApplication, "fixtures", name), { today });
  });

test("halfway amounts, days that net to nothing and rows after today survive the short form", async () => {
  const [bank, savings] = ["Assets:Bank:Main", "Assets:Bank:Savings"];
  const rows = [
    ["2026-08-05", "Expenses:Food", "50.00", bank],
    ["2026-08-05", "Expenses:Food", "-50.00", bank],
    ["2026-09-10", "Expenses:Food", "-0.125", bank],
    ["2026-10-01", bank, "2500.50", "Income:Salary"],
    ["2026-10-01", "Income:Salary", "-10.10", savings],
    ["2026-10-20", "Expenses:Food", "20.00", bank],
    ["2026-11-01", "Expenses:Food", "10.00", savings],
  ];
  const ledger = await writeLedger({
    defaultCurrency: "USD",
    accounts: {
      [bank]: { kind: "bank", currency: "USD", label: "Main Bank" },
      [savings]: { kind: "bank", currency: "USD", label: "Savings" },
      "Income:Salary": {},
      "Expenses:Food": {},
    },
    entries: rows.map(([date, to, amount, from], index) =>
      store.entry({
        id: (index + 1).toString(16).padStart(16, "0"),
        date,
        postings: [
          store.posting(to, amount, "USD"),
          store.posting(from, amount.startsWith("-") ? amount.slice(1) : `-${amount}`, "USD"),
        ],
      }),
    ),
  });
  const data = await check(ledger, { today: "2026-10-15" });
  const month = (name) => data.months.find((row) => row.month === name);
  assert.equal(month("2026-09").total, -0.13);
  assert.deepEqual(month("2026-08").daily, [{ day: 5, amount: 0 }]);
  assert.equal(month("2026-10").total, 0, "Spending after today waits for its day");
});

test("a document that is not in the short form passes through unchanged", () => {
  for (const data of [null, undefined, { v: 1, transactions: [] }, { meta: {} }])
    assert.equal(unpackDashboard(data), data);
});
