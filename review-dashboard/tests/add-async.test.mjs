import "./test-isolation.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { apiClient, rulesHarness, deferred, hookHarness, stubImports } from "./hook-harness.mjs";
import ruleCardRefusals from "../server/tests/fixtures/rule-card-refusals.json" with { type: "json" };

function resultsHarness(overrides) {
  const file = "../app/live/add-results.tsx";
  return hookHarness(file, {
    ...stubImports(file),
    "react/jsx-runtime": {},
    "../data": { dashboard: { transactions: [] } },
    "../ui": { announce() {} },
    ...overrides,
  });
}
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
    const other = body?.detail?.kind === "other_page";
    if (other) this.otherPage = true;
    else this.refusal = body?.detail;
  }
}
const json = (method, body) => ({
  method,
  ...(body === undefined
    ? {}
    : {
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }),
});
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
      return { ...record };
    },
    cancelUpload: async () => ({ ...record }),
    ...overrides.api,
  };
  const dependencies = {
    "./add-intake": { useAddInterpretation: () => ({ value: null, busy: false, error: "" }) },
    "./add-visit": { rememberResults() {} },
    "../date-time": { clientTime: () => ({}), localDate: () => overrides.day?.() ?? "2026-11-02" },
    "../data": {
      dashboard: { meta: { ledger: { modules: {} }, accounts: {} } },
    },
    "./add-patterns": {
      fetchAddPatterns: async () => ({ patterns: {}, people: [], accounts: [] }),
    },
    "../../scripts/account-metadata.mjs": { paymentAccounts: () => ({}) },
    "../ui": { announce() {} },
    "./api": {
      json,
      api,
      ApiError,
      isRemovalPending: () => false,
      isRemoved: (value) => removed.has(value),
      request: async () => ({}),
      upload: async () => {
        record = { ...record, files: [file] };
        return { ...record };
      },
      ...overrides.transport,
    },
    "./builder": {
      buildSentence: (text) => ({
        fields: { what: { value: text }, ...overrides.fields?.(text) },
      }),
      buildDraftPieces: (text, _patterns, _meta, edits) => ({
        fields: { what: { value: text } },
        edits,
      }),
    },
    "./persistence": {
      readTabStored: () => saved,
      writeTabStored: (_key, next) => {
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

test("A change made just as the first autosave replies keeps that draft (ae-8m5j)", async () => {
  const held = deferred();
  let creates = 0;
  const edits = [];
  const f = composerFixture({
      api: {
        create: async (text) => {
          creates++;
          await held.promise;
          return { id, text, state: "editing", files: [], declined_rules: [] };
        },
        edit: async (_id, text, _pieces, _at, declined_rules) => {
          edits.push([_id, declined_rules]);
          return { id, text, state: "editing", files: [], declined_rules };
        },
      },
    }),
    { h } = f,
    rule = "f00000000000a001";
  try {
    await h.settle();
    f.type("Birch rent 100");
    await h.advance(350);
    assert.equal(creates, 1);
    // The button was drawn before the reply, so its form has no id.
    const drawn = h.current;
    held.resolve();
    for (let i = 0; i < 20; i++) await Promise.resolve();
    assert.equal(drawn.form.id, null);
    drawn.update((form) => ({ ...form, declined_rules: [rule] }));
    h.render();
    await h.advance(350);
    await h.settle();
    assert.equal(h.current.form.id, id);
    assert.equal(creates, 1, "one expense is one draft");
    assert.equal(JSON.stringify(edits), JSON.stringify([[id, [rule]]]));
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
    requests[1].resolve({ people: ["New Contact"] });
    await h.settle();
    requests[0].resolve({ people: ["Old Contact"] });
    await h.settle();
    assert.deepEqual(h.current.patterns.people, ["New Contact"]);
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

test("Just added ignores held lookups after a newer visit or removal", async () => {
  let ids = [{ id, type: "draft" }],
    removed = false;
  const requests = [];
  const h = resultsHarness({
    "./api": {
      json,
      isRemoved: () => removed,
      api: {
        get: () => {
          const hold = deferred();
          requests.push(hold);
          return hold.promise;
        },
      },
    },
    "./add-visit": { readVisit: () => ids },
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
  const h = resultsHarness({
    "./api": { isRemoved: () => false, isStopped: () => false, api: { get: () => read.promise } },
    "./add-visit": { readVisit: () => [{ id, type: "draft" }] },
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
    h = rulesHarness({
      json,
      request: (path, options) => {
        const hold = deferred();
        requests.push({ path, options, ...hold });
        return hold.promise;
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

test("useRules requests compact rules with If-None-Match and reuses cached data on 304", async () => {
  const calls = [];
  const api = apiClient(async (url, init) => {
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
  });
  const h = rulesHarness(api.exports);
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
  const pending = [];
  const h = hookHarness("../app/live/add-patterns.ts", {
    "../data": {
      dataVersion: () => version,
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
      json,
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

test("Add uses a live statement caption and fetches the filed result when it leaves Queue", async () => {
  const summary = {
    id,
    state: "review",
    created_at: "2026-01-28",
    original_name: "fictional.pdf",
    statement: { accountLabel: "Card", currency: "INR", account: "Main", periodEnd: "2026-01-28" },
  };
  const live = { drafts: [], statements: [summary], online: true };
  let gets = 0;
  const h = resultsHarness({
    "./api": { isRemoved: () => false, isStopped: () => false },
    "./statements-api": {
      isStoppedReading: () => false,
      statementCaption: (session) => session,
      statementsApi: {
        get: async () => {
          gets++;
          if (gets === 1) throw new Error("Disconnected");
          return { ...summary, state: "applied" };
        },
      },
    },
    "./add-visit": { readVisit: () => [{ id, type: "statement" }] },
  });
  try {
    const render = () => h.render((m) => m.useAddResults(live));
    render();
    await h.settle();
    assert.equal(gets, 0);
    assert.equal(h.current[0].value.statement.accountLabel, "Card");
    live.statements = [];
    render();
    await h.settle();
    live.online = false;
    render();
    await h.settle();
    assert.equal(gets, 1);
    assert.equal(h.current[0].value.state, "review");
    live.online = true;
    render();
    await h.settle();
    assert.equal(gets, 2);
    assert.equal(h.current[0].value.state, "applied");
  } finally {
    h.close();
  }
});

test("A payment just accepted is being saved, though the list still has it unsent", async () => {
  const sent = { id, state: "queued", text: "Rent 900", usual_payment: { rule_id: "r" } };
  const h = resultsHarness({
    "./api": { isRemoved: () => false, isStopped: () => false, api: { get: async () => sent } },
    "./add-visit": { readVisit: () => [{ id, type: "draft" }] },
  });
  const live = { drafts: [{ id, state: "editing", text: "Rent 900" }], statements: [] };
  try {
    h.render((m) => m.useAddResults(live));
    await h.settle();
    assert.deepEqual(h.current[0].value, sent);
  } finally {
    h.close();
  }
});

test("Queue is read again as soon as a usual payment is accepted", async () => {
  let reads = 0;
  const server = sharedServer({ "./use-drafts": { draftsChanged: () => reads++ } }),
    page = await openAdd(server);
  try {
    page.type("Rent 900");
    await page.h.advance(350);
    reads = 0;
    assert.equal(await page.h.current.save({ rule_id: "r", date: "2026-11-02" }), true);
    assert.ok(reads > 0);
  } finally {
    page.h.close();
  }
});

test("Add retries only failed details once on unchanged polls, then on focus, and cancels stale reads", async () => {
  const held = deferred(),
    gets = [];
  const live = { drafts: [], statements: [], online: true };
  const other = "b".repeat(32);
  const h = resultsHarness({
    "./api": { isRemoved: () => false, isStopped: () => false },
    "./statements-api": {
      isStoppedReading: () => false,
      statementCaption: (session) => session,
      statementsApi: {
        get: async (key, signal) => {
          gets.push({ key, signal });
          if (key === other) return { id: other, state: "applied" };
          if (gets.length <= 3) throw new Error("Lost detail");
          return held.promise;
        },
      },
    },
    "./add-visit": { readVisit: () => [id, other].map((key) => ({ id: key, type: "statement" })) },
  });
  try {
    h.render((m) => m.useAddResults(live));
    await h.settle();
    await h.advance(1999);
    assert.equal(gets.length, 2);
    await h.advance(60000);
    assert.deepEqual(
      gets.map((x) => x.key),
      [id, other, id],
    );
    h.events.dispatchEvent(new Event("focus"));
    await h.settle();
    assert.equal(gets.length, 4);
    live.statements = [{ id, state: "saved" }];
    h.render();
    await h.settle();
    assert.ok(gets[3].signal.aborted);
    held.resolve({ id, state: "locked", trashed_at: "yesterday" });
    await h.settle();
    assert.equal(h.exports.statementStatus(h.current[0].value), "Saved");
    assert.equal(h.current[1].value.state, "applied");
    await h.advance(60000);
    assert.equal(gets.length, 5);
  } finally {
    h.close();
  }
});

// The server's rules for one unfinished item in several open pages (test_add_intake.AddPages).
function sharedServer(dependencies = {}) {
  const items = new Map();
  let clock = 0;
  const copy = (d) => structuredClone(d);
  const own = (d, page, ...states) => {
    if (
      (d.edited_by && d.edited_by !== page.tab && d.updated_at !== page.seen) ||
      (states.length && !states.includes(d.state))
    )
      throw new ApiError(409, "Changed in another tab.", { detail: { kind: "other_page" } });
  };
  const change = (d, page, values) => {
    // A change of the guesses alone leaves whose words they are.
    if (values.text !== d.text) d.edited_by = page.tab;
    Object.assign(d, values, { updated_at: String(++clock).padStart(9, "0") });
    return copy(d);
  };
  const sent = ["queued", "working", "added"];
  const api = {
    list: async () => [...items.values()].map(copy),
    get: async (key) => copy(items.get(key)),
    create: async (text, pieces, client_updated_at, _declined, page) => {
      const d = { id: String(items.size + 1).repeat(32), state: "editing", files: [] };
      items.set(d.id, d);
      return change(d, page, { text, pieces, client_updated_at });
    },
    edit: async (key, text, pieces, client_updated_at, _declined, _choices, page) => {
      own(items.get(key), page, "editing");
      return change(items.get(key), page, { text, pieces, client_updated_at });
    },
    save: async (key, page) => {
      own(items.get(key), page, "editing", ...sent);
      items.get(key).state = "queued";
      return copy(items.get(key));
    },
  };
  const transport = {
    upload: async (key, _file, _progress, _signal, token, _claim, page) => {
      own(items.get(key), page, "editing");
      const files = [...items.get(key).files, { ...file, id: token }];
      return change(items.get(key), page, { files });
    },
    request: async (path, options) => {
      const d = items.get(path.split("/")[1]);
      own(d, JSON.parse(options.body).page);
      d.state = "queued";
      return { blocked: false, statements: [], drafts: [copy(d)] };
    },
  };
  let latest = null; // The copy every tab of the browser can read.
  const persistence = (stored) => ({
    readTabStored: () => (stored.value ??= latest ?? {}),
    writeTabStored: (_key, next) => {
      stored.value = latest = structuredClone(next);
      return true;
    },
    findRecoveryDraft: (_local, list) => list.findLast((d) => d.state === "editing"),
    restorePieceEdits: (pieces) => pieces?.edits || {},
  });
  return {
    items,
    api,
    words: () => [...items.values()].map((d) => [d.text, d.state, d.files.length]),
    page: (stored = { value: null }) =>
      composerFixture({
        api,
        transport,
        dependencies: { "./persistence": persistence(stored), ...dependencies },
      }),
  };
}
/** Two pages that opened Add together and hold the same unfinished item. */
async function twoPages(text = "") {
  const server = sharedServer();
  await server.api.create(text, null, 1, [], {});
  const pages = [server.page(), server.page()];
  for (const { h } of pages) {
    await h.settle();
    await h.current.restore();
    await h.settle();
    assert.equal(h.current.form.id, "1".repeat(32));
  }
  return { server, pages, close: () => pages.forEach(({ h }) => h.close()) };
}

test("Words typed in two pages at once both reach Queue, and each page sends its own", async () => {
  const { server, pages, close } = await twoPages();
  try {
    const [a, b] = pages;
    a.type("Tea 20");
    b.type("Rent 900");
    await a.h.advance(350);
    await b.h.advance(350);
    assert.equal(b.h.current.form.text, "Rent 900");
    assert.match(b.h.current.notice, /changed in another tab.*now a separate item/);
    await b.h.advance(350);
    assert.deepEqual(server.words(), [
      ["Tea 20", "editing", 0],
      ["Rent 900", "editing", 0],
    ]);
    assert.equal(await b.h.current.save(), true);
    assert.equal(await a.h.current.save(), true);
    assert.deepEqual(server.words(), [
      ["Tea 20", "queued", 0],
      ["Rent 900", "queued", 0],
    ]);
  } finally {
    close();
  }
});

test("After one page sends the item, the other page's different words are sent as a new one", async () => {
  const { server, pages, close } = await twoPages();
  try {
    const [a, b] = pages;
    a.type("Tea 20");
    b.type("Rent 900");
    // Both press Continue before any autosave.
    assert.deepEqual(await Promise.all([a.h.current.save(), b.h.current.save()]), [true, true]);
    assert.deepEqual(server.words(), [
      ["Tea 20", "queued", 0],
      ["Rent 900", "queued", 0],
    ]);
    for (const { h } of pages) {
      await h.settle();
      assert.equal(h.current.form.text, "");
      assert.equal(h.current.error, "");
    }
  } finally {
    close();
  }
});

test("The same words sent from two pages, or again after a lost reply, are one item", async () => {
  const { server, pages, close } = await twoPages("Tea 20");
  try {
    const [a, b] = pages;
    const save = server.api.save;
    a.api.save = async (...args) => {
      await save(...args);
      a.api.save = save;
      throw Error("Could not reach the live server.");
    };
    assert.equal(await a.h.current.save(), false);
    await a.h.settle();
    assert.equal(a.h.current.form.text, "Tea 20");
    // The agent had a question before the second press.
    server.items.get("1".repeat(32)).state = "question";
    assert.equal(await a.h.current.save(), true);
    assert.equal(await b.h.current.save(), true);
    await a.h.settle();
    assert.equal(a.h.current.form.text, "");
    assert.equal(a.h.current.error, "");
    assert.deepEqual(server.words(), [["Tea 20", "question", 0]]);
  } finally {
    close();
  }
});

test("Words changed after a lost reply stay, and are sent only when the owner continues again", async () => {
  const { server, pages, close } = await twoPages();
  try {
    const [a] = pages;
    a.type("Tea 20");
    await a.h.advance(350);
    const save = server.api.save;
    a.api.save = async (...args) => {
      await save(...args);
      a.api.save = save;
      throw Error("Could not reach the live server.");
    };
    assert.equal(await a.h.current.save(), false);
    await a.h.settle();
    a.type("Tea 25");
    assert.equal(await a.h.current.save(), false);
    await a.h.settle();
    assert.equal(a.h.current.form.text, "Tea 25");
    assert.match(a.h.current.notice, /already sent.*now a separate item/);
    assert.equal(server.items.size, 1);
    assert.equal(await a.h.current.save(), true);
    assert.deepEqual(server.words(), [
      ["Tea 20", "queued", 0],
      ["Tea 25", "queued", 0],
    ]);
  } finally {
    close();
  }
});

test("A file goes with the words of the page that attached it", async () => {
  const { server, pages, close } = await twoPages();
  try {
    const [a, b] = pages;
    a.type("Tea 20");
    await a.h.advance(350);
    b.h.current.pick([{ name: "Fictional-receipt.png" }]);
    await b.h.settle();
    b.type("Rent 900");
    await b.h.advance(350);
    assert.equal(b.h.current.pending.length, 0);
    assert.equal(b.h.current.draft.files.length, 1);
    assert.deepEqual(server.words(), [
      ["Tea 20", "editing", 0],
      ["Rent 900", "editing", 1],
    ]);
    assert.equal(await a.h.current.save(), true);
    assert.equal(await b.h.current.save(), true);
    assert.deepEqual(
      server.words().map(([, state]) => state),
      ["queued", "queued"],
    );
  } finally {
    close();
  }
});

test("A page that shows files another tab's item keeps says so instead of sending without them", async () => {
  const { server, pages, close } = await twoPages();
  try {
    const [a, b] = pages;
    a.h.current.pick([{ name: "Fictional-receipt.png" }]);
    await a.h.settle();
    await b.h.current.restore("1".repeat(32));
    await b.h.settle();
    assert.equal(b.h.current.draft.files.length, 1);
    a.type("Tea 20");
    await a.h.advance(350);
    b.type("Rent 900");
    assert.equal(await b.h.current.save(), false);
    await b.h.settle();
    assert.equal(b.h.current.form.text, "Rent 900");
    assert.match(b.h.current.notice, /files stayed with it/);
    assert.deepEqual(server.words(), [["Tea 20", "editing", 1]]);
  } finally {
    close();
  }
});

test("A reload keeps unsent words when another page sent or changed their item", async () => {
  for (const state of ["queued", "editing"]) {
    const server = sharedServer();
    await server.api.create("", null, 1, [], {});
    const stored = { value: null },
      page = server.page(stored),
      other = { tab: "other", seen: server.items.get("1".repeat(32)).updated_at };
    await page.h.settle();
    await page.h.current.restore();
    await page.h.settle();
    page.type("Rent 900");
    page.h.close();
    await server.api.edit("1".repeat(32), "Tea 20", null, Number.MAX_SAFE_INTEGER, [], {}, other);
    server.items.get("1".repeat(32)).state = state;
    const reloaded = server.page(stored);
    try {
      await reloaded.h.settle();
      await reloaded.h.current.restore();
      await reloaded.h.settle();
      assert.equal(reloaded.h.current.form.text, "Rent 900", state);
      assert.equal(reloaded.h.current.form.id, null);
      await reloaded.h.advance(350);
      assert.deepEqual(server.words(), [
        ["Tea 20", state, 0],
        ["Rent 900", "editing", 0],
      ]);
    } finally {
      reloaded.h.close();
    }
  }
});

async function openAdd(server, stored) {
  const page = server.page(stored);
  await page.h.settle();
  await page.h.current.restore();
  await page.h.settle();
  return page;
}

test("A second tab never takes the first tab's later words for its own", async () => {
  const server = sharedServer(),
    a = await openAdd(server);
  a.type("Ginger tea 20");
  await a.h.advance(350);
  const b = await openAdd(server);
  try {
    assert.equal(b.h.current.form.text, "Ginger tea 20");
    a.type("Notebooks 900");
    await a.h.advance(350);
    b.type("Ginger tea 25");
    await b.h.advance(350);
    await b.h.advance(350);
    assert.match(b.h.current.notice, /now a separate item/);
    assert.deepEqual(server.words(), [
      ["Notebooks 900", "editing", 0],
      ["Ginger tea 25", "editing", 0],
    ]);
  } finally {
    a.h.close();
    b.h.close();
  }
});

test("Choices made in the first tab are not replaced by a second tab's words", async () => {
  const server = sharedServer(),
    a = await openAdd(server);
  a.type("Tea 20");
  await a.h.advance(350);
  const b = await openAdd(server);
  try {
    a.h.current.update((form) => ({ ...form, edits: { amount: "25" } }));
    a.h.render();
    await a.h.advance(350);
    b.type("Tea 20 with cake");
    await b.h.advance(350);
    await b.h.advance(350);
    assert.match(b.h.current.notice, /now a separate item/);
    assert.deepEqual(
      [...server.items.values()].map((d) => [d.text, d.pieces.edits]),
      [
        ["Tea 20", { amount: "25" }],
        ["Tea 20 with cake", {}],
      ],
    );
  } finally {
    a.h.close();
    b.h.close();
  }
});

test("After a reload, declining a rule leaves an item that can still be sent", async () => {
  for (const usual of [undefined, { rule_id: "f".repeat(16), date: "2026-11-02" }]) {
    const server = sharedServer(),
      stored = { value: null },
      first = await openAdd(server, stored);
    first.type("Rent 900");
    await first.h.advance(350);
    first.h.close();
    const page = await openAdd(server, stored);
    try {
      page.h.current.update((form) => ({ ...form, declined_rules: ["a".repeat(16)] }));
      page.h.render();
      await page.h.advance(350);
      assert.equal(await page.h.current.save(usual), true, page.h.current.error);
      assert.deepEqual(server.words(), [["Rent 900", "queued", 0]]);
    } finally {
      page.h.close();
    }
  }
});

test("A reload shows this tab's unsaved words, not those of another tab", async () => {
  const server = sharedServer(),
    stored = { value: null },
    a = await openAdd(server, stored),
    b = await openAdd(server);
  a.api.create = async () => {
    throw new Error("The server cannot be reached.");
  };
  a.type("Rent 900");
  await a.h.advance(350);
  b.type("Tea 20");
  await b.h.advance(350);
  a.h.close();
  const reloaded = await openAdd(server, stored);
  try {
    assert.equal(reloaded.h.current.form.text, "Rent 900");
    await reloaded.h.advance(350);
    assert.deepEqual(server.words(), [
      ["Tea 20", "editing", 0],
      ["Rent 900", "editing", 0],
    ]);
  } finally {
    reloaded.h.close();
    b.h.close();
  }
});

test("A reload that cuts off a save's reply carries on with the same item", async () => {
  const server = sharedServer(),
    stored = { value: null },
    a = await openAdd(server, stored);
  a.type("Tea 2");
  await a.h.advance(350);
  a.api.edit = async (...args) => {
    await server.api.edit(...args);
    return new Promise(() => {});
  };
  a.type("Tea 20");
  await a.h.advance(350);
  a.type("Tea 205");
  a.h.close();
  assert.deepEqual(server.words(), [["Tea 20", "editing", 0]]);
  const reloaded = await openAdd(server, stored);
  try {
    await reloaded.h.advance(350);
    assert.equal(reloaded.h.current.form.text, "Tea 205");
    assert.deepEqual(server.words(), [["Tea 205", "editing", 0]]);
  } finally {
    reloaded.h.close();
  }
});

test("Words typed while an unfinished item loads never replace its words", async () => {
  const server = sharedServer();
  await server.api.create("Tea 20", null, 1, [], {});
  const held = deferred(),
    list = server.api.list,
    page = server.page();
  page.api.list = () => held.promise;
  try {
    await page.h.settle();
    const restoring = page.h.current.restore();
    // The item was found, and its details are still on their way.
    const details = deferred(),
      get = page.api.get;
    page.api.get = async (key) => (await details.promise, get(key));
    held.resolve(await list());
    await page.h.settle();
    page.type("Rent 900");
    details.resolve();
    await restoring;
    await page.h.settle();
    await page.h.advance(350);
    assert.deepEqual(server.words(), [
      ["Tea 20", "editing", 0],
      ["Rent 900", "editing", 0],
    ]);
  } finally {
    page.h.close();
  }
});

/** A usual payment whose request waits for `reply`; the server takes it when `accept` is called. */
function usualPayment() {
  const reply = deferred();
  let accept;
  const f = composerFixture({
    initial: { id, text: "Rent", edits: {} },
    api: { get: async () => ({ id, text: "Rent", state: "editing", files: [file] }) },
    transport: {
      request: (_path, options) => {
        accept = options.onAccepted;
        return reply.promise;
      },
    },
    dependencies: {
      "./add-intake": {
        canUseForPayment: () => true,
        useAddInterpretation: () => ({
          value: { files: [{ id: file.id, kind: "receipt" }] },
          busy: false,
          error: "",
        }),
      },
    },
  });
  return { ...f, reply, accept: () => accept(), type: f.type };
}
const usual = { rule_id: "rent", date: "2026-11-02" };

test("A usual payment clears Add when the server accepts it", async () => {
  const { h, reply, accept, type } = usualPayment();
  try {
    await h.settle();
    await h.current.restore(id);
    await h.settle();
    const saving = h.current.save(usual);
    await h.settle();
    assert.equal(h.current.form.text, "Rent", "Nothing clears before the server has it");
    accept();
    assert.equal(await saving, true);
    await h.settle();
    assert.equal(h.current.form.text, "");
    assert.equal(h.current.draft, null);
    assert.equal(h.current.saving, false);
    type("Lunch 14");
    reply.resolve({ state: "added" });
    await h.settle();
    assert.equal(h.current.form.text, "Lunch 14");
  } finally {
    h.close();
  }
});

test("A usual payment that fails later gives back its words and files, but not over new words", async () => {
  for (const next of ["", "Lunch 14"]) {
    const { h, reply, accept, type } = usualPayment();
    try {
      await h.settle();
      await h.current.restore(id);
      await h.settle();
      const saving = h.current.save(usual);
      await h.settle();
      accept();
      await saving;
      await h.settle();
      if (next) type(next);
      reply.reject(Object.assign(new ApiError(409, "The ledger is busy."), { terminal: true }));
      await h.settle();
      assert.equal(h.current.form.text, next || "Rent");
      assert.equal(h.current.draft?.files.length || 0, next ? 0 : 1);
      assert.match(h.current.error, next ? /^$/ : /The ledger is busy/);
    } finally {
      h.close();
    }
  }
});

test("A usual payment that the server refuses at once keeps its words and files", async () => {
  const { h, reply } = usualPayment();
  try {
    await h.settle();
    await h.current.restore(id);
    await h.settle();
    const saving = h.current.save(usual);
    await h.settle();
    reply.reject(new ApiError(409, "This period already has a payment"));
    assert.equal(await saving, false);
    await h.settle();
    assert.equal(h.current.form.text, "Rent");
    assert.equal(h.current.draft.files.length, 1);
  } finally {
    h.close();
  }
});

test("After midnight the default payment date is the new day, and a date from the words stays", async () => {
  let day = "2026-11-02";
  const f = composerFixture({
    day: () => day,
    fields: (text) => ({
      date: text.includes("yesterday")
        ? { value: "2026-11-01", source: "typed" }
        : { value: day, source: "usual" },
    }),
  });
  try {
    await f.h.settle();
    f.type("Rent");
    day = "2026-11-03";
    f.h.render();
    assert.equal(f.h.current.built.fields.date.value, "2026-11-03");
    day = "2026-11-02";
    f.type("Rent yesterday");
    day = "2026-11-03";
    f.h.render();
    assert.equal(f.h.current.built.fields.date.value, "2026-11-01");
  } finally {
    f.h.close();
  }
});
