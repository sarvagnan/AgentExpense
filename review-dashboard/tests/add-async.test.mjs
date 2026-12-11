import "./test-isolation.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { deferred, hookHarness, stubImports } from "./hook-harness.mjs";
import * as recurring from "../scripts/recurring-ui.mjs";
import ruleCardRefusals from "../server/tests/fixtures/rule-card-refusals.json" with { type: "json" };

const id = "a".repeat(32),
  file = {
    id: "receipt",
    original_name: "Fictional-receipt.png",
    media_type: "image/png",
    size: 20,
  };
class ApiError extends Error {
  constructor(status, message, body) {
    super(message);
    this.status = status;
    this.refusal = body?.detail;
  }
}
function composerFixture(overrides = {}) {
  let saved = overrides.initial || null,
    record = { id, text: "", state: "editing", files: [], declined_rules: [] };
  const calls = [],
    removed = new Set();
  const api = {
    list: async () => [],
    get: async () => ({ ...record }),
    create: async (text) => {
      record = { ...record, text };
      return { ...record };
    },
    edit: async (_id, text) => {
      calls.push(text);
      record = { ...record, text };
      return { ...record };
    },
    save: async () => ({ ...record, state: "queued" }),
    remove: async () => {
      record = { ...record, files: [] };
    },
    cancelUpload: async () => ({ ...record }),
    ...overrides.api,
  };
  const dependencies = {
    "./add-intake": { useAddInterpretation: () => ({ value: null, busy: false, error: "" }) },
    "./add-visit": { rememberResults() {} },
    "../date-time": { clientTime: () => ({}) },
    "../data": {
      dashboard: { meta: { ledger: { modules: {} }, accounts: {} } },
    },
    "./add-patterns": {
      fetchAddPatterns: async () => ({ patterns: {}, people: [], accounts: [] }),
    },
    "../../scripts/account-metadata.mjs": { paymentAccounts: () => ({}) },
    "../ui": { announce() {} },
    "./api": {
      api,
      ApiError,
      isRemovalPending: () => false,
      isRemoved: (value) => removed.has(value),
      request: async () => ({}),
      upload: async () => {
        record = { ...record, files: [file] };
      },
      ...overrides.transport,
    },
    "./builder": {
      buildSentence: (text) => ({ fields: { what: { value: text } } }),
      draftPieces: (built) => built,
    },
    "./persistence": {
      readStored: () => saved,
      writeStored: (_key, next) => {
        saved = next;
        return true;
      },
      findRecoveryDraft: () => null,
      restorePieceEdits: () => ({}),
    },
    "./use-drafts": { draftsChanged() {} },
    ...overrides.dependencies,
  };
  const h = hookHarness("../app/live/composer.ts", dependencies, overrides.globals);
  let active = true;
  h.render((m) => m.useComposer(active));
  return {
    h,
    api,
    calls,
    removed,
    get saved() {
      return saved;
    },
    get record() {
      return record;
    },
    set record(next) {
      record = next;
    },
    type(text) {
      h.current.update({ ...h.current.form, text });
      h.render();
    },
    active(value) {
      active = value;
      h.render();
    },
  };
}

test("Add defers local recovery to the next task and flushes pending words on departure", async () => {
  const f = composerFixture(),
    { h } = f;
  try {
    await h.settle();
    h.current.update({ ...h.current.form, text: "First fictional meal" }, true);
    h.render();
    assert.equal(f.saved, null);
    await h.advance(0);
    assert.equal(f.saved.text, "First fictional meal");
    h.current.update({ ...h.current.form, text: "Newer fictional meal" }, true);
    h.render();
    assert.equal(f.saved.text, "First fictional meal");
    h.events.dispatchEvent(new Event("pagehide"));
    assert.equal(f.saved.text, "Newer fictional meal");
  } finally {
    h.close();
  }
});

test("Add autosave waits 350ms, serializes held edits, and preserves newer words across a late response", async () => {
  const f = composerFixture(),
    { h } = f;
  try {
    await h.settle();
    f.type("First meal");
    await h.advance(349);
    assert.equal(f.record.text, "");
    assert.equal(f.calls.length, 0);
    await h.advance(1);
    assert.equal(f.record.text, "First meal");
    assert.equal(f.calls.length, 0, "Initial create already synced First meal");
    const held = deferred();
    let entered = false;
    f.api.edit = async (_id, text) => {
      f.calls.push(text);
      if (!entered) {
        entered = true;
        return held.promise;
      }
      return { ...f.record, text };
    };
    f.type("Second meal");
    await h.advance(350);
    assert.ok(entered);
    f.type("Third meal");
    await h.advance(350);
    assert.equal(f.calls.at(-1), "Second meal", "No competing autosave");
    held.resolve({ ...f.record, text: "Second meal" });
    await h.settle();
    assert.equal(f.calls.at(-1), "Third meal");
    assert.equal(h.current.form.text, "Third meal");
    assert.equal(h.current.draft.text, "Third meal");
    assert.equal(f.saved.text, "Third meal");
    assert.equal(h.current.syncError, "");
  } finally {
    h.close();
  }
});

test("Discard during a held autosave ignores its late failure and keeps the next expense", async () => {
  const f = composerFixture(),
    { h } = f;
  try {
    await h.settle();
    f.type("First meal");
    await h.advance(350);
    const held = deferred();
    f.api.edit = () => held.promise;
    f.type("Old words");
    await h.advance(350);
    f.removed.add(id);
    h.current.forgetDiscarded(id);
    h.render();
    f.type("Next meal");
    held.reject(Error("Item moved to Trash"));
    await h.settle();
    assert.equal(h.current.form.text, "Next meal");
    assert.equal(h.current.syncError, "", "A gone item must not show a late autosave error");
    assert.equal(h.current.draft, null);
  } finally {
    h.close();
  }
});

test("Add waits for a held autosave before saving and refuses duplicate clicks; route changes retain the next input", async () => {
  const f = composerFixture(),
    { h } = f;
  try {
    await h.settle();
    f.type("First meal");
    await h.advance(350);
    const held = deferred(),
      saving = deferred();
    let submits = 0;
    f.api.edit = () => held.promise;
    f.type("Final words");
    await h.advance(350);
    f.api.save = () => {
      submits++;
      return saving.promise;
    };
    const run = h.current.save();
    await h.settle();
    assert.equal(h.current.saving, true);
    assert.equal(submits, 0);
    assert.equal(await h.current.save(), undefined);
    held.resolve({ ...f.record, text: "Final words" });
    await h.settle();
    assert.equal(submits, 1);
    f.active(false);
    saving.resolve({ ...f.record, state: "queued" });
    assert.equal(await run, true);
    await h.settle();
    f.active(true);
    f.type("Next meal");
    await h.settle();
    assert.equal(h.current.form.text, "Next meal");
    assert.equal(h.current.saving, false);
  } finally {
    h.close();
  }
});

test("Confirmed balance refusal has no save-bar error; ordinary save failures retain theirs", async () => {
  const f = composerFixture(),
    { h } = f;
  try {
    await h.settle();
    f.type("Fictional meal");
    await h.advance(350);
    f.api.save = async () => {
      throw new ApiError(409, "A confirmed balance would change.", {
        detail: { kind: "confirmed_balance" },
      });
    };
    assert.equal(await h.current.save(), false);
    await h.settle();
    assert.equal(h.current.error, "");
    assert.equal(h.current.form.text, "Fictional meal");
    f.api.save = async () => {
      throw Error("Try again later");
    };
    assert.equal(await h.current.save(), false);
    await h.settle();
    assert.match(h.current.error, /Try again later/);
  } finally {
    h.close();
  }
});

test("Held uploads survive Add navigation; cancelling one leaves newer words and the other file intact", async () => {
  const held = deferred(),
    started = deferred();
  let cancelled = 0;
  const f = composerFixture({
      transport: {
        upload: async (_id, selected, progress, signal) => {
          progress(50);
          if (selected.name === "Held.png") {
            started.resolve();
            await held.promise;
          } else f.record = { ...f.record, files: [file] };
          if (signal.aborted) throw new DOMException("cancelled", "AbortError");
        },
      },
      api: {
        cancelUpload: async () => {
          cancelled++;
          return { ...f.record };
        },
      },
    }),
    { h } = f;
  try {
    await h.settle();
    f.type("First words");
    h.current.pick([new File(["x"], "Held.png"), new File(["y"], "Ready.png")]);
    await started.promise;
    await h.settle();
    assert.equal(h.current.pending.length, 1);
    const pending = h.current.pending[0];
    assert.equal(pending.progress, 50);
    f.type("New words");
    f.active(false);
    await h.current.cancel(pending);
    await h.settle();
    f.active(true);
    held.resolve();
    await h.settle();
    assert.equal(cancelled, 1);
    assert.equal(h.current.pending.length, 0);
    assert.equal(h.current.form.text, "New words");
    assert.equal(h.current.draft.files.length, 1);
    assert.equal(h.current.error, "");
  } finally {
    h.close();
  }
});

test("Late file refreshes cannot restore a removed receipt or overwrite newer words", async () => {
  const f = composerFixture(),
    { h } = f;
  try {
    await h.settle();
    f.type("Meal");
    await h.advance(350);
    f.record = { ...f.record, files: [file] };
    const old = deferred();
    let reads = 0;
    f.api.get = () => (++reads === 1 ? old.promise : Promise.resolve({ ...f.record }));
    const removing = h.current.remove(file);
    await h.settle();
    f.type("New words");
    const newer = h.current.remove(file);
    await newer;
    await h.settle();
    old.resolve({ ...f.record, files: [file] });
    await removing;
    await h.settle();
    assert.equal(h.current.draft.files.length, 0);
    assert.equal(h.current.form.text, "New words");
  } finally {
    h.close();
  }
});

test("Interpretation waits 250ms and ignores held stale words, receipt, password and removed-file responses", async () => {
  const requests = [],
    h = hookHarness("../app/live/add-intake.ts", {
      "../data": {},
      "./api": {
        request: (path, options) => {
          const hold = deferred();
          requests.push({ path, options, ...hold });
          return hold.promise;
        },
      },
    });
  const args = [null, "Meal", "", {}, {}, true];
  const render = () => h.render((m) => m.useAddInterpretation(...args));
  try {
    render();
    await h.settle();
    await h.advance(249);
    assert.equal(requests.length, 0);
    await h.advance(1);
    assert.equal(requests.length, 1);
    args[1] = "Next meal";
    render();
    await h.advance(250);
    requests[1].resolve({ kind: "expense" });
    await h.settle();
    requests[0].resolve({ kind: "statement" });
    await h.settle();
    assert.equal(h.current.value.words.kind, "expense");
    args[0] = id;
    args[2] = "receipt";
    render();
    await h.advance(250);
    args[4] = { receipt: "new password" };
    render();
    await h.advance(250);
    requests[3].resolve({
      words: { kind: "expense" },
      files: [{ id: "receipt", kind: "receipt" }],
    });
    await h.settle();
    requests[2].reject(Error("Old password"));
    await h.settle();
    assert.equal(h.current.error, "");
    assert.equal(h.current.value.files[0].kind, "receipt");
    args[2] = "";
    render();
    await h.advance(250);
    args[5] = false;
    render();
    requests[4].resolve({ kind: "statement" });
    await h.settle();
    args[5] = true;
    render();
    await h.advance(250);
    requests[5].resolve({ kind: "expense" });
    await h.settle();
    assert.equal(h.current.value.files.length, 0);
    assert.equal(h.current.error, "");
  } finally {
    h.close();
  }
});

test("Live rule refresh waits 30s and rejects an older held snapshot after a newer refresh", async () => {
  const requests = [],
    h = hookHarness("../app/live/rules-api.ts", {
      "../data": { dashboard: {} },
      "./add-patterns": { fetchAddPatterns: async () => ({ rules: [] }) },
      "../date-time": {},
      "./use-drafts": {},
      "./api": {
        readSnapshot: (path, previous) => {
          assert.equal(path, "rules?compact=1");
          const hold = deferred();
          requests.push({
            previous,
            resolve: (value) =>
              hold.resolve({
                etag: value.projection ? `W/"p${value.projection}"` : null,
                value,
                ...(value.fresh === false ? { fresh: false } : {}),
              }),
            resolveRaw: hold.resolve,
            reject: hold.reject,
          });
          return hold.promise;
        },
      },
    });
  try {
    h.render((m) => m.useRules(true));
    requests[0].resolve({ rules: [{ id: "first" }], projection: 1 });
    await h.settle();
    await h.advance(29999);
    assert.equal(requests.length, 1);
    await h.advance(1);
    assert.equal(requests.length, 2);
    const next = h.current.refresh();
    requests[2].resolve({ rules: [{ id: "new" }], projection: 3 });
    await next;
    await h.settle();
    requests[1].resolve({ rules: [{ id: "old" }], projection: 2 });
    await h.settle();
    assert.equal(h.current.data.rules[0].id, "new", "A poll cannot undo a newer rule action");
    const disconnected = h.current.refresh();
    h.render((m) => m.useRules(false));
    await h.settle();
    assert.equal(h.current.ready, false);
    h.render((m) => m.useRules(true));
    requests[4].resolve({ rules: [{ id: "reconnected" }], projection: 3 });
    await h.settle();
    requests[3].resolve({ rules: [{ id: "old connection" }], projection: 4 });
    await disconnected;
    await h.settle();
    assert.equal(
      h.current.data.rules[0].id,
      "reconnected",
      "An earlier connection cannot publish after reconnect",
    );
  } finally {
    h.close();
  }
});

test("Successful rule operation publishes the saved rule before a later held read releases", async () => {
  const reads = [],
    post = deferred(),
    snapshot = (description) => ({
      rules: [{ id: "dues", description }],
      suggestions: [],
      projection: description === "Hawthorn dues" ? 1 : 2,
    });
  const h = hookHarness("../app/live/rules-api.ts", {
    "../data": { reloadData: async () => {} },
    "./add-patterns": { fetchAddPatterns: async () => ({ rules: [] }) },
    "../date-time": { clientTime: () => ({}) },
    "./use-drafts": { draftsChanged() {} },
    "./api": {
      readSnapshot(path) {
        assert.equal(path, "rules?compact=1");
        const hold = deferred();
        reads.push({
          resolve: (value) =>
            hold.resolve({
              etag: value.projection ? `W/"p${value.projection}"` : null,
              value,
              ...(value.fresh === false ? { fresh: false } : {}),
            }),
          reject: hold.reject,
        });
        return hold.promise;
      },
      request() {
        return post.promise;
      },
    },
  });
  try {
    h.render((m) => {
      const view = m.useRules(true);
      return { view, op: m.useRuleOperation(view.refresh) };
    });
    reads[0].resolve(snapshot("Hawthorn dues"));
    await h.settle();
    h.events.dispatchEvent(new Event("drafts-changed")); // Pre-commit read, answered late.
    const saving = h.current.op.operate({ action: "edited", rule_id: "dues" });
    post.resolve({});
    await h.settle();
    assert.equal(reads.length, 3);
    h.events.dispatchEvent(new Event("drafts-changed")); // Newer background read starts before Save finishes.
    reads[2].resolve({ ...snapshot("Hawthorn dues"), fresh: false });
    await h.settle();
    assert.equal(h.current.view.data.fresh, false);
    assert.equal(h.current.view.ready, true);
    await h.advance(399);
    assert.equal(reads.length, 4, "The stale view stays open for the retry interval");
    await h.advance(1);
    assert.equal(reads.length, 5, "The save waits for the next Rules read");
    reads[4].resolve(snapshot("Hawthorn annual dues"));
    assert.equal(await saving, true);
    await h.settle();
    assert.equal(
      h.current.view.data.rules[0].description,
      "Hawthorn annual dues",
      "Closing the editor can now release the saved Rules view",
    );
    reads[3].resolve({ ...snapshot("Hawthorn dues"), fresh: false });
    reads[1].resolve(snapshot("Hawthorn dues"));
    await h.settle();
    assert.equal(h.current.view.data.fresh, undefined);
    assert.equal(
      h.current.view.data.rules[0].description,
      "Hawthorn annual dues",
      "A late pre-commit read cannot bring the old card back",
    );
  } finally {
    h.close();
  }
});

test("A save releases the editor and shows a refresh error after bounded stale retries", async () => {
  let reads = 0;
  const h = hookHarness("../app/live/rules-api.ts", {
    "../data": { reloadData: async () => {} },
    "./add-patterns": { fetchAddPatterns: async () => ({ rules: [] }) },
    "../date-time": { clientTime: () => ({}) },
    "./use-drafts": { draftsChanged() {} },
    "./api": {
      async readSnapshot(path) {
        assert.equal(path, "rules?compact=1");
        const fresh = ++reads > 1 ? false : undefined;
        return {
          etag: fresh === false ? null : 'W/"1"',
          value: { rules: [], fresh },
          ...(fresh === false ? { fresh: false } : {}),
        };
      },
      async request() {
        return {};
      },
    },
  });
  try {
    h.render((m) => {
      const view = m.useRules(true);
      return { view, op: m.useRuleOperation(view.refresh) };
    });
    await h.settle();
    const saving = h.current.op.operate({ action: "edited", rule_id: "dues" });
    await h.settle();
    assert.equal(h.current.op.busy, true);
    await h.advance(5 * 400);
    assert.equal(reads, 7);
    await h.advance(2999);
    assert.equal(reads, 7);
    await h.advance(1 + 2 * 3000);
    assert.equal(h.current.op.busy, false);
    assert.equal(await saving, true);
    assert.match(h.current.view.error, /Rules could not refresh/);
    assert.equal(reads, 10);
  } finally {
    h.close();
  }
});

test("Add health/draft polling uses 30s idle and 3s active, coalesces held reads, and reloads additions", async () => {
  let drafts = [],
    healthCount = 0,
    reloads = 0,
    healthHold = null,
    listHold = null,
    revision = 0;
  const observed = [];
  const h = hookHarness("../app/live/use-drafts.ts", {
    "../data": {
      savedViewRevision: () => revision,
      observeDataStatus: (_status, _refresh, startedAt) => observed.push(startedAt),
      reloadData: async () => {
        reloads++;
      },
    },
    "./api": {
      api: {
        health: () => {
          healthCount++;
          return healthHold?.promise || Promise.resolve({ ok: true });
        },
        queue: async () => ({
          drafts: await (listHold?.promise || Promise.resolve(drafts)),
          review: { revision: "fixture", items: [], needs_you: 0 },
        }),
      },
      isRemoved: () => false,
      rememberRemoved() {},
      request: async (path) => (path === "trash" ? { items: [] } : { state: "ready" }),
    },
    "./statements-api": { statementsApi: { list: async () => ({ sessions: [] }) } },
  });
  try {
    h.render((m) => m.useDrafts());
    await h.settle();
    assert.equal(h.current.online, true);
    await h.advance(29999);
    assert.equal(healthCount, 1);
    await h.advance(1);
    assert.equal(healthCount, 2);
    healthHold = deferred();
    const check = h.current.refresh();
    await h.settle();
    assert.equal(h.current.online, true, "Held health checks do not disable Continue");
    healthHold.resolve({ ok: false });
    await check;
    await h.settle();
    assert.equal(h.current.online, true, "One failed check is retried before showing offline");
    healthHold = { promise: Promise.resolve({ ok: false }) };
    const retried = healthCount;
    await h.advance(1999);
    assert.equal(healthCount, retried);
    await h.advance(1);
    await h.settle();
    assert.equal(healthCount, retried + 1, "The follow-up check runs after 2 s");
    assert.equal(h.current.online, false, "A second consecutive failure shows offline");
    healthHold = deferred();
    const beforeSave = h.current.refresh();
    await h.settle();
    revision++;
    healthHold.resolve({ ok: true, data: { data_stale: false } });
    await beforeSave;
    assert.deepEqual(observed, [0], "A late health reply carries the revision it started at");
    healthHold = null;
    drafts = [{ id, state: "working", created_at: "2026-11-01" }];
    await h.current.refresh();
    await h.settle();
    const before = healthCount;
    await h.advance(2999);
    assert.equal(healthCount, before);
    await h.advance(1);
    assert.equal(healthCount, before + 1);
    listHold = deferred();
    const pending = h.current.refresh();
    await h.settle();
    drafts = [{ id, state: "added", created_at: "2026-11-01", result: { entry_id: "entry" } }];
    void h.current.refresh();
    const old = listHold;
    listHold = null;
    old.resolve([{ id, state: "question", created_at: "2026-11-01" }]);
    await pending;
    await h.settle();
    assert.equal(h.current.drafts[0].state, "added");
    assert.equal(reloads, 1);
    assert.equal(h.current.online, true);
    h.events.dispatchEvent(new Event("pagehide"));
    const hiddenCount = healthCount;
    await h.advance(30000);
    assert.equal(healthCount, hiddenCount);
    h.events.dispatchEvent(new Event("pageshow"));
    await h.settle();
    assert.ok(healthCount > hiddenCount);
  } finally {
    h.close();
  }
});

test("History suggestions arriving after navigation cannot replace the current Add snapshot", async () => {
  const requests = [],
    f = composerFixture({
      dependencies: {
        "./add-patterns": {
          fetchAddPatterns: () => {
            const hold = deferred();
            requests.push(hold);
            return hold.promise;
          },
        },
      },
    }),
    { h } = f;
  try {
    f.type("New meal");
    f.active(false);
    f.active(true);
    requests[1].resolve({ patterns: { new: { count: 2 } } });
    await h.settle();
    requests[0].resolve({ patterns: { old: { count: 1 } } });
    await h.settle();
    assert.equal(h.current.patterns.patterns.new.count, 2);
    assert.equal(h.current.patterns.patterns.old, undefined);
    assert.equal(h.current.form.text, "New meal");
  } finally {
    h.close();
  }
});

test("Held recovery is invalidated by discard and cannot replace a new input", async () => {
  const held = deferred(),
    f = composerFixture({
      initial: { id, text: "Original words", edits: {} },
      api: { get: () => held.promise },
    }),
    { h } = f;
  try {
    const run = h.current.restore(id);
    await h.settle();
    h.current.forgetDiscarded(id);
    h.render();
    f.type("Next meal");
    held.resolve({
      id,
      state: "editing",
      files: [file],
      text: "Old recovered words",
      pieces: null,
    });
    await run;
    await h.settle();
    assert.equal(h.current.form.text, "Next meal");
    assert.equal(h.current.draft, null);
    assert.equal(h.current.recovering, false);
  } finally {
    h.close();
  }
});

test("Rule guesses wait 180ms, cancel obsolete matches, and retry stale choices after a refresh", async () => {
  const rule = { id: "rent", description: "Birch rent", amount: "fixed" },
    result = { matches: [{ id: "rent" }], rule_id: "rent", pick_list: false, stamp: "v1" },
    ledger = { locale: "en-US", defaultCurrency: "INR" },
    requests = [];
  let rules = [rule],
    stamp = "v1",
    currency = "INR",
    day = "2026-11-02",
    refreshes = 0;
  const refresh = async () => {
    refreshes++;
    return { stamp };
  };
  const saved = [];
  const composer = {
    form: { text: "Birch rent", declined_rules: [], edits: {} },
    ruleSaveRefusals: 0,
    built: { fields: {} },
    draft: null,
    pending: [],
    interpretation: { busy: false, value: null },
    update() {},
    save: (body) => saved.push(body),
    setUsualCard() {},
  };
  const element = (type, props, key) => ({ type, props, key });
  const rulesFile = "../app/live/rules-api.ts";
  const rulesClient = hookHarness(
    rulesFile,
    {
      ...stubImports(rulesFile),
      "./api": {
        request: (path, { signal }) => {
          const url = new URL(path, "http://fixture.invalid/expenses/api/");
          const { text, currency: requestedCurrency } = Object.fromEntries(url.searchParams);
          const hold = deferred();
          requests.push({ text, currency: requestedCurrency, url, signal, ...hold });
          signal.addEventListener("abort", () =>
            hold.reject(new DOMException("cancelled", "AbortError")),
          );
          return hold.promise;
        },
      },
    },
    { URLSearchParams },
  );
  const h = hookHarness("../app/live/rule-guess.tsx", {
    "./add-intake": {},
    "../data": { dashboard: { meta: { ledger, accounts: {} } } },
    "../date-time": { localDate: () => day },
    "../ui": {},
    "../rules": {},
    "./builder": { mentionsPoints: () => false },
    "../../scripts/recurring-ui.mjs": { matchRules: () => result },
    "./rules-api": {
      useRules: () => ({ data: { rules, stamp, defaultCurrency: currency }, ready: true, refresh }),
      rulesApi: rulesClient.exports.rulesApi,
    },
    "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
  });
  function choice(node) {
    if (!node || typeof node !== "object") return;
    if (node.type?.name === "RuleGuessChoice") return node;
    for (const child of [node.props?.children].flat()) {
      const found = choice(child);
      if (found) return found;
    }
  }
  const render = () =>
    h.render((m) =>
      m.RuleGuess({ composer: { ...composer, previewText: composer.form.text }, online: true }),
    );
  try {
    render();
    await h.advance(179);
    assert.equal(requests.length, 0);
    await h.advance(1);
    assert.equal(requests.length, 1);
    assert.equal(choice(h.current).props.disabled, true);
    composer.form.text = "Birch rent today";
    render();
    assert.equal(requests[0].signal.aborted, true);
    await h.advance(180);
    requests[1].resolve(result);
    await h.settle();
    assert.equal(choice(h.current).props.disabled, false);
    rules = [{ ...rule }];
    render();
    assert.equal(
      choice(h.current).props.disabled,
      false,
      "An identical Rules refresh keeps authority",
    );
    await h.advance(180);
    assert.equal(requests.length, 2);
    composer.form.edits.currency = "USD";
    render();
    assert.equal(
      choice(h.current).props.disabled,
      true,
      "The old currency cannot authorize a save",
    );
    await h.advance(180);
    assert.equal(requests[2].currency, "USD");
    requests[2].resolve({ ...result, stamp: "v2" });
    await h.settle();
    assert.equal(choice(h.current).props.disabled, true, "A v2 match cannot authorize a v1 card");
    assert.equal(refreshes, 1);
    assert.equal(requests.length, 4);
    stamp = "v2";
    currency = "USD";
    composer.form.edits.currency = "";
    rules = [{ ...rule, description: "Birch rent revised" }];
    render();
    assert.equal(choice(h.current).props.rule.description, "Birch rent revised");
    assert.equal(
      choice(h.current).props.disabled,
      false,
      "The v2 match authorizes the v2 Rules snapshot",
    );
    await h.advance(180);
    assert.equal(ledger.defaultCurrency, "INR");
    assert.equal(choice(h.current).props.currency, "USD");
    assert.equal(requests[4].currency, "USD", "Rules can publish USD before dashboard data");
    requests[4].resolve({ ...result, stamp });
    await h.settle();
    const yesterday = choice(h.current).props.onAdd;
    day = "2026-11-03";
    render();
    assert.equal(choice(h.current).props.disabled, true, "Midnight invalidates the match");
    yesterday({ rule_id: "rent" });
    assert.deepEqual(saved, [], "A submission from yesterday's render cannot save");
    await h.advance(180);
    assert.equal(
      requests[5].url.searchParams.get("today"),
      day,
      "The match URL carries the new browser day",
    );
    requests[5].resolve({ ...result, stamp });
    await h.settle();
    assert.equal(choice(h.current).props.disabled, false);
    const previousChoice = choice(h.current).key;
    composer.ruleSaveRefusals++;
    render();
    assert.equal(choice(h.current).props.disabled, true, "A refused save needs a new match");
    assert.notEqual(choice(h.current).key, previousChoice, "Reconsider the previous choice");
    await h.advance(180);
    const retryError = "Suggestions could not refresh. Retrying shortly.";
    requests[6].resolve({ ...result, stamp, fresh: false, retry_error: retryError });
    await h.settle();
    assert.match(JSON.stringify(h.current), new RegExp(retryError));
    assert.equal(choice(h.current).props.disabled, true);
    for (const [attempt, interval] of [400, 400, 400, 400, 400, 3000, 3000].entries()) {
      const count = requests.length;
      rules = [...rules];
      render();
      await h.advance(interval - 1);
      assert.equal(requests.length, count);
      await h.advance(1);
      assert.equal(requests.length, count + 1, `A stale match retries after ${interval} ms`);
      assert.equal(requests.at(-1).text, composer.form.text);
      if (attempt === 5) requests.at(-1).reject(Error("Connection interrupted"));
      else requests.at(-1).resolve({ ...result, stamp, fresh: false, retry_error: retryError });
      await h.settle();
      if (attempt !== 5) assert.match(JSON.stringify(h.current), new RegExp(retryError));
    }
    await h.advance(3000);
    requests.at(-1).resolve({ ...result, stamp });
    await h.settle();
    assert.equal(choice(h.current).props.disabled, false);
    assert.doesNotMatch(JSON.stringify(h.current), new RegExp(retryError));
    composer.form.declined_rules = ["rent"];
    render();
    assert.equal(h.current, null, "Not this stays dismissed after an authoritative response");
  } finally {
    h.close();
    rulesClient.close();
  }
});

// A read's answer can settle before its abort while its continuation runs after it;
// a match that ignores the signal stands in for that order (carry-over from terra.patch).
test("A rule match answered after its request was aborted cannot replace the newer match", async () => {
  const rule = { id: "rent", description: "Birch rent", amount: "fixed" },
    rules = [rule],
    result = { matches: [{ id: "rent" }], rule_id: "rent", pick_list: false, stamp: "v1" },
    requests = [];
  let composer = {
    form: { text: "Birch rent", declined_rules: [] },
    built: { fields: {} },
    draft: null,
    pending: [],
    interpretation: { busy: false, value: null },
    update() {},
    save() {},
    setUsualCard() {},
  };
  const element = (type, props) => ({ type, props });
  const h = hookHarness("../app/live/rule-guess.tsx", {
    "./add-intake": {},
    "../data": { dashboard: { meta: { ledger: { locale: "en-US" }, accounts: {} } } },
    "../date-time": { localDate: () => "2026-11-02" },
    "../ui": {},
    "../rules": {},
    "./builder": { mentionsPoints: () => false },
    "../../scripts/recurring-ui.mjs": { matchRules: () => result },
    "./rules-api": {
      useRules: () => ({ data: { rules, stamp: "v1" }, ready: true }),
      rulesApi: {
        match: (text, _currency, _day, signal) => {
          const hold = deferred();
          requests.push({ text, signal, ...hold });
          return hold.promise;
        },
      },
    },
    "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
  });
  function choice(node) {
    if (!node || typeof node !== "object") return;
    if (node.type?.name === "RuleGuessChoice") return node;
    for (const child of [node.props?.children].flat()) {
      const found = choice(child);
      if (found) return found;
    }
  }
  const render = () =>
    h.render((m) =>
      m.RuleGuess({ composer: { ...composer, previewText: composer.form.text }, online: true }),
    );
  try {
    render();
    await h.advance(180);
    assert.equal(requests.length, 1);
    // Each edit is a new form, as the composer makes it.
    composer = { ...composer, form: { ...composer.form, text: "Birch rent today" } };
    render();
    assert.equal(requests[0].signal.aborted, true);
    await h.advance(180);
    assert.equal(requests.length, 2);
    requests[1].resolve(result);
    await h.settle();
    assert.equal(choice(h.current).props.disabled, false);
    assert.equal(choice(h.current).props.text, "Birch rent today");
    requests[0].resolve(result);
    await h.settle();
    assert.equal(
      choice(h.current).props.disabled,
      false,
      "The aborted answer for older words cannot take the newer match’s place",
    );
  } finally {
    h.close();
  }
});

test("Usual payment keeps the native payer and amount choice through a rule refresh", async () => {
  const read = deferred(),
    pay = "Assets:Bank:Willow",
    sent = [];
  const dashboard = {
    meta: {
      ledger: { defaultCurrency: "EUR", locale: "en-GB" },
      accounts: { [pay]: { kind: "bank", currency: "GBP" } },
    },
  };
  const match = { matched_words: ["fable"], matched_amounts: [] };
  const rule = {
    id: "fable",
    description: "Fable support",
    date: "2026-11-02",
    schedule: { every: "month", from: "2026-11-02" },
    postings: [
      {
        account: "Expenses:Fable support",
        amount: "15.00",
        commodity: "EUR",
        cost: { amount: "12.00", commodity: "GBP", per: "total" },
      },
      { account: "Equity:Rule Unassigned", amount: "-12.00", commodity: "GBP" },
    ],
  };
  const props = {
    rule,
    match,
    text: "Fable support 16 EUR",
    currency: "EUR",
    onAdd: (body) => sent.push(body),
    onDecline() {},
  };
  const element = (type, props) => ({ type, props });
  const h = hookHarness("../app/live/rule-guess.tsx", {
    "./add-intake": {},
    "../data": { dashboard },
    "../date-time": { localDate: () => "2026-11-02" },
    "../ui": { dayLabel: (day) => day, money: (n, c) => `${n} ${c}` },
    "../rules": {},
    "./builder": {},
    "../../scripts/recurring-ui.mjs": recurring,
    "./rules-api": {},
    "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
  });
  const nodes = (node) =>
    !node || typeof node !== "object"
      ? []
      : Array.isArray(node)
        ? node.flatMap(nodes)
        : [node, ...nodes(node.props?.children)];
  const find = (predicate) => nodes(h.current).find(predicate),
    select = () => find((n) => n.type === "select"),
    button = () => find((n) => n.type === "button" && n.props.children === "Add as usual");
  try {
    h.render((m) => {
      const choice = m.RuleGuessChoice(props);
      return choice.type(choice.props);
    });
    const refresh = read.promise.then((rule) => {
      props.rule = rule;
      h.render();
    });
    find((n) => n.props.type === "radio").props.onChange();
    await h.settle();
    assert.equal(button().props.disabled, true);
    const input = { value: pay },
      event = { target: input, currentTarget: input };
    select().props.onInputCapture?.(event);
    read.resolve({ ...rule, version: "live" });
    await refresh;
    input.value = select().props.value; // Replay controlled writeback before the bubbling input or change.
    (select().props.onInput || select().props.onChange)(event);
    await h.settle();
    assert.equal(select().props.value, pay);
    assert.equal(find((n) => n.props.type === "radio").props.checked, true);
    assert.match(
      nodes(h.current)
        .find((n) => n.props.className === "rule-conversion")
        .props.children.join(""),
      /Planned conversion: 15 EUR at 12 GBP/,
    );
    assert.equal(button().props.disabled, false);
    button().props.onClick();
    assert.equal(sent[0].account, pay);
    assert.equal(sent[0].amount, "16");
    assert.equal(sent[0].update_rule, false);
    assert.equal(sent[0].version, "live");
  } finally {
    h.close();
  }
});

test("Just added ignores held lookups after a newer visit or removal", async () => {
  let ids = [{ id, type: "draft" }],
    removed = false;
  const requests = [];
  const h = hookHarness("../app/live/add-results.tsx", {
    "../data": { dashboard: { transactions: [] } },
    "../ui": { announce() {} },
    "./api": {
      isRemoved: () => removed,
      api: {
        get: () => {
          const hold = deferred();
          requests.push(hold);
          return hold.promise;
        },
      },
    },
    "./statements-api": {},
    "./add-visit": { readVisit: () => ids },
    "./rule-saved": {},
    "./receipt-reading": {},
    "../dashboard": {},
    "../first-run": {},
    "../rules": {},
    "react/jsx-runtime": {},
  });
  const live = { drafts: [], statements: [] };
  const render = () => h.render((m) => m.useAddResults(live));
  try {
    render();
    ids = [];
    h.events.dispatchEvent(new Event("add-results-changed"));
    await h.settle();
    requests[0].resolve({ id, state: "working" });
    await h.settle();
    assert.equal(h.current.length, 0);
    ids = [{ id, type: "draft" }];
    h.events.dispatchEvent(new Event("add-results-changed"));
    await h.settle();
    removed = true;
    requests[1].resolve({ id, state: "question" });
    await h.settle();
    render();
    assert.equal(h.current.length, 0, "Removed rows cannot reappear from a late get");
  } finally {
    h.close();
  }
});

test("A saved usual payment receipt stays visible while Queue and draft reads still show it working", async () => {
  const working = { id, state: "working", text: "Lantern journal" },
    added = {
      ...working,
      state: "added",
      result: { audit_id: id, usual_payment: { estimated: true } },
    };
  const read = deferred(),
    live = { drafts: [working], statements: [] };
  const h = hookHarness("../app/live/add-results.tsx", {
    "../data": { dashboard: { transactions: [] } },
    "../ui": { announce() {} },
    "./api": { isRemoved: () => false, api: { get: () => read.promise } },
    "./statements-api": {},
    "./add-visit": { readVisit: () => [{ id, type: "draft" }] },
    "./rule-saved": {},
    "./receipt-reading": {},
    "../dashboard": {},
    "../first-run": {},
    "../rules": {},
    "react/jsx-runtime": {},
  });
  try {
    h.render((m) => m.useAddResults(live));
    assert.equal(h.current[0].value.state, "working");
    h.events.dispatchEvent(
      new CustomEvent("direct-write-saved", {
        detail: { path: `drafts/${id}/usual`, result: added },
      }),
    );
    await h.settle();
    assert.equal(
      h.current[0].value.result?.usual_payment?.estimated,
      true,
      "The acknowledged receipt is ready before either read returns",
    );
    read.resolve(working);
    await h.settle();
    assert.equal(
      h.current[0].value.result?.usual_payment?.estimated,
      true,
      "An older read cannot hide the conversion notice",
    );
  } finally {
    h.close();
  }
});

test("Just added rule actions keep operation identity while held and reject duplicate submission", async () => {
  const requests = [],
    h = hookHarness("../app/live/rules-api.ts", {
      "../data": { reloadData: async () => {} },
      "./add-patterns": { fetchAddPatterns: async () => ({ rules: [] }) },
      "../date-time": { clientTime: () => ({}) },
      "./use-drafts": { draftsChanged() {} },
      "./api": {
        request: (path, options) => {
          const hold = deferred();
          requests.push({ path, options, ...hold });
          return hold.promise;
        },
      },
    });
  let refreshed = 0;
  try {
    h.render((m) =>
      m.useRuleOperation(async () => {
        refreshed++;
      }),
    );
    const first = h.current.operate({ action: "kept", rule_id: "rent" });
    await h.settle();
    assert.equal(h.current.busy, true);
    assert.equal(await h.current.operate({ action: "kept", rule_id: "rent" }), false);
    assert.equal(requests.length, 1);
    requests[0].reject(Error("Uncertain response"));
    assert.equal(await first, false);
    await h.settle();
    const retry = h.current.operate({ action: "kept", rule_id: "rent" });
    assert.equal(requests[1].path, requests[0].path);
    assert.equal(requests[1].options.body, requests[0].options.body);
    requests[1].resolve({});
    assert.equal(await retry, true);
    await h.settle();
    assert.equal(refreshed, 1);
    assert.equal(h.current.error, "");
  } finally {
    h.close();
  }
});

test("Health, autosave and long request deadlines fire at 5s, 12s and 120s on a controlled clock", async () => {
  const signals = [],
    h = hookHarness(
      "../app/live/api.ts",
      { "../date-time": { clientTime: () => ({}) } },
      {
        Error,
        fetch: async (_url, options) => {
          signals.push(options.signal);
          return new Promise((_, reject) =>
            options.signal.addEventListener("abort", () =>
              reject(new DOMException("aborted", "AbortError")),
            ),
          );
        },
      },
    );
  try {
    const health = h.exports.api.health().then(
      () => null,
      (error) => error.message,
    );
    await h.advance(4999);
    assert.equal(signals[0].aborted, false);
    await h.advance(1);
    assert.match(await health, /took too long/);
    const saving = h.exports.api.edit(id, "Fictional words", null).then(
      () => null,
      (error) => error.message,
    );
    await h.advance(11999);
    assert.equal(signals[1].aborted, false);
    await h.advance(1);
    assert.match(await saving, /took too long/);
    const continuing = h.exports.request(`drafts/${id}/continue`, { method: "POST" }, 120000).then(
      () => null,
      (error) => error.message,
    );
    await h.advance(119999);
    assert.equal(signals[2].aborted, false);
    await h.advance(1);
    assert.match(await continuing, /took too long/);
    assert.equal(h.timers.size, 0);
  } finally {
    h.close();
  }
});

test("Composer restoration started with no ID cannot clear newer typing after a completed draft replies", async () => {
  const held = deferred(),
    f = composerFixture({ api: { list: () => held.promise } }),
    { h } = f;
  try {
    await h.settle();
    const restoring = h.current.restore();
    await h.settle();
    f.type("New words while recovery is loading");
    held.resolve([
      { id, text: "Old completed words", state: "added", files: [], result: { outcome: "added" } },
    ]);
    await restoring;
    await h.settle();
    assert.equal(h.current.form.text, "New words while recovery is loading");
  } finally {
    h.close();
  }
});

test("Composer restore of a previous queued item never clears words typed during its held reply", async () => {
  const held = deferred(),
    f = composerFixture({
      initial: { id, text: "Original words", edits: {} },
      api: { get: () => held.promise },
    }),
    { h } = f;
  try {
    await h.settle();
    const restoring = h.current.restore();
    await h.settle();
    f.type("Newer words");
    held.resolve({
      id,
      text: "Original words",
      state: "added",
      files: [],
      result: { outcome: "added" },
    });
    await restoring;
    await h.settle();
    assert.equal(h.current.form.text, "Newer words");
    assert.equal(f.saved.text, "Newer words");
  } finally {
    h.close();
  }
});

test("Completed recovery cannot switch to another server draft after newer typing, including during the fallback list", async () => {
  for (const editDuring of ["get", "list"]) {
    const held = deferred(),
      other = "b".repeat(32);
    let saved = { id, text: "Original words", edits: {} };
    const f = composerFixture({
        initial: saved,
        api: {
          get: async (value) =>
            value === other
              ? {
                  id: other,
                  text: "Other server words",
                  state: "editing",
                  files: [],
                  client_updated_at: 9999999999999,
                }
              : editDuring === "get"
                ? held.promise
                : { id, state: "added", files: [] },
          list: async () => (editDuring === "list" ? held.promise : [{ id: other }]),
        },
        dependencies: {
          "./persistence": {
            readStored: () => saved,
            writeStored: (_key, next) => {
              saved = next;
              return true;
            },
            findRecoveryDraft: () => ({ id: other }),
            restorePieceEdits: () => ({}),
          },
        },
      }),
      { h } = f;
    try {
      await h.settle();
      const restoring = h.current.restore();
      await h.settle();
      f.type("Newer words");
      held.resolve(editDuring === "get" ? { id, state: "added", files: [] } : [{ id: other }]);
      await restoring;
      await h.settle();
      assert.equal(h.current.form.text, "Newer words", editDuring);
      assert.equal(h.current.form.id, null);
      assert.equal(saved.text, "Newer words");
    } finally {
      h.close();
    }
  }
});

test("A usual-payment retry keeps its original words and a shelf completion preserves the next draft", async () => {
  const held = deferred(),
    posted = [],
    edits = [];
  let fail = true,
    created = 0;
  const f = composerFixture({
      transport: {
        request: async (path, options) => {
          posted.push({ path, body: options.body });
          if (fail) return held.promise;
          return {
            id,
            text: "Original usual payment",
            state: "added",
            result: { entry_id: "saved" },
          };
        },
      },
    }),
    { h } = f;
  const writes = [];
  f.api.create = async (text) => {
    f.record = { ...f.record, id: ++created === 1 ? id : "b".repeat(32), text };
    writes.push({ draftId: f.record.id, text });
    return { ...f.record };
  };
  f.api.edit = async (draftId, text) => {
    edits.push({ draftId, text });
    writes.push({ draftId, text });
    f.record = { ...f.record, text };
    return { ...f.record };
  };
  try {
    await h.settle();
    f.type("Original usual payment");
    await h.advance(350);
    const saving = h.current.save({ rule_id: "rule", date: "2026-11-09" });
    await h.settle();
    f.type("Next expense typed during the save");
    assert.equal(h.current.form.id, null);
    held.reject(Error("Fictional lost response"));
    assert.equal(await saving, false);
    await h.settle();
    await h.advance(350);
    const next = h.current.form.id;
    assert.equal(next, "b".repeat(32));
    assert.equal(
      h.current.directPath,
      null,
      "New item feedback cannot show the earlier payment’s job",
    );
    assert.deepEqual(
      edits.filter((item) => item.draftId === id),
      [],
      "Already-synced original payment needs no follow-up PATCH",
    );
    assert.equal(
      writes.findLast((item) => item.draftId === id).text,
      "Original usual payment",
      "Newer autosave must never change the original audit words",
    );
    h.events.dispatchEvent(
      new CustomEvent("direct-write-saved", {
        detail: {
          path: `drafts/${id}/usual`,
          result: {
            id,
            state: "added",
            text: "Original usual payment",
            result: { entry_id: "saved" },
          },
        },
      }),
    );
    await h.settle();
    assert.equal(h.current.form.text, "Next expense typed during the save");
    assert.equal(h.current.form.id, next);
    assert.equal(h.current.error, "");
    assert.equal(h.current.lastSavedId, id);
  } finally {
    h.close();
  }
});

test("Failed usual payment keeps the receipt layout settled through Retry", async () => {
  const reread = deferred(),
    firstReply = deferred(),
    retryReply = deferred(),
    posts = [],
    reads = [];
  const interpretation = { words: { kind: "expense" }, files: [{ ...file, kind: "receipt" }] };
  const intake = hookHarness("../app/live/add-intake.ts", {
    "../data": {},
    "./api": {
      request: (path) => {
        reads.push(path);
        return reads.length === 1 ? Promise.resolve(interpretation) : reread.promise;
      },
    },
  });
  const writes = hookHarness(
    "../app/live/direct-writes.ts",
    {},
    { location: { pathname: "/expenses/add/", search: "" } },
  ).exports;
  const f = composerFixture({
      dependencies: {
        "./add-intake": {
          canUseForPayment: intake.exports.canUseForPayment,
          useAddInterpretation: (...args) => intake.render((m) => m.useAddInterpretation(...args)),
        },
      },
      transport: {
        request: (path, options) =>
          writes.enqueueWrite(path, options, async () => {
            posts.push({ path, body: options.body });
            return posts.length === 1 ? firstReply.promise : retryReply.promise;
          }),
      },
    }),
    { h } = f;
  try {
    f.type("Birch rent today");
    h.current.pick([new File(["x"], file.original_name)]);
    await h.settle();
    await intake.advance(250);
    assert.deepEqual(reads, [`drafts/${id}/interpret`]);
    assert.equal(intake.current.busy, false);
    h.render();
    const saving = h.current.save({ rule_id: "rent", date: "2026-11-02" });
    await h.settle();
    assert.equal(h.current.saving, true);
    firstReply.reject(new ApiError(422, "Fictional refusal before commit"));
    assert.equal(await saving, false);
    await h.settle();
    await intake.settle();
    const failed = writes.writeSnapshot()[0];
    assert.equal(failed.path, h.current.directPath);
    assert.equal(failed.state, "failed");
    // Reach the 250 ms file check during a pointer click. Its busy hint is
    // rendered above the Retry button and moves it when the reply removes it.
    const busyAtPointerDown = intake.current.busy;
    await intake.advance(250);
    reread.resolve(interpretation);
    await intake.settle();
    assert.equal(
      busyAtPointerDown,
      intake.current.busy,
      "The file-check hint must not disappear during Retry",
    );
    assert.deepEqual(
      reads,
      [`drafts/${id}/interpret`],
      "A failed save must not reread the same receipt",
    );
    const retry = writes.retryWrite(failed.id);
    await h.settle();
    assert.deepEqual(JSON.parse(posts[0].body).file_kinds, { [file.id]: "receipt" });
    assert.deepEqual(posts, [posts[0], posts[0]]);
    retryReply.resolve({ ...f.record, state: "added", result: { outcome: "added" } });
    await retry;
    assert.equal(writes.writeSnapshot()[0].state, "saved");
  } finally {
    reread.resolve(interpretation);
    firstReply.resolve({});
    retryReply.resolve({});
    h.close();
    intake.close();
  }
});
for (const state of ["editing", "added"])
  test(`Held ${state} restoration keeps displayed attachments and submit identity together`, async () => {
    const held = deferred(),
      f = composerFixture({ api: { get: () => held.promise } }),
      { h } = f;
    try {
      await h.settle();
      const restoring = h.current.restore(id);
      await h.settle();
      f.type("Newer words");
      held.resolve({
        ...f.record,
        state,
        files: [file],
        file_choices: { [file.id]: { kind: "receipt" } },
        result: state === "added" ? { entry_id: "saved" } : null,
      });
      await restoring;
      await h.settle();
      assert.equal(h.current.form.text, "Newer words");
      if (state === "editing") {
        assert.equal(h.current.form.id, id);
        assert.equal(h.current.draft.id, id);
        assert.equal(h.current.draft.files[0].id, file.id);
        assert.equal(h.current.form.fileChoices[file.id].kind, "receipt");
        await h.advance(350);
        assert.equal(f.calls.at(-1), "Newer words");
      } else {
        assert.equal(h.current.form.id, null);
        assert.equal(h.current.draft, null);
      }
    } finally {
      h.close();
    }
  });
test("New Add words during a pending removal use a new identity and survive the old commit", async () => {
  let removing = false;
  const f = composerFixture({
      transport: { isRemovalPending: (value) => removing && value === id },
    }),
    { h } = f,
    newId = "b".repeat(32);
  try {
    await h.settle();
    f.type("Old words");
    await h.advance(350);
    assert.equal(h.current.form.id, id);
    removing = true;
    f.api.create = async (text) => ({ ...f.record, id: newId, text });
    f.type("Newer words during removal");
    assert.equal(h.current.form.id, null);
    assert.equal(h.current.draft, null);
    await h.advance(350);
    assert.equal(h.current.form.id, newId);
    h.current.forgetDiscarded(id);
    h.render();
    assert.equal(h.current.form.text, "Newer words during removal");
  } finally {
    h.close();
  }
});

test("An autosave resumed after usual Retry must not put next-expense words on the earlier payment", async () => {
  const reply = deferred();
  let submitted = 0;
  const f = composerFixture({
      transport: {
        request: async () => {
          if (++submitted === 1) throw new ApiError(422, "Fictional refusal before commit");
          return reply.promise;
        },
      },
    }),
    { h } = f;
  let retry;
  try {
    await h.settle();
    f.type("Birch rent today");
    await h.advance(350);
    assert.equal(await h.current.save({ rule_id: "rent", date: "2026-11-02" }), false);
    await h.settle();
    let reads = 0,
      editsAfterFail = 0;
    f.api.get = async () => {
      reads++;
      return { ...f.record };
    };
    f.api.edit = async () => {
      editsAfterFail++;
      return { ...f.record };
    };
    await h.advance(350);
    assert.equal(reads, 0, "Autosave skips redundant draft reads on a failed usual payment");
    assert.equal(editsAfterFail, 0, "Autosave skips edits on a failed usual payment");
    retry = h.current.retrySave();
    await h.settle();
    assert.equal(submitted, 2);
    const nextId = "b".repeat(32);
    f.api.create = async (text) => ({ ...f.record, id: nextId, text });
    f.type("Birch rent today next expense");
    assert.equal(h.current.form.id, null, "New words belong to a new composer draft");
    reply.resolve({ ...f.record, state: "queued" });
    await retry;
    await h.settle();
    await h.advance(350);
    assert.equal(h.current.form.id, nextId, "Next expense autosaves to its own draft");
    assert.equal(
      f.record.text,
      "Birch rent today",
      "An earlier autosave cannot rewrite the payment with the next expense",
    );
    assert.equal(h.current.form.text, "Birch rent today next expense");
  } finally {
    reply.resolve({ ...f.record, state: "queued" });
    await retry;
    await h.settle();
    h.close();
  }
});

test("Server rule-card refusal wording and client handling agree", () => {
  const apiFile = "../app/live/api.ts";
  const api = hookHarness(apiFile, stubImports(apiFile));
  try {
    for (const [kind, detail] of Object.entries(ruleCardRefusals)) {
      const message = api.exports.errorMessage(409, { detail });
      assert.equal(new api.exports.ApiError(409, message).retryable, false, kind);
      assert.equal(api.exports.staleRuleCard(message), kind !== "outdated", kind);
    }
  } finally {
    api.close();
  }
});

for (const after503 of [false, true]) {
  const step = after503 ? "Visible Retry after a 503" : "The first usual payment submission";
  test(`${step} recovers when the rule has changed`, async () => {
    let refreshes = 0,
      beforeRefusal;
    const requests = [],
      rejection = after503 ? 2 : 1,
      events = new EventTarget();
    const direct = hookHarness(
      "../app/live/direct-writes.ts",
      {},
      {
        window: events,
        Error,
        location: { pathname: "/expenses/add/", search: "" },
      },
    );
    const apiFile = "../app/live/api.ts";
    const api = hookHarness(
      apiFile,
      { ...stubImports(apiFile), "./direct-writes": direct.exports },
      {
        window: events,
        fetch: async (url, options) => {
          requests.push({ url, body: options.body });
          if (after503 && requests.length === 1)
            return Response.json({ detail: "Rules are busy." }, { status: 503 });
          if (requests.length === rejection) {
            beforeRefusal = refreshes;
            return Response.json({ detail: ruleCardRefusals.changed }, { status: 409 });
          }
          return Response.json({ state: "added", result: {} });
        },
      },
    );
    const f = composerFixture({
      globals: { window: events },
      dependencies: { "./use-drafts": { draftsChanged: () => refreshes++ } },
      transport: {
        ApiError: api.exports.ApiError,
        staleRuleCard: api.exports.staleRuleCard,
        request: api.exports.request,
      },
    });
    const feedbackFile = "../app/live/pending-actions.tsx";
    const element = (type, props) => ({ type, props });
    const feedback = hookHarness(feedbackFile, {
      ...stubImports(feedbackFile),
      "./direct-writes": direct.exports,
      "react/jsx-runtime": { jsx: element, jsxs: element },
    });
    const { h } = f;
    const retryButton = () => {
      const slot = feedback.render((m) =>
        m.ActionFeedback({ scope: "entry", path: h.current.directPath }),
      ).props.children;
      return slot
        ?.type(slot.props)
        .props.children.find(
          (child) => child?.type === "button" && child.props.children === "Retry",
        );
    };
    try {
      await h.settle();
      f.type("Birch rent");
      await h.advance(350);
      const body = { rule_id: "rent", date: "2026-11-02", stamp: "old", version: "v1" };
      assert.equal(await h.current.save(body), false);
      await h.settle();
      if (after503) {
        assert.equal(h.current.ruleSaveRefusals, 0);
        const button = retryButton();
        assert.ok(button, "The transient failure exposes Retry");
        await button.props.onClick();
        await h.settle();
        assert.deepEqual(requests[1], requests[0], "The visible Retry sends the original request");
      }
      assert.equal(h.current.form.text, "Birch rent");
      assert.equal(h.current.form.id, id);
      assert.equal(h.current.ruleSaveRefusals, 1, "The owning composer invalidates its choice");
      assert.match(h.current.error, /This rule changed/);
      assert.equal(refreshes, beforeRefusal + 1, "The refusal refreshes Rules");
      assert.equal(retryButton(), undefined, "The stale request loses its Retry button");
      await h.current.retrySave();
      assert.equal(requests.length, rejection, "Retry cannot resubmit the refused payload");
      assert.equal(await h.current.save({ ...body, stamp: "current", version: "v2" }), true);
      assert.equal(requests[rejection].url, requests[0].url);
      assert.equal(JSON.parse(requests[rejection].body).stamp, "current");
    } finally {
      h.close();
      feedback.close();
      api.close();
      direct.close();
    }
  });
}

for (const completion of ["before", "after"])
  test(`A usual bill Retry must not autosave its frozen payment or retain a Queue error (${completion} completion)`, async () => {
    const edit = deferred();
    edit.promise.catch(() => {});
    let edits = 0;
    const f = composerFixture({
        transport: {
          request: async () => {
            throw new ApiError(409, "Too many actions are waiting. Try this action again.");
          },
        },
      }),
      { h } = f;
    try {
      await h.settle();
      f.type("Hearth Energy bill");
      await h.advance(350);
      assert.equal(
        await h.current.save({
          rule_id: "hearth",
          date: "2026-11-02",
          bill_only: true,
          pay_by: "2026-11-20",
        }),
        false,
      );
      await h.settle();
      assert.equal(h.current.form.text, "Hearth Energy bill");
      assert.equal(h.current.form.id, id);
      assert.equal(h.current.directPath, `drafts/${id}/bill`);
      assert.match(h.current.error, /Too many actions are waiting/);
      f.api.edit = () => {
        edits++;
        return edit.promise;
      };
      await h.advance(350);
      const saved = () =>
        h.events.dispatchEvent(
          Object.assign(new Event("direct-write-saved"), {
            detail: {
              path: "drafts/" + id + "/bill",
              result: { ...f.record, state: "added", result: { outcome: "bill" } },
            },
          }),
        );
      if (completion === "before") {
        saved();
        await h.settle();
      }
      edit.reject(new ApiError(409, "Item is queued; expected editing"));
      await h.settle();
      if (completion === "after") {
        saved();
        await h.settle();
      }
      assert.equal(
        h.current.syncError,
        "",
        "A committed bill must not retain an obsolete autosave alert",
      );
      assert.equal(
        edits,
        0,
        "The failed usual request owns its submitted draft until explicit Retry finishes",
      );
      f.type("Next fictional meal");
      assert.equal(h.current.form.text, "Next fictional meal");
    } finally {
      edit.resolve({ ...f.record });
      await h.settle();
      h.close();
    }
  });

test("useRules requests compact rules with If-None-Match and reuses cached data on 304", async () => {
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
            { rules: [{ id: "rent", description: "Birch rent" }], suggestions: [], projection: 1 },
            { headers: { ETag: 'W/"rules-1"' } },
          );
        if (calls.length === 2) return new Response(null, { status: 304 });
        if (calls.length === 3)
          return Response.json({
            rules: [{ id: "rent", description: "Birch rent" }],
            suggestions: [],
            projection: 1,
            fresh: false,
          });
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
    assert.equal(calls[0].url, "/expenses/api/rules?compact=1");
    assert.equal(calls[0].ifNoneMatch, undefined);
    assert.equal(initial.rules[0].id, "rent");

    await h.advance(30000);
    assert.equal(calls.length, 2);
    assert.equal(calls[1].url, "/expenses/api/rules?compact=1");
    assert.equal(calls[1].ifNoneMatch, 'W/"rules-1"');
    assert.equal(h.current.data, initial, "304 reuses the parsed RuleData object");

    const retryRefresh = h.current.refresh();
    await h.settle();
    assert.equal(calls.length, 3);
    assert.equal(calls[2].ifNoneMatch, 'W/"rules-1"');
    assert.equal(h.current.data.fresh, false);
    await h.advance(400);
    await retryRefresh;
    assert.equal(calls.length, 4);
    assert.equal(
      calls[3].ifNoneMatch,
      'W/"rules-1"',
      "A stale reply keeps the last fresh ETag for the retry",
    );
    assert.equal(h.current.data, initial);
  } finally {
    h.close();
    api.close();
  }
});

test("fetchAddPatterns deduplicates per data generation, invalidates on publish and retries errors", async () => {
  let version = 1;
  const listeners = new Set();
  const pending = [];
  const h = hookHarness("../app/live/add-patterns.ts", {
    "../data": {
      dataVersion: () => version,
      subscribeData: (listener) => {
        listeners.add(listener);
        return () => listeners.delete(listener);
      },
      fetchGzipJson: (name) => {
        assert.equal(name, "add-patterns");
        const hold = deferred();
        pending.push(hold);
        return hold.promise;
      },
    },
  });
  try {
    const first = h.exports.fetchAddPatterns();
    const second = h.exports.fetchAddPatterns();
    assert.equal(pending.length, 1, "Concurrent calls share one in-flight fetch");
    const gen1 = { patterns: {}, people: [], accounts: [], rules: [{ id: "v1" }] };
    pending[0].resolve(gen1);
    assert.equal(await first, gen1);
    assert.equal(await second, gen1);
    assert.equal(await h.exports.fetchAddPatterns(), gen1, "Repeated calls reuse cached snapshot");
    assert.equal(pending.length, 1);

    version = 2;
    for (const listener of listeners) listener();
    const failing = h.exports.fetchAddPatterns();
    assert.equal(pending.length, 2, "Publishing a new generation invalidates the cache");
    pending[1].reject(new Error("Temporary network error"));
    await assert.rejects(failing, /Temporary network error/);

    const retried = h.exports.fetchAddPatterns();
    assert.equal(pending.length, 3, "Failed fetches are not pinned in cache");
    const gen2 = { patterns: {}, people: [], accounts: [], rules: [{ id: "v2" }] };
    pending[2].resolve(gen2);
    assert.equal(await retried, gen2);
  } finally {
    h.close();
  }
});

test("Autosave and Save skip redundant draft GET/PATCH calls and send partial PATCH payloads", async () => {
  const counts = { get: 0, create: 0, edit: 0, save: 0 };
  const editArgs = [];
  const f = composerFixture({
      api: {
        get: async () => {
          counts.get++;
          return { ...f.record };
        },
        create: async (text) => {
          counts.create++;
          f.record = { ...f.record, text };
          return { ...f.record };
        },
        edit: async (_id, text, pieces, clientUpdatedAt, declinedRules, fileChoices) => {
          counts.edit++;
          editArgs.push({ text, pieces, clientUpdatedAt, declinedRules, fileChoices });
          f.record = {
            ...f.record,
            text,
            ...(declinedRules ? { declined_rules: declinedRules } : {}),
            ...(fileChoices ? { file_choices: fileChoices } : {}),
          };
          return { ...f.record };
        },
        save: async () => {
          counts.save++;
          return { ...f.record, state: "queued" };
        },
      },
    }),
    { h } = f;
  try {
    await h.settle();
    f.type("Coffee 50");
    await h.advance(350);
    assert.deepEqual(counts, { get: 0, create: 1, edit: 0, save: 0 });
    assert.equal(h.current.serverSaved, true);

    // Waiting another autosave window after form.id is assigned must not GET or PATCH.
    await h.advance(350);
    assert.deepEqual(counts, { get: 0, create: 1, edit: 0, save: 0 });

    // Editing text sends PATCH without GET and omits empty declined_rules / file_choices.
    f.type("Coffee 60");
    await h.advance(350);
    assert.deepEqual(counts, { get: 0, create: 1, edit: 1, save: 0 });
    assert.equal(editArgs[0].text, "Coffee 60");
    assert.equal(editArgs[0].declinedRules, undefined);
    assert.equal(editArgs[0].fileChoices, undefined);

    // Declining a rule without changing text/pieces omits unchanged pieces.
    h.current.update({ ...h.current.form, declined_rules: ["a".repeat(16)] });
    h.render();
    await h.advance(350);
    assert.deepEqual(counts, { get: 0, create: 1, edit: 2, save: 0 });
    assert.equal(editArgs[1].pieces, undefined, "Unchanged pieces are omitted from partial PATCH");
    assert.deepEqual([...editArgs[1].declinedRules], ["a".repeat(16)]);
    assert.equal(editArgs[1].fileChoices, undefined);

    // Saving an already-synced draft skips both GET and PATCH.
    assert.equal(await h.current.save(), true);
    await h.settle();
    assert.deepEqual(counts, { get: 0, create: 1, edit: 2, save: 1 });
  } finally {
    h.close();
  }
});

test("api.edit omits undefined partial fields while preserving client time metadata", async () => {
  const bodies = [];
  const api = hookHarness(
    "../app/live/api.ts",
    {
      "../date-time": {
        clientTime: () => ({ client_time: "2026-11-02T10:00:00+00:00", client_zone: "UTC" }),
      },
    },
    {
      Error,
      fetch: async (_url, init) => {
        bodies.push(JSON.parse(init.body));
        return Response.json({ id, state: "editing", text: "Updated", files: [] });
      },
    },
  );
  try {
    await api.exports.api.edit(id, "Updated", undefined, 123, undefined, undefined);
    assert.deepEqual(Object.keys(bodies[0]).sort(), [
      "client_time",
      "client_updated_at",
      "client_zone",
      "text",
    ]);
    await api.exports.api.edit(id, "Updated", null, 124, ["a".repeat(16)], {
      receipt: { kind: "receipt" },
    });
    assert.deepEqual(bodies[1].declined_rules, ["a".repeat(16)]);
    assert.deepEqual(bodies[1].file_choices, { receipt: { kind: "receipt" } });
  } finally {
    api.close();
  }
});

test("upload, cancelUpload and remove reuse returned Draft without extra GET and keep concurrent uploads monotonic", async () => {
  let gets = 0;
  const firstUpload = deferred(),
    secondUpload = deferred(),
    secondFile = { ...file, id: "receipt2", original_name: "Second.png" };
  let uploadCalls = 0;
  const f = composerFixture({
      api: {
        get: async () => {
          gets++;
          return { ...f.record };
        },
        remove: async (_id, fileId) => {
          f.record = {
            ...f.record,
            updated_at: "2026-11-02T10:00:03+00:00",
            files: f.record.files.filter((item) => item.id !== fileId),
          };
          return { ...f.record };
        },
      },
      transport: {
        upload: async () => (++uploadCalls === 1 ? firstUpload.promise : secondUpload.promise),
      },
    }),
    { h } = f;
  try {
    await h.settle();
    f.type("Receipt lunch");
    h.current.pick([new File(["a"], "First.png"), new File(["b"], "Second.png")]);
    await h.settle();

    // Newer server response arrives first, then stale earlier response arrives second.
    secondUpload.resolve({
      ...f.record,
      updated_at: "2026-11-02T10:00:02+00:00",
      files: [file, secondFile],
    });
    await h.settle();
    assert.equal(h.current.draft.files.length, 2);

    firstUpload.resolve({
      ...f.record,
      updated_at: "2026-11-02T10:00:01+00:00",
      files: [file],
    });
    await h.settle();
    assert.equal(
      h.current.draft.files.length,
      2,
      "Stale concurrent upload response cannot drop a newer file",
    );
    f.record = { ...h.current.draft };

    await h.current.remove(secondFile);
    await h.settle();
    assert.equal(h.current.draft.files.length, 1);
    assert.equal(h.current.draft.files[0].id, file.id);
    assert.equal(gets, 0, "Draft returned by upload/remove avoids extra GET /api/drafts/{id}");
  } finally {
    h.close();
  }
});

test("Empty Add input skips POST /api/add/interpret and settles locally", async () => {
  const requests = [];
  const h = hookHarness("../app/live/add-intake.ts", {
    "../data": {},
    "./api": {
      request: (path, options) => {
        requests.push({ path, options });
        return Promise.resolve({ kind: "expense" });
      },
    },
  });
  const args = [null, "   ", "", {}, {}, true];
  const render = () => h.render((m) => m.useAddInterpretation(...args));
  try {
    render();
    await h.settle();
    assert.equal(h.current.busy, false);
    assert.deepEqual(JSON.parse(JSON.stringify(h.current.value)), {
      words: { kind: "expense" },
      files: [],
    });
    await h.advance(500);
    assert.equal(requests.length, 0, "Blank input with no files must not hit /api/add/interpret");

    args[1] = "Coffee 50";
    render();
    await h.advance(249);
    assert.equal(requests.length, 0);
    await h.advance(1);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].path, "add/interpret");
  } finally {
    h.close();
  }
});

test("Overlapping attachment removals serialize per draft and keep both files removed", async () => {
  const fileA = {
    id: "receipt-a",
    original_name: "Receipt-A.png",
    media_type: "image/png",
    size: 20,
  };
  const fileB = {
    id: "receipt-b",
    original_name: "Receipt-B.png",
    media_type: "image/png",
    size: 30,
  };
  const removeCalls = [];
  const f = composerFixture({
    api: {
      remove: (_draftId, fileId) => {
        const hold = deferred();
        removeCalls.push({ fileId, ...hold });
        return hold.promise;
      },
    },
  });
  const { h } = f;
  try {
    await h.settle();
    f.type("Dinner");
    await h.advance(350);
    f.record = { ...f.record, files: [fileA, fileB] };
    await h.current.pick([new File(["a"], fileA.original_name)]);
    await h.settle();

    // Trigger removal of A and B back-to-back without awaiting A first.
    const removeA = h.current.remove(fileA);
    const removeB = h.current.remove(fileB);
    await h.settle();
    assert.deepEqual(
      removeCalls.map((c) => c.fileId),
      ["receipt-a"],
      "Removal B must wait in queue until removal A finishes",
    );

    // Server finishes A first -> returns draft with only B remaining.
    f.record = { ...f.record, files: [fileB] };
    removeCalls[0].resolve({ ...f.record });
    await removeA;
    await h.settle();
    assert.deepEqual(
      h.current.draft.files.map((item) => item.id),
      ["receipt-b"],
    );
    assert.deepEqual(
      removeCalls.map((c) => c.fileId),
      ["receipt-a", "receipt-b"],
      "Removal B starts only after removal A completes",
    );

    // Server finishes B -> returns draft with no files remaining.
    f.record = { ...f.record, files: [] };
    removeCalls[1].resolve({ ...f.record });
    await removeB;
    await h.settle();
    assert.deepEqual(h.current.draft.files, [], "Both A and B end up removed");

    // Switching drafts mid-queue skips queued removals for the previous draft.
    f.record = { ...f.record, files: [fileA, fileB] };
    const staleA = h.current.remove(fileA);
    const staleB = h.current.remove(fileB);
    await h.settle();
    assert.equal(removeCalls.length, 3);
    h.current.forgetDiscarded(id);
    await h.settle();
    removeCalls[2].resolve({ ...f.record, files: [fileB] });
    await Promise.all([staleA, staleB]);
    await h.settle();
    assert.equal(
      removeCalls.length,
      3,
      "Queued removal B is skipped once the composer switches to a different draft",
    );
  } finally {
    h.close();
  }
});
