import { test } from "node:test";
import assert from "node:assert/strict";
import { buildLedger } from "./build-data.mjs";
import * as store from "./store-fixtures.mjs";

test("provenance publishes addition words, answers and doubts without tool payloads", async () => {
  const provenance = async (audit) =>
    (
      await buildLedger({
        accounts: { "Assets:Cash": { kind: "cash", currency: "INR" }, "Expenses:Test": {} },
        entries: ["b", "d"].map((id) => store.entry({ id: id.repeat(16) })),
        audit,
      })
    ).dashboard.transactions.map((row) => row.provenance);
  assert.deepEqual(await provenance(), [null, null]);
  const record = {
    version: 1,
    id: "a".repeat(32),
    kind: "draft",
    outcome: "added",
    entry_id: "b".repeat(16),
    text: "Lunch",
    time: "2026-10-30T12:00:00Z",
    saved_at: null,
    questions: [{ question: "Which bank?", answer: "Savings Account", asked_at: "time" }],
    doubts: ["No receipt"],
    runs: [{ model: "fake", effort: "offline", lookups: [{ private: "full payload" }] }],
  };
  const [current, unaudited] = await provenance([
    record,
    { ...record, id: "c".repeat(32), outcome: "failed", entry_id: null },
  ]);
  assert.equal(unaudited, null);
  assert.equal(current.text, "Lunch");
  assert.deepEqual(current.questions, [{ question: "Which bank?", answer: "Savings Account" }]);
  assert.deepEqual(current.models, ["fake · offline"]);
  assert.deepEqual(current.doubts, ["No receipt"]);
  assert.ok(!JSON.stringify(current).includes("full payload"));
  assert.equal(current.savedAt, null);
  const local = "2026-10-30T01:30:00-05:00";
  const [saved] = await provenance([
    { ...record, client_time: local, client_zone: "America/Chicago" },
  ]);
  assert.equal(saved.savedAt, local);
  assert.equal(saved.time, record.time);
});
