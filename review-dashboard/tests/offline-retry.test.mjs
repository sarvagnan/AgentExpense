import "./test-isolation.mjs";
// One failed or slow live check is retried after OFFLINE_RETRY_MS; only a second
// consecutive failure shows "offline". Real hook, deterministic effect and timer doubles.
import assert from "node:assert/strict";
import { hookHarness } from "./hook-harness.mjs";

let health = "ok",
  healthCalls = 0,
  statementDown = false,
  listHold = null;
const api = {
  health: async () => {
    healthCalls++;
    if (health === "timeout") throw new DOMException("The operation was aborted.", "AbortError");
    if (health === "down") throw new Error("Failed to fetch");
    return { ok: true };
  },
  queue: async () => ({
    drafts: listHold ? await listHold.promise : [],
    review: { revision: "fixture", items: [], needs_you: 0 },
  }),
};
const h = hookHarness("../app/live/use-drafts.ts", {
  "../data": { reloadData: async () => {}, savedViewRevision: () => 0 },
  "./statements-api": {
    statementsApi: {
      queue: async () => {
        if (statementDown) throw new Error("Statement transfer failed");
        return { sessions: [{ id: "current", state: "review" }] };
      },
    },
  },
  "./api": {
    isRemoved: () => false,
    rememberRemoved() {},
    request: async (path) => (path === "trash" ? { items: [] } : { state: "ready", reason: null }),
    api,
  },
});
const { events: window, settle, timers } = h;
const delays = () => [...timers.values()].map((t) => t.delay).sort((a, b) => a - b);
function fire(delay) {
  const entry = [...timers].find(([, t]) => t.delay === delay);
  assert.ok(entry, `a ${delay} ms timer is pending`);
  timers.delete(entry[0]);
  entry[1].fn();
}
h.render((m) => m.useDrafts());
await settle();
assert.equal(h.current.online, true);
assert.deepEqual(delays(), [30000]);
// Health alone does not end a series of broken statement transfers.
statementDown = true;
await h.current.refresh();
await settle();
assert.equal(h.current.online, true);
assert.deepEqual(delays(), [2000, 30000]);
fire(2000);
await settle();
assert.equal(h.current.online, false);
assert.match(h.current.error, /Statement transfer failed/);
assert.equal(h.current.statements[0].id, "current");
assert.deepEqual(delays(), [30000]);
statementDown = false;
await h.current.refresh();
await settle();
assert.equal(h.current.online, true);
assert.equal(h.current.error, "");
// A single timed-out health read: still online, one quick retry pending, nothing shown.
health = "timeout";
window.dispatchEvent(new Event("focus"));
await settle();
assert.equal(h.current.online, true, "One slow check must not declare the page offline");
assert.equal(h.current.error, "");
assert.deepEqual(
  delays(),
  [2000, 30000],
  "A failed check schedules one retry at OFFLINE_RETRY_MS beside the poll",
);
// The retry succeeds: still online, and the retry timer is gone.
health = "ok";
let before = healthCalls;
fire(2000);
await settle();
assert.equal(healthCalls, before + 1, "The retry runs one health check");
assert.equal(h.current.online, true);
assert.deepEqual(delays(), [30000]);
// Two consecutive failures: offline after the retry, with no further quick retry.
health = "down";
window.dispatchEvent(new Event("focus"));
await settle();
assert.equal(h.current.online, true);
assert.deepEqual(delays(), [2000, 30000]);
before = healthCalls;
fire(2000);
await settle();
assert.equal(healthCalls, before + 1);
assert.equal(h.current.online, false, "The second consecutive failure means offline");
assert.match(h.current.error, /Failed to fetch/);
assert.deepEqual(delays(), [30000], "Offline waits for the ordinary poll or Check connection");
// Still offline on later failures; back online on the first success.
await h.current.refresh();
await settle();
assert.equal(h.current.online, false);
assert.deepEqual(delays(), [30000]);
health = "ok";
await h.current.refresh();
await settle();
assert.equal(h.current.online, true);
assert.equal(h.current.error, "");
// A success resets the count: the next single failure is not offline, and a
// failure from any later refresh (here a focus) is the second one.
health = "down";
await h.current.refresh();
await settle();
assert.equal(h.current.online, true);
assert.deepEqual(delays(), [2000, 30000]);
window.dispatchEvent(new Event("focus"));
await settle();
assert.equal(h.current.online, false, "A second failure from any refresh counts");
assert.deepEqual(delays(), [30000], "Declaring offline cancels the pending quick retry");
health = "ok";
await h.current.refresh();
await settle();
health = "down";
await h.current.refresh();
await settle();
assert.deepEqual(delays(), [2000, 30000]);
// An answered check ends the run of failures even when a newer refresh supersedes its pass:
// failure, then a check that succeeds while its reads are held and a newer refresh is queued,
// then one failure. That is one failure since the last answer, not two.
health = "ok";
await h.current.refresh();
await settle();
health = "down";
await h.current.refresh();
await settle();
assert.equal(h.current.online, true);
health = "ok";
let releaseList;
listHold = { promise: new Promise((r) => (releaseList = r)) };
const pass = h.current.refresh();
await settle();
health = "down";
void h.current.refresh();
releaseList([]);
listHold = null;
await pass;
await settle();
assert.equal(
  h.current.online,
  true,
  "A failure after a superseded successful check is the first one",
);
assert.deepEqual(delays(), [2000, 30000]);
h.close();
assert.equal(timers.size, 0, "Unmount removes the poll and the pending retry");
console.log(
  "Offline retry: one failed check retries after 2 s without changing the screen; two consecutive failures show offline; success resets; unmount clears the retry.",
);
