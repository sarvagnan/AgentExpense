import "./test-isolation.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { hookHarness, storageOf } from "./hook-harness.mjs";

const post = (body) => ({ method: "POST", body: JSON.stringify(body) });
function writes(stored = new Map()) {
  const storage = storageOf(stored);
  const h = hookHarness(
    "../app/live/direct-writes.ts",
    {},
    { Error, Date, location: { pathname: "/", search: "" }, sessionStorage: storage },
  );
  return { h, api: h.exports, stored };
}
for (const path of ["drafts/item/hand-add", "setup/import"])
  test(`A failed result poll stays waiting and eventually commits: ${path}`, async () => {
    const { api } = writes();
    let polls = 0,
      waiting = 0;
    const pauses = [];
    const queued = { state: "queued", id: "item" },
      added = {
        state: path === "setup/import" ? "applied" : "added",
        id: "item",
        result: { commit_id: "committed" },
      };
    const result = await api.committedResult(
      path,
      async () => (path === "setup/import" ? { sessions: [queued] } : queued),
      async () => {
        if (++polls === 1) throw Error("Fictional offline poll");
        return added;
      },
      async (slow) => {
        pauses.push(slow);
      },
      undefined,
      () => {},
      () => waiting++,
    );
    assert.deepEqual(
      [...pauses],
      [false, true],
      "Read retries switch from 250 ms to one second after a failure",
    );
    assert.ok(waiting);
    assert.equal(path === "setup/import" ? result.sessions[0].state : result.state, added.state);
  });
test("Kept form fields and their version clear as one group, never partially", async () => {
  const { api, stored } = writes(
    new Map([
      ["form", "newer"],
      ["version", "old-version"],
    ]),
  );
  await api.enqueueWrite(
    "settings/name",
    {
      ...post({ name: "submitted" }),
      clearRetained: { form: "submitted", version: "old-version" },
    },
    async () => ({}),
  );
  assert.equal(stored.get("form"), "newer");
  assert.equal(stored.get("version"), "old-version");
});
test("A recovery snapshot includes absent fields so later typing cannot lose its old version", () => {
  const h = hookHarness(
    "../app/live/retained-state.ts",
    { "../data": { dashboard: { meta: { ledger: { id: "fictional" } } } } },
    { sessionStorage: { getItem: (key) => (key.endsWith("version") ? "old-version" : null) } },
  );
  const snapshot = h.exports.retainedSnapshot(["form", "version"]);
  assert.equal(snapshot["ledger-form-fictional-form"], null);
  assert.equal(snapshot["ledger-form-fictional-version"], "old-version");
  h.close();
});
