import assert from "node:assert/strict";
import { test } from "node:test";
import { deferred, hookHarness } from "./hook-harness.mjs";
function fixture(stored = new Map()) {
  const h = hookHarness(
    "../app/live/direct-writes.ts",
    {},
    {
      Error,
      location: { pathname: "/expenses/add/", search: "" },
      sessionStorage: {
        getItem: (key) => stored.get(key) || null,
        setItem: (key, value) => stored.set(key, value),
      },
    },
  );
  return { h, api: h.exports, stored };
}
const options = (body) => ({ method: "POST", body: JSON.stringify(body) });
test("Direct writes immediately publish pending, serialize saves, keep reads free and acknowledge only a real result", async () => {
  const { h, api } = fixture(),
    first = deferred(),
    calls = [];
  const a = api.enqueueWrite("settings/name", options({ name: "Fictional" }), () => {
    calls.push("a");
    return first.promise;
  });
  assert.equal(api.writeSnapshot()[0].state, "queued");
  const b = api.enqueueWrite(
    "settings/default-currency",
    options({ currency: "USD" }),
    async () => {
      calls.push("b");
      return {};
    },
  );
  const read = await api.enqueueWrite("health", {}, async () => {
    calls.push("read");
    return true;
  });
  assert.equal(read, true);
  await h.settle();
  assert.deepEqual(calls, ["read", "a"]);
  assert.equal(api.writeSnapshot()[0].state, "saving");
  assert.equal(api.writeSnapshot()[1].state, "queued");
  first.resolve({});
  await Promise.all([a, b]);
  assert.deepEqual(calls, ["read", "a", "b"]);
  assert.ok(api.writeSnapshot().every((item) => item.state === "saved"));
});
test("A failed direct write keeps its exact request, exposes its reason, retries once, and does not block the next action", async () => {
  const { h, api } = fixture();
  let attempts = 0;
  const send = async () => {
    if (++attempts === 1) throw Error("Fictional refusal");
    return {};
  };
  await assert.rejects(
    api.enqueueWrite("rules/operations/op", options({ action: "paused" }), send),
    /Fictional refusal/,
  );
  const failed = api.writeSnapshot()[0];
  assert.equal(failed.state, "failed");
  assert.equal(failed.reason, "Fictional refusal");
  await api.enqueueWrite("settings/name", options({ name: "Other" }), async () => ({}));
  api.retryWrite(failed.id);
  api.retryWrite(failed.id);
  await h.settle();
  assert.equal(attempts, 2);
  assert.equal(api.writeSnapshot().at(-1).state, "saved");
  assert.equal(api.writeSnapshot().at(-1).body, failed.body);
});
test("Identical in-flight requests coalesce, including a second save on the same entry", async () => {
  const { h, api } = fixture(),
    hold = deferred();
  let calls = 0;
  const send = () => {
    calls++;
    return hold.promise;
  };
  const first = api.enqueueWrite("entries/entry/corrections/op", options({ version: "old" }), send),
    second = api.enqueueWrite("entries/entry/corrections/op", options({ version: "old" }), send);
  assert.equal(first, second);
  await h.settle();
  assert.equal(calls, 1);
  hold.resolve({});
  await first;
});
test("Reload preserves the request without sending; an explicit Retry uses the original identity and bytes", async () => {
  const stored = new Map(),
    first = fixture(stored);
  first.api.recoverWrites("fictional", async () => ({}));
  const hold = deferred();
  void first.api.enqueueWrite(
    "retention/operations/original",
    options({ action: "restore", item_id: "item" }),
    () => hold.promise,
  );
  const second = fixture(stored),
    calls = [];
  second.api.recoverWrites("fictional", async (path, init) => {
    calls.push({ path, init });
    return {};
  });
  assert.equal(calls.length, 0);
  assert.equal(second.api.writeSnapshot()[0].state, "interrupted");
  second.api.retryWrite(second.api.writeSnapshot()[0].id);
  await second.h.settle();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].path, "retention/operations/original");
  assert.equal(calls[0].init.body, JSON.stringify({ action: "restore", item_id: "item" }));
  hold.resolve({});
  await first.h.settle();
});
test("An asynchronous hand save stays pending through held polls and checks the 250ms interval with a controlled clock", async () => {
  const { h, api } = fixture(),
    held = deferred();
  let polls = 0,
    done = false;
  const operation = api
    .committedResult(
      "drafts/item/hand-add",
      async () => ({ state: "queued" }),
      async () => {
        polls++;
        return held.promise;
      },
      () => new Promise((resolve) => h.events.addEventListener("tick", resolve, { once: true })),
    )
    .then((value) => {
      done = true;
      return value;
    });
  await h.settle();
  assert.equal(done, false);
  assert.equal(polls, 0);
  h.events.dispatchEvent(new Event("tick"));
  await h.settle();
  assert.equal(polls, 1);
  assert.equal(done, false);
  held.resolve({ state: "added", result: { entry_id: "entry" } });
  assert.equal((await operation).state, "added");
  // The actual browser/API scheduler uses 250ms, without relying on real engine speed.
  const apiHook = hookHarness(
    "../app/live/api.ts",
    { "./direct-writes": api, "../date-time": { clientTime: () => ({}) } },
    {
      Error,
      fetch: async (_url, init) =>
        new Response(
          JSON.stringify(init.method ? { state: "applying" } : { state: "applied", result: {} }),
        ),
    },
  );
  const applying = apiHook.exports.request("statements/statement/apply", { method: "POST" });
  await apiHook.settle();
  await apiHook.advance(249);
  assert.equal(api.writeSnapshot().at(-1).state, "saving");
  await apiHook.advance(1);
  assert.equal((await applying).state, "applied");
  assert.equal(api.writeSnapshot().at(-1).state, "saved");
  apiHook.close();
});
test("Every direct-action family uses the same pending pattern; structured refusals never become saved", async () => {
  const { api } = fixture();
  for (const path of [
    "entries/id/corrections/op",
    "drafts/id/hand-add",
    "drafts/id/usual",
    "drafts/id/bill",
    "retention/operations/id",
    "rules/operations/id",
    "statements/id/apply",
    "review/actions",
    "setup/about",
    "setup/opening",
    "setup/accounts",
    "setup/import",
    "accounts",
    "drafts/id/approve-accounts",
    "drafts/id/receipt-choice",
    "settings/name",
    "settings/default-currency",
    "accounts/currency",
  ])
    assert.ok(api.writeDescription(path, "POST", "{}"), path);
  assert.equal(
    (
      await api.enqueueWrite(
        "retention/operations/id",
        options({ action: "restore" }),
        async () => ({ refused: true, reason: "A statement now covers this entry." }),
      )
    ).refused,
    true,
  );
  assert.equal(api.writeSnapshot()[0].state, "failed");
});

test("Healthy save progress holds one wait for concurrent accepted saves and reads only signalled results", async () => {
  const { api } = fixture(),
    calls = [],
    holds = [];
  const h = hookHarness(
    "../app/live/api.ts",
    { "./direct-writes": api, "../date-time": { clientTime: () => ({}) } },
    {
      Error,
      fetch: async (url, init) => {
        const path = url.split("/api/")[1];
        calls.push(path);
        if (init.method) return Response.json({ state: "queued", save_attempt: "accepted" });
        if (!path.startsWith("save-progress?"))
          return Response.json({ state: "added", result: {}, save_attempt: "accepted" });
        const hold = deferred();
        holds.push(hold);
        init.signal.addEventListener("abort", () =>
          hold.reject(new DOMException("", "AbortError")),
        );
        return hold.promise;
      },
    },
  );
  const first = h.exports.request("drafts/first/bill", { method: "POST" });
  await h.settle();
  const second = h.exports.request("drafts/second/usual", { method: "POST" });
  await h.settle();
  await h.advance(1000);
  assert.equal(holds.length, 2);
  assert.deepEqual(
    calls.filter((path) => !path.includes("?")),
    ["drafts/first/bill", "drafts/second/usual"],
  );
  const target = (id) => "drafts/" + id + "@accepted";
  holds[1].resolve(Response.json({ cursor: "one", ready: [target("second")] }));
  assert.equal((await second).state, "added");
  await h.settle();
  assert.deepEqual(calls.filter((path) => !path.includes("?")).slice(2), ["drafts/second"]);
  holds[2].resolve(Response.json({ cursor: "two", ready: [target("first")] }));
  assert.equal((await first).state, "added");
  assert.equal(calls.at(-1), "drafts/first");
});

test("A synchronous save reports only its own stages and keeps the request pending", async () => {
  const { api } = fixture(),
    post = deferred(),
    replies = [];
  let key;
  const h = hookHarness(
    "../app/live/api.ts",
    { "./direct-writes": api, "../date-time": {} },
    {
      fetch: async (url, init) => {
        if (init.method === "POST") {
          key = "write/" + init.headers.get("X-Save-Attempt");
          assert.equal(init.body, '{"name":"Fictional"}');
          return post.promise;
        }
        assert.match(url, /\/save-progress\?/);
        const hold = deferred();
        replies.push(hold);
        return hold.promise;
      },
    },
  );
  const save = h.exports.request("settings/name", options({ name: "Fictional" }));
  assert.equal(api.writeSnapshot()[0].state, "queued");
  await h.advance(1000);
  assert.match(key, /^write\/[a-f0-9]{32}$/);
  const reply = async (version, stages) => {
    replies.shift().resolve(Response.json({ cursor: "fixture." + version, ready: [], stages }));
    await h.settle();
  };
  await reply(0, { ["write/" + "a".repeat(32)]: "Writing" });
  assert.equal(api.writeSnapshot()[0].stage, undefined);
  await reply(1, { [key]: "Waiting for the ledger" });
  assert.equal(api.writeSnapshot()[0].stage, "Waiting for the ledger");
  await reply(2, { [key]: "Writing" });
  await reply(1, { [key]: "Waiting for the ledger" });
  assert.equal(api.writeSnapshot()[0].stage, "Writing");
  assert.equal(api.writeSnapshot()[0].state, "saving");
  post.resolve(Response.json({ commit_id: "fictional" }));
  await save;
  assert.equal(api.writeSnapshot()[0].state, "saved");
  h.close();
});

test("Receipt choice sends an attempt header and returns its receipt result", async () => {
  const { api } = fixture();
  const h = hookHarness(
    "../app/live/api.ts",
    { "./direct-writes": api, "../date-time": {} },
    {
      fetch: async (_url, init) => {
        if (!init.method) return Response.json({ cursor: "fixture.1", ready: [] });
        assert.match(init.headers?.get("X-Save-Attempt") ?? "", /^[a-f0-9]{32}$/);
        assert.equal(init.body, '{"choice":"use","version":"fixture"}');
        return Response.json({
          receipt_reading: { state: "done", result: { commit_id: "fixture" } },
        });
      },
    },
  );
  const result = await h.exports.request(
    "drafts/item/receipt-choice",
    options({ choice: "use", version: "fixture" }),
  );
  assert.equal(result.receipt_reading.result.commit_id, "fixture");
  assert.equal(api.writeSnapshot()[0].state, "saved");
  h.close();
});

test("Progress reconnect backs off while result polling keeps an accepted save alive", async () => {
  const { api } = fixture(),
    reconnect = deferred();
  let now = 0,
    attaches = 0,
    reads = 0;
  const h = hookHarness(
    "../app/live/api.ts",
    { "./direct-writes": api, "../date-time": { clientTime: () => ({}) } },
    {
      Error,
      Date: { now: () => now },
      fetch: async (url, init) => {
        if (url.includes("/save-progress?")) {
          assert.match(url, /cursor=&/);
          if (++attaches === 1) throw new TypeError("Connection lost");
          if (attaches === 2) return Response.json({}, { status: 404 });
          return reconnect.promise;
        }
        if (!init.method) reads++;
        return Response.json({
          state: attaches === 3 ? "added" : "queued",
          save_attempt: "accepted",
          result: attaches === 3 ? { entry_id: "entry" } : null,
        });
      },
    },
  );
  const operation = h.exports.request("drafts/item/bill", { method: "POST" });
  await h.settle();
  await h.advance(249);
  assert.equal(reads, 0);
  await h.advance(1);
  assert.equal(reads, 1);
  assert.equal(attaches, 1);
  now = 1000;
  await h.advance(250);
  assert.equal(attaches, 2);
  now = 2999;
  await h.advance(250);
  assert.equal(attaches, 2);
  now = 3000;
  await h.advance(250);
  assert.equal(attaches, 3);
  const beforeSignal = reads;
  await h.advance(1000);
  assert.equal(reads, beforeSignal);
  reconnect.resolve(Response.json({ cursor: "new", ready: ["drafts/item@accepted"] }));
  assert.equal((await operation).result.entry_id, "entry");
  assert.equal(reads, beforeSignal + 1);
  h.close();
});

test("Repeated immediate empty progress replies back off while canonical reads continue", async () => {
  const { api } = fixture(),
    polls = [];
  let now = 0,
    reads = 0;
  const h = hookHarness(
    "../app/live/api.ts",
    { "./direct-writes": api, "../date-time": { clientTime: () => ({}) } },
    {
      Error,
      Date: { now: () => now },
      fetch: async (url, init) => {
        if (init.method) return Response.json({ state: "queued" });
        if (url.includes("/save-progress?")) {
          polls.push(now);
          if (polls.length === 26) throw new TypeError("Stopped an immediate request loop");
          return Response.json({ cursor: "same", ready: [] });
        }
        reads++;
        return Response.json(now < 23250 ? { state: "working" } : { state: "added", result: {} });
      },
    },
  );
  const operation = h.exports.request("drafts/item/bill", { method: "POST" });
  await h.settle();
  assert.deepEqual(polls, [0, 0]);
  assert.equal(reads, 0);
  for (now = 250; now <= 23250; now += 250) await h.advance(250);
  assert.deepEqual(polls, [0, 0, 1000, 1000, 3000, 3000, 7000, 7000, 15000, 15000, 23000, 23000]);
  assert.equal(reads, 93);
  assert.equal((await operation).state, "added");
  h.close();
});

test("A large statement import polls its results until the remaining targets fit one progress request", async () => {
  const { api } = fixture(),
    sizes = [],
    reads = [];
  let waiting = true;
  const sessions = Array.from({ length: 65 }, (_, id) => ({ id: String(id), state: "applying" }));
  const h = hookHarness(
    "../app/live/api.ts",
    { "./direct-writes": api, "../date-time": { clientTime: () => ({}) } },
    {
      Error,
      fetch: async (url, init) => {
        if (init.method) return Response.json({ sessions });
        if (url.includes("/save-progress?")) {
          const ready = url.split("&target=").slice(1).map(decodeURIComponent);
          sizes.push(ready.length);
          waiting = false;
          return Response.json({ cursor: "done", ready });
        }
        const id = url.split("/").at(-1);
        reads.push(id);
        return Response.json({ id, state: waiting && id !== "0" ? "applying" : "applied" });
      },
    },
  );
  const operation = h.exports.request("setup/import", { method: "POST" });
  await h.settle();
  assert.deepEqual(sizes, []);
  await h.advance(250);
  assert.deepEqual(sizes, [64]);
  assert.equal(reads.filter((id) => id === "0").length, 1);
  assert.ok((await operation).sessions.every((item) => item.state === "applied"));
  h.close();
});

test("A quiet progress stream preserves the waiting notice and falls back at its network deadline", async () => {
  const { h: writes, api } = fixture(),
    polls = [];
  let now = 0,
    reads = 0;
  const h = hookHarness(
    "../app/live/api.ts",
    { "./direct-writes": api, "../date-time": { clientTime: () => ({}) } },
    {
      Error,
      Date: { now: () => now },
      fetch: async (url, init) => {
        if (init.method) return Response.json({ state: "queued", save_attempt: "accepted" });
        if (!url.includes("/save-progress?")) {
          reads++;
          return Response.json({ state: "added", save_attempt: "accepted", result: {} });
        }
        const hold = deferred();
        polls.push(hold);
        init.signal.addEventListener("abort", () =>
          hold.reject(new DOMException("", "AbortError")),
        );
        return hold.promise;
      },
    },
  );
  const operation = h.exports.request("drafts/item/bill", { method: "POST" });
  await h.settle();
  for (let interval = 0; interval < 4; interval++) {
    now += 25000;
    await h.advance(25000);
    polls[interval].resolve(Response.json({ cursor: "same", ready: [] }));
    await h.settle();
  }
  await h.advance(19999);
  await writes.advance(119999);
  assert.equal(reads, 0);
  assert.equal(api.writeSnapshot()[0].state, "saving");
  await h.advance(1);
  await writes.advance(1);
  assert.equal(api.writeSnapshot()[0].state, "waiting");
  await h.advance(10999);
  assert.equal(reads, 0);
  await h.advance(1);
  assert.equal((await operation).state, "added");
  assert.equal(reads, 1);
  h.close();
  writes.close();
});

test("Statement Apply holds the FIFO through a cancelled terminal result", async () => {
  const { api } = fixture(),
    progress = deferred(),
    calls = [];
  const h = hookHarness(
    "../app/live/api.ts",
    { "./direct-writes": api, "../date-time": { clientTime: () => ({}) } },
    {
      Error,
      fetch: async (url) => {
        const path = url.split("/api/")[1];
        calls.push(path);
        if (path.startsWith("save-progress?")) return progress.promise;
        if (path.endsWith("/apply"))
          return Response.json({ state: "applying", queued_at: "accepted" });
        return Response.json({ state: "review", queued_at: "accepted" });
      },
    },
  );
  const applying = h.exports.request("statements/statement/apply", { method: "POST" });
  const later = h.exports.request("settings/name", options({ name: "Fictional" }));
  await h.settle();
  assert.equal(api.writeSnapshot().at(-1).state, "queued");
  await h.exports.request("statements/statement/cancel", { method: "POST" });
  progress.resolve(Response.json({ cursor: "done", ready: ["statements/statement@accepted"] }));
  await assert.rejects(applying, (error) => error.applyCancelled);
  await later;
  assert.deepEqual(
    calls.filter((path) => !path.includes("?")),
    [
      "statements/statement/apply",
      "statements/statement/cancel",
      "statements/statement",
      "settings/name",
    ],
  );
  assert.equal(api.writeSnapshot()[0].state, "cancelled");
  h.close();
});

test("First-run statement import stays pending until every committed session, with the same controlled poll interval", async () => {
  const { h, api } = fixture();
  let polls = 0;
  const pending = api.committedResult(
    "setup/import",
    async () => ({
      sessions: [
        { id: "first", state: "applying" },
        { id: "second", state: "applied" },
      ],
    }),
    async (path) => {
      polls++;
      return { id: path.split("/").at(-1), state: "applied" };
    },
    () => new Promise((resolve) => h.events.addEventListener("tick", resolve, { once: true })),
  );
  await h.settle();
  assert.equal(polls, 0);
  h.events.dispatchEvent(new Event("tick"));
  const result = await pending;
  assert.equal(polls, 1, "Only the unfinished session is read; the committed session stays known");
  assert.ok(result.sessions.every((item) => item.state === "applied"));
});

test("An uncertain worker response retries by reading its existing result before sending another write", async () => {
  const { h, api } = fixture(),
    flags = [];
  await assert.rejects(
    api.enqueueWrite("drafts/item/hand-add", options({ proposal_hash: "same" }), async (retry) => {
      flags.push(retry);
      throw Error("Reply lost");
    }),
    /Reply lost/,
  );
  const failed = api.writeSnapshot()[0];
  api.retryWrite(failed.id);
  await h.settle();
  assert.deepEqual(flags, [false, true]);
  const methods = [],
    apiHook = hookHarness(
      "../app/live/api.ts",
      { "./direct-writes": api, "../date-time": { clientTime: () => ({}) } },
      {
        Error,
        fetch: async (_url, init) => {
          methods.push(init.method || "GET");
          return new Response(
            JSON.stringify({
              state: "added",
              finished_by: { actor: "user" },
              result: { entry_id: "already-committed" },
            }),
          );
        },
      },
    );
  const result = await apiHook.exports.resumeWrite(
    "drafts/item/hand-add",
    options({ proposal_hash: "same" }),
    12000,
    true,
  );
  assert.equal(result.result.entry_id, "already-committed");
  assert.deepEqual(methods, ["GET"], "Never repeat hand-add after its claim was consumed");
  apiHook.close();
});

test("An uncertain Settings response confirms matching committed metadata without a second write", async () => {
  const methods = [],
    h = hookHarness(
      "../app/live/api.ts",
      { "../date-time": { clientTime: () => ({}) } },
      {
        Error,
        fetch: async (_url, init) => {
          methods.push(init.method || "GET");
          return new Response(
            JSON.stringify({
              name: "Fictional committed name",
              currency: "INR",
              commit_id: "committed",
            }),
          );
        },
      },
    );
  const result = await h.exports.resumeWrite(
    "settings/name",
    options({ name: "Fictional committed name" }),
    12000,
    true,
  );
  assert.equal(result.replayed, true);
  assert.equal(result.commit_id, "committed");
  assert.deepEqual(methods, ["GET"]);
  h.close();
});

test("A ready signal preserves a confirmed-balance refusal from the canonical result", async () => {
  const refusal = {
    kind: "confirmed_balance",
    message: "A confirmed balance would change.",
    account: "Assets:Bank:Willow",
  };
  const h = hookHarness(
    "../app/live/api.ts",
    { "./direct-writes": fixture().api, "../date-time": { clientTime: () => ({}) } },
    {
      Error,
      fetch: async (url, init) => {
        if (init.method) return Response.json({ state: "queued", save_attempt: "accepted" });
        if (url.includes("/save-progress?"))
          return Response.json({ cursor: "done", ready: ["drafts/item@accepted"] });
        return Response.json({
          state: "failed",
          save_attempt: "accepted",
          error: refusal.message,
          refusal,
        });
      },
    },
  );
  try {
    await assert.rejects(
      h.exports.resumeWrite("drafts/item/usual", options({ rule_id: "rule" })),
      (error) =>
        error instanceof h.exports.ApiError &&
        JSON.stringify(error.refusal) === JSON.stringify(refusal),
    );
  } finally {
    h.close();
  }
});

test("Retry after a lost bill acceptance reuses the draft and exact request bytes", async () => {
  const { api } = fixture(),
    posts = [];
  const h = hookHarness(
    "../app/live/api.ts",
    { "./direct-writes": api, "../date-time": { clientTime: () => ({}) } },
    {
      Error,
      fetch: async (url, init) => {
        if (init.method) {
          posts.push([url, init.body]);
          if (posts.length === 1) throw new TypeError("Acceptance lost");
          return Response.json({ state: "queued", save_attempt: "accepted" });
        }
        if (url.includes("/save-progress?"))
          return Response.json({ cursor: "done", ready: ["drafts/same@accepted"] });
        return Response.json({ state: "added", save_attempt: "accepted", result: {} });
      },
    },
  );
  await assert.rejects(
    h.exports.request("drafts/same/bill", options({ stamp: "frozen", amount: "100.00" })),
  );
  const failed = api.writeSnapshot()[0];
  api.retryWrite(failed.id);
  await h.settle();
  assert.equal(api.writeSnapshot()[0].id, failed.id);
  assert.equal(api.writeSnapshot()[0].state, "saved");
  assert.deepEqual(posts, [posts[0], posts[0]]);
  h.close();
});

test("New account declarations and decisions keep unrelated failed requests available for exact Retry", async () => {
  for (const path of ["setup/accounts", "accounts", "review/actions"]) {
    const { api } = fixture();
    const original = { label: "Willow original", name: "Willow original", entry_id: "first" };
    await assert.rejects(
      api.enqueueWrite(path, options(original), async () => {
        throw Error("Fictional uncertain reply");
      }),
    );
    const first = api.writeSnapshot()[0];
    await api.enqueueWrite(
      path,
      options({ label: "Willow next", name: "Willow next", entry_id: "second" }),
      async () => ({}),
    );
    assert.equal(
      api.writeSnapshot().find((item) => item.id === first.id)?.body,
      JSON.stringify(original),
      path,
    );
    assert.equal(api.writeSnapshot().find((item) => item.id === first.id)?.state, "failed", path);
  }
});
