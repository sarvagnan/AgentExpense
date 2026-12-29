import "./test-isolation.mjs";
// Exercise the actual polling hook with deterministic React/effect and timer doubles.
import assert from "node:assert/strict";
import { hookHarness } from "./hook-harness.mjs";

let records = [],
  statements = [],
  ledgerCheck = { available: false, checking: false, item: null },
  healthWait = null,
  listWait = [],
  calls = 0,
  reloads = 0;
let review = { revision: "initial", items: [], needs_you: 0 };
let fresh;
class ApiError extends Error {
  status = 503;
}
let statementsError = null,
  statementsFresh;
const h = hookHarness("../app/live/use-drafts.ts", {
  "../data": {
    savedViewRevision: () => 0,
    reloadData: async () => {
      reloads++;
    },
  },
  "./statements-api": {
    statementsApi: {
      queue: async () => {
        if (statementsError) throw statementsError;
        return { sessions: statements, fresh: statementsFresh };
      },
    },
  },
  "./api": {
    ApiError,
    isRemoved: () => false,
    rememberRemoved() {},
    request: async (path) =>
      path === "trash"
        ? { items: [] }
        : path === "ledger-check"
          ? ledgerCheck instanceof Error
            ? Promise.reject(ledgerCheck)
            : ledgerCheck
          : { state: "ready", reason: null },
    api: {
      health: async () => healthWait || { ok: true },
      queue: async () => {
        calls++;
        const snapshot = review;
        return {
          drafts: listWait.length ? await listWait.shift() : records,
          review: snapshot,
          fresh,
        };
      },
    },
  },
});
const { document, events: window, exports, settle, timers } = h;
function delay() {
  assert.equal(timers.size, 1, "Exactly one poll timer must exist");
  return [...timers.values()][0].delay;
}
function fire() {
  const [id, t] = [...timers][0];
  timers.delete(id);
  t.fn();
}
const draft = (state, result = null) => ({ id: "one", state, created_at: "2026-10-30", result });
h.render((m) => m.useDrafts());
await settle();
assert.equal(delay(), 30000);
assert.equal(h.current.online, true);
fresh = false;
review = { revision: "contended", items: [{ id: "current-finding" }], needs_you: 1 };
records = [draft("added")];
fire();
await settle();
assert.equal(
  h.current.drafts[0].state,
  "added",
  "A stale Queue read still includes live completions",
);
assert.equal(
  h.current.review.revision,
  "contended",
  "Queue displays the current committed revision",
);
assert.equal(delay(), 400, "A contended Queue read brings the next poll forward");
fresh = undefined;
review = { revision: "initial", items: [], needs_you: 0 };
records = [];
fire();
await settle();
assert.equal(delay(), 30000, "A fresh reply restores the idle interval");
statementsFresh = false;
fire();
await settle();
assert.equal(delay(), 400, "A stale statement snapshot schedules a quick retry");
statementsFresh = undefined;
fire();
await settle();
assert.equal(delay(), 30000);
records = [draft("queued")];
window.dispatchEvent(new Event("drafts-changed"));
await settle();
assert.equal(delay(), 3000, "First queued draft starts three-second polling");
records = [draft("question")];
fire();
await settle();
assert.equal(delay(), 30000);
assert.equal(h.current.attention, 1);
statements = [
  { state: "reading" },
  { state: "review" },
  { state: "found", duplicate_of: "one" },
  { state: "applied" },
];
await h.current.refresh();
await settle();
assert.equal(
  h.current.attention,
  2,
  "One question and one statement need attention; working and duplicate sessions do not",
);
assert.equal(
  delay(),
  3000,
  "Reading statements must poll promptly even without an active expense draft",
);
statements = [{ state: "applying" }];
await h.current.refresh();
await settle();
assert.equal(delay(), 3000, "Applying statements keep the active polling interval");
statements = [{ state: "currency_mismatch" }];
fire();
await settle();
assert.equal(delay(), 30000, "A settled statement restores the idle polling interval");
records = [{ ...draft("added"), statement_file: "receipt-file" }];
statements = [];
await h.current.refresh();
await settle();
assert.equal(h.current.attention, 1, "A recognized statement waiting for handover needs attention");
records[0].handover_session = "session";
await h.current.refresh();
await settle();
assert.equal(h.current.attention, 0, "The handed-over statement is counted by its session only");
for (const [state, count] of [
  ["question", 1],
  ["failed", 1],
  ["reading", 0],
  ["done", 0],
]) {
  records = [{ ...draft("added"), receipt_reading: { state } }];
  await h.current.refresh();
  await settle();
  assert.equal(
    h.current.attention,
    count,
    `A saved payment whose receipt reading is ${state} counts ${count}`,
  );
}
// hledger's background check: while it runs the poll comes back in three seconds; its open item counts in Needs you.
statements = [];
records = [];
ledgerCheck = { available: true, checking: true, item: null };
await h.current.refresh();
await settle();
assert.equal(delay(), 3000, "A running ledger check keeps the active polling interval");
assert.equal(h.current.attention, 0);
ledgerCheck = {
  available: true,
  checking: false,
  item: { id: "ledger-check", title: "An entry doesn’t balance" },
};
fire();
await settle();
assert.equal(delay(), 30000, "A finished check restores the idle interval");
assert.equal(h.current.attention, 1, "The open Ledger check item needs attention");
assert.equal(h.current.ledgerCheck.item.title, "An entry doesn’t balance");
// A failing status read (a 500) keeps the last status and never stops the Queue's own updates.
ledgerCheck = new Error("Fictional server error");
records = [draft("question")];
fire();
await settle();
assert.equal(h.current.online, true);
assert.equal(h.current.drafts[0].state, "question", "Drafts still update");
assert.equal(h.current.ledgerCheck.item.title, "An entry doesn’t balance", "The last status stays");
ledgerCheck = { available: true, checking: false, item: null };
records = [];
fire();
await settle();
assert.equal(h.current.attention, 0, "The item leaves Needs you when a check passes");
review = { revision: "waiting", items: [{ id: "finding", followup: "waiting" }], needs_you: 0 };
await h.current.refresh();
await settle();
assert.equal(delay(), 3000, "An outstanding reviewer reply keeps the active polling interval");
assert.equal(h.current.attention, 0);
review = { revision: "replied", items: [{ id: "finding" }], needs_you: 1 };
fire();
await settle();
assert.equal(delay(), 30000);
assert.equal(h.current.attention, 1, "The server’s Needs you count includes the replied finding");
review = { revision: "empty", items: [], needs_you: 0 };
statements = [];
records = [draft("working")];
await h.current.refresh();
await settle();
assert.equal(delay(), 3000, "Answer/retry transition resets the previous idle timer");
const before = calls;
document.hidden = true;
document.dispatchEvent(new Event("visibilitychange"));
await settle();
assert.equal(timers.size, 0);
assert.equal(calls, before, "Hidden pages do not fetch");
document.hidden = false;
document.dispatchEvent(new Event("visibilitychange"));
await settle();
assert.equal(delay(), 3000);
records = [draft("added", { entry_id: "entry" })];
fire();
await settle();
assert.equal(delay(), 30000);
assert.equal(reloads, 1);
window.dispatchEvent(new Event("focus"));
await settle();
assert.equal(reloads, 1, "Retained additions do not repeatedly reload ledger data");
window.dispatchEvent(new Event("pagehide"));
await settle();
assert.equal(timers.size, 0);
window.dispatchEvent(new Event("pageshow"));
await settle();
assert.equal(delay(), 30000);
let releaseHealth;
healthWait = new Promise((resolve) => {
  releaseHealth = resolve;
});
window.dispatchEvent(new Event("focus"));
await settle();
const beforeLeaving = calls;
window.dispatchEvent(new Event("pagehide"));
releaseHealth({ ok: true });
await settle();
assert.equal(
  calls,
  beforeLeaving,
  "A late health response must not start draft requests after departure",
);
assert.equal(timers.size, 0);
healthWait = null;
window.dispatchEvent(new Event("pageshow"));
await settle();
assert.equal(delay(), 30000);
// A mutation requests a fresh pass while an older poll is held open.
let releaseOld, releaseNew;
listWait = [new Promise((r) => (releaseOld = r)), new Promise((r) => (releaseNew = r))];
review = { revision: "old", items: [{ id: "obsolete" }], needs_you: 1 };
statements = [{ id: "late", state: "review" }];
const pending = h.current.refresh();
await settle();
review = { revision: "fresh", items: [], needs_you: 0 };
statements = [];
void h.current.refresh();
releaseOld([{ ...draft("question"), id: "obsolete" }]);
await settle();
assert.equal(h.current.statements.length, 0, "A superseded statement cannot reappear");
assert.equal(h.current.attention, 0, "A superseded review revision cannot restore an old badge");
assert.equal(
  h.current.drafts.some((d) => d.id === "obsolete"),
  false,
  "A poll superseded by an action cannot publish its older rows",
);
releaseNew([draft("editing")]);
await pending;
await settle();
assert.equal(h.current.drafts[0].state, "editing");
statementsError = new ApiError("The ledger is busy; this page will retry.");
fire();
await settle();
assert.equal(h.current.online, true);
assert.equal(h.current.error, statementsError.message);
assert.equal(h.current.drafts[0].state, "editing");
assert.equal([...timers.values()][0].delay, exports.OFFLINE_RETRY_MS);
statementsError = null;
fire();
await settle();
assert.equal(h.current.error, "");
h.close();
assert.equal(timers.size, 0, "Unmount removes polling");
console.log(
  "Draft polling: initial active draft, answer/retry interval transitions, one timer, visibility pause, focus refresh, one reload per addition cleanup and held poll superseded by an action passed.",
);
