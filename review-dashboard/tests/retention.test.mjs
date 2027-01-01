import "./test-isolation.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import ts from "typescript";
import { apiClient, hookHarness, stubImports } from "./hook-harness.mjs";

test("the inspector gives Delete controls a different React key for each entry", () => {
  const file = new URL("../app/dashboard.tsx", import.meta.url);
  const source = ts.createSourceFile(
    file.pathname,
    readFileSync(file, "utf8"),
    ts.ScriptTarget.Latest,
  );
  const components = [];
  function visit(node) {
    if (ts.isJsxSelfClosingElement(node) && node.tagName.getText(source) === "DeleteEntry")
      components.push(node);
    ts.forEachChild(node, visit);
  }
  visit(source);
  assert.equal(components.length, 1);
  const key = components[0].attributes.properties.find(
    (attribute) => ts.isJsxAttribute(attribute) && attribute.name.getText(source) === "key",
  );
  assert.equal(key?.initializer?.expression?.getText(source), "transaction.id");
});

const resultsFile = "../app/live/add-results.tsx";
const draftsFile = "../app/live/drafts.tsx";
test("Discard suppresses later result GETs and stale list rows", async () => {
  let fetched = 0;
  const d = {
    id: "a".repeat(32),
    text: "Fictional item",
    state: "editing",
    questions: [],
    trashed_at: "2026-11-04T00:00:00Z",
  };
  const run = (removed) => {
    const h = hookHarness(resultsFile, {
      ...stubImports(resultsFile),
      "react/jsx-runtime": {},
      "./api": {
        isRemoved: () => removed,
        isStopped: () => false,
        api: {
          get: async () => {
            fetched++;
            throw Error("GET 404 after Discard");
          },
        },
      },
      "./add-visit": { readVisit: () => [{ id: d.id, type: "draft" }] },
    });
    try {
      return h.render((m) =>
        m.useAddResults({
          drafts: [removed ? { ...d, trashed_at: null } : d],
          statements: [],
        }),
      );
    } finally {
      h.close();
    }
  };
  assert.equal(run(false).length, 0);
  assert.equal(run(true).length, 0);
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(
    fetched,
    0,
    "Discard must stop all subsequent result polling, including a stale list response",
  );
});
test("Queue groups omit added items, order worker before FIFO, and preserve Saved for later", () => {
  const { exports } = hookHarness(draftsFile, {
    ...stubImports(draftsFile),
    "react/jsx-runtime": {},
  });
  const base = {
    created_at: "2026-11-01T00:00:00Z",
    queued_at: "2026-11-01T00:00:00Z",
    files: [],
    text: "Fictional item",
  };
  const groups = exports.queueGroups([
    { ...base, id: "a", state: "added" },
    { ...base, id: "b", state: "editing" },
    { ...base, id: "c", state: "question" },
    { ...base, id: "d", state: "queued" },
    { ...base, id: "e", state: "working" },
    { ...base, id: "f", state: "queued", queued_at: "2026-11-01T01:00:00Z" },
  ]);
  assert.equal(
    JSON.stringify(groups.map((g) => [g.name, g.items.map((d) => d.id)])),
    JSON.stringify([
      ["Needs you", ["c"]],
      ["In progress", ["e", "d", "f"]],
      ["Saved for later", ["b"]],
    ]),
  );
});
test("Discard fences late reads and autosaves at the API boundary", async () => {
  let reads = 0,
    writes = 0,
    release;
  const { exports } = apiClient(async (_path, options) => {
    if (options.method === "DELETE") {
      writes++;
      return new Response(null, { status: 204 });
    }
    reads++;
    return new Promise((resolve) => {
      release = () =>
        resolve(
          new Response(
            JSON.stringify({
              id: "f".repeat(32),
              state: "editing",
              text: "Stale words",
              files: [],
            }),
          ),
        );
    });
  });
  const id = "f".repeat(32),
    pending = exports.api.get(id);
  await exports.api.discard(id);
  await assert.rejects(
    exports.api.edit(id, "Late words", null),
    (error) => error.name === "AbortError",
  );
  assert.ok((await exports.api.get(id)).trashed_at);
  release();
  assert.ok((await pending).trashed_at);
  assert.equal(reads, 1, "No later result read reaches the removed record");
  assert.equal(writes, 1, "No later autosave reaches the removed record");
});
test("Just added follows the actual ledger after Delete and Restore", () => {
  const run = (transactions) => {
    const id = "e".repeat(32),
      entryId = "a".repeat(16),
      d = {
        id,
        state: "added",
        text: "Fictional payment",
        questions: [],
        result: { outcome: "ready", entry_id: entryId },
      };
    const h = hookHarness(resultsFile, {
      ...stubImports(resultsFile),
      "react/jsx-runtime": {},
      "../data": { dashboard: { transactions } },
      "./api": { isRemoved: () => false, api: { get: async () => d } },
      "./add-visit": { readVisit: () => [{ id, type: "draft" }] },
    });
    try {
      return h.render((m) => m.useAddResults({ drafts: [d], statements: [] }));
    } finally {
      h.close();
    }
  };
  assert.equal(run([]).length, 0, "A retained completion cannot display a removed ledger entry");
  assert.equal(
    run([{ storeId: "a".repeat(16) }]).length,
    1,
    "Restoring the same entry makes its result available again",
  );
});
test("Queue totals keep an explicitly typed foreign currency without conversion", () => {
  const { exports } = hookHarness(draftsFile, {
    ...stubImports(draftsFile),
    "react/jsx-runtime": {},
    "../data": {
      dashboard: {
        meta: {
          ledger: { defaultCurrency: "EUR" },
          accounts: { "Assets:Bank:Willow": { currency: "EUR" } },
        },
      },
    },
    "../../scripts/account-metadata.mjs": {
      isPointsCurrency: () => false,
      paymentAccounts: () => ({}),
    },
    "../../scripts/formatting.mjs": { isCurrency: () => true },
    "./builder": { mentionsPoints: () => false },
  });
  const pieces = {
    fields: {
      amount: { value: "12.34", source: "typed" },
      currency: { value: "GBP", source: "typed" },
      pay: { value: "Assets:Bank:Willow", source: "typed" },
    },
  };
  assert.equal(
    JSON.stringify(exports.typedAmount({ pieces })),
    JSON.stringify({ amount: 12.34, currency: "GBP" }),
  );
  pieces.fields.currency = { value: "EUR", source: "usual" };
  assert.equal(exports.typedAmount({ pieces }).currency, "EUR");
});
