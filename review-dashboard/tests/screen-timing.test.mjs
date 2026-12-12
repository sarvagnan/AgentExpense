import "./test-isolation.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { deferred, hookHarness } from "./hook-harness.mjs";

// Review, rules, receipt and statement screens: each test holds the real hook's I/O open,
// acts, releases it late and checks that the newer state survives.
class BusyApiError extends Error {
  status = 503;
}
function reviewHarness(detailed = true, options = {}) {
  const requests = [];
  const h = hookHarness(
    "../app/review/api.ts",
    {
      "../data": {
        dashboard: options.dashboard,
        subscribeData: () => () => {},
      },
      "../../scripts/account-metadata.mjs": {
        reviewKeys: (ledger) => ({
          decisions: `agentexpense-review-v2:${ledger.id}`,
          drafts: `agentexpense-review-drafts-v1:${ledger.id}`,
        }),
      },
      "../live/api": {
        ApiError: BusyApiError,
        readSnapshot: (path, previous, signal, timeout) => {
          const hold = deferred();
          requests.push({ path, previous, signal, timeout, ...hold });
          return hold.promise;
        },
        ...options.api,
      },
    },
    options.globals,
  );
  h.render((m) => m.useReview(detailed));
  const answer = async (index, data) => {
    requests[index].resolve({ etag: "poll-" + index, value: data });
    await h.settle();
    if (detailed) {
      assert.equal(requests.at(-1).path, "review/details");
      requests.at(-1).resolve({ etag: "details-" + index, value: data });
      await h.settle();
    }
  };
  return { h, requests, answer };
}
const snapshot = (count, ids) => ({
  count,
  important: 0,
  items: ids.map((id) => ({ id, kind: "doubt", important: false, reason: "", entries: [] })),
  entries: {},
  export_entries: {},
  decisions: {},
  accounts: [],
  history: [],
});

test("Review polls after two seconds, skips details after 304 and stops on departure", async () => {
  const { h, requests, answer } = reviewHarness();
  try {
    assert.equal(requests.length, 1);
    assert.equal(requests[0].path, "review");
    assert.equal(requests[0].timeout, 120000);
    await h.advance(5000);
    assert.equal(requests.length, 1, "A held read schedules no second poll");
    await answer(0, snapshot(2, ["a", "b"]));
    const displayed = h.current.data;
    assert.equal(displayed.count, 2);
    assert.equal(h.current.readTicket, 1);
    await h.advance(1999);
    assert.equal(requests.length, 2);
    await h.advance(1);
    assert.equal(requests.length, 3);
    requests[2].resolve(requests[2].previous);
    await h.settle();
    assert.equal(requests.length, 3);
    assert.equal(h.current.data, displayed);
    assert.equal(h.current.readTicket, 2, "A 304 validates the same projection under a new ticket");
    await h.advance(2000);
    assert.equal(requests.length, 4);
    h.close();
    await h.advance(4000);
    assert.equal(requests.length, 4, "Leaving stops the poll");
    assert.equal(requests[3].signal.aborted, true);
  } finally {
    h.close();
  }
});

test("Review retains its snapshot during ledger contention and recovers on the next poll", async () => {
  const { h, requests, answer } = reviewHarness();
  try {
    await answer(0, snapshot(1, ["a"]));
    await h.advance(2000);
    requests[2].reject(new BusyApiError("The ledger is busy; this page will retry."));
    await h.settle();
    assert.equal(h.current.ledgerBusy, true);
    assert.equal(h.current.data.count, 1);
    await h.advance(2000);
    await answer(3, snapshot(0, []));
    assert.equal(h.current.ledgerBusy, false);
    assert.equal(h.current.error, "");
    assert.equal(h.current.data.count, 0);
  } finally {
    h.close();
  }
});

test("The badge polls counts only at 30 seconds, refreshes after a save and pauses while hidden", async () => {
  const { h, requests, answer } = reviewHarness(false);
  try {
    assert.equal(requests[0].path, "review?summary=true");
    await answer(0, { count: 2, important: 1 });
    await h.advance(29999);
    assert.equal(requests.length, 1);
    await h.advance(1);
    assert.equal(requests.length, 2);
    h.events.dispatchEvent(
      new CustomEvent("direct-write-saved", { detail: { path: "review/actions" } }),
    );
    assert.equal(requests.length, 3, "A save requests counts immediately");
    await answer(2, { count: 1, important: 0 });
    requests[1].resolve(requests[1].previous);
    await h.settle();
    assert.equal(h.current.counts.count, 1);
    assert.equal(h.current.data, null);
    h.document.hidden = true;
    h.document.dispatchEvent(new Event("visibilitychange"));
    await h.advance(60000);
    assert.equal(requests.length, 3);
    h.document.hidden = false;
    h.document.dispatchEvent(new Event("visibilitychange"));
    assert.equal(requests.length, 4, "Returning to the page refreshes the badge");
  } finally {
    h.close();
  }
});

test("A held Review detail read cannot bring back a decided item or the old badge count", async () => {
  const { h, requests, answer } = reviewHarness();
  try {
    await answer(0, snapshot(2, ["a", "b"]));
    await h.advance(2000);
    requests[2].resolve({ etag: "old-poll", value: snapshot(2, ["a", "b"]) });
    await h.settle();
    assert.equal(requests[3].path, "review/details");
    const after = h.current.refresh();
    await answer(4, snapshot(1, ["b"]));
    assert.equal((await after).count, 1);
    requests[3].resolve({ etag: "old-details", value: snapshot(2, ["a", "b"]) });
    await h.settle();
    assert.equal(h.current.counts.count, 1, "The badge keeps the newer count");
    assert.deepEqual(
      h.current.data.items.map((i) => i.id),
      ["b"],
      "The decided item stays gone",
    );
    await h.advance(2000);
    assert.equal(requests.length, 7, "Polling continues after the stale answer");
  } finally {
    h.close();
  }
});

test("A held Review poll that fails after a newer refresh shows no error", async () => {
  const { h, requests, answer } = reviewHarness();
  try {
    await answer(0, snapshot(1, ["a"]));
    await h.advance(2000);
    const after = h.current.refresh();
    await answer(3, snapshot(0, []));
    await after;
    requests[2].reject(Error("The server took too long. Try again."));
    await h.settle();
    assert.equal(h.current.error, "");
    assert.equal(h.current.data.count, 0);
  } finally {
    h.close();
  }
});

test("Review details passes legacy decision IDs only when present and clears stale ETag when removed", async () => {
  const storage = new Map([
    [
      "agentexpense-review-v2:fictional",
      JSON.stringify({
        "bbbbbbbbbbbbbbbb-INR": {
          status: "resolved",
          account: "Expenses:Food",
          label: "",
          notes: "",
          updatedAt: "",
        },
        aaaaaaaaaaaaaaaa: {
          status: "followup",
          account: "",
          label: "",
          notes: "Check",
          updatedAt: "",
        },
        bbbbbbbbbbbbbbbb: {
          status: "resolved",
          account: "Expenses:Food",
          label: "",
          notes: "",
          updatedAt: "",
        },
      }),
    ],
  ]);
  const { h, requests } = reviewHarness(true, {
    dashboard: { meta: { ledger: { id: "fictional" } } },
    globals: {
      localStorage: {
        getItem: (key) => storage.get(key) ?? null,
      },
    },
  });
  try {
    assert.equal(
      h.exports.reviewDetailsPath(true),
      "review/details?fresh=true&ids=aaaaaaaaaaaaaaaa,bbbbbbbbbbbbbbbb",
    );
    requests[0].resolve({ etag: "poll-1", value: { count: 1, important: 0 } });
    await h.settle();
    assert.equal(requests[1].path, "review/details?ids=aaaaaaaaaaaaaaaa,bbbbbbbbbbbbbbbb");
    assert.equal(requests[1].previous, undefined);
    requests[1].resolve({ etag: "details-1", value: snapshot(1, ["a"]) });
    await h.settle();

    // Clearing legacy decisions switches back to plain review/details without reusing the ?ids= ETag.
    storage.delete("agentexpense-review-v2:fictional");
    assert.equal(h.exports.reviewDetailsPath(true), "review/details?fresh=true");
    const refreshed = h.current.refresh();
    requests[2].resolve(requests[2].previous);
    await h.settle();
    assert.equal(requests[3].path, "review/details");
    assert.equal(requests[3].previous, undefined);
    requests[3].resolve({ etag: "details-2", value: snapshot(1, ["a"]) });
    await refreshed;
    await h.settle();
  } finally {
    h.close();
  }
});

test("Review details chunks >200 legacy decision IDs, keeps URLs short, and guards cross-revision merges", async () => {
  const legacyEntries = {};
  const totalIds = 505;
  for (let i = 0; i < totalIds; i++) {
    const id = i.toString(16).padStart(16, "0");
    legacyEntries[id] = {
      status: "resolved",
      account: "Expenses:Food",
      label: "",
      notes: "",
      updatedAt: "",
    };
  }
  const storage = new Map([["agentexpense-review-v2:fictional", JSON.stringify(legacyEntries)]]);
  const directRequests = [];
  let mismatchFirstExport = true;
  const { h, requests } = reviewHarness(true, {
    dashboard: { meta: { ledger: { id: "fictional" } } },
    api: {
      request: async (path) => {
        directRequests.push(path);
        const query = new URLSearchParams(path.split("?")[1] || "");
        const ids = (query.get("ids") || "").split(",").filter(Boolean);
        const entries = Object.fromEntries(ids.map((id) => [id, { id, version: "v1" }]));
        // Simulate a write landing between chunk 1 and chunk 2 on the first export attempt.
        const rev =
          mismatchFirstExport && directRequests.length === 2 ? "rev-changed" : "rev-stable";
        if (directRequests.length === 3) mismatchFirstExport = false;
        return {
          ...snapshot(0, []),
          snapshot_revision: rev,
          entries,
          export_entries: entries,
        };
      },
    },
    globals: {
      localStorage: {
        getItem: (key) => storage.get(key) ?? null,
      },
    },
  });
  try {
    const paths = h.exports.reviewDetailsPaths(true);
    assert.equal(paths.length, 3, "505 IDs split into three chunks (200 + 200 + 105)");
    assert.equal(new URLSearchParams(paths[0].split("?")[1]).get("ids").split(",").length, 200);
    assert.equal(new URLSearchParams(paths[1].split("?")[1]).get("ids").split(",").length, 200);
    assert.equal(new URLSearchParams(paths[2].split("?")[1]).get("ids").split(",").length, 105);
    assert.ok(
      paths.every((p) => p.length < 4096),
      "Each chunked review/details URL stays safely under 4 KiB",
    );

    // useReview fetches all 3 chunks and merges entries + export_entries into data
    requests[0].resolve({ etag: "poll-1", value: { count: 0, important: 0 } });
    await h.settle();
    assert.equal(requests.length, 4, "Poll + 3 chunked review/details requests");
    const chunkResponses = [1, 2, 3].map((idx) => {
      const ids = new URLSearchParams(requests[idx].path.split("?")[1]).get("ids").split(",");
      const entries = Object.fromEntries(ids.map((id) => [id, { id, version: "v1" }]));
      return {
        etag: `d-${idx}`,
        value: {
          ...snapshot(0, []),
          snapshot_revision: "rev-1",
          entries,
          export_entries: entries,
        },
      };
    });
    requests[1].resolve(chunkResponses[0]);
    requests[2].resolve(chunkResponses[1]);
    requests[3].resolve(chunkResponses[2]);
    await h.settle();
    assert.equal(Object.keys(h.current.data.entries).length, totalIds);
    assert.equal(Object.keys(h.current.data.export_entries).length, totalIds);
    const lastId = (totalIds - 1).toString(16).padStart(16, "0");
    assert.ok(h.current.data.export_entries[lastId], "505th legacy ID is preserved");

    // fetchReviewDetails(true) retries automatically when chunks cross a revision boundary
    const exported = await h.exports.fetchReviewDetails(true);
    assert.equal(directRequests.length, 6, "Retried cleanly after cross-revision mismatch");
    assert.equal(exported.snapshot_revision, "rev-stable");
    assert.equal(Object.keys(exported.export_entries).length, totalIds);
    assert.ok(exported.export_entries[lastId], "Export preserves legacy decisions past 500");
  } finally {
    h.close();
  }
});

function ruleGuessHarness(instant, fresh = undefined) {
  const requests = [],
    updates = [];
  const composer = {
    form: { text: "Clover", declined_rules: ["birch"] },
    built: { fields: {} },
    draft: null,
    pending: [],
    interpretation: { busy: false, value: null },
    update(change) {
      const next = typeof change === "function" ? change(composer.form) : change;
      updates.push(next);
      composer.form = next;
    },
    save() {},
    setUsualCard() {},
  };
  const element = (type, props) => ({ type, props });
  const rules = [
    { id: "birch", description: "Birch rent", postings: [] },
    { id: "music", description: "Clover music", postings: [] },
    { id: "lessons", description: "Clover lessons", postings: [] },
  ];
  const h = hookHarness("../app/live/rule-guess.tsx", {
    "./add-intake": {},
    "../data": { dashboard: { meta: { ledger: { locale: "en-US" }, accounts: {} } } },
    "../date-time": { localDate: () => "2026-11-02" },
    "../ui": { money: () => "" },
    "../rules": {},
    "./builder": { mentionsPoints: () => false },
    "../../scripts/recurring-ui.mjs": {
      matchRules: () => instant,
      payer: () => null,
      ruleAmounts: () => ({}),
    },
    "./rules-api": {
      useRules: () => ({ data: { rules, stamp: "v1", fresh }, ready: true }),
      rulesApi: {
        match: (text, _currency, _day, signal) => {
          const hold = deferred();
          requests.push({ text, signal, ...hold });
          signal.addEventListener("abort", () =>
            hold.reject(new DOMException("cancelled", "AbortError")),
          );
          return hold.promise.then((value) => ({ ...value, stamp: "v1" }));
        },
      },
    },
    "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
  });
  const nodes = (node) =>
    !node || typeof node !== "object"
      ? []
      : Array.isArray(node)
        ? node.flatMap(nodes)
        : [node, ...nodes(node.props?.children)];
  const render = () =>
    h.render((m) =>
      m.RuleGuess({ composer: { ...composer, previewText: composer.form.text }, online: true }),
    );
  return {
    h,
    requests,
    updates,
    composer,
    render,
    button: (text) =>
      nodes(h.current).find((n) => n.type === "button" && n.props.children === text),
    choice: () => nodes(h.current).find((n) => n.type?.name === "RuleGuessChoice"),
  };
}

test("Pick-list Not this stays dismissed when the held authoritative match arrives afterwards (ae-bvv)", async () => {
  const pick = {
    matches: [
      { id: "music", matched_words: ["clover"] },
      { id: "lessons", matched_words: ["clover"] },
    ],
    pick_list: true,
    rule_id: null,
  };
  for (const late of [pick, { ...pick, pick_list: false, rule_id: "music" }]) {
    const g = ruleGuessHarness(pick);
    try {
      g.render();
      await g.h.advance(180);
      assert.equal(g.requests.length, 1, "The authoritative match is in flight");
      g.button("Not this").props.onClick();
      g.render();
      assert.deepEqual([...g.composer.form.declined_rules], ["birch", "music", "lessons"]);
      assert.equal(g.h.current, null);
      g.requests[0].resolve(late);
      await g.h.settle();
      g.render();
      assert.equal(g.h.current, null, "A late authoritative answer cannot show a dismissed rule");
    } finally {
      g.h.close();
    }
  }
});

function handHarness(
  directWrites = { subscribeWrites: () => () => {}, writeSnapshot: () => [] },
  correction = false,
  options = {},
) {
  const calls = [],
    holds = {},
    stored = options.stored || new Map();
  const hold = (name) => {
    const d = deferred();
    (holds[name] ??= []).push(d);
    return d.promise;
  };
  class ApiError extends Error {
    constructor(status, message, body) {
      super(message);
      this.status = status;
      this.refusal = body?.detail;
    }
  }
  const api = {
    cancelEdit: (id, token) => {
      calls.push(["cancel", id, token]);
      return hold("cancel");
    },
    claim: (id, token) => {
      calls.push(["claim", id, token]);
      return hold("claim");
    },
    release: (id, token, form) => {
      calls.push(["release", id, token, form?.entry?.date]);
      return hold("release");
    },
    handForm: (id, token, form, sources, reason) => {
      calls.push(["form", id, token, form.entry.date, sources, reason]);
      return hold("form");
    },
    discard: (id, token) => {
      calls.push(["discard", id, token]);
      return hold("discard");
    },
  };
  const element = (type, props) => ({ type, props });
  const h = hookHarness(
    "../app/live/hand-finish.tsx",
    {
      "../review/suggestion-diff": { SuggestionBanner: () => null },
      "./direct-writes": directWrites,
      "./retained-state": "actual",
      "./balance-refusal": { BalanceNotice: "notice", balanceSource: () => "" },
      "../date-time": { formatCalendarDate: (x) => x },
      "../ui": {
        Dialog: "dialog",
        Icon: "icon",
        plural: (n, one) => `${n} ${n === 1 ? one : one + "s"}`,
      },
      "../data": {
        dashboard: {
          meta: { ledger: { id: "fixture", defaultCurrency: "USD" }, accounts: {} },
          transactions: [],
        },
      },
      "../account-labels": { accountFieldLabel: (account) => account },
      "../extensions": { ExtensionFields: "extension-fields" },
      "./api": {
        api,
        ApiError,
        apiUrl: (path) => "/expenses/api/" + path,
        fileUrl: () => "",
        upload: async () => {},
      },
      "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
    },
    {
      sessionStorage: {
        getItem: (key) => stored.get(key) ?? null,
        setItem: (key, value) => stored.set(key, value),
        removeItem: (key) => stored.delete(key),
      },
      fetch: async () => ({ ok: true }),
    },
  );
  let done = 0;
  const draft = {
    id: "d".repeat(32),
    files: [],
    state: "failed",
    ...(correction
      ? {
          correction: {
            entry_id: "entry",
            version: "original",
            sources: [],
            before: { description: "Saved entry", postings: [], evidence: [] },
          },
        }
      : {}),
  };
  const nodes = (node) =>
    !node || typeof node !== "object"
      ? []
      : Array.isArray(node)
        ? node.flatMap(nodes)
        : [node, ...nodes(node.props?.children)];
  Object.assign(draft, options.draft || {});
  h.render((m) =>
    m.default({
      draft,
      onDone: async () => {
        done++;
      },
    }),
  );
  const form = {
    entry: { date: "2026-11-02", description: "Fictional lunch", postings: [], notes: [] },
    "new-accounts": [],
    "attachment-names": [],
  };
  const buttonText = ({ children, type }) =>
    type === "submit"
      ? children.props.pending
        ? "Saving…"
        : children.props.text || children.props.children
      : children;
  return {
    h,
    api,
    ApiError,
    calls,
    holds,
    stored,
    form,
    draft,
    get done() {
      return done;
    },
    nodes: () => nodes(h.current),
    button: (text) =>
      nodes(h.current).find((n) => n.type === "button" && buttonText(n.props) === text),
    submit: () =>
      nodes(h.current)
        .find((n) => n.type === "form")
        .props.onSubmit({ preventDefault() {} }),
  };
}

test("Cancel waits for a held autosave, removes the draft once and clears recovery without releasing it again", async () => {
  const g = handHarness(undefined, true);
  try {
    g.holds.claim[0].resolve({ claim_token: "token", form: g.form, original_form: g.form });
    await g.h.settle();
    const description = g
      .nodes()
      .find((n) => n.type === "input" && n.props.value === "Fictional lunch");
    description.props.onChange({ target: { value: "Changed lunch" } });
    await g.h.settle();
    await g.h.advance(500);
    g.button("Cancel").props.onClick();
    await g.h.settle();
    assert.ok(
      g.nodes().some((n) => n.type === "dialog"),
      "Changed edits require one question",
    );
    g.button("Keep editing").props.onClick();
    await g.h.settle();
    assert.ok(!g.nodes().some((n) => n.type === "dialog"));
    g.button("Cancel").props.onClick();
    await g.h.settle();
    g.button("Discard changes").props.onClick();
    await g.h.settle();
    assert.equal(
      g.calls.filter((c) => c[0] === "cancel").length,
      0,
      "No cancellation races the held autosave",
    );
    g.holds.form[0].resolve({ ok: true, checks: [], new_accounts: [], proposal_hash: "checked" });
    await g.h.settle();
    assert.equal(g.calls.filter((c) => c[0] === "cancel").length, 1);
    g.holds.cancel[0].resolve({ cancelled: true });
    await g.h.settle();
    assert.equal(g.done, 1);
    assert.equal(g.stored.size, 0);
    g.h.close();
    await g.h.settle();
    assert.equal(g.calls.filter((c) => c[0] === "release").length, 0);
  } finally {
    g.holds.form?.forEach((hold) => hold.resolve({}));
    g.h.close();
  }
});

test("A Cancel response after leaving cannot navigate the newer page", async () => {
  const g = handHarness(undefined, true);
  try {
    g.holds.claim[0].resolve({ claim_token: "token", form: g.form, original_form: g.form });
    await g.h.settle();
    g.button("Cancel").props.onClick();
    await g.h.settle();
    g.h.close();
    g.holds.cancel[0].resolve({ cancelled: true });
    await g.h.settle();
    assert.equal(g.done, 0, "A late cancellation cannot replace a newer navigation");
    assert.equal(
      g.calls.filter((call) => call[0] === "release").length,
      0,
      "Departure cannot race cancellation with a claim release",
    );
  } finally {
    g.h.close();
  }
});

test("Cancel with no changes leaves without a question", async () => {
  const g = handHarness(undefined, true);
  try {
    g.holds.claim[0].resolve({ claim_token: "token", form: g.form, original_form: g.form });
    await g.h.settle();
    g.button("Cancel").props.onClick();
    await g.h.settle();
    assert.ok(!g.nodes().some((n) => n.type === "dialog"));
    assert.equal(g.calls.filter((c) => c[0] === "cancel").length, 1);
    g.holds.cancel[0].resolve({ cancelled: true });
    await g.h.settle();
    assert.equal(g.done, 1);
  } finally {
    g.h.close();
  }
});

test("Leaving the hand form before its claim arrives gives the late claim back", async () => {
  const g = handHarness();
  try {
    assert.deepEqual(
      g.calls.map((c) => c[0]),
      ["claim"],
    );
    g.button("Back to Queue").props.onClick();
    await g.h.settle();
    assert.equal(g.done, 1);
    g.h.close();
    g.holds.claim[0].resolve({ claim_token: "t".repeat(64), form: g.form });
    await g.h.settle();
    assert.deepEqual(
      g.calls.at(-1),
      ["release", "d".repeat(32), "t".repeat(64), undefined],
      "The claim is released, not held for 30 minutes",
    );
    g.holds.release[0].resolve({});
    await g.h.settle();
    assert.equal(g.stored.size, 0, "The claim token clears only after release is acknowledged");
  } finally {
    g.h.close();
  }
});

test("The hand form autosaves 500ms after a change and serializes a held save behind newer edits", async () => {
  const g = handHarness();
  try {
    g.holds.claim[0].resolve({ claim_token: "t".repeat(64), form: g.form });
    await g.h.settle();
    const date = () =>
      g.nodes().find((n) => n.type === "input" && n.props["aria-label"] === "Date");
    await g.h.advance(500);
    assert.equal(g.calls.at(-1)[0], "form", "The loaded form is saved once");
    g.holds.form[0].resolve({});
    await g.h.settle();
    g.calls.length = 0;
    date().props.onChange({ target: { value: "2026-11-03" } });
    g.h.render();
    await g.h.advance(499);
    assert.equal(g.calls.length, 0);
    await g.h.advance(1);
    assert.deepEqual(
      g.calls.map((c) => c[3]),
      ["2026-11-03"],
    );
    date().props.onChange({ target: { value: "2026-11-04" } });
    g.h.render();
    await g.h.advance(500);
    assert.equal(g.calls.length, 1, "One save in flight at a time");
    g.holds.form[1].resolve({});
    await g.h.settle();
    assert.deepEqual(
      g.calls.map((c) => c[3]),
      ["2026-11-03", "2026-11-04"],
      "The newer edit is saved last",
    );
  } finally {
    g.holds.form?.forEach((d) => d.resolve({}));
    g.h.close();
  }
});

function statementHarness(onChange) {
  const lists = [],
    applies = [],
    stored = new Map(),
    reloads = { count: 0, events: 0 },
    frames = [];
  let selectedSession = "s".repeat(32);
  const row = {
    serial: "S1",
    date: "2026-11-02",
    description: "Fern lunch",
    amount: "10.00",
    direction: "Debit",
    page: 1,
    foreignAmount: null,
    foreignCurrency: null,
  };
  const session = (state, updated) => ({
    id: "s".repeat(32),
    state,
    checklist_revision: updated,
    created_at: "2026-11-05T10:00:00.000000+00:00",
    updated_at: updated,
    original_name: "fictional.pdf",
    client_time: "2026-11-05T10:00:00",
    statement: {
      account: "Liabilities:Card",
      accountLabel: "Fern Card",
      periodStart: "2026-10-01",
      periodEnd: "2026-10-31",
      totalDue: "10.00",
      previousBalance: "0",
      purchasesCharges: "10.00",
      paymentsCredits: "0",
      rows: [row],
      kind: "card",
    },
    checks: [],
    plan: {
      items: [
        {
          row,
          rule: "exact",
          why: "Exact match",
          entry_id: "e".repeat(16),
          entry_description: "Fern lunch",
          postings: null,
          needs_user: false,
          decision: null,
          candidates: [],
        },
      ],
      unmatched: [],
    },
  });
  const element = (type, props) => ({ type, props });
  const statementsApi = {
    list: (signal) => {
      const d = deferred();
      lists.push({ signal, ...d });
      return d.promise;
    },
    apply: (id) => {
      const d = deferred();
      applies.push({ id, ...d });
      return d.promise;
    },
    discard: async () => {
      throw Error("Fictional refused discard");
    },
    get: async () => {
      throw Error("not used");
    },
  };
  const document = Object.assign(new EventTarget(), {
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
        money: (v) => String(v),
        plural: (n, one, many = one + "s") => `${n} ${n === 1 ? one : many}`,
        useQueryState: (name, initial) =>
          name === "session"
            ? [
                selectedSession,
                (value) => {
                  selectedSession = value;
                },
              ]
            : [initial, () => {}],
      },
      "../data": {
        dashboard: { meta: { accounts: {} } },
        reloadData: async () => {
          reloads.count++;
        },
      },
      "./api": { api: {}, ApiError: class extends Error {}, isRemoved: () => false },
      "./statement-account": { StatementAccount: "statement-account" },
      "./statements-api": { statementsApi, statementHref: () => "", filedHref: () => "" },
      "react/jsx-runtime": { jsx: element, jsxs: element, Fragment: "fragment" },
      "./context": { LiveDraftsContext: { value: null } },
      "./ledger-check": {
        LEDGER_CHECK_HREF: "/expenses/queue/?check=ledger",
        ledgerCheckBlock: () => null,
      },
    },
    {
      document,
      performance: { getEntriesByType: () => [] },
      localStorage: {
        getItem: (k) => stored.get(k) ?? null,
        setItem: (k, v) => stored.set(k, v),
        removeItem: (k) => stored.delete(k),
      },
      requestAnimationFrame: (fn) => {
        frames.push(fn);
        return frames.length;
      },
      cancelAnimationFrame() {},
      innerHeight: 900,
    },
  );
  const nodes = (node) =>
    !node || typeof node !== "object"
      ? []
      : Array.isArray(node)
        ? node.flatMap(nodes)
        : [node, ...nodes(node.props?.children)];
  h.render((m) => m.default({ initialId: "s".repeat(32), onChange }));
  const list = (s) => ({ sessions: [s], filed: [], accounts: [] });
  h.events.addEventListener("drafts-changed", () => reloads.events++);
  return {
    h,
    lists,
    applies,
    session,
    list,
    reloads,
    frames,
    document,
    statementsApi,
    nodes: () => nodes(h.current),
    button: (text) =>
      nodes(h.current).find((n) => n.type === "button" && n.props.children === text),
  };
}

test("Statements poll every 1.5 seconds, skip while a read is held, and stop on pagehide", async () => {
  const g = statementHarness();
  try {
    assert.equal(g.lists.length, 1, "One read on open; the selection refresh joins it");
    await g.h.advance(3000);
    assert.equal(g.lists.length, 1, "No second read while one is held");
    g.lists[0].resolve(g.list(g.session("review", "2026-11-05T10:00:01.000000+00:00")));
    await g.h.settle();
    await g.h.advance(1499);
    assert.equal(g.lists.length, 1);
    await g.h.advance(1);
    assert.equal(g.lists.length, 2);
    g.h.events.dispatchEvent(new Event("pagehide"));
    assert.equal(g.lists[1].signal.aborted, true);
    g.lists[1].reject(new DOMException("cancelled", "AbortError"));
    await g.h.settle();
    await g.h.advance(3000);
    assert.equal(g.lists.length, 2, "Hidden pages do not poll");
    g.h.events.dispatchEvent(new Event("pageshow"));
    await g.h.settle();
    assert.equal(g.lists.length, 3);
    g.lists[2].resolve(g.list(g.session("review", "2026-11-05T10:00:01.000000+00:00")));
    await g.h.settle();
  } finally {
    g.h.close();
  }
});

test("A statement poll held across Apply cannot bring back the checklist or re-enable Apply", async () => {
  const g = statementHarness();
  try {
    g.lists[0].resolve(g.list(g.session("review", "2026-11-05T10:00:01.000000+00:00")));
    await g.h.settle();
    assert.equal(g.button("Review apply").props.disabled, false);
    await g.h.advance(1500);
    assert.equal(g.lists.length, 2, "This poll read the session before Apply");
    g.button("Review apply").props.onClick();
    g.h.render();
    g.button("Apply statement").props.onClick();
    await g.h.settle();
    assert.equal(g.button("Apply statement").props.disabled, true, "One Apply at a time");
    g.applies[0].resolve(g.session("applying", "2026-11-05T10:00:02.000000+00:00"));
    await g.h.settle();
    g.lists[1].resolve(g.list(g.session("review", "2026-11-05T10:00:01.000000+00:00")));
    await g.h.settle();
    assert.equal(g.applies.length, 1);
    assert.equal(
      g.button("Review apply")?.props.disabled ?? true,
      true,
      "The stale checklist cannot offer Apply again",
    );
  } finally {
    g.h.close();
  }
});

test("An applied statement reloads the dashboard once, however many polls see it", async () => {
  const g = statementHarness();
  try {
    g.lists[0].resolve(g.list(g.session("applying", "2026-11-05T10:00:02.000000+00:00")));
    await g.h.settle();
    assert.equal(g.reloads.count, 0);
    await g.h.advance(1500);
    g.lists[1].resolve(
      g.list({
        ...g.session("applied", "2026-11-05T10:00:03.000000+00:00"),
        result: { changed: 1, converted: 0, added: 0 },
      }),
    );
    await g.h.settle();
    assert.equal(g.reloads.count, 1);
    const events = g.reloads.events;
    await g.h.advance(1500);
    g.lists[2].resolve(
      g.list({
        ...g.session("applied", "2026-11-05T10:00:03.000000+00:00"),
        result: { changed: 1, converted: 0, added: 0 },
      }),
    );
    await g.h.settle();
    assert.equal(g.reloads.count, 1, "One data reload per applied statement");
    assert.equal(g.reloads.events, events, "Badges refresh once");
  } finally {
    g.h.close();
  }
});

test("Queue polls every 3 seconds while a statement is read, waits for the agent or applies, otherwise every 30", async () => {
  const h = hookHarness("../app/live/use-drafts.ts", {
    "../data": { reloadData: async () => {} },
    "./api": { api: {}, request: async () => ({}), isRemoved: () => false, rememberRemoved() {} },
    "./statements-api": { statementsApi: {} },
  });
  const { pollDelay } = h.exports;
  for (const state of ["reading", "applying", "agent_waiting"])
    assert.equal(pollDelay([], [{ state }]), 3000, state);
  for (const state of ["review", "found", "applied", "failed"])
    assert.equal(pollDelay([], [{ state }]), 30000, state);
  assert.equal(
    pollDelay([{ state: "added", receipt_reading: { state: "reading" } }], []),
    3000,
    "A receipt being read after a save keeps the fast poll",
  );
  assert.equal(pollDelay([{ state: "added", receipt_reading: { state: "question" } }], []), 30000);
  assert.equal(pollDelay([], [], null, { items: [{ followup: "waiting" }] }), 3000);
  assert.equal(pollDelay([], [], null, { items: [{ followup: "failed" }] }), 30000);
});

test("A committed action cannot close its form after a newer focus, key, pointer action or unmount", () => {
  const h = hookHarness("../app/live/interaction.ts");
  const guard = h.render((m) => m.useActionGuard());
  for (const event of ["onFocusCapture", "onKeyDownCapture", "onPointerDownCapture"]) {
    const ticket = guard.begin();
    assert.equal(guard.unchanged(ticket), true);
    guard.interaction[event]();
    assert.equal(guard.unchanged(ticket), false, event);
  }
  const ticket = guard.begin();
  h.close();
  assert.equal(guard.unchanged(ticket), false);
});

test("An inert disabled control cannot invalidate its own in-flight completion", () => {
  const h = hookHarness("../app/live/interaction.ts");
  try {
    h.render((m) => m.useActionGuard());
    const ticket = h.current.begin();
    h.current.interaction.onPointerDownCapture({
      target: { closest: (selector) => (selector === ":disabled" ? {} : null) },
    });
    assert.equal(h.current.unchanged(ticket), true);
    h.current.interaction.onPointerDownCapture({ target: { closest: () => null } });
    assert.equal(h.current.unchanged(ticket), false);
  } finally {
    h.close();
  }
});

test("A hand worker refusal keeps its reason, reclaims the form and checks again on Retry", async () => {
  const g = handHarness();
  try {
    g.holds.claim[0].resolve({ claim_token: "original", form: g.form });
    await g.h.settle();
    g.api.handAdd = async () => {
      throw Object.assign(Error("Worker refused this entry"), { terminal: true });
    };
    g.submit();
    await g.h.settle();
    g.holds.form[0].resolve({ ok: true, checks: [], new_accounts: [], proposal_hash: "checked" });
    await g.h.settle();
    assert.equal(
      g.calls.filter((call) => call[0] === "claim").length,
      2,
      "The worker consumed the original claim",
    );
    g.holds.claim[1].resolve({ claim_token: "renewed", form: g.form });
    await g.h.settle();
    assert.equal(g.button("Retry").props.disabled, false);
    assert.ok(JSON.stringify(g.h.current).includes("Worker refused this entry"));
    g.api.handAdd = async (_id, token, hash) => {
      g.calls.push(["add", token, hash]);
    };
    g.submit();
    await g.h.settle();
    assert.equal(g.calls.at(-1)[2], "renewed");
    g.holds.form
      .at(-1)
      .resolve({ ok: true, checks: [], new_accounts: [], proposal_hash: "rechecked" });
    await g.h.settle();
    assert.deepEqual(g.calls.at(-1), ["add", "renewed", "rechecked"]);
    const date = g.nodes().find((n) => n.type === "input" && n.props["aria-label"] === "Date");
    date.props.onChange({ target: { value: "2026-11-03" } });
    g.h.render();
    await g.h.advance(500);
    assert.equal(g.calls.at(-1)[2], "renewed", "Autosave uses the renewed claim too");
  } finally {
    g.holds.form?.forEach((hold) => hold.resolve({}));
    g.h.close();
  }
});

test("An uncertain Hand transport failure never reclaims an accepted worker draft", async () => {
  const g = handHarness();
  try {
    g.holds.claim[0].resolve({ claim_token: "original", form: g.form });
    await g.h.settle();
    g.api.handAdd = async () => {
      throw Error("Fictional network interruption");
    };
    g.submit();
    await g.h.settle();
    g.holds.form[0].resolve({ ok: true, checks: [], new_accounts: [], proposal_hash: "checked" });
    await g.h.settle();
    assert.equal(
      g.calls.filter((call) => call[0] === "claim").length,
      1,
      "An unknown result cannot pull queued work into a new claim",
    );
  } finally {
    g.holds.form?.forEach((hold) => hold.resolve({}));
    g.h.close();
  }
});
