import test from "node:test";
import assert from "node:assert/strict";
import { deferred, hookHarness, stubImports } from "./hook-harness.mjs";
import * as navigation from "../scripts/edit-navigation.mjs";
import * as recurringUI from "../scripts/recurring-ui.mjs";
const nodes = (n) =>
  !n || typeof n !== "object"
    ? []
    : Array.isArray(n)
      ? n.flatMap(nodes)
      : [n, ...nodes(n.props?.children)];
test("A back-forward-cache editor return reloads Queue instead of reviving a released form", () => {
  const target = new EventTarget(),
    replaced = [];
  const cleanup = navigation.watchEditRestores(
    target,
    { search: "?draft=kept", replace: (value) => replaced.push(value) },
    { state: { agentExpenseEditing: true } },
    "/expenses/queue/",
  );
  const event = new Event("pageshow");
  Object.defineProperty(event, "persisted", { value: true });
  target.dispatchEvent(new Event("pageshow"));
  assert.deepEqual(replaced, []);
  target.dispatchEvent(event);
  assert.deepEqual(replaced, ["/expenses/queue/"]);
  cleanup();
  target.dispatchEvent(event);
  assert.equal(replaced.length, 1);
});
test("The changed-entry notice belongs only to the month of its current entry", () => {
  assert.equal(navigation.showEntryChangedNotice("?edit_changed=2026-11", "2026-11"), true);
  assert.equal(navigation.showEntryChangedNotice("?edit_changed=2026-11", "2026-10"), false);
});
test("The first stale Rules list has one notice and usable controls", () => {
  const deps = stubImports("../app/rules.tsx"),
    writes = [];
  Object.assign(deps, {
    "react/jsx-runtime": {
      jsx: (type, props) => ({ type, props }),
      jsxs: (type, props) => ({ type, props }),
    },
    "../scripts/rule-sort.mjs": { sortRules: (r) => r },
    "./live/interaction": {
      useInteractionSnapshot: (d) => [d, {}, () => {}],
      useActionGuard: () => ({}),
    },
    "./data": { dashboard: { meta: { accounts: {} } } },
    "./ui": {
      PageHeader: "header",
      useQueryState: (name, value) => [value, (...args) => writes.push([name, ...args])],
    },
    "./live/rules-api": {
      useRules: () => ({ data: { rules: [], suggestions: [], fresh: false }, ready: true }),
      useRuleOperation: () => ({}),
    },
  });
  const h = hookHarness("../app/rules.tsx", deps, { location: { hash: "" } });
  try {
    h.render((m) => m.default({ online: true }));
    const page = nodes(h.current);
    assert.equal(page.find((n) => n.type === "header").props.subtitle, "Rules are catching up.");
    assert.ok(!page.some((n) => n.props?.role === "status"));
    assert.equal(page.find((n) => n.type === "button").props.disabled, false);
    const controls = page.filter((n) => n.type === "select");
    controls[0].props.onChange({ target: { value: "amount" } });
    controls[1].props.onChange({ target: { value: "desc" } });
    assert.deepEqual(writes, [
      ["sort", "amount", "replace"],
      ["direction", "desc", "replace"],
    ]);
  } finally {
    h.close();
  }
});

test("Versioned Rules actions wait for fresh data and serialize proposal clicks", async () => {
  const old = {
      id: "dues",
      description: "Willow membership",
      date: "2026-11-15",
      version: "old",
      schedule: { every: "month", from: "2026-11-15" },
      review: { id: "proposal", rule_verdict: "propose-removal", reason: "No recent payments" },
    },
    snapshot = (rule, projection = 1) => ({
      rules: [rule],
      suggestions: [],
      stamp: "same",
      projection,
    }),
    deps = stubImports("../app/rules.tsx"),
    writes = [],
    held = hookHarness("../app/live/interaction.ts");
  let live = { ...snapshot(old), fresh: false },
    wait = deferred(),
    error = "",
    refreshes = 0,
    saveSucceeds = true;
  const element = (type, props) => ({ type, props });
  Object.assign(deps, {
    "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
    "../scripts/rule-sort.mjs": { sortRules: (rules) => rules },
    "../scripts/recurring-ui.mjs": recurringUI,
    "./date-time": { localDate: () => "2026-11-15" },
    "./live/interaction": {
      useInteractionSnapshot: (...args) => held.render((m) => m.useInteractionSnapshot(...args)),
      useActionGuard: () => ({ begin: () => 0, unchanged: () => true, mounted: () => true }),
    },
    "./data": { dashboard: { meta: { accounts: {} } } },
    "./ui": { PageHeader: "page-header", useQueryState: (_, value) => [value], dayLabel: (x) => x },
    "./live/rules-api": {
      useRules: () => ({
        data: live,
        ready: true,
        refresh: () => {
          refreshes++;
          return wait.promise;
        },
      }),
      useRuleOperation: () => ({
        error,
        setError: (value) => (error = value),
        operate: async (body) => {
          writes.push(body);
          error = saveSucceeds ? "" : "The rule changed; reload it";
          return saveSucceeds;
        },
      }),
    },
  });
  const h = hookHarness("../app/rules.tsx", deps, { location: { hash: "" } });
  const row = () => nodes(h.current).find((n) => n.type === h.exports.RuleRow);
  const button = (name) =>
    nodes(h.exports.RuleRow(row().props)).find(
      (n) => n.type === "button" && n.props.children === name,
    );
  try {
    h.render((m) => m.default({ online: true }));
    assert.equal(button("Keep").props.disabled, false);
    const keep = button("Keep"),
      remove = button("Remove");
    keep.props.onClick();
    remove.props.onClick();
    await h.settle();
    h.render();
    assert.equal(button("Keep").props.disabled, true);
    assert.equal(button("Remove").props.disabled, true);
    assert.ok(nodes(h.exports.RuleRow(row().props)).some((n) => n.props?.role === "status"));
    assert.equal(refreshes, 1);
    assert.equal(writes.length, 0, "Keep must wait while the rebuild is held");
    wait.resolve((live = snapshot(old, 2)));
    await h.settle();
    assert.equal(writes.length, 1);
    assert.equal(writes[0].action, "kept");
    assert.equal(writes[0].version, "old");
    assert.equal(writes[0].review_proposal_id, "proposal");

    const replacement = { ...old, review: { ...old.review, id: "replacement" } };
    for (const changed of [replacement, { ...replacement, version: "edited" }]) {
      h.render();
      const clicked = row().props.rule;
      h.current.props.onPointerEnter();
      live = snapshot(changed, live.projection + 1);
      h.render();
      assert.equal(row().props.rule, clicked);
      assert.equal(
        nodes(h.current).find((n) => n.type === "page-header").props.subtitle,
        "Rules are catching up.",
      );
      wait = deferred();
      const calls = refreshes;
      button(changed === replacement ? "End" : "Remove").props.onClick();
      await h.settle();
      assert.equal(refreshes, calls + 1);
      assert.equal(writes.length, 1, "The held proposal cannot be sent");
      wait.resolve(live);
      await h.settle();
      h.render();
      assert.equal(error, "This rule changed; check it and try again");
      assert.equal(row().props.rule, changed);
      assert.equal(writes.length, 1);
    }

    error = "";
    h.current.props.onPointerEnter();
    h.render();
    saveSucceeds = false;
    button("Keep").props.onClick();
    // Simulate a commit landing after the click and the server refusing that operation.
    live = snapshot({ ...live.rules[0], version: "new" }, live.projection + 1);
    await h.settle();
    h.render();
    assert.equal(row().props.rule.version, "new");
    saveSucceeds = true;
    wait = deferred();
    button("Keep").props.onClick();
    assert.equal(writes.length, 2, "A rejected save gets a fresh read before another write");
    wait.resolve(live);
    await h.settle();
    assert.equal(writes.at(-1).version, "new");

    const current = { ...live.rules[0], review: null };
    live = { ...snapshot(current, live.projection + 1), fresh: false };
    h.render();
    wait = deferred();
    button("End").props.onClick();
    await h.settle();
    assert.equal(writes.length, 3, "End waits for a fresh version");
    wait.resolve((live = snapshot(current, live.projection + 1)));
    await h.settle();
    assert.equal(writes.at(-1).action, "ended");
    assert.equal(writes.at(-1).version, current.version);
    assert.equal(writes.at(-1).review_proposal_id, undefined);

    const rolledBack = snapshot(current, live.projection);
    live = { ...rolledBack, fresh: false };
    h.render();
    h.current.props.onPointerEnter();
    h.render();
    live = rolledBack;
    h.render();
    assert.equal(button("End").props.disabled, false);
    assert.equal(
      nodes(h.current).find((n) => n.type === "page-header").props.subtitle,
      "Regular payments, on your terms.",
      "A held row can recover when the same projection becomes fresh after rollback",
    );
  } finally {
    held.close();
    h.close();
  }
});

test("An End click stays pending across Rules mounts and checks the newest accepted version", async () => {
  for (const outcome of ["same", "detached changed", "remounted changed"]) {
    let remember;
    const reads = [],
      posts = [],
      postReply = deferred(),
      queue = hookHarness("../app/live/direct-writes.ts"),
      guard = hookHarness("../app/live/interaction.ts"),
      api = hookHarness("../app/live/rules-api.ts", {
        "../data": { reloadData: async () => {}, fetchGzipJson: async () => ({ rules: [] }) },
        "../date-time": { clientTime: () => ({}) },
        "./use-drafts": { draftsChanged() {} },
        "./api": {
          request(path, options) {
            if (options.method === "POST")
              return queue.exports.enqueueWrite(path, options, async () => {
                posts.push(JSON.parse(options.body));
                return postReply.promise;
              });
            const hold = deferred();
            reads.push({ ...hold, signal: options.signal });
            return hold.promise;
          },
        },
      }),
      element = (type, props) => ({ type, props }),
      page = hookHarness(
        "../app/rules.tsx",
        {
          ...stubImports("../app/rules.tsx"),
          "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
          "../scripts/rule-sort.mjs": { sortRules: (rules) => rules },
          "../scripts/recurring-ui.mjs": recurringUI,
          "./date-time": { localDate: () => "2026-11-15" },
          "./data": { dashboard: { meta: { accounts: {} } } },
          "./ui": {
            PageHeader: "page-header",
            useQueryState: (_, value) => [value],
            dayLabel: (x) => x,
          },
          "./live/direct-writes": queue.exports,
          "./live/interaction": {
            useInteractionSnapshot: (value) => [value, {}, () => {}],
            useActionGuard: () => guard.render((m) => m.useActionGuard()),
          },
          "./live/rules-api": {
            useRules: (_online, onAccepted) => {
              remember = onAccepted;
              return api.current.view;
            },
            useRuleOperation: () => api.current.op,
          },
        },
        { location: { hash: "" } },
      );
    const rule = {
      id: "dues",
      description: "Willow membership",
      date: "2026-11-15",
      version: "v1",
      schedule: { every: "month", from: "2026-11-15" },
    };
    const accepted = (value) => remember?.(value);
    const open = () =>
      api.render((m) => {
        const view = m.useRules(true, accepted);
        return { view, op: m.useRuleOperation(view.refresh) };
      });
    const endButton = () => {
      const row = nodes(page.current).find((n) => n.type === page.exports.RuleRow);
      return nodes(page.exports.RuleRow(row.props)).find(
        (n) => n.type === "button" && n.props.children === "End",
      );
    };
    try {
      open();
      reads[0].resolve({ rules: [rule], suggestions: [], projection: 1, fresh: false });
      await api.settle();
      page.render((m) => m.default({ online: true }));
      const ending = endButton().props.onClick();
      assert.equal(reads.length, 2);
      assert.equal(posts.length, 0);
      page.close();
      guard.close();
      api.close();
      assert.ok(!reads[1].signal?.aborted);
      if (outcome !== "detached changed") {
        open();
        reads[2].resolve({
          rules: [{ ...rule, version: outcome === "remounted changed" ? "v2" : "v1" }],
          suggestions: [],
          projection: 3,
        });
        await api.settle();
        page.render((m) => m.default({ online: true }));
        assert.equal(endButton().props.disabled, true, "The new mount shows the pending End");
        void endButton().props.onClick();
        await api.settle();
        assert.equal(posts.length, 0);
      }
      reads[1].resolve({
        rules: [{ ...rule, version: outcome === "detached changed" ? "v2" : "v1" }],
        suggestions: [],
        projection: 2,
      });
      if (outcome === "same") {
        await api.settle();
        page.render();
        assert.equal(endButton().props.disabled, true, "End stays pending while the POST is held");
      }
      postReply.resolve({});
      await ending;
      const [item] = queue.exports.writeSnapshot();
      assert.equal(queue.exports.writeSnapshot().length, 1);
      assert.equal(item.href, "/expenses/forecast/?section=rules#rule-dues");
      if (outcome !== "same") {
        assert.deepEqual(posts, []);
        assert.equal(item.state, "failed");
        assert.equal(item.reason, "This rule changed; check it and try again");
        assert.equal(item.retryable, false);
      } else {
        assert.deepEqual(posts, [{ action: "ended", rule_id: "dues", version: "v1" }]);
        assert.equal(item.state, "saved");
        page.render();
        assert.equal(endButton().props.disabled, false);
      }
    } finally {
      page.close();
      guard.close();
      api.close();
      queue.close();
    }
  }
});

test("Rule version refusals are final while uncertain writes retry the exact request", async () => {
  for (const failure of [
    "The rule changed; reload it",
    "The rule removal proposal changed; reload rules",
    new TypeError("Fictional connection failure"),
    new DOMException("Fictional timeout", "AbortError"),
    503,
  ]) {
    const final = typeof failure === "string",
      sent = [];
    const queue = hookHarness(
      "../app/live/direct-writes.ts",
      {},
      {
        location: { pathname: "/expenses/forecast/", search: "?section=rules" },
      },
    );
    const api = hookHarness(
      "../app/live/api.ts",
      {
        "./direct-writes": queue.exports,
        "../date-time": {},
      },
      {
        Error,
        TypeError,
        fetch: async (url, options) => {
          if (url.includes("/api/save-progress?")) return Response.json({}, { status: 404 });
          sent.push({ url, body: options.body });
          if (sent.length > 1) return Response.json({});
          if (final) return Response.json({ detail: failure }, { status: 409 });
          if (typeof failure === "number") return Response.json({}, { status: failure });
          throw failure;
        },
      },
    );
    try {
      const path = "rules/operations/" + "a".repeat(32),
        body = JSON.stringify({ action: "ended", rule_id: "dues", version: "v1" });
      await assert.rejects(api.exports.request(path, { method: "POST", body }));
      const [failed] = queue.exports.writeSnapshot();
      assert.equal(failed.retryable, !final);
      await queue.exports.retryWrite(failed.id);
      assert.deepEqual(sent, final ? [sent[0]] : [sent[0], sent[0]]);
      assert.equal(queue.exports.writeSnapshot()[0].state, final ? "failed" : "saved");
    } finally {
      api.close();
      queue.close();
    }
  }
});

test("Queue Discard keeps its own draft form and never imports another kept edit for the same entry", async () => {
  const stored = new Map(),
    sent = [],
    base = { entry: { description: "Draft A server words" } },
    ledger = { meta: { ledger: { id: "fixture" } } };
  for (const [name, value] of Object.entries({
    form: { entry: { description: "Draft B words" } },
    sources: ["Bills/b.png"],
    reason: "B reason",
    version: "v",
  })) {
    stored.set("ledger-form-fixture-hand-B-" + name, JSON.stringify(value));
    stored.set("ledger-form-fixture-hand-entry-" + name, JSON.stringify(value));
  }
  const api = {
    claim: async (_id, token) => ({ claim_token: token, form: base }),
    handForm: async (...args) => sent.push(args),
    release: async () => {},
    discard: async () => {},
  };
  const h = hookHarness(
    "../app/live/edit-recovery.ts",
    { "./api": { api }, "../data": { dashboard: ledger }, "./retained-state": "actual" },
    {
      sessionStorage: {
        getItem: (k) => stored.get(k) ?? null,
        setItem: (k, v) => stored.set(k, v),
        removeItem: (k) => stored.delete(k),
      },
    },
  );
  await h.exports.discardEdit({
    id: "A",
    state: "question",
    correction: { entry_id: "entry", sources: ["Bills/a.png"], reason: "A reason" },
  });
  assert.equal(sent[0][2].entry.description, "Draft A server words");
  assert.deepEqual(sent[0].slice(3), [["Bills/a.png"], "A reason"]);
  assert.equal(stored.get("ledger-form-fixture-hand-B-reason"), JSON.stringify("B reason"));
});

function detailHarness(items = [], options = {}) {
  const deps = stubImports("../app/live/drafts.tsx"),
    calls = [],
    checks = [],
    retries = [],
    listeners = new Set();
  let writes = items;
  const api = {
    retryCheck: () => {
      let resolve;
      const promise = new Promise((r) => (resolve = r));
      checks.push({ resolve });
      return promise;
    },
    retry: (...args) => {
      calls.push(args);
      return options.retry?.(...args) ?? Promise.resolve({ state: "queued" });
    },
  };
  Object.assign(deps, {
    "react/jsx-runtime": {
      jsx: (type, props) => ({ type, props }),
      jsxs: (type, props) => ({ type, props }),
    },
    "../data": { dashboard: { meta: { ledger: { id: "fixture" }, accounts: {} } } },
    "../ui": {
      Dialog: "dialog",
      Icon: "icon",
      formatTimestamp: (x) => x,
      announce: options.announce,
    },
    "../date-time": { formatTimestamp: (x) => x },
    "./api": { api: options.api || api, ApiError: options.ApiError || Error },
    "./answers": { useAnswer: () => ({ flush: async () => {}, clear() {} }) },
    "./write-completion": { useCommittedError: () => ["", () => {}] },
    "./direct-writes": options.direct || {
      writeSnapshot: () => writes,
      subscribeWrites: (fn) => {
        listeners.add(fn);
        return () => listeners.delete(fn);
      },
    },
    "./edit-recovery": {
      discardEdit: async () => {},
      prepareFixRetry: (d) => api.retryCheck(d.id),
      runFixRetry: (d, p) => api.retry(d.id, p.replace_edits ? p.version : undefined),
      editSaveReason: (d) =>
        d.correction_save
          ? "Save is in progress."
          : writes.some(
                (w) =>
                  w.path === `entries/entry/corrections/${d.id}` &&
                  ["queued", "saving", "waiting", "failed", "interrupted"].includes(w.state),
              )
            ? "Save’s result is unknown."
            : "",
    },
  });
  const draft = {
    id: "d".repeat(32),
    state: "failed",
    text: "Fictional fix",
    created_at: "2026-11-10",
    files: [],
    questions: [],
    correction: {
      entry_id: "entry",
      version: "version",
      sources: [],
      before: { description: "Saved entry", postings: [] },
    },
    ledger_fix: { state: "failed", title: "Fictional fix" },
    hand_form: { entry: { description: "Kept owner edits" } },
    ...options.draft,
  };
  const h = hookHarness("../app/live/drafts.tsx", deps);
  h.render((m) => m.DraftDetail({ draft, onAction: async () => {} }));
  return {
    h,
    draft,
    calls,
    checks,
    button: (label) =>
      nodes(h.current).find((n) => n.type === "button" && n.props.children === label),
    writes: (next) => {
      writes = next;
      listeners.forEach((fn) => fn());
    },
  };
}
for (const trashed of [true, false]) {
  test(`Queue Discard during Retry uses a fresh ID and ${trashed ? "reports the move to Trash" : "keeps the item visible without a Trash notice"}`, async () => {
    const write = hookHarness(
      "../app/live/direct-writes.ts",
      {},
      {
        Error,
        location: { pathname: "/expenses/queue/", search: "" },
      },
    );
    const direct = write.exports;
    const replay = deferred(),
      operations = [],
      notices = [];
    const transport = hookHarness(
      "../app/live/api.ts",
      {
        "./direct-writes": direct,
        "../date-time": { clientTime: () => ({}) },
      },
      {
        Error,
        fetch: async (_url, init) => {
          if (init.method !== "DELETE") return Response.json({});
          operations.push(new Headers(init.headers).get("X-Retention-Operation"));
          if (operations.length === 1) throw Error("Lost reply");
          if (operations.length === 2) return replay.promise;
          return trashed ? new Response(null, { status: 204 }) : Response.json({ trashed: false });
        },
      },
    );
    const api = transport.exports.api;
    const g = detailHarness([], {
      api,
      direct,
      announce: (message) => notices.push(message),
      draft: { correction: undefined, ledger_fix: undefined, hand_form: undefined },
    });
    try {
      await assert.rejects(api.discard(g.draft.id), /Lost reply/);
      const retry = direct.retryWrite(direct.writeSnapshot()[0].id);
      await g.h.settle();
      assert.ok(operations[0]);
      assert.deepEqual(operations, [operations[0], operations[0]]);
      assert.equal(g.button("Discard").props.disabled, false);
      g.button("Discard").props.onClick();
      await g.h.settle();
      assert.deepEqual(notices, []);
      replay.resolve(Response.json({ trashed: false }));
      await retry;
      await g.h.settle();
      assert.deepEqual(
        {
          requests: operations.length,
          fresh: Boolean(operations[2] && operations[2] !== operations[0]),
          notices,
          removed: transport.exports.isRemoved(g.draft.id),
        },
        {
          requests: 3,
          fresh: true,
          notices: trashed ? ["Item moved to Trash."] : [],
          removed: trashed,
        },
      );
    } finally {
      g.h.close();
      transport.close();
      write.close();
    }
  });
}
test("Retry shows password fields as soon as a stale Queue detail is refused", async () => {
  class Refusal extends Error {
    receiptPasswordsNeeded = ["file"];
  }
  const g = detailHarness([], {
    draft: {
      correction: undefined,
      ledger_fix: undefined,
      hand_form: undefined,
      files: [{ id: "file", original_name: "Locked receipt.pdf" }],
    },
    ApiError: Refusal,
    retry: async () => {
      throw new Refusal("Enter the password again for Locked receipt.pdf.");
    },
  });
  const password = () => nodes(g.h.current).find((node) => node.props?.type === "password");
  try {
    assert.equal(password(), undefined);
    g.button("Retry").props.onClick();
    await g.h.settle();
    assert.ok(password());
    assert.equal(g.button("Retry").props.disabled, true);
  } finally {
    g.h.close();
  }
});

test("Queue only offers a person payer already used by the entry", () => {
  const path = "../app/live/drafts.tsx";
  const person = "Liabilities:Payables:Rowan";
  const deps = stubImports(path);
  Object.assign(deps, {
    "react/jsx-runtime": {
      jsx: (type, props) => ({ type, props }),
      jsxs: (type, props) => ({ type, props }),
    },
    "../data": {
      dashboard: {
        meta: {
          accounts: {
            "Assets:Cash": { kind: "cash", currency: "USD", label: "Cash" },
            [person]: { kind: "person", currency: "USD", label: "Rowan" },
            "Liabilities:Payables:Robin": { kind: "person", currency: "USD", label: "Robin" },
          },
        },
      },
    },
    "../ui": { Icon: "icon" },
    "../date-time": { formatTimestamp: (value) => value },
    "./answers": { useAnswer: () => ({ text: "" }) },
    "./write-completion": { useCommittedError: () => ["", () => {}] },
    "./direct-writes": { subscribeWrites: () => () => {} },
    "./edit-recovery": { editSaveReason: () => "" },
  });
  const draft = {
    id: "d".repeat(32),
    state: "question",
    text: "Lunch 12",
    created_at: "2026-11-10T12:00:00Z",
    files: [],
    runs: [],
    questions: [{ question: "Which account did you pay from?", answer: null }],
  };
  const h = hookHarness(path, deps);
  const options = () => {
    h.render((m) => m.DraftDetail({ draft, onAction: async () => {} }));
    return nodes(h.current)
      .filter((n) => n.type === "option")
      .map((n) => n.props.value);
  };
  try {
    assert.deepEqual(options(), ["", "Assets:Cash"]);
    draft.last_proposal = { entry: { postings: [{ account: person }] } };
    assert.deepEqual(options(), ["", "Assets:Cash", person]);
  } finally {
    h.close();
  }
});

test("Fix Retry asks before replacing kept changes and Keep my changes never queues it", async () => {
  const g = detailHarness();
  try {
    g.button("Retry").props.onClick();
    await g.h.settle();
    assert.equal(g.calls.length, 0);
    assert.equal(g.checks.length, 1);
    g.checks[0].resolve({ replace_edits: true, version: "kept-version" });
    await g.h.settle();
    assert.ok(nodes(g.h.current).some((n) => n.type === "dialog"));
    g.button("Keep my changes").props.onClick();
    await g.h.settle();
    assert.equal(g.calls.length, 0);
    g.button("Retry").props.onClick();
    await g.h.settle();
    g.checks[1].resolve({ replace_edits: true, version: "kept-version" });
    await g.h.settle();
    g.button("Ask the agent again").props.onClick();
    await g.h.settle();
    assert.deepEqual(g.calls, [[g.draft.id, "kept-version"]]);
    g.button("Retry").props.onClick();
    await g.h.settle();
    g.checks[2].resolve({ replace_edits: false, version: "unchanged" });
    await g.h.settle();
    assert.equal(g.calls.length, 2);
    assert.equal(g.calls[1][1], undefined);
    assert.ok(!nodes(g.h.current).some((n) => n.type === "dialog"));
  } finally {
    g.h.close();
  }
});
test("Queue Discard stays disabled with a reason while this edit Save is pending or unknown", async () => {
  const path = "entries/entry/corrections/" + "d".repeat(32),
    g = detailHarness([{ path, state: "saving" }]);
  try {
    assert.equal(g.button("Discard proposal").props.disabled, true);
    assert.match(JSON.stringify(g.h.current), /Save/);
    g.writes([{ path, state: "failed", outcomeUnknown: true }]);
    await g.h.settle();
    assert.equal(g.button("Discard proposal").props.disabled, true);
    g.writes([]);
    await g.h.settle();
    assert.equal(g.button("Discard proposal").props.disabled, false);
  } finally {
    g.h.close();
  }
});
test("Queued fix Discard without recovery goes straight to the atomic discard endpoint", async () => {
  const calls = [],
    stored = new Map(),
    h = hookHarness(
      "../app/live/edit-recovery.ts",
      {
        "./api": {
          api: {
            claim: async () => {
              throw Error("A queued discard must not claim then release");
            },
            discard: async (...args) => calls.push(args),
          },
        },
        "../data": { dashboard: { meta: { ledger: { id: "fixture" } } } },
        "./retained-state": "actual",
      },
      {
        sessionStorage: {
          getItem: (k) => stored.get(k) ?? null,
          setItem: (k, v) => stored.set(k, v),
          removeItem: (k) => stored.delete(k),
        },
      },
    );
  await h.exports.discardEdit({
    id: "queued",
    state: "queued",
    files: [],
    correction: { entry_id: "entry", sources: [] },
    ledger_fix: { state: "queued" },
  });
  assert.deepEqual(calls, [["queued", undefined]]);
});

test("Retry includes browser-kept edits in its question and clears only the confirmed recovery", async () => {
  const stored = new Map(),
    calls = [],
    draft = {
      id: "retry",
      state: "failed",
      correction: { entry_id: "entry", sources: [], reason: "" },
    },
    base = { entry: { description: "Agent baseline" } };
  for (const [field, value] of Object.entries({
    form: { entry: { description: "Browser kept edit" } },
    sources: ["Bills/kept.png"],
    reason: "Browser reason",
    version: "v",
  }))
    stored.set("ledger-form-fixture-hand-retry-" + field, JSON.stringify(value));
  const api = {
    claim: async (_id, token) => {
      calls.push(["claim"]);
      return { claim_token: token, form: base, draft };
    },
    handForm: async (...args) => calls.push(["form", ...args]),
    release: async (...args) => calls.push(["release", ...args]),
    retryCheck: async () => {
      calls.push(["check"]);
      return { replace_edits: true, version: "confirmed" };
    },
    retry: async (...args) => calls.push(["retry", ...args]),
  };
  const h = hookHarness(
    "../app/live/edit-recovery.ts",
    {
      "./api": { api },
      "../data": { dashboard: { meta: { ledger: { id: "fixture" } } } },
      "./retained-state": "actual",
    },
    {
      sessionStorage: {
        getItem: (k) => stored.get(k) ?? null,
        setItem: (k, v) => stored.set(k, v),
        removeItem: (k) => stored.delete(k),
      },
    },
  );
  const prepared = await h.exports.prepareFixRetry(draft);
  assert.deepEqual(
    calls.map((c) => c[0]),
    ["claim", "form", "release", "check"],
  );
  assert.equal(calls[1][3].entry.description, "Browser kept edit");
  assert.equal(calls[1][5], "Browser reason");
  assert.equal([...stored.keys()].filter((k) => k.startsWith("ledger-form")).length, 4);
  await h.exports.runFixRetry(draft, prepared);
  assert.deepEqual(calls.at(-1), ["retry", "retry", "confirmed"]);
  assert.equal([...stored.keys()].filter((k) => k.startsWith("ledger-form")).length, 0);
});
test("Save-aware discard guard distinguishes this draft from other writes and known refusals", () => {
  const h = hookHarness(
      "../app/live/edit-recovery.ts",
      {
        "./api": { api: {} },
        "../data": { dashboard: { meta: { ledger: { id: "fixture" } } } },
        "./retained-state": "actual",
      },
      { sessionStorage: { getItem: () => null } },
    ),
    d = { id: "draft", correction: { entry_id: "entry" } },
    path = "entries/entry/corrections/draft";
  for (const state of ["queued", "saving", "waiting", "interrupted"])
    assert.match(h.exports.editSaveReason(d, [{ path, state }]), /Save/);
  assert.match(
    h.exports.editSaveReason(d, [{ path, state: "failed", outcomeUnknown: true }]),
    /unknown/,
  );
  assert.equal(h.exports.editSaveReason(d, [{ path, state: "failed", outcomeUnknown: false }]), "");
  assert.equal(
    h.exports.editSaveReason(d, [{ path: "entries/entry/corrections/other", state: "saving" }]),
    "",
  );
});

test("Retry acknowledgement preserves a successor claim and identical recovery bytes", async () => {
  const stored = new Map(),
    draft = {
      id: "retry-owner",
      state: "failed",
      correction: { entry_id: "entry", sources: [], reason: "" },
    };
  let resolve;
  for (const [field, value] of Object.entries({
    form: { entry: { description: "Kept" } },
    sources: [],
    reason: "",
    version: "v",
  }))
    stored.set("ledger-form-fixture-hand-retry-owner-" + field, JSON.stringify(value));
  const api = {
    claim: async (_id, token) => ({ claim_token: token, form: { entry: {} }, draft }),
    handForm: async () => {},
    release: async () => {},
    retryCheck: async () => ({ replace_edits: true, version: "hash" }),
    retry: () => new Promise((r) => (resolve = r)),
  };
  const h = hookHarness(
    "../app/live/edit-recovery.ts",
    {
      "./api": { api },
      "../data": { dashboard: { meta: { ledger: { id: "fixture" } } } },
      "./retained-state": "actual",
    },
    {
      sessionStorage: {
        getItem: (k) => stored.get(k) ?? null,
        setItem: (k, v) => stored.set(k, v),
        removeItem: (k) => stored.delete(k),
      },
    },
  );
  const prepared = await h.exports.prepareFixRetry(draft),
    saving = h.exports.runFixRetry(draft, prepared);
  stored.set("hand-claim-fixture-retry-owner", "successor");
  resolve({ state: "queued" });
  await saving;
  assert.equal([...stored.keys()].filter((k) => k.startsWith("ledger-form")).length, 4);
  assert.equal(stored.get("hand-claim-fixture-retry-owner"), "successor");
});

test("Resolved notice Discard does not wait for an edit claim when there are no local edits", async () => {
  const calls = [],
    stored = new Map();
  let release;
  const held = new Promise((resolve) => (release = resolve));
  const api = {
    claim: async (_id, token) => {
      calls.push("claim");
      await held;
      return { claim_token: token, form: { entry: { description: "Server proposal" } } };
    },
    handForm: async () => calls.push("form"),
    discard: async () => calls.push("discard"),
  };
  const h = hookHarness(
    "../app/live/edit-recovery.ts",
    {
      "./api": { api },
      "../data": { dashboard: { meta: { ledger: { id: "fixture" } } } },
      "./retained-state": "actual",
    },
    {
      sessionStorage: {
        getItem: (k) => stored.get(k) ?? null,
        setItem: (k, v) => stored.set(k, v),
        removeItem: (k) => stored.delete(k),
      },
    },
  );
  const work = h.exports.discardEdit({
    id: "resolved",
    state: "question",
    files: [],
    correction: { entry_id: "entry", sources: [] },
    ledger_fix: { state: "resolved" },
  });
  try {
    await Promise.resolve();
    assert.deepEqual(
      calls,
      ["discard"],
      "Discarding a resolved notice has no edit claim to wait for",
    );
    await work;
  } finally {
    release();
    await work;
    h.close();
  }
});

test("Resolved notice Discard still keeps browser edits in Trash", async () => {
  const stored = new Map(),
    sent = [],
    draft = {
      id: "resolved-kept",
      state: "question",
      files: [],
      correction: { entry_id: "entry", sources: [], reason: "" },
      ledger_fix: { state: "resolved" },
    };
  for (const [field, value] of Object.entries({
    form: { entry: { description: "Kept owner edit" } },
    sources: ["Bills/kept.png"],
    reason: "Kept reason",
    version: "v",
  }))
    stored.set("ledger-form-fixture-hand-resolved-kept-" + field, JSON.stringify(value));
  const api = {
    claim: async (_id, token) => ({
      claim_token: token,
      form: { entry: { description: "Server proposal" } },
    }),
    handForm: async (...args) => sent.push(args),
    discard: async () => {
      assert.equal(sent[0][2].entry.description, "Kept owner edit");
      assert.deepEqual(JSON.parse(JSON.stringify(sent[0].slice(3))), [
        ["Bills/kept.png"],
        "Kept reason",
      ]);
    },
  };
  const h = hookHarness(
    "../app/live/edit-recovery.ts",
    {
      "./api": { api },
      "../data": { dashboard: { meta: { ledger: { id: "fixture" } } } },
      "./retained-state": "actual",
    },
    {
      sessionStorage: {
        getItem: (k) => stored.get(k) ?? null,
        setItem: (k, v) => stored.set(k, v),
        removeItem: (k) => stored.delete(k),
      },
    },
  );
  try {
    await h.exports.discardEdit(draft);
    assert.equal([...stored.keys()].filter((k) => k.startsWith("ledger-form")).length, 0);
  } finally {
    h.close();
  }
});
