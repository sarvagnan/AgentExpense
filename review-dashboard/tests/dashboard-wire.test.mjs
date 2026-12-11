import "./test-isolation.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { sourceApplication, temporaryDirectory } from "./test-isolation.mjs";
import {
  DASHBOARD_WIRE_VERSION,
  packDashboard,
  unpackDashboard,
} from "../scripts/dashboard-wire.mjs";

const buildDashboardScript = fileURLToPath(
  new URL("../scripts/build-dashboard-data.mjs", import.meta.url),
);

async function buildFixtureDashboard(name) {
  const out = await temporaryDirectory(`wire-fixture-${name}-`);
  const ledger = join(sourceApplication, "fixtures/ledgers", name);
  const run = spawnSync(process.execPath, [buildDashboardScript], {
    env: { ...process.env, LEDGER_DIR: ledger, DASHBOARD_DATA_DIR: out },
    encoding: "utf8",
  });
  assert.equal(run.status, 0, `${name}: ${run.stderr}`);
  return JSON.parse(await readFile(join(out, "app/data/dashboard.json"), "utf8"));
}

test("packDashboard / unpackDashboard round-trips losslessly across all fixtures", async () => {
  for (const name of ["asha", "sam", "jordan", "empty"]) {
    const canonical = await buildFixtureDashboard(name);
    const packed = packDashboard(canonical);
    assert.equal(packed.v, DASHBOARD_WIRE_VERSION, `${name}: wire version`);
    assert.equal(Object.hasOwn(packed, "months"), false, `${name}: months omitted`);
    assert.equal(Object.hasOwn(packed, "monthOverrides"), false, `${name}: no month overrides`);
    assert.equal(Object.hasOwn(packed, "forecast"), false, `${name}: duplicate forecast omitted`);
    assert.equal(
      Object.hasOwn(packed, "reimbursementGroups"),
      false,
      `${name}: reimbursementGroups omitted`,
    );
    assert.equal(
      Object.hasOwn(packed.meta, "currencyMinorUnits"),
      false,
      `${name}: default currencyMinorUnits omitted`,
    );
    const overrideCount = packed.transactions.filter((tx) => tx[4]?.ov).length;
    assert.equal(overrideCount, 0, `${name}: zero per-transaction overrides`);

    const serialized = JSON.stringify(packed);
    assert.ok(
      serialized.length < JSON.stringify(canonical).length,
      `${name}: wire JSON is smaller than canonical JSON`,
    );
    for (const tx of canonical.transactions) {
      assert.ok(serialized.includes(tx.id), `${name}: entry id ${tx.id} stays plain in wire JSON`);
    }

    const wire = JSON.parse(serialized);
    const unpacked = unpackDashboard(wire);
    assert.deepStrictEqual(unpacked, canonical, `${name}: lossless round-trip`);
  }
});

test("unpackDashboard passes canonical and non-v2 payloads through unchanged", async () => {
  const canonical = await buildFixtureDashboard("empty");
  assert.equal(unpackDashboard(canonical), canonical);
  assert.equal(unpackDashboard(null), null);
  assert.equal(unpackDashboard(undefined), undefined);

  const legacy = { v: 1, transactions: [{ id: "abc" }] };
  assert.equal(unpackDashboard(legacy), legacy);

  const nonDashboard = { fictional: "dashboard" };
  assert.equal(packDashboard(nonDashboard), nonDashboard);
});

test("packDashboard / unpackDashboard preserves edge cases and override safety nets", async () => {
  const base = await buildFixtureDashboard("asha");
  const mutated = structuredClone(base);

  // 1. Custom currencyMinorUnits & non-default forecast & unknown top-level key
  mutated.meta.currencyMinorUnits = { ...mutated.meta.currencyMinorUnits, XTS: 4 };
  mutated.forecast = { ...mutated.forecast, asOf: "2026-10-31" };
  mutated.extraCustomField = { preserved: true };

  // 2. Divergent derived fields on transactions (originalDate, custom posting label, storeId, Bank import, points)
  mutated.transactions[0].originalDate = "2026-05-31";
  mutated.transactions[0].postings[0].label = "Custom Overridden Label";
  mutated.transactions[1].storeId = "split-store-id";
  mutated.transactions[1].sourceKind = "Bank import";
  mutated.transactions[1].status = "Pending";
  mutated.transactions[1].originalAmount = "12.50 USD";

  // 3. Single month divergence -> monthOverrides safety net
  mutated.months[0].recurring = 12345.67;

  const packed = packDashboard(mutated);
  assert.equal(packed.v, DASHBOARD_WIRE_VERSION);
  assert.ok(Object.hasOwn(packed.meta, "currencyMinorUnits"), "custom minor units retained");
  assert.ok(Object.hasOwn(packed, "forecast"), "divergent forecast retained");
  assert.ok(Object.hasOwn(packed, "monthOverrides"), "single divergent month uses monthOverrides");
  assert.equal(Object.hasOwn(packed, "months"), false, "full months array still omitted");

  const unpacked = unpackDashboard(JSON.parse(JSON.stringify(packed)));
  assert.deepStrictEqual(unpacked, mutated);

  // 4. Mismatched months array length -> full months fallback safety net
  const truncatedMonths = structuredClone(base);
  truncatedMonths.months.pop();
  const packedTrunc = packDashboard(truncatedMonths);
  assert.ok(Object.hasOwn(packedTrunc, "months"), "mismatched length falls back to months");
  assert.deepStrictEqual(unpackDashboard(JSON.parse(JSON.stringify(packedTrunc))), truncatedMonths);
});

test("packDashboard / unpackDashboard handles synthetic multi-currency, points, and transfer subtypes", () => {
  const canonical = {
    meta: {
      currencyMinorUnits: { USD: 2, EUR: 2 },
      ledger: { id: "synthetic", name: "Synthetic", defaultCurrency: "USD", extensions: {} },
      accounts: {
        "Assets:Bank:Main": { kind: "bank", currency: "USD", label: "Main Bank" },
        "Liabilities:Card:Blue": { kind: "card", currency: "USD", label: "Blue Card" },
        "Assets:Wallet:Transit": { kind: "wallet", currency: "USD", label: "Transit" },
        "Assets:People:Alex": { kind: "person", currency: "USD", label: "Alex" },
        "Assets:Invest:Fund": { kind: "investment", currency: "FUND", label: "Index Fund" },
        "Assets:Points:Miles": { kind: "points", currency: "MILES", label: "Miles" },
      },
      extensions: [],
      generatedAt: "2026-10-15T00:00:00.000Z",
      today: "2026-10-15",
      defaultMonth: "2026-10",
      firstMonth: "2026-09",
      lastMonth: "2026-10",
      transactionCount: 5,
    },
    months: [],
    forecast: { currency: "USD", recurringAccounts: [] },
    forecasts: [{ currency: "USD", recurringAccounts: [] }],
    prices: [],
    reimbursementGroups: [],
    confirmedBalances: [],
    cardStatements: [],
    transactions: [
      {
        id: "tx-card-pay",
        provenance: null,
        sequence: 0,
        currency: "USD",
        date: "2026-09-10",
        originalDate: "2026-09-10",
        month: "2026-09",
        status: "Cleared",
        description: "Pay Blue Card",
        kind: "Transfer",
        displayType: "Card payment",
        amount: 200,
        signedExpense: 0,
        category: "Transfers",
        ledgerAccount: "Liabilities:Card:Blue",
        paymentAccount: "Assets:Bank:Main",
        paymentLabel: "Main Bank",
        reimbursementGroup: "",
        reimbursementLabel: "",
        reimbursementParty: "",
        reimbursementAmount: 0,
        sources: [],
        source: "Derived ledger entry",
        sourceKind: "Derived",
        sourceReference: "",
        classification: "",
        originalAmount: "",
        fuelLog: null,
        postings: [
          { account: "Liabilities:Card:Blue", amount: 200, currency: "USD", label: "Blue Card" },
          { account: "Assets:Bank:Main", amount: -200, currency: "USD", label: "Main Bank" },
        ],
        extensions: {},
      },
      {
        id: "tx-topup",
        provenance: null,
        sequence: 1,
        currency: "USD",
        date: "2026-09-12",
        originalDate: "2026-09-12",
        month: "2026-09",
        status: "Cleared",
        description: "Wallet top-up",
        kind: "Transfer",
        displayType: "Balance top-up",
        amount: 50,
        signedExpense: 0,
        category: "Transfers",
        ledgerAccount: "Assets:Wallet:Transit",
        paymentAccount: "Liabilities:Card:Blue",
        paymentLabel: "Blue Card",
        reimbursementGroup: "",
        reimbursementLabel: "",
        reimbursementParty: "",
        reimbursementAmount: 0,
        sources: ["Bills/2026-09-12/receipt.pdf"],
        source: "Bills/2026-09-12/receipt.pdf",
        sourceKind: "Receipt",
        sourceReference: "",
        classification: "",
        originalAmount: "",
        fuelLog: null,
        postings: [
          { account: "Assets:Wallet:Transit", amount: 50, currency: "USD", label: "Transit" },
          { account: "Liabilities:Card:Blue", amount: -50, currency: "USD", label: "Blue Card" },
        ],
        extensions: {},
      },
      {
        id: "tx-points-expired",
        provenance: null,
        sequence: 2,
        currency: "MILES",
        date: "2026-09-20",
        originalDate: "2026-09-20",
        month: "2026-09",
        status: "Cleared",
        description: "Points expired",
        kind: "Points",
        displayType: "Points expired",
        amount: 100,
        signedExpense: 0,
        category: "Points",
        ledgerAccount: "Assets:Points:Miles",
        paymentAccount: "Assets:Points:Miles",
        paymentLabel: "Miles",
        reimbursementGroup: "",
        reimbursementLabel: "",
        reimbursementParty: "",
        reimbursementAmount: 0,
        sources: [],
        source: "Derived ledger entry",
        sourceKind: "Derived",
        sourceReference: "",
        classification: "",
        originalAmount: "",
        fuelLog: null,
        postings: [
          {
            account: "Assets:Points:Miles",
            amount: -100,
            currency: "MILES",
            points: true,
            label: "Miles",
          },
          {
            account: "Expenses:Points Expired",
            amount: 100,
            currency: "MILES",
            points: true,
            label: "Expenses · Points Expired",
          },
        ],
        extensions: {},
      },
      {
        id: "tx-fx-expense",
        provenance: null,
        sequence: 3,
        currency: "USD",
        date: "2026-10-03",
        originalDate: "2026-10-03",
        month: "2026-10",
        status: "Pending",
        description: "Euro hotel",
        kind: "Expense",
        displayType: "Expense",
        amount: 112.4,
        signedExpense: 112.4,
        category: "Travel",
        ledgerAccount: "Expenses:Travel",
        paymentAccount: "Liabilities:Card:Blue",
        paymentLabel: "Blue Card",
        reimbursementGroup: "",
        reimbursementLabel: "",
        reimbursementParty: "",
        reimbursementAmount: 0,
        sources: ["Bills/2026-10-03/hotel.pdf", "Bills/2026-10-28/statement.pdf"],
        source: "Bills/2026-10-03/hotel.pdf",
        sourceKind: "Statement",
        sourceReference: "ROW-42",
        classification: "",
        originalAmount: "100.00 EUR",
        fuelLog: null,
        postings: [
          {
            account: "Expenses:Travel",
            amount: 100,
            currency: "EUR",
            costCurrency: "USD",
            cost: 112.4,
            label: "Expenses · Travel",
          },
          { account: "Liabilities:Card:Blue", amount: -112.4, currency: "USD", label: "Blue Card" },
        ],
        extensions: {},
      },
      {
        id: "tx-refund",
        provenance: null,
        sequence: 4,
        currency: "USD",
        date: "2026-10-05",
        originalDate: "2026-10-05",
        month: "2026-10",
        status: "Cleared",
        description: "Hotel partial refund",
        kind: "Refund",
        displayType: "Refund",
        amount: 20,
        signedExpense: -20,
        category: "Travel",
        ledgerAccount: "Expenses:Travel",
        paymentAccount: "Liabilities:Card:Blue",
        paymentLabel: "Blue Card",
        reimbursementGroup: "",
        reimbursementLabel: "",
        reimbursementParty: "",
        reimbursementAmount: 0,
        sources: [],
        source: "Derived ledger entry",
        sourceKind: "Derived",
        sourceReference: "",
        classification: "",
        originalAmount: "",
        fuelLog: null,
        postings: [
          { account: "Expenses:Travel", amount: -20, currency: "USD", label: "Expenses · Travel" },
          { account: "Liabilities:Card:Blue", amount: 20, currency: "USD", label: "Blue Card" },
        ],
        extensions: {},
      },
    ],
  };

  // Populate canonical months via unpack of an empty-months wire? No, build canonical months directly:
  const packed = packDashboard(canonical);
  assert.equal(
    packed.transactions.filter((tx) => tx[4]?.ov).length,
    0,
    "all synthetic transaction subtypes hydrate cleanly with zero overrides",
  );
  const unpacked = unpackDashboard(JSON.parse(JSON.stringify(packed)));
  assert.deepStrictEqual(unpacked, canonical);
});

test("packDashboard with trustCanonical preserves fuelLog.confirmed=false when raw classification had extra spaces", () => {
  // build-dashboard-data tests FUEL_MATCH_RE on raw classification ("user-confirmed match from fuel   log" -> false)
  // while storing compact(classification) ("user-confirmed match from fuel log").
  const rawClassification = "user-confirmed match from fuel   log";
  const compactedClassification = rawClassification.replace(/\s+/g, " ").trim();
  const canonical = {
    meta: {
      ledger: {
        name: "Fuel Space Fixture",
        defaultCurrency: "USD",
        locale: "en-US",
        extensions: [{ name: "fuel" }],
        modules: {},
      },
      accounts: {
        "Expenses:Transport:Fuel": { kind: "", label: "Fuel", currency: "USD" },
        "Assets:Bank:Checking": { kind: "bank", label: "Checking", currency: "USD" },
      },
      currencyMinorUnits: { USD: 2 },
    },
    transactions: [
      {
        id: "tx-fuel-extra-spaces",
        provenance: null,
        sequence: 0,
        currency: "USD",
        date: "2026-10-01",
        originalDate: "2026-10-01",
        month: "2026-10",
        status: "Cleared",
        description: "Station fill-up",
        kind: "Expense",
        displayType: "Expense",
        amount: 50,
        signedExpense: 50,
        category: "Transport",
        ledgerAccount: "Expenses:Transport:Fuel",
        paymentAccount: "Assets:Bank:Checking",
        paymentLabel: "Checking",
        reimbursementGroup: "",
        reimbursementLabel: "",
        reimbursementParty: "",
        reimbursementAmount: 0,
        sources: [],
        source: "Derived ledger entry",
        sourceKind: "Derived",
        sourceReference: "",
        classification: compactedClassification,
        originalAmount: "",
        fuelLog: {
          litres: 10,
          tripKm: 180,
          confirmed: false,
        },
        postings: [
          {
            account: "Expenses:Transport:Fuel",
            amount: 50,
            currency: "USD",
            label: "Expenses · Transport · Fuel",
          },
          {
            account: "Assets:Bank:Checking",
            amount: -50,
            currency: "USD",
            label: "Checking",
          },
        ],
        extensions: {
          fuel: { litres: "10", "trip-km": "180" },
        },
      },
    ],
  };

  const packed = packDashboard(canonical, { trustCanonical: true });
  const unpacked = unpackDashboard(JSON.parse(JSON.stringify(packed)));
  assert.equal(unpacked.transactions[0].fuelLog.confirmed, false);
  assert.deepStrictEqual(unpacked.transactions[0].fuelLog, canonical.transactions[0].fuelLog);
});
