import { test } from "node:test";
import assert from "node:assert/strict";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createTestServer } from "./test-isolation.mjs";
import { loadPublishedData } from "./load-data.mjs";

const EXIT = "Agent exited 1; output withheld",
  QUESTION =
    "Update the rule from this payment? Amount from 499 INR to 549 INR. Date from 2026-03-05 to 2026-03-15.";
/** Its own entry, because one of the fictional ledgers has none. */
const BOUGHT = {
  id: "b".repeat(16),
  currency: "INR",
  date: "2026-03-15",
  originalDate: "2026-03-15",
  month: "2026-03",
  status: "Cleared",
  description: "Garden seeds",
  kind: "Expense",
  displayType: "Expense",
  amount: 549,
  signedExpense: 549,
  category: "Garden",
  ledgerAccount: "Expenses:Garden",
  paymentAccount: "Assets:Cash",
  paymentLabel: "Cash",
  reimbursementGroup: "",
  reimbursementLabel: "",
  reimbursementParty: "",
  reimbursementAmount: 0,
  sources: [],
  source: "",
  sourceKind: "User confirmed",
  sourceReference: "",
  classification: "",
  originalAmount: "",
  notes: [],
  references: [],
  fuelLog: null,
  postings: [
    { account: "Expenses:Garden", amount: 549, currency: "INR", label: "Garden" },
    { account: "Assets:Cash", amount: -549, currency: "INR", label: "Cash" },
  ],
  extensions: {},
};

test("Just added, Fix in words and entry details hide exit codes and write rule questions as Queue does", async () => {
  const server = await createTestServer();
  try {
    const data = await loadPublishedData(server);
    data.dashboard.meta.ledger.locale = "en-IN";
    (await server.ssrLoadModule("/app/data.ts")).setData(data);
    const { AddResults } = await server.ssrLoadModule("/app/live/add-results.tsx"),
      { WordsDetail } = await server.ssrLoadModule("/app/fix-in-words.tsx"),
      { TransactionDetails } = await server.ssrLoadModule("/app/dashboard.tsx");
    const draft = (values) => ({
      id: "a".repeat(32),
      text: "Garden seeds",
      created_at: "2026-03-15T10:00:00+05:30",
      files: [],
      questions: [],
      ...values,
    });
    const added = (values) =>
      renderToStaticMarkup(
        createElement(AddResults, {
          live: { drafts: [], statements: [], online: false },
          rows: [{ id: "a".repeat(32), type: "draft", value: draft(values) }],
        }),
      );
    const words = (error) =>
      renderToStaticMarkup(
        createElement(WordsDetail, {
          draft: draft({ state: "failed", error, words: { state: "failed", exchange: [] } }),
          onAction: async () => {},
          onSaved() {},
          onDiscard: async () => {},
          blocked: false,
        }),
      );
    const failed = added({ state: "failed", error: EXIT });
    assert.match(failed, /Your words and files are kept\./);
    assert.doesNotMatch(failed, />More</);
    assert.match(added({ state: "failed", error: "The amount is missing" }), />More</);
    // Until the page reads the item again, it does not know whether an agent works on it.
    assert.match(added({ state: "editing" }), />Sent\. You can keep adding\.</);
    assert.match(added({ state: "queued", usual_payment: {} }), /It is being saved\./);
    assert.match(added({ state: "queued" }), /The agent is working on it\./);
    assert.doesNotMatch(words(EXIT), /exited/);
    assert.match(words("The amount is missing"), /The amount is missing/);

    const details = renderToStaticMarkup(
      createElement(TransactionDetails, {
        transaction: {
          ...BOUGHT,
          provenance: {
            text: "Garden seeds",
            time: "2026-03-15T10:00:00+05:30",
            savedAt: null,
            models: [],
            doubts: [],
            questions: [{ question: QUESTION, answer: "Yes" }],
          },
        },
        onClose() {},
      }),
    );
    const { OpeningGap } = await server.ssrLoadModule("/app/live/statement-detail.tsx"),
      entry = { id: "e1", date: "2026-10-01", description: "Interest", amount: "75.00" },
      gap = (values) =>
        renderToStaticMarkup(
          createElement(OpeningGap, {
            gap: {
              statement: "14575.00",
              ledger: "14500.00",
              difference: "75.00",
              currency: "INR",
              start: "2026-10-01",
              entry: null,
              ...values,
            },
          }),
        ).replace(/<[^>]+>/g, "");
    assert.match(gap(), /differ by ₹75\.00.*opens at ₹14,575\.00.*has ₹14,500\.00 before/);
    assert.match(gap(), /Add or correct what is missing/);
    assert.match(
      gap({ entry: { ...entry, move_to: "2026-09-30" } }),
      /Interest \(₹75\.00.*counts it before this statement\. Change its date to .*30/,
    );
    assert.match(
      gap({ entry: { ...entry, move_to: "2026-10-02" } }),
      /counts it in this statement/,
    );

    for (const html of [
      added({ state: "question", questions: [{ question: QUESTION, answer: null }] }),
      details,
    ]) {
      assert.match(html, /Amount from ₹499\.00 to ₹549\.00\. Date from /);
      assert.doesNotMatch(html, /2026-03-05|499 INR/);
    }
  } finally {
    await server.close();
  }
});
