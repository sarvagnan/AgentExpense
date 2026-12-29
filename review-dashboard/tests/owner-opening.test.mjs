import "./test-isolation.mjs";
import assert from "node:assert/strict";
import test from "node:test";
import * as jsx from "react/jsx-runtime";
import { minorUnits } from "../scripts/formatting.mjs";
import { hookHarness, stubImports } from "./hook-harness.mjs";

const amounts = hookHarness("../app/amount-input.ts", {
  "./data": { dashboard: { meta: { ledger: {} } } },
  "../scripts/formatting.mjs": { minorUnits },
}).exports;

test("opening balance Settings previews and submits the ledger's localized amount", async () => {
  const settings = "../app/owner-settings.tsx";
  const account = "Assets:Bank:Example";
  const view = {
    accounts: { [account]: { kind: "bank", currency: "EUR" } },
    openings: { [account]: "10.00" },
    start: "2026-01-01",
    locale: "de-DE",
    version: "fixture",
  };
  const sent = [];
  const h = hookHarness(
    settings,
    {
      ...stubImports(settings),
      "react/jsx-runtime": jsx,
      "./amount-input": amounts,
      "./data": { reloadData: async () => {} },
      "./review/api": { requestId: () => "fixture-request" },
      "./date-time": { today: () => view.start },
      "./live/api": {
        json: (method, body) => ({ method, body: JSON.stringify(body) }),
        async request(_path, options) {
          const body = JSON.parse(options.body);
          if (body.action === "view") return view;
          sent.push(body);
          return {};
        },
      },
    },
    {
      FormData: class {
        entries() {
          return Object.entries({ account, start: view.start, amount: "12,50", previous: "10.00" });
        }
      },
    },
  );
  try {
    h.render(() => h.exports.OwnerSettings({ area: "opening", onDirty() {}, dirty: false }));
    await h.settle();
    const submit = () => h.current.props.onSubmit({ preventDefault() {} });
    submit();
    await h.settle();
    assert.equal(sent.length, 0);
    submit();
    await h.settle();
    assert.equal(sent[0].amount, "12.50");
    assert.equal(sent[0].previous, "10.00");
  } finally {
    h.close();
  }
});

test("typed amounts follow the locale and refuse an ambiguous sign", () => {
  for (const [text, locale, value] of [
    ["1,00,000.00", "en-IN", "100000.00"],
    ["100,000", "en-IN", "100000"],
    ["12,50", "en-IN", null],
    ["1.840,25", "de-DE", "1840.25"],
    ["1840.25", "de-DE", null],
    ["1 234,56", "fr-FR", "1234.56"],
    ["1\u202f234,56", "fr-FR", "1234.56"],
    ["1 23,56", "fr-FR", null],
    ["\u221275", "en-GB", "-75"],
    ["1.2.3", "en-GB", null],
  ])
    assert.equal(amounts.parseAmount(text, "INR", locale).value, value, `${text} in ${locale}`);
  assert.equal(
    amounts.parseAmount("abc", "EUR", "de-DE").error,
    "Enter a number, such as 1840,25.",
  );
  for (const [stored, currency, locale, shown] of [
    ["100.00", "JPY", "de-DE", "100"],
    ["-12.50", "EUR", "de-DE", "-12,50"],
    ["1.250", "KWD", "en-GB", "1.250"],
  ]) {
    assert.equal(amounts.typedAmount(stored, currency, locale), shown);
    assert.equal(amounts.parseAmount(shown, currency, locale).error, "");
  }
  assert.equal(amounts.fullAmount("75", "EUR", "de-DE"), "75,00");
});
