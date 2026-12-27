import "./test-isolation.mjs";
import assert from "node:assert/strict";
import test from "node:test";
import { deferred, hookHarness } from "./hook-harness.mjs";

const jsx = (type, props) => ({ type, props });

test("request(..., { conditional: true }), api.health(), and api.list() reuse 304 responses and preserve ETags across fresh: false", async () => {
  const calls = [];
  const responses = [
    // 1. request("trash", { conditional: true }) -> 200 with ETag
    () => Response.json({ items: [{ id: "one" }] }, { headers: { ETag: 'W/"trash-1"' } }),
    // 2. request("trash", { conditional: true }) -> 304
    () => new Response(null, { status: 304 }),
    // 3. request("trash", { conditional: true }) -> 200 fresh: false (must not overwrite ETag!)
    () =>
      Response.json(
        { items: [{ id: "stale" }], fresh: false },
        { headers: { ETag: 'W/"trash-stale"' } },
      ),
    // 4. request("trash", { conditional: true }) -> 304 reusing W/"trash-1"
    () => new Response(null, { status: 304 }),
    // 5. api.health() -> 200 ok: true with ETag
    () => Response.json({ ok: true }, { headers: { ETag: 'W/"health-1"' } }),
    // 6. api.health() -> 304
    () => new Response(null, { status: 304 }),
    // 7. api.health() -> 200 ok: false (must NOT be cached!)
    () => Response.json({ ok: false }, { headers: { ETag: 'W/"health-bad"' } }),
    // 8. api.health() -> 200 ok: true (must NOT send W/"health-bad")
    () => Response.json({ ok: true }, { headers: { ETag: 'W/"health-2"' } }),
    // 9. request("trash", { conditional: true }) after clearConditionalCache -> 200
    () => Response.json({ items: [] }, { headers: { ETag: 'W/"trash-2"' } }),
    // 10. api.list() -> 200 with ETag
    () =>
      Response.json([{ id: "draft-1", state: "editing", text: "Coffee", files: [] }], {
        headers: { ETag: 'W/"list-1"' },
      }),
    // 11. api.list() -> 304
    () => new Response(null, { status: 304 }),
  ];
  const h = hookHarness(
    "../app/live/api.ts",
    { "../date-time": { clientTime: () => ({}) } },
    {
      Error,
      fetch: async (url, init) => {
        calls.push({
          url,
          ifNoneMatch: init.headers?.["If-None-Match"],
          keepalive: init.keepalive,
        });
        return responses.shift()();
      },
    },
  );
  try {
    const first = await h.exports.request("trash", { conditional: true });
    assert.deepEqual(first, { items: [{ id: "one" }] });
    assert.equal(calls[0].ifNoneMatch, undefined);

    const second = await h.exports.request("trash", { conditional: true });
    assert.equal(second, first, "304 reuses the cached response object");
    assert.equal(calls[1].ifNoneMatch, 'W/"trash-1"');

    const stale = await h.exports.request("trash", { conditional: true });
    assert.equal(stale.fresh, false);
    assert.equal(calls[2].ifNoneMatch, 'W/"trash-1"');

    const afterStale = await h.exports.request("trash", { conditional: true });
    assert.equal(
      calls[3].ifNoneMatch,
      'W/"trash-1"',
      "A fresh: false response preserves the prior cached ETag",
    );
    assert.equal(afterStale, first, "304 after stale reuses the last fresh response");

    // Health conditional caching (caches only ok: true)
    const health1 = await h.exports.api.health();
    assert.deepEqual(health1, { ok: true });
    assert.equal(calls[4].ifNoneMatch, undefined);
    assert.equal(calls[4].keepalive, true);

    const health2 = await h.exports.api.health();
    assert.equal(health2, health1, "304 reuses cached ok: true health response");
    assert.equal(calls[5].ifNoneMatch, 'W/"health-1"');

    const healthBad = await h.exports.api.health();
    assert.deepEqual(healthBad, { ok: false });
    assert.equal(calls[6].ifNoneMatch, 'W/"health-1"');

    const healthRecovered = await h.exports.api.health();
    assert.deepEqual(healthRecovered, { ok: true });
    assert.equal(
      calls[7].ifNoneMatch,
      undefined,
      "ok: false health responses must never be cached",
    );

    // clearConditionalCache clears cached ETags
    h.exports.clearConditionalCache();
    await h.exports.request("trash", { conditional: true });
    assert.equal(calls[8].ifNoneMatch, undefined, "clearConditionalCache resets cached ETags");

    // api.list uses conditionalList and hits 304
    const list1 = await h.exports.api.list();
    assert.equal(list1.length, 1);
    assert.equal(list1[0].id, "draft-1");
    assert.equal(calls[9].ifNoneMatch, undefined);

    const list2 = await h.exports.api.list();
    assert.equal(list2.length, 1);
    assert.equal(list2[0].id, "draft-1");
    assert.equal(calls[10].ifNoneMatch, 'W/"list-1"');
  } finally {
    h.close();
  }
});

test("useRules reuses its module-level ETag across unmount and remount to hit 304", async () => {
  const calls = [];
  const api = hookHarness(
    "../app/live/api.ts",
    { "../date-time": { clientTime: () => ({}) } },
    {
      Error,
      fetch: async (url, init) => {
        calls.push({ url, ifNoneMatch: init.headers?.["If-None-Match"] });
        if (calls.length === 1)
          return Response.json(
            {
              rules: [{ id: "rent", description: "Birch rent" }],
              suggestions: [],
              projection: 2,
            },
            { headers: { ETag: 'W/"rules-2"' } },
          );
        return new Response(null, { status: 304 });
      },
    },
  );
  const h = hookHarness("../app/live/rules-api.ts", {
    "../data": { reloadData: async () => {} },
    "./add-patterns": { fetchAddPatterns: async () => ({ rules: [] }) },
    "../date-time": { clientTime: () => ({}) },
    "./use-drafts": { draftsChanged() {} },
    "./api": api.exports,
  });
  try {
    h.render((m) => m.useRules(true));
    await h.settle();
    const initial = h.current.data;
    assert.equal(calls.length, 1);
    assert.equal(calls[0].ifNoneMatch, undefined);
    assert.equal(initial.rules[0].id, "rent");

    // Unmount and remount the hook in the same module instance (e.g. Rules <-> Add navigation).
    h.close();
    h.render((m) => m.useRules(true));
    await h.settle();
    assert.equal(calls.length, 2);
    assert.equal(
      calls[1].ifNoneMatch,
      'W/"rules-2"',
      "Remounted useRules must send the module-cached ETag",
    );
    assert.equal(h.current.data, initial, "Remounted 304 reuses the cached RuleData object");
    assert.equal(h.current.ready, true);
  } finally {
    h.close();
    api.close();
  }
});

test("rules reads never overlap: callers share one, and later callers share the next", async () => {
  const reads = [];
  let running = 0;
  const h = hookHarness("../app/live/rules-api.ts", {
    "../data": { reloadData: async () => {} },
    "./add-patterns": { fetchAddPatterns: async () => ({ rules: [] }) },
    "../date-time": { clientTime: () => ({}) },
    "./use-drafts": { draftsChanged() {} },
    "./api": {
      readSnapshot: (path, previous, signal) => {
        assert.equal(++running, 1, "two rules reads overlapped");
        const read = deferred();
        reads.push({ path, previous, signal, ...read });
        return read.promise.finally(() => running--);
      },
    },
  });
  const reply = (projection, id) => ({
    etag: `W/"${projection}"`,
    value: { rules: [{ id }], suggestions: [], projection },
  });
  try {
    h.render((m) => m.useRules(true));
    const { refresh } = h.current;
    const together = [refresh(), refresh()];
    await h.settle();
    assert.equal(reads.length, 1, "callers in one moment share a read");
    assert.equal(reads[0].signal, undefined, "one caller's unmount must not cancel it");

    // A save lands here: its refresh must not accept the read already running.
    const after = [refresh(), refresh()];
    await h.settle();
    assert.equal(reads.length, 1);
    const old = reply(1, "old");
    reads[0].resolve(old);
    assert.deepEqual(
      (await Promise.all(together)).map((v) => v.rules[0].id),
      ["old", "old"],
    );
    await h.settle();
    assert.equal(reads.length, 2, "later callers share one following read");
    assert.equal(reads[1].previous, old);
    reads[1].resolve(reply(2, "saved"));
    assert.deepEqual(
      (await Promise.all(after)).map((v) => v.rules[0].id),
      ["saved", "saved"],
    );

    // A failed read does not block the next one.
    const failed = refresh();
    await h.settle();
    reads[2].reject(new Error("Offline"));
    await failed;
    await h.settle();
    assert.equal(h.current.error, "Offline");
    const recovered = refresh();
    await h.settle();
    reads[3].resolve(reply(3, "back"));
    assert.equal((await recovered).rules[0].id, "back");
  } finally {
    h.close();
  }
});

test("useDrafts dedupes passive triggers, preserves explicit refresh, and keeps working draft progress live", async () => {
  let healthCalls = 0,
    queueCalls = 0,
    healthHold = null,
    queueDrafts = [];
  const conditionalPaths = [];
  const h = hookHarness("../app/live/use-drafts.ts", {
    "../data": {
      savedViewRevision: () => 0,
      observeDataStatus() {},
      reloadData: async () => {},
    },
    "./api": {
      api: {
        health: () => {
          healthCalls++;
          return healthHold ? healthHold.promise : Promise.resolve({ ok: true });
        },
        queue: async () => {
          queueCalls++;
          return { drafts: queueDrafts, review: { revision: "r1", items: [], needs_you: 0 } };
        },
      },
      isRemoved: () => false,
      rememberRemoved() {},
      request: async (path, options) => {
        if (options?.conditional) conditionalPaths.push(path);
        return path === "trash"
          ? { items: [] }
          : path === "ledger-check"
            ? { available: false, checking: false, item: null }
            : { state: "ready", reason: null };
      },
    },
    "./statements-api": { statementsApi: { queue: async () => ({ sessions: [] }) } },
  });
  try {
    healthHold = deferred();
    h.render((m) => m.useDrafts());
    await h.settle();
    assert.equal(healthCalls, 1);

    // Passive focus + visibilitychange + pageshow while the initial passive poll is in flight
    // must NOT queue a second back-to-back poll.
    h.events.dispatchEvent(new Event("focus"));
    h.document.dispatchEvent(new Event("visibilitychange"));
    h.events.dispatchEvent(new Event("pageshow"));
    await h.settle();

    healthHold.resolve({ ok: true });
    healthHold = null;
    await h.settle();
    assert.equal(
      healthCalls,
      1,
      "Overlapping passive focus/visibility/pageshow must not double-poll",
    );
    assert.equal(queueCalls, 1);
    assert.deepEqual(
      conditionalPaths.sort(),
      ["agent-status", "ledger-check", "trash"],
      "useDrafts passes { conditional: true } on agent-status, trash, and ledger-check",
    );

    // Explicit drafts-changed while a passive poll is in flight MUST still trigger a follow-up pass.
    healthHold = deferred();
    h.events.dispatchEvent(new Event("focus"));
    await h.settle();
    assert.equal(healthCalls, 2);

    h.events.dispatchEvent(new Event("drafts-changed"));
    await h.settle();
    const releaseFirst = healthHold;
    healthHold = null;
    releaseFirst.resolve({ ok: true });
    await h.settle();
    assert.equal(
      healthCalls,
      3,
      "drafts-changed during an in-flight passive poll queues a follow-up pass",
    );

    // Explicit refresh() while a passive poll is in flight MUST also trigger a follow-up pass.
    healthHold = deferred();
    h.events.dispatchEvent(new Event("focus"));
    await h.settle();
    assert.equal(healthCalls, 4);

    const explicit = h.current.refresh();
    const releaseSecond = healthHold;
    healthHold = null;
    releaseSecond.resolve({ ok: true });
    await explicit;
    await h.settle();
    assert.equal(
      healthCalls,
      5,
      "Explicit refresh() during an in-flight passive poll queues a follow-up pass",
    );

    queueDrafts = [{ id: "draft-1", state: "working", created_at: "2026-11-01" }];
    h.events.dispatchEvent(new Event("drafts-changed"));
    await h.settle();
    const working = h.current.drafts;
    const pollsBeforeTick = queueCalls;
    await h.advance(3000);
    assert.equal(queueCalls, pollsBeforeTick + 1);
    assert.deepEqual(h.current.drafts, working);
    assert.notEqual(
      h.current.drafts,
      working,
      "A working draft's progress follows each Queue poll",
    );
  } finally {
    h.close();
  }
});

test("useDrafts resumes Queue polling after hide -> show while passive health fetch is in flight", async () => {
  const healthDeferreds = [];
  let queueCalls = 0;
  const h = hookHarness("../app/live/use-drafts.ts", {
    "../data": {
      savedViewRevision: () => 0,
      observeDataStatus() {},
      reloadData: async () => {},
    },
    "./api": {
      api: {
        health: () => {
          const d = deferred();
          healthDeferreds.push(d);
          return d.promise;
        },
        queue: async () => {
          queueCalls++;
          return { drafts: [], review: { revision: "r1", items: [], needs_you: 0 } };
        },
      },
      isRemoved: () => false,
      rememberRemoved() {},
      request: async (path) =>
        path === "trash"
          ? { items: [] }
          : path === "ledger-check"
            ? { available: false, checking: false, item: null }
            : { state: "ready", reason: null },
    },
    "./statements-api": { statementsApi: { queue: async () => ({ sessions: [] }) } },
  });
  try {
    h.render((m) => m.useDrafts());
    await h.settle();
    assert.equal(healthDeferreds.length, 1, "Initial passive health fetch starts");

    // Hide the tab while health #1 is still in flight, then become visible BEFORE health #1 settles.
    h.document.hidden = true;
    h.document.dispatchEvent(new Event("visibilitychange"));
    await h.settle();
    assert.equal(h.timers.size, 0, "Hiding cancels polling timers");

    h.document.hidden = false;
    h.document.dispatchEvent(new Event("visibilitychange"));
    await h.settle();
    assert.equal(
      healthDeferreds.length,
      2,
      "Becoming visible starts a fresh poll instead of being blocked by the aborted passive request",
    );

    // Late resolution of aborted health #1 must not clobber health #2 or call queue().
    healthDeferreds[0].resolve({ ok: true });
    await h.settle();
    assert.equal(queueCalls, 0, "Aborted health #1 must not proceed to queue()");

    // Completing health #2 fetches queue and schedules the next 30s poll timer.
    healthDeferreds[1].resolve({ ok: true });
    await h.settle();
    assert.equal(queueCalls, 1);
    assert.equal(h.timers.size, 1, "Fresh visible poll schedules the next polling timer");

    // Advancing 30s fires the next poll, proving Queue polling did not stall.
    await h.advance(30000);
    assert.equal(healthDeferreds.length, 3, "Scheduled poll timer fires after hide -> show");
    healthDeferreds[2].resolve({ ok: true });
    await h.settle();
    assert.equal(queueCalls, 2);
  } finally {
    h.close();
  }
});

test("WeeklyReview slows to 30s when idle, switches to 2s when active, and resumes on visibilitychange", async () => {
  const reads = [];
  let status = {
    enabled: false,
    day: "Monday",
    gate: { state: "ready" },
    active: null,
    history: [],
    next_offset: null,
  };
  const h = hookHarness("../app/review/weekly.tsx", {
    "../live/agent-status": { ReviewerRetry: "reviewer-retry" },
    "../live/agent-sign-in": { AgentSignIn: "sign-in", signsInHere: () => false },
    "../date-time": { formatTimestamp: (x) => x },
    "../ui": {
      dayLabel: (x) => x,
      plural: (n, word) => `${n} ${word}`,
      useQueryState: (_k, init) => [init, () => {}],
    },
    "../live/api": {
      request: async (path, options) => {
        reads.push({ path, conditional: options?.conditional });
        return status;
      },
    },
    "./api": { requestId: () => "req-1" },
    "./weekly-api": {
      reviewPost: async () => {
        status = {
          ...status,
          active: {
            run_id: "r1",
            state: "running",
            adapter: "codex",
            model: "m",
            effort: "high",
            period: [],
            checked: 0,
            issues: 0,
            batch_count: 1,
            committed_batches: 0,
          },
        };
      },
    },
    "./weekly-history": { ReviewEvidence: "evidence" },
    "react/jsx-runtime": { jsx, jsxs: jsx, Fragment: "fragment" },
  });
  const nodes = (node) =>
    !node || typeof node !== "object"
      ? []
      : Array.isArray(node)
        ? node.flatMap(nodes)
        : [node, ...nodes(node.props?.children)];
  try {
    h.render((m) => m.WeeklyReview({ agent: { state: "ready", reason: null }, foreground: false }));
    await h.settle();
    assert.equal(reads.length, 1);
    assert.equal(reads[0].conditional, true);

    // Idle: no poll at 29999ms, fires at 30000ms.
    await h.advance(29999);
    assert.equal(reads.length, 1, "Idle WeeklyReview waits 30s before polling");
    await h.advance(1);
    assert.equal(reads.length, 2);

    // Clicking "Review now" starts an active run and immediately switches to 2000ms polling.
    const startButton = nodes(h.current).find(
      (n) => n.type === "button" && n.props?.children === "Review now",
    );
    await startButton.props.onClick();
    await h.settle();
    assert.equal(reads.length, 3);
    await h.advance(2000);
    assert.equal(reads.length, 4, "Active WeeklyReview polls every 2000ms");

    // Hiding the document pauses polling; showing it resumes immediately.
    h.document.hidden = true;
    h.document.dispatchEvent(new Event("visibilitychange"));
    await h.advance(10000);
    assert.equal(reads.length, 4, "Hidden WeeklyReview does not poll");
    h.document.hidden = false;
    h.document.dispatchEvent(new Event("visibilitychange"));
    await h.settle();
    assert.equal(reads.length, 5, "Visible WeeklyReview resumes immediately");
  } finally {
    h.close();
  }
});

test("Trash skips duplicate 30s polling under LiveDraftsContext and reloads on trashCount changes", async () => {
  const reads = [];
  const context = { value: { trashCount: 1 } };
  const h = hookHarness(
    "../app/live/retention.tsx",
    {
      "./api": {
        request: async (path, options) => {
          reads.push({ path, conditional: options?.conditional });
          return { items: [] };
        },
        forgetRemoved() {},
      },
      "./context": { LiveDraftsContext: context },
      "./interaction": { useInteractionSnapshot: (items) => [items, {}, () => {}] },
      "../date-time": { formatTimestamp: (x) => x },
      "../ui": {
        Dialog: "dialog",
        PageHeader: "header",
        Icon: "icon",
        plural: (n, word) => `${n} ${word}`,
      },
      "react/jsx-runtime": { jsx, jsxs: jsx, Fragment: "fragment" },
    },
    { location: { search: "" }, URLSearchParams },
  );
  try {
    h.render((m) => m.default());
    await h.settle();
    assert.equal(reads.length, 1);
    assert.equal(reads[0].path, "trash");
    assert.equal(reads[0].conditional, true);
    assert.equal(h.timers.size, 0, "Trash inside LiveDraftsContext must not create a 30s interval");

    await h.advance(60000);
    assert.equal(reads.length, 1, "No duplicate 30s poll fires while inside LiveDraftsContext");

    context.value = { trashCount: 2 };
    h.render();
    await h.settle();
    assert.equal(reads.length, 2, "Trash reloads when live.trashCount changes");
  } finally {
    h.close();
  }
});

test("StatementDetail pauses polling on document.hidden and resumes on visibilitychange", async () => {
  const lists = [];
  const doc = Object.assign(new EventTarget(), {
    hidden: false,
    querySelector: () => null,
    querySelectorAll: () => [],
    getElementById: () => null,
  });
  const h = hookHarness(
    "../app/live/statement-detail.tsx",
    {
      "./agent-progress": { AgentProgress: "agent-progress" },
      "../date-time": { formatCalendarDate: (x) => x, formatTimestamp: (x) => x },
      "../ui": {
        Dialog: "dialog",
        Icon: "icon",
        PanelHeader: "header",
        announce() {},
        evidenceHref: () => "",
        money: String,
        plural: (n, word) => `${n} ${word}`,
        useQueryState: (_k, init) => [init, () => {}],
      },
      "../data": { dashboard: { meta: { accounts: {} } }, reloadData: async () => {} },
      "./api": { api: {}, ApiError: class extends Error {}, isRemoved: () => false },
      "./statement-account": { StatementAccount: "statement-account" },
      "./statements-api": {
        statementsApi: {
          list: (signal) => {
            const d = deferred();
            lists.push({ signal, ...d });
            return d.promise;
          },
          get: async () => {
            throw Error("unexpected get");
          },
        },
        statementHref: () => "",
        filedHref: () => "",
      },
      "./context": { LiveDraftsContext: { value: null } },
      "./ledger-check": { LEDGER_CHECK_HREF: "/expenses/queue/", ledgerCheckBlock: () => null },
      "react/jsx-runtime": { jsx, jsxs: jsx, Fragment: "fragment" },
    },
    {
      document: doc,
      performance: { getEntriesByType: () => [] },
      localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
      requestAnimationFrame: () => 1,
      cancelAnimationFrame() {},
      innerHeight: 900,
    },
  );
  try {
    h.render((m) => m.default({ initialId: "" }));
    assert.equal(lists.length, 1, "Initial mount fires a single list request");
    lists[0].resolve({ sessions: [], filed: [], accounts: [] });
    await h.settle();

    // Hiding the document clears the pending timer and stops background polling.
    doc.hidden = true;
    doc.dispatchEvent(new Event("visibilitychange"));
    await h.advance(5000);
    assert.equal(lists.length, 1, "Hidden StatementDetail does not poll");

    // Becoming visible immediately resumes polling.
    doc.hidden = false;
    doc.dispatchEvent(new Event("visibilitychange"));
    await h.settle();
    assert.equal(lists.length, 2, "Visible StatementDetail resumes polling immediately");
    lists[1].resolve({ sessions: [], filed: [], accounts: [] });
    await h.settle();
  } finally {
    h.close();
  }
});

test("statement poll accepts legacy lists and isolates ETags and pending deletes from detail", async () => {
  const id = "a".repeat(32),
    summary = {
      id,
      state: "review",
      original_name: "fictional.pdf",
      created_at: "2026-12-01",
      error: null,
      statement: {
        account: "Main",
        accountLabel: "Main card",
        currency: "USD",
        periodEnd: "2026-11-30",
      },
    },
    full = {
      sessions: [
        {
          ...summary,
          statement: { ...summary.statement, rows: ["purchase"] },
          plan: { items: ["decision"] },
        },
      ],
      accounts: ["Cash"],
      filed: [],
    },
    calls = [],
    writes = [],
    late = deferred();
  const response = (body, etag) => Response.json(body, { headers: { ETag: etag } });
  const replies = [
    () => response(full, '"legacy"'),
    () => new Response(null, { status: 304 }),
    () => response(full, '"full"'),
    () => late.promise,
    () => response({ sessions: [summary] }, '"queue"'),
    () => response({ sessions: [{ id }] }, '"incomplete"'),
    () => response({ sessions: [], fresh: false }, '"stale"'),
    () => {
      throw new TypeError("disconnected");
    },
    () => new Response(null, { status: 304 }),
    () => response({ sessions: [] }, '"removed"'),
    () => new Response(null, { status: 304 }),
    () => new Response(null, { status: 304 }),
  ];
  const api = hookHarness(
    "../app/live/api.ts",
    {
      "../date-time": {},
      "./direct-writes": { writeSnapshot: () => writes },
    },
    {
      Error,
      TypeError,
      fetch: async (url, init) => {
        calls.push([url, init.headers?.["If-None-Match"]]);
        return replies.shift()();
      },
    },
  );
  const h = hookHarness("../app/live/statements-api.ts", {
    "./api": api.exports,
    "../date-time": {},
  });
  const { queue, list, get } = h.exports.statementsApi;
  try {
    const legacy = await queue();
    assert.deepEqual(structuredClone(legacy), { sessions: [summary] });
    assert.equal((await queue()).sessions[0], legacy.sessions[0], "304 reuses only the caption");
    assert.equal((await list()).accounts[0], "Cash");
    const held = queue();
    assert.deepEqual(structuredClone((await queue()).sessions[0]), summary);
    late.resolve(response({ sessions: [] }, '"late"'));
    assert.deepEqual(structuredClone((await held).sessions[0]), summary);
    await assert.rejects(queue(), /incomplete/);
    const stale = await queue();
    assert.equal(stale.fresh, false);
    assert.deepEqual(structuredClone(stale.sessions[0]), summary);
    await assert.rejects(queue(), /Could not reach/);
    const visible = (await queue()).sessions;
    assert.deepEqual(structuredClone(visible[0]), summary);
    writes.push({ path: "statements/" + id, method: "DELETE", state: "saving" });
    assert.equal((await queue(undefined, visible)).sessions[0], visible[0]);
    assert.equal((await queue()).sessions.length, 0, "A new screen cannot resurrect a former row");
    assert.deepEqual((await get(id)).plan, full.sessions[0].plan);
    assert.deepEqual((await list()).sessions[0], full.sessions[0]);
    const path = "/expenses/api/statements",
      poll = path + "?view=queue-v1";
    assert.deepEqual(calls, [
      [poll, undefined],
      [poll, '"legacy"'],
      [path, undefined],
      [poll, '"legacy"'],
      [poll, '"legacy"'],
      [poll, '"queue"'],
      [poll, '"queue"'],
      [poll, '"queue"'],
      [poll, '"queue"'],
      [poll, '"queue"'],
      [poll, '"removed"'],
      [path, '"full"'],
    ]);
  } finally {
    h.close();
    api.close();
  }
});

test("only a fresh active Queue row can clear its own earlier removal", async () => {
  const writes = [];
  const state = hookHarness("../app/live/api.ts", {
    "../date-time": {},
    "./direct-writes": { writeSnapshot: () => writes },
  });
  const { rememberRemoved, isRemoved } = state.exports;
  const restored = [];
  state.events.addEventListener("item-restored", (event) => restored.push(event.detail));
  const draft = { id: "draft", state: "editing", created_at: "2026-12-02" };
  const statement = { id: "statement", state: "saved", created_at: "2026-12-02" };
  const listed = deferred();
  let trash = { items: [] },
    session = { sessions: [statement] };
  const h = hookHarness("../app/live/use-drafts.ts", {
    "../data": { savedViewRevision: () => 0 },
    "./api": {
      get removalRevision() {
        return state.exports.removalRevision;
      },
      rememberRemoved,
      isRemoved,
      restoreListedItem: state.exports.restoreListedItem,
      api: {
        health: async () => ({ ok: true }),
        queue: async () => ({ drafts: await listed.promise }),
      },
      request: async (path) => (path === "trash" ? trash : {}),
    },
    "./statements-api": { statementsApi: { queue: async () => session } },
  });
  try {
    rememberRemoved(draft);
    rememberRemoved(statement);
    h.render((m) => m.useDrafts());
    await h.settle();
    // Simulate another discard of the same id as an active read finishes.
    rememberRemoved(statement);
    rememberRemoved(draft);
    listed.resolve([draft]);
    await h.settle();
    assert.deepEqual(restored, []);
    const refresh = async () => {
      await h.current.refresh();
      await h.settle();
    };
    session = { sessions: [statement], fresh: false };
    trash = { items: [{ id: draft.id }] };
    await refresh();
    assert.deepEqual(restored, [], "Neither a stale list nor conflicting Trash proves a restore");
    session = { sessions: [statement] };
    trash = { items: [], fresh: false };
    await refresh();
    assert.deepEqual(restored, []);
    trash = { items: [] };
    writes.push({ path: "drafts/draft", method: "DELETE", state: "saving" });
    await refresh();
    assert.ok(isRemoved(draft.id));
    assert.deepEqual(restored, [statement.id]);
    assert.equal(h.current.statements[0].id, statement.id);
    writes.pop();
    await refresh();
    await refresh();
    assert.deepEqual(restored, [statement.id, draft.id], "Revalidation never repeats a restore");
    assert.equal(h.current.drafts[0].id, draft.id);
    assert.equal(isRemoved(draft.id), false);
  } finally {
    h.close();
    state.close();
  }
});
