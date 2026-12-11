import "./test-isolation.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { deferred, hookHarness } from "./hook-harness.mjs";
const post = (body) => ({ method: "POST", body: JSON.stringify(body) });
const response = (body, status = 200) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});
function client(fetch, stored = new Map()) {
  const storage = {
    getItem: (k) => stored.get(k) ?? null,
    setItem: (k, v) => stored.set(k, v),
    removeItem: (k) => stored.delete(k),
  };
  const d = hookHarness(
    "../app/live/direct-writes.ts",
    {},
    {
      Error,
      TypeError,
      Date,
      location: { pathname: "/expenses/queue/", search: "" },
      sessionStorage: storage,
    },
  );
  const a = hookHarness(
    "../app/live/api.ts",
    { "./direct-writes": d.exports, "../date-time": { clientTime: () => ({}) } },
    { Error, TypeError, Date, fetch, location: { pathname: "/expenses/queue/", search: "" } },
  );
  const recover = () =>
    d.exports.recoverWrites("fictional", (path, options, accepted, waiting) =>
      a.exports.resumeWrite(path, options, 120000, true, accepted, waiting),
    );
  return {
    d,
    a,
    stored,
    recover,
    close() {
      d.close();
      a.close();
    },
  };
}
for (const reload of [false, true])
  test(`Claimed queued Hand: failed-before-server ${reload ? "reload recovery" : "slot Retry"} sends the exact second POST`, async () => {
    const calls = [],
      held = deferred(),
      stored = new Map();
    let posts = 0,
      accepted = false;
    const fetch = async (url, init = {}) => {
      const path = url.replace("/expenses/api/", "");
      calls.push({ path, method: init.method || "GET", body: init.body });
      if (path === "drafts/item/hand-add" && init.method === "POST") {
        posts++;
        if (posts === 1) {
          if (reload) return held.promise;
          throw new TypeError("Fictional network drop");
        }
        accepted = true;
        return response(
          { id: "item", state: "queued", finished_by: { actor: "user" }, claim: null },
          202,
        );
      }
      return response(
        accepted
          ? {
              id: "item",
              state: "added",
              finished_by: { actor: "user" },
              result: { entry_id: "kept", commit_id: "committed" },
            }
          : { id: "item", state: "queued", claim: { expires_at: "later" }, finished_by: null },
      );
    };
    const first = client(fetch, stored);
    first.recover();
    const body = {
      claim_token: "original-claim",
      proposal_hash: "original-hash",
      approved_accounts: [],
    };
    const pending = first.a.exports.request("drafts/item/hand-add", post(body)).catch((e) => e);
    await first.a.settle();
    if (!reload) assert.match((await pending).message, /Could not reach/);
    const current = reload ? client(fetch, stored) : first;
    if (reload) current.recover();
    try {
      assert.equal(posts, 1, "Reload never sends automatically");
      const id = current.d.exports.writeSnapshot()[0].id;
      const retry = current.d.exports.retryWrite(id);
      await current.a.settle();
      assert.equal(posts, 2, "A queued draft with a claim is not an accepted Hand write");
      assert.deepEqual(
        calls.filter((x) => x.method === "POST").map((x) => x.body),
        [JSON.stringify(body), JSON.stringify(body)],
      );
      await current.a.advance(250);
      await retry;
      assert.equal(current.d.exports.writeSnapshot().find((x) => x.id === id).state, "saved");
    } finally {
      current.close();
      if (reload) first.close();
    }
  });
for (const [path, value, shouldSend] of [
  ["drafts/item/hand-add", { state: "queued", finished_by: { actor: "user" }, claim: null }, false],
  [
    "drafts/item/hand-add",
    { state: "working", finished_by: { actor: "user" }, claim: null },
    false,
  ],
  [
    "drafts/item/hand-add",
    { state: "working", finished_by: null, claim: { expires_at: "later" } },
    true,
  ],
  // The claim expired and the agent added the draft itself: that result is not this Hand write.
  [
    "drafts/item/hand-add",
    { state: "added", finished_by: null, result: { entry_id: "agent", commit_id: "agent" } },
    true,
  ],
  [
    "drafts/item/approve-accounts",
    { state: "queued", account_question: { proposal_hash: "original" } },
    true,
  ],
  ["drafts/item/approve-accounts", { state: "queued", account_question: null }, false],
  ["drafts/item/approve-accounts", { state: "working", account_question: null }, true],
  ["drafts/item/usual", { state: "queued" }, true],
  ["drafts/item/bill", { state: "working" }, true],
  ["drafts/item/usual", { state: "queued", usual_payment: { request_hash: "original" } }, true],
  [
    "drafts/item/bill",
    { state: "working", bill_request: { body: { proposal_hash: "original" } } },
    true,
  ],
  ["statements/item/apply", { state: "applying" }, false],
])
  test(`Recovery acceptance is specific: ${path} ${JSON.stringify(value)}`, async () => {
    let posts = 0;
    const done = path.startsWith("statements/")
      ? { state: "applied", result: { commit_id: "committed" } }
      : {
          state: "added",
          finished_by: { actor: "user" },
          result: { entry_id: "kept", commit_id: "committed" },
        };
    let reads = 0;
    const g = client(async (_url, init = {}) => {
      if (init.method === "POST") {
        posts++;
        return response(done);
      }
      return response(++reads === 1 ? value : done);
    });
    try {
      const result = g.a.exports
        .resumeWrite(path, post({ proposal_hash: "original" }), 120000, true)
        .catch((e) => e);
      await g.a.settle();
      assert.equal(posts, shouldSend ? 1 : 0);
      await g.a.advance(250);
      assert.ok((await result).result);
    } finally {
      g.close();
    }
  });
test("A Cancel response lost after server cancellation still ends Apply as cancelled", async () => {
  let cancelled = false;
  const g = client(async (url, init = {}) => {
    const path = url.replace("/expenses/api/", "");
    if (path.endsWith("/cancel")) {
      cancelled = true;
      throw new TypeError("Fictional lost cancel response");
    }
    return response(
      path.endsWith("/apply")
        ? { state: "applying" }
        : { state: cancelled ? "review" : "applying", error: null },
    );
  });
  try {
    const apply = g.a.exports.request("statements/item/apply", post({})).catch((e) => e);
    await g.a.settle();
    await assert.rejects(
      g.a.exports.request("statements/item/cancel", post({})),
      /Could not reach/,
    );
    await g.a.advance(250);
    assert.equal((await apply).applyCancelled, true);
    assert.equal(g.d.exports.writeSnapshot()[0].state, "cancelled");
  } finally {
    g.close();
  }
});
for (const path of ["statements/item/apply", "drafts/item/hand-add", "setup/import"])
  test(`404 ends an unavailable result without claiming failure or Saved: ${path}`, async () => {
    let reads = 0,
      later = false,
      savedEvents = 0;
    const stored = new Map([["kept", "newer words"]]);
    const g = client(async (url, init = {}) => {
      const p = url.replace("/expenses/api/", "");
      if (init.method === "POST")
        return response(
          p === "setup/import"
            ? { sessions: [{ id: "item", state: "applying" }] }
            : p === "settings/name"
              ? ((later = true), { commit_id: "later" })
              : { state: p.startsWith("statements/") ? "applying" : "queued" },
        );
      if (p.startsWith("save-progress?")) return response({}, 404);
      reads++;
      return response({ detail: "Not found" }, 404);
    }, stored);
    g.d.events.addEventListener("direct-write-saved", () => savedEvents++);
    try {
      const first = g.a.exports
        .request(path, { ...post({ sessions: ["item"] }), clearRetained: { kept: "newer words" } })
        .catch((e) => e);
      await g.a.settle();
      const second = g.a.exports.request("settings/name", post({ name: "later" }));
      await g.a.advance(250);
      const job = g.d.exports.writeSnapshot().find((x) => x.path === path);
      assert.equal(
        job.state,
        "interrupted",
        "A missing result is unknown, not a failed save or a continuing poll",
      );
      assert.equal(job.retryable, false);
      assert.match(job.reason, /may already.*saved|may already.*filed/i);
      assert.match(job.reason, /Queue|history|entry/);
      assert.equal(stored.get("kept"), "newer words");
      assert.equal(later, true, "A permanent missing result releases the FIFO");
      await first;
      await second;
      await g.a.advance(10000);
      assert.equal(reads, 1);
      assert.equal(savedEvents, 1, "Only the known later Settings commit gets Saved");
    } finally {
      g.close();
    }
  });
test("Import keeps already committed sessions without rereading a purged saved record", async () => {
  const d = hookHarness(
    "../app/live/direct-writes.ts",
    {},
    {
      Error,
      location: { pathname: "/", search: "" },
      sessionStorage: { getItem: () => null, setItem() {} },
    },
  );
  const reads = [];
  try {
    const result = await d.exports.committedResult(
      "setup/import",
      async () => ({
        sessions: [
          { id: "saved", state: "applied", result: { commit_id: "known" } },
          { id: "pending", state: "applying" },
        ],
      }),
      async (path) => {
        reads.push(path);
        if (path === "statements/saved") {
          if (reads.filter((x) => x === path).length === 1)
            throw Object.assign(Error("gone"), { status: 404 });
          return { id: "saved", state: "applied", result: { commit_id: "known" } };
        }
        return { id: "pending", state: "applied", result: { commit_id: "later" } };
      },
      async () => {},
    );
    assert.deepEqual(reads, ["statements/pending"]);
    assert.equal(result.sessions[0].result.commit_id, "known");
  } finally {
    d.close();
  }
});
test("already_filed says another session filed a statement, not that an entry failed", async () => {
  const g = client(async () => response({ state: "already_filed", error: null }));
  try {
    await assert.rejects(
      g.a.exports.request("statements/item/apply", post({})),
      (e) =>
        /statement.*another session|another session.*statement/i.test(e.message) &&
        /history|reconciliation/.test(e.message) &&
        !e.message.includes("entry was not saved"),
    );
  } finally {
    g.close();
  }
});

test("Network errors and 5xx keep Apply waiting at the controlled slow interval, then commit", async () => {
  let reads = 0,
    later = false;
  const g = client(async (url, init = {}) => {
    const path = url.replace("/expenses/api/", "");
    if (init.method === "POST")
      return response(
        path === "settings/name" ? ((later = true), { commit_id: "later" }) : { state: "applying" },
      );
    if (path.startsWith("save-progress?")) return response({}, 404);
    if (++reads === 1) throw new TypeError("Fictional offline read");
    if (reads === 2) return response({}, 503);
    return response({ state: "applied", result: { commit_id: "saved" } });
  });
  try {
    const apply = g.a.exports.request("statements/item/apply", post({}));
    await g.a.settle();
    const next = g.a.exports.request("settings/name", post({ name: "later" }));
    await g.a.advance(250);
    assert.equal(g.d.exports.writeSnapshot()[0].state, "waiting");
    assert.equal(later, false);
    await g.a.advance(999);
    assert.equal(reads, 1);
    await g.a.advance(1);
    assert.equal(reads, 2);
    assert.equal(later, false);
    await g.a.advance(1000);
    await apply;
    await next;
    assert.equal(later, true);
    assert.ok(g.d.exports.writeSnapshot().every((x) => x.state === "saved"));
  } finally {
    g.close();
  }
});
test("Reload retains the unavailable outcome and never automatically retries a purged record", async () => {
  let posts = 0;
  const stored = new Map(),
    fetch = async (_url, init = {}) =>
      init.method === "POST" ? (posts++, response({ state: "applying" })) : response({}, 404);
  const first = client(fetch, stored);
  first.recover();
  try {
    const request = first.a.exports.request("statements/item/apply", post({})).catch((e) => e);
    await first.a.settle();
    await first.a.advance(250);
    await request;
    const reason = first.d.exports.writeSnapshot()[0].reason;
    const second = client(fetch, stored);
    try {
      second.recover();
      const job = second.d.exports.writeSnapshot()[0];
      assert.equal(job.state, "interrupted");
      assert.equal(job.reason, reason);
      assert.match(reason, /may already.*saved/);
      assert.equal(job.retryable, false);
      second.d.exports.retryWrite(job.id);
      await second.a.settle();
      assert.equal(posts, 1);
    } finally {
      second.close();
    }
  } finally {
    first.close();
  }
});
